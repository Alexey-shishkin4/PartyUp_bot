"""Process-local admission, quotas and bounded runtime measurements."""
import asyncio
import logging
from collections import Counter, OrderedDict, defaultdict, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from math import ceil
from time import monotonic

log = logging.getLogger("app.runtime")


class Timing:
    def __init__(self):
        self.count = 0
        self.recent_ms = deque(maxlen=512)

    def add(self, seconds):
        self.count += 1
        self.recent_ms.append(seconds * 1000)

    def snapshot(self):
        ordered = sorted(self.recent_ms)
        return {"count": self.count, "p95_ms": round(ordered[ceil(len(ordered) * .95) - 1], 3) if ordered else None}


class AdmissionRejected(Exception):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class Lane:
    def __init__(self, slots, queue, wait):
        self.slots = slots
        self.queue = queue
        self.wait = wait
        self.active = 0
        self.waiting = 0
        self.peak_waiting = 0
        self.semaphore = asyncio.Semaphore(slots)

    async def acquire(self):
        if not self.semaphore.locked():
            await self.semaphore.acquire()
        else:
            if self.waiting >= self.queue:
                raise AdmissionRejected("queue_full")
            self.waiting += 1
            self.peak_waiting = max(self.peak_waiting, self.waiting)
            try:
                async with asyncio.timeout(self.wait):
                    await self.semaphore.acquire()
            except TimeoutError:
                raise AdmissionRejected("admission_timeout") from None
            finally:
                self.waiting -= 1
        self.active += 1

    def release(self):
        self.active -= 1
        self.semaphore.release()


@dataclass
class Bucket:
    tokens: float
    used_at: float

    def take(self, burst, refill, now):
        self.tokens = min(burst, self.tokens + (now - self.used_at) * refill)
        self.used_at = now
        if self.tokens < 1:
            return max(1, ceil((1 - self.tokens) / refill))
        self.tokens -= 1
        return 0


USER_QUOTAS = {
    "heavy": (8, 2),
    "light": (24, 10),
    "write": (8, 3),
    "external": (4, .5),
    "media": (32, 12),
}

HTTP_INGRESS = {"heavy": (256, 160), "light": (128, 80), "external": (32, 24), "callback": (16, 8)}


class UserQuotas:
    def __init__(self, capacity, ttl=600, clock=monotonic):
        self.capacity = capacity
        self.ttl = ttl
        self.clock = clock
        self.buckets = OrderedDict()

    def expire(self, now=None):
        now = self.clock() if now is None else now
        while self.buckets and next(iter(self.buckets.values())).used_at <= now - self.ttl:
            self.buckets.popitem(last=False)

    def take(self, user_id, group):
        now = self.clock()
        self.expire(now)
        key = user_id, group
        burst, refill = USER_QUOTAS[group]
        bucket = self.buckets.get(key)
        if bucket is None:
            if len(self.buckets) >= self.capacity:
                # Preserve existing quotas even if many other valid identities are active.
                oldest = next(iter(self.buckets.values())).used_at
                return max(1, ceil(oldest + self.ttl - now)), "quota_store_full"
            bucket = self.buckets[key] = Bucket(burst, now)
        self.buckets.move_to_end(key)
        return bucket.take(burst, refill, now), "rate_limit"


class OverloadProtection:
    def __init__(self, settings):
        wait = settings.admission_wait_timeout
        self.lanes = {
            "heavy": Lane(settings.admission_heavy_slots, settings.admission_heavy_queue, wait),
            "light": Lane(settings.admission_light_slots, settings.admission_light_queue, wait),
            "external": Lane(settings.admission_external_slots, settings.admission_external_queue, wait),
            "background": Lane(1, 2, wait),
        }
        self.read_timeout = settings.admission_read_timeout
        self.quotas = UserQuotas(settings.user_quota_capacity)
        now = monotonic()
        self.authentication = {name: Bucket(burst, now) for name, (burst, _) in HTTP_INGRESS.items()}
        self.rejected = Counter()
        self.wait_times = defaultdict(Timing)
        self.run_times = defaultdict(Timing)
        self.loop_lag = Timing()

    def reject(self, source, lane, reason):
        self.rejected[source, lane, reason] += 1

    def admits_authentication(self, group):
        burst, rate = HTTP_INGRESS[group]
        return not self.authentication[group].take(burst, rate, monotonic())

    @asynccontextmanager
    async def admit(self, source, lane):
        gate = self.lanes[lane]
        started = monotonic()
        try:
            await gate.acquire()
        except AdmissionRejected as error:
            self.reject(source, lane, error.reason)
            self.wait_times[source, lane].add(monotonic() - started)
            raise
        except asyncio.CancelledError:
            self.reject(source, lane, "admission_cancelled")
            self.wait_times[source, lane].add(monotonic() - started)
            raise
        entered = monotonic()
        self.wait_times[source, lane].add(entered - started)
        try:
            yield
        except asyncio.CancelledError:
            self.reject(source, lane, "execution_cancelled")
            raise
        finally:
            gate.release()
            self.run_times[source, lane].add(monotonic() - entered)

    def snapshot(self):
        return {
            "lanes": {name: dict(active=gate.active, waiting=gate.waiting, peak_waiting=gate.peak_waiting)
                      for name, gate in self.lanes.items()},
            "rejected": {"/".join(k): n for k, n in self.rejected.items()},
            "wait": {"/".join(k): timing.snapshot() for k, timing in self.wait_times.items()},
            "execution": {"/".join(k): timing.snapshot() for k, timing in self.run_times.items()},
            "loop_lag": self.loop_lag.snapshot(),
            "quota_entries": len(self.quotas.buckets),
        }

    async def monitor(self, db):
        last_log = monotonic()
        while True:
            deadline = monotonic() + .1
            await asyncio.sleep(.1)
            now = monotonic()
            self.loop_lag.add(max(0, now - deadline))
            if now - last_log >= 30:
                self.quotas.expire(now)
                log.info("runtime metrics=%s pool=%s", self.snapshot(), db.pool_snapshot())
                last_log = now
