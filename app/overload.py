"""Process-local admission, quotas and bounded runtime measurements."""
import asyncio
import logging
from collections import Counter, OrderedDict, deque
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from functools import wraps
from math import ceil
from time import monotonic

from .config import USER_BUCKETS
from .domain.errors import DomainError

log = logging.getLogger("app.runtime")


class Timing:
    def __init__(self, observer=None):
        self.count = 0
        self.recent_ms = deque(maxlen=512)
        self.observer = observer

    def add(self, seconds):
        self.count += 1
        self.recent_ms.append(seconds * 1000)
        if self.observer is not None:
            self.observer(seconds)

    def snapshot(self):
        ordered = sorted(self.recent_ms)
        return {"count": self.count, "p95_ms": round(ordered[ceil(len(ordered) * .95) - 1], 3) if ordered else None}


class AdmissionRejected(Exception):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class ProviderTimeout(DomainError):
    pass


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

    def take(self, policy, now):
        burst, refill = policy.burst, policy.refill
        self.tokens = min(burst, self.tokens + (now - self.used_at) * refill)
        self.used_at = now
        if self.tokens < 1:
            return max(1, ceil((1 - self.tokens) / refill))
        self.tokens -= 1
        return 0


class UserQuotas:
    def __init__(self, capacity, ttl=600, clock=monotonic, *, policies=USER_BUCKETS):
        self.capacity = capacity
        self.ttl = ttl
        self.clock = clock
        self.policies = policies
        self.buckets = OrderedDict()

    def expire(self, now=None):
        now = self.clock() if now is None else now
        while self.buckets and next(iter(self.buckets.values())).used_at <= now - self.ttl:
            self.buckets.popitem(last=False)

    def take(self, user_id, group):
        now = self.clock()
        self.expire(now)
        key = user_id, group
        policy = self.policies[group]
        bucket = self.buckets.get(key)
        if bucket is None:
            if len(self.buckets) >= self.capacity:
                # Preserve existing quotas even if many other valid identities are active.
                oldest = next(iter(self.buckets.values())).used_at
                return max(1, ceil(oldest + self.ttl - now)), "quota_store_full"
            bucket = self.buckets[key] = Bucket(policy.burst, now)
        self.buckets.move_to_end(key)
        return bucket.take(policy, now), "rate_limit"

    def refund(self, user_id, group):
        bucket = self.buckets[user_id, group]
        bucket.tokens = min(self.policies[group].burst, bucket.tokens + 1)


class OverloadProtection:
    def __init__(self, settings, *, telemetry=None):
        self.settings = settings
        wait = settings.admission_wait_timeout
        self.lanes = {
            "heavy": Lane(settings.admission_heavy_slots, settings.admission_heavy_queue, wait),
            "light": Lane(settings.admission_light_slots, settings.admission_light_queue, wait),
            "critical": Lane(settings.admission_critical_slots, settings.admission_critical_queue, wait),
            "external": Lane(settings.admission_external_slots, settings.admission_external_queue, wait),
            "psn": Lane(1, settings.admission_psn_queue, wait),
            # Only the fixed workers enqueue here. Let them take turns instead of timing each other out.
            "background": Lane(1, settings.admission_background_queue, None),
        }
        self.read_timeout = settings.admission_read_timeout
        self.quotas = UserQuotas(settings.user_quota_capacity, settings.user_quota_ttl, policies={
            group: getattr(settings, f"user_quota_{group}") for group in USER_BUCKETS
        })
        self.uncached_peers = UserQuotas(settings.ingress_peer_capacity, settings.user_quota_ttl,
                                        policies={"peer": settings.ingress_peer})
        self.ingress = {group: getattr(settings, f"ingress_{group}")
                        for group in ("heavy", "light", "critical", "external", "psn", "callback", "unverified")}
        now = monotonic()
        self.authentication = {name: Bucket(policy.burst, now) for name, policy in self.ingress.items()}
        self.rejected = Counter()
        self.wait_times = {}
        self.run_times = {}
        self.wait_histogram = telemetry.admission_wait if telemetry else None
        self.run_histogram = telemetry.admission_execution if telemetry else None
        self.loop_lag = Timing(telemetry.loop_lag.observe if telemetry else None)
        self.psn_metrics = None

    def reject(self, source, lane, reason):
        self.rejected[source, lane, reason] += 1

    def admits_authentication(self, group):
        return not self.authentication[group].take(self.ingress[group], monotonic())

    def background_slot(self):
        return self.admit("background", "background")

    @staticmethod
    def observe_time(timings, histogram, source, lane, seconds):
        key = source, lane
        if key not in timings:
            timings[key] = Timing(histogram.labels(*key).observe if histogram is not None else None)
        timings[key].add(seconds)

    @asynccontextmanager
    async def admit(self, source, lane):
        gate = self.lanes[lane]
        started = monotonic()
        try:
            await gate.acquire()
        except AdmissionRejected as error:
            self.reject(source, lane, error.reason)
            self.observe_time(self.wait_times, self.wait_histogram, source, lane, monotonic() - started)
            raise
        except asyncio.CancelledError:
            self.reject(source, lane, "admission_cancelled")
            self.observe_time(self.wait_times, self.wait_histogram, source, lane, monotonic() - started)
            raise
        entered = monotonic()
        self.observe_time(self.wait_times, self.wait_histogram, source, lane, entered - started)
        try:
            yield
        except asyncio.CancelledError:
            self.reject(source, lane, "execution_cancelled")
            raise
        finally:
            gate.release()
            self.observe_time(self.run_times, self.run_histogram, source, lane, monotonic() - entered)

    def snapshot(self):
        metrics = {
            "lanes": {name: dict(active=gate.active, waiting=gate.waiting, peak_waiting=gate.peak_waiting)
                      for name, gate in self.lanes.items()},
            "rejected": {"/".join(k): n for k, n in self.rejected.items()},
            "wait": {"/".join(k): timing.snapshot() for k, timing in self.wait_times.items()},
            "execution": {"/".join(k): timing.snapshot() for k, timing in self.run_times.items()},
            "loop_lag": self.loop_lag.snapshot(),
            "quota_entries": len(self.quotas.buckets),
        }
        if self.psn_metrics is not None:
            metrics.update(self.psn_metrics())
        return metrics

    async def monitor(self, db, *, worker):
        last_log = monotonic()
        while True:
            deadline = monotonic() + .1
            await asyncio.sleep(.1)
            now = monotonic()
            with worker.iteration():
                self.loop_lag.add(max(0, now - deadline))
                if now - last_log >= 30:
                    self.quotas.expire(now)
                    self.uncached_peers.expire(now)
                    log.info("Runtime metrics", extra={"event": "runtime", "runtime": self.snapshot(),
                                                       "pool": db.pool_snapshot()})
                    last_log = now
                worker.succeeded()


def optional_admission(protection, source, lane):
    return protection.admit(source, lane) if protection else nullcontext()


def bound_provider(fetch, seconds):
    if fetch is None:
        return None

    @wraps(fetch)
    async def bounded(*args, **kwargs):
        try:
            async with asyncio.timeout(seconds):
                return await fetch(*args, **kwargs)
        except TimeoutError:
            raise ProviderTimeout("Игровой сервис не ответил вовремя. Попробуй чуть позже.") from None

    return bounded
