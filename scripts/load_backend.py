"""Run closed- and open-loop load against a separate AltTab backend process."""

import argparse
import asyncio
import hashlib
import hmac
import json
import math
import os
import platform
import random
import subprocess
import sys
import time
from collections import Counter
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from secrets import token_hex, token_urlsafe
from time import perf_counter
from urllib.parse import urlencode

import httpx
from prometheus_client import ProcessCollector
from sqlalchemy import event, func, insert, select, text
from sqlalchemy.exc import SQLAlchemyError

from app.domain.errors import DomainError
from app.persistence.models import Event, Match, PartyMember, Reaction, User, UserGame, utcnow
from app.services.application import Services
from scripts.bench_partyup import write_samples
from scripts.bench_prometheus import export_phase, wait_for_scrape
from scripts.bench_stress_policy import account_state, assess_stress, expected_fault
from scripts.bench_stress_workload import STRESS_ROUTES, StressActors, stress_plan
from scripts.bench_traffic_profile import (
    arrival_offsets, export_profile, incremental_samples, parse_profile, profile_summary,
)
from scripts.bench_workload import BASELINE_SUITE, MIXES, PREFIX, ROUTES, ROUTE_CLASSES, Job, Workload, prepare, verify_writes
from scripts.seed_load import (
    BASE, DATASETS, DatasetError, as_of, cleanup_dataset, create_dataset, manifest, schema_name, scoped_db, user_row,
)

REQUEST_METRICS = ContextVar("bench_metrics", default=None)
MAX_SAMPLES = 1_000_000
REJECTIONS = {"429", "503"}
ADMISSION_REASONS = {"queue_full", "admission_timeout", "ingress", "preauth_peer", "preauth_global", "quota_store_full"}
INFRASTRUCTURE_REASONS = {"pool_timeout", "execution_timeout", "body_timeout", "mock_queue_full"}
GENERATOR_DROP_LIMIT = .01
RECOVERY_TIMEOUT = 15

@dataclass
class RequestMetrics:
    sql: int = 0
    sql_ms: float = 0
    acquire_ms: float = 0
    connection_ms: float = 0
    handler_ms: float = 0
    injected_fault: str | None = None


def instrument_database(engine, explain=None):
    pool = engine.pool
    connect = pool.connect

    def timed_connect():
        metrics = REQUEST_METRICS.get()
        start = perf_counter()
        try:
            return connect()
        finally:
            if metrics is not None:
                metrics.acquire_ms += (perf_counter() - start) * 1000

    pool.connect = timed_connect

    @event.listens_for(pool, "checkout")
    def checkout(connection, record, proxy):
        metrics = REQUEST_METRICS.get()
        if metrics is not None:
            record.info["bench_checkout"] = metrics, perf_counter()

    @event.listens_for(pool, "checkin")
    def checkin(connection, record):
        if checkout_data := record.info.pop("bench_checkout", None):
            metrics, start = checkout_data
            metrics.connection_ms += (perf_counter() - start) * 1000

    @event.listens_for(engine, "before_cursor_execute")
    def start_sql(conn, cursor, statement, parameters, context, executemany):
        if (metrics := REQUEST_METRICS.get()) is not None:
            metrics.sql += 1
            context.bench_start = perf_counter()

    @event.listens_for(engine, "after_cursor_execute")
    def end_sql(conn, cursor, statement, parameters, context, executemany):
        if (metrics := REQUEST_METRICS.get()) is not None:
            elapsed = perf_counter() - context.bench_start
            metrics.sql_ms += elapsed * 1000
            if explain is not None and not executemany:
                explain(metrics, statement, parameters, elapsed)


def signed(token, tg):
    fields = {"auth_date":str(int(time.time())),"user":json.dumps(
        {"id":tg,"first_name":"Bench","username":f"player{tg}"})}
    payload = "\n".join(f"{k}={v}" for k,v in sorted(fields.items()))
    key = hmac.digest(b"WebAppData",token.encode(),"sha256")
    fields["hash"] = hmac.new(key,payload.encode(),hashlib.sha256).hexdigest()
    return {"Authorization":"tma "+urlencode(fields)}


def percentile(values,p):
    return round(sorted(values)[max(0,math.ceil(p*len(values))-1)],3) if values else None


@dataclass
class Sample:
    scenario: str
    concurrency: int
    index: int
    route: str
    scheduled_s: float
    status: str
    ok: bool = False
    ms: float | None = None
    schedule_lag_ms: float = 0
    scheduled_latency_ms: float | None = None
    sent: bool = False
    completed: bool = False
    reason: str | None = None
    response_bytes: int | None = None
    sql: int | None = None
    sql_ms: float | None = None
    acquire_ms: float | None = None
    connection_ms: float | None = None
    handler_ms: float | None = None
    user: int | None = None
    target: int | None = None
    result_id: int | None = None
    retry_after_seconds: int | None = None
    outcome: str | None = None
    uncertain_write: bool = False
    recovery: bool = False
    fixture_exhausted: bool = False
    phase: str | None = None
    repetition: int = 1
    audience: str = "ordinary"
    injected_fault: str | None = None
    expected_provider_fault: bool = False

    @property
    def failure(self):
        if self.ok or not self.sent:
            return None
        if self.expected_provider_fault:
            return "expected_provider_fault"
        if self.reason in INFRASTRUCTURE_REASONS:
            return self.reason
        if self.status in {"timeout", "transport_error"}:
            return self.status
        if self.outcome == "unknown":
            return "uncertain_write"
        if self.status == "429" and (self.reason, self.outcome) in {(None, None), ("rate_limit", "rejected")}:
            return "rate_limit"
        if self.status == "503" and self.outcome == "rejected" and (
            self.reason in ADMISSION_REASONS or self.route == "telegram" and self.reason == "telegram_admission"
        ):
            return "admission"
        return "service_unavailable" if self.status == "503" else "unexpected_response"


def quantiles(values):
    values = sorted(values)
    return {name: round(values[max(0, math.ceil(value * len(values)) - 1)], 3) if values else None
            for name, value in (("p50", .5), ("p95", .95), ("p99", .99))}


def summarize(samples, offer_seconds, drain_seconds):
    offered = len(samples)
    sent = sum(sample.sent for sample in samples)
    completed = sum(sample.completed for sample in samples)
    successful = sum(sample.ok for sample in samples)
    failures = [(sample, sample.failure) for sample in samples if sample.sent and not sample.ok]
    rejections = [sample for sample, failure in failures if failure in {"admission", "rate_limit"}]
    rejected = Counter(sample.status for sample in rejections)
    drops = Counter(sample.reason for sample in samples if not sample.sent)
    errors = Counter(sample.status for sample, failure in failures if failure not in {"admission", "rate_limit", "timeout", "expected_provider_fault"})
    infrastructure = Counter(failure for sample, failure in failures if failure in INFRASTRUCTURE_REASONS
                             or failure in {"service_unavailable", "transport_error", "uncertain_write"}
                             or sample.status.startswith("5") and failure == "unexpected_response")
    latency = {}
    for name, group in (("successful", [s for s in samples if s.ok]),
                        ("rejected", rejections),
                        ("all_sent", [s for s in samples if s.sent])):
        latency[name] = {"service_ms": quantiles([s.ms for s in group]),
                         "from_schedule_ms": quantiles([s.scheduled_latency_ms for s in group])}
    elapsed = max(offer_seconds, drain_seconds, .000001)
    return {
        "offered": offered, "sent": sent, "completed": completed, "successful": successful,
        "offered_rps": round(offered / max(offer_seconds, .000001), 3),
        "sent_rps": round(sent / elapsed, 3), "completed_rps": round(completed / elapsed, 3),
        "successful_rps": round(successful / elapsed, 3),
        "success_pct_of_offered": round(100 * successful / offered, 2) if offered else None,
        "client_drops": dict(drops), "rejected": {code: rejected[code] for code in sorted(REJECTIONS)},
        "http_statuses": dict(Counter(s.status for s in samples if s.completed)),
        "client_pacing": drops["user_interval"],
        "generator_drops": drops["scheduler_late"] + drops["inflight_limit"],
        "fixture_exhausted": sum(s.fixture_exhausted or s.reason == "fixture_exhausted" for s in samples),
        "infrastructure_errors": dict(infrastructure), "uncertain_writes": sum(s.uncertain_write for s in samples),
        "unexpected_uncertain_writes": sum(s.uncertain_write and not s.expected_provider_fault for s in samples),
        "expected_provider_failures": sum(s.expected_provider_fault for s in samples),
        "pool_timeouts": infrastructure["pool_timeout"], "execution_timeouts": infrastructure["execution_timeout"],
        "unexpected_errors": dict(errors), "timeouts": sum(s.status == "timeout" for s in samples),
        "reasons": dict(Counter(s.reason for s in samples if s.sent and s.reason)), "latency": latency,
        "schedule_lag_ms": quantiles([s.schedule_lag_ms for s in samples]),
        "max_schedule_lag_ms": round(max((s.schedule_lag_ms for s in samples), default=0), 3),
        "offer_seconds": round(offer_seconds, 6), "elapsed_seconds": round(elapsed, 6),
        "sql_per_success": quantiles([s.sql for s in samples if s.ok and s.sql is not None]),
        "pool_acquire_ms": quantiles([s.acquire_ms for s in samples if s.ok and s.acquire_ms is not None]),
        "response_bytes": quantiles([s.response_bytes for s in samples if s.response_bytes is not None]),
    }


def capacity_assessment(stats):
    drops = stats["generator_drops"]
    drop_fraction = drops / max(stats["sent"] + drops, 1)
    reasons = []
    if not stats["sent"]:
        reasons.append("no_sent_requests")
    if stats["fixture_exhausted"]:
        reasons.append("fixture_exhausted")
    if stats["sample_limit_reached"]:
        reasons.append("sample_limit_reached")
    p95_lag = stats["schedule_lag_ms"]["p95"] or 0
    if drop_fraction >= GENERATOR_DROP_LIMIT or p95_lag > stats.get("schedule_lag_budget_ms", math.inf):
        reasons.append("generator_overload")
    if stats.get("strict_arrivals") and (drops or stats["client_pacing"]):
        reasons.append("arrival_distribution")
    if (stats["unexpected_errors"] or stats["timeouts"]
            or stats.get("unexpected_uncertain_writes", stats["uncertain_writes"])):
        reasons.append("request_failures")
    if stats.get("prometheus_scraping") is False:
        reasons.append("prometheus_coverage")
    return {"valid": not reasons, "reasons": reasons, "generator_drop_fraction": drop_fraction,
            "generator_drop_limit": GENERATOR_DROP_LIMIT}


def response_ok(route, status, data):
    if route in {"party-create", "party-join"}:
        return status == 201 and isinstance(data, dict) and type(data.get("id")) is int
    if status != 200:
        return False
    if route in {"feed", "matches"}:
        return isinstance(data, list)
    if not isinstance(data, dict):
        return False
    if route in {"party-resize", "party-leave", "party-accept"}:
        return data.get("ok") is True
    if route in {"party", "party-filter", "party-poll"}:
        return "lobbies" in data
    if route == "bootstrap":
        return data.get("profile", {}).get("registered") is True
    if route == "patch":
        return data.get("saved") is True
    if route == "me":
        return data.get("registered") is True
    if route == "react":
        return "matched" in data and "feed" in data
    if route == "telegram":
        return data.get("outcome") == "handled"
    return bool(data)


async def hit(client, auth, etags, job, scheduled, start, scenario, concurrency, *, provider_fault="none"):
    method, path, payload = job.request()
    mutation = method not in {"GET", "HEAD", "OPTIONS"} and job.route != "telegram"
    sent_at = perf_counter()
    sample = Sample(scenario, concurrency, job.index, job.route, scheduled - start, "transport_error",
                    sent=True, schedule_lag_ms=(sent_at - scheduled) * 1000, user=job.user, target=job.target)
    tag = etags.get(job.actor) if job.route == "party-poll" else None
    headers = {**auth[job.actor], "If-None-Match": tag} if tag else auth[job.actor]
    try:
        response = await client.request(method, path, headers=headers, json=payload)
        sample.completed = True
        sample.status = str(response.status_code)
        sample.response_bytes = len(response.content)
        sample.reason = response.headers.get("X-AltTab-Reason")
        sample.outcome = response.headers.get("X-AltTab-Outcome")
        sample.uncertain_write = mutation and (sample.outcome == "unknown" or (
            response.status_code >= 500 and sample.outcome not in {"rejected", "timeout"}
        ))
        retry_after = response.headers.get("Retry-After", "")
        if retry_after.isascii() and retry_after.isdecimal() and len(retry_after) <= 10:
            sample.retry_after_seconds = int(retry_after)
        for key, value in json.loads(response.headers.get("X-Bench-Metrics", "{}")).items():
            if key in RequestMetrics.__dataclass_fields__:
                setattr(sample, key, value)
        sample.expected_provider_fault = expected_fault(
            job.route, provider_fault, sample.injected_fault, sample.status, sample.reason, sample.outcome,
        )
        if response.status_code == 304 and tag:
            sample.ok = True
        elif response.is_success:
            data = response.json()
            sample.ok = response_ok(job.route, response.status_code, data)
            if isinstance(data, dict) and type(data.get("id")) is int:
                sample.result_id = data["id"]
            if not sample.ok:
                sample.status = "bad_payload"
            elif job.route == "party-poll" and (tag := response.headers.get("ETag")):
                etags[job.actor] = tag
        if job.route == "slow-provider" and provider_fault != "none" and sample.ok:
            # A configured fault must never silently become a successful import.
            sample.ok = False
    except httpx.TimeoutException as error:
        sample.status, sample.reason = "timeout", type(error).__name__
        sample.uncertain_write = mutation and not isinstance(error, (httpx.ConnectTimeout, httpx.PoolTimeout))
    except httpx.HTTPError as error:
        sample.status, sample.reason = "transport_error", type(error).__name__
        sample.uncertain_write = mutation and not isinstance(error, httpx.ConnectError)
    except ValueError as error:
        sample.status, sample.reason = "bad_payload", type(error).__name__
    done = perf_counter()
    sample.ms = (done - sent_at) * 1000
    sample.scheduled_latency_ms = (done - scheduled) * 1000
    return sample


async def run_load(client, token, actors, fixtures, args, scenario, concurrency, *, workload=None,
                   index_offset=0, choices=None, etags=None, minimum_window=0, plan=None, schedule=None,
                   progress_path=None):
    rng = random.Random(args.seed)
    choices = choices or MIXES.get(scenario, [scenario])
    rate, duration, requested = args.arrival_rate, args.duration, args.requests
    workload = workload or Workload(actors, fixtures, hot=args.hot_user or scenario == "hot-user")
    auth = {actor: signed(token, actor) for _, actor in actors}
    etags = {} if etags is None else etags
    samples = []
    start = perf_counter()
    start_epoch = time.time()
    deadline = start + duration if duration is not None else None

    def choose(index, scheduled, drop=None):
        route, audience = plan[index] if plan else (
            choices[index % len(choices)] if scenario == "baseline-suite" else rng.choice(choices), "ordinary",
        )
        index += index_offset
        job, reason = workload.pick(index, route, scheduled, reserve=not drop)
        if drop or job is None:
            samples.append(Sample(scenario, concurrency, index, route, scheduled - start, "client_drop",
                                  schedule_lag_ms=(perf_counter()-scheduled)*1000, reason=drop or reason,
                                  fixture_exhausted=reason == "fixture_exhausted", audience=audience))
            return None
        return job

    async def send(job, scheduled):
        sample = await hit(client, auth, etags, job, scheduled, start, scenario, concurrency,
                           provider_fault=getattr(args, "provider_fault", "none"))
        sample.audience = job.audience
        workload.retry_after(job, sample.retry_after_seconds, perf_counter())
        samples.append(sample)

    if rate is None:
        indexes = count()

        async def worker():
            for index in indexes:
                # Keep smoke requests one-shot while allowing at least one 1 s Prometheus scrape.
                if getattr(args, "smoke", False) and getattr(args, "prometheus_port", None) and index == 1:
                    await asyncio.sleep(max(0, start + 1.25 - perf_counter()))
                if minimum_window and index == requested - 1:
                    await asyncio.sleep(max(0, start + minimum_window - perf_counter()))
                scheduled = perf_counter()
                if index >= (requested or MAX_SAMPLES) or deadline is not None and scheduled >= deadline:
                    return
                if job := choose(index, scheduled):
                    await send(job, scheduled)
                elif duration is not None:
                    await asyncio.sleep(.01)

        async with asyncio.TaskGroup() as running:
            for _ in range(concurrency):
                running.create_task(worker())
    else:
        arrivals = (len(schedule) if schedule is not None else
                    requested if duration is None else math.ceil(rate * duration))
        pending = set()
        next_progress = 60
        def checkpoint(path, rows):
            write_samples(path, rows, Sample, append=True)
        async with incremental_samples(progress_path, samples, checkpoint), asyncio.TaskGroup() as running:
            for index in range(arrivals):
                scheduled = start + (schedule[index] if schedule is not None else index / rate)
                if schedule is not None and schedule[index] >= next_progress:
                    print(f"Traffic profile: {next_progress}s / {duration:g}s; "
                          f"{index}/{arrivals} arrivals scheduled", flush=True)
                    next_progress += 60
                await asyncio.sleep(max(0, scheduled - perf_counter()))
                if perf_counter() - scheduled > args.max_schedule_lag:
                    drop = "scheduler_late"
                else:
                    drop = "inflight_limit" if len(pending) >= concurrency else None
                if job := choose(index, scheduled, drop):
                    task = running.create_task(send(job, scheduled))
                    pending.add(task)
                    task.add_done_callback(pending.discard)
        if plan:
            await asyncio.sleep(max(0, deadline - perf_counter()))
    elapsed = perf_counter() - start
    finished_at = start + elapsed
    finish_epoch = time.time()
    offer_seconds = duration or (requested / rate if rate is not None else elapsed)
    result = summarize(samples, offer_seconds, elapsed)
    by_route = {route: [sample for sample in samples if sample.route == route]
                for route in {sample.route for sample in samples}}
    result.update(scenario=scenario, concurrency=concurrency, arrival_rate=rate,
                  measurement_started_epoch=start_epoch, measurement_finished_epoch=finish_epoch,
                  _finished_at=finished_at,
                  sample_limit_reached=rate is None and duration is not None and len(samples) == MAX_SAMPLES,
                  routes={route: summarize(rows, offer_seconds, elapsed) for route, rows in sorted(by_route.items())},
                  classes={group: summarize([s for r in routes for s in by_route.get(r, [])], offer_seconds, elapsed)
                           for group, routes in ROUTE_CLASSES.items() if routes & by_route.keys()})
    if rate is not None:
        result["schedule_lag_budget_ms"] = args.max_schedule_lag * 1000
    if plan:
        result["strict_arrivals"] = True
        result["audiences"] = {
            audience: summarize([s for s in samples if s.audience == audience], offer_seconds, elapsed)
            for audience in {s.audience for s in samples}
        }
    if schedule is not None:
        result["traffic_profile"] = profile_summary(args.traffic_profile, samples, summarize)
    return sorted(samples, key=lambda sample: sample.index), result


async def race_users(db,base):
    async with db.session.begin() as s:
        pairs=(await s.execute(insert(User).returning(User.id,User.telegram_id),
                               [user_row(base+i) for i in range(5)])).all()
        ids=[uid for uid,_ in sorted(pairs,key=lambda x:x[1])]
        await s.execute(insert(UserGame),[dict(user_id=uid,app_id=730,selected=True) for uid in ids])
        await s.execute(insert(Event),[dict(actor_id=ids[0],target_id=ids[1],kind="impression"),
                                       dict(actor_id=ids[1],target_id=ids[0],kind="impression")])
    return ids


async def race(db,other,service,client,token,base,number):
    ids=await race_users(db,base)
    a,b,leader,p1,p2=ids
    results=[]
    async def together(label,*calls):
        start=perf_counter()
        gate=asyncio.Event()
        async def run(call):
            await gate.wait()
            return await call()
        tasks=[asyncio.create_task(run(call)) for call in calls]
        gate.set()
        values=await asyncio.gather(*tasks,return_exceptions=True)
        return values,round(1000*(perf_counter()-start),3)
    def record(label,ms,ok,values):
        results.append(dict(round=number,scenario=label,ms=ms,ok=bool(ok),
                            results=[type(v).__name__ if isinstance(v,BaseException) else v for v in values]))
    # Real HTTP PATCH + an independent Services instance, simulating a bot-origin operation.
    async def patch():
        r=await client.patch(PREFIX+"me",headers=signed(token,base),json={"bio":"Concurrent HTTP edit"})
        return r.status_code
    values,ms=await together("profile",patch,lambda:other.profiles.save_profile(
        base,None,username=f"player{base}",changes={"name":"Concurrent service edit"}))
    async with db.session() as s:
        row=await s.get(User,a)
        ok=row.bio=="Concurrent HTTP edit" and row.name=="Concurrent service edit"
    record("profile",ms,ok and values[0]==200 and values[1]==a,values)
    values,ms=await together("mutual_like",lambda:service.discovery.react(a,b,"like",fresh=True),
                            lambda:other.discovery.react(b,a,"like",fresh=True))
    async with db.session() as s:
        matches=await s.scalar(select(func.count()).select_from(Match).where(Match.low_id==min(a,b),Match.high_id==max(a,b)))
        likes=await s.scalar(select(func.count()).select_from(Reaction).where(Reaction.actor_id.in_([a,b]),
                    Reaction.target_id.in_([a,b]),Reaction.kind=="like"))
    record("mutual_like",ms,matches==1 and likes==2 and all(isinstance(v,dict) for v in values),values)
    lobby=await service.party.create(leader,730,1,1,"Synthetic race",True)
    offer1=await service.party.propose(p1,lobby,seats=1,consent=True)
    offer2=await service.party.propose(p2,lobby,seats=1,consent=True)
    values,ms=await together("last_seat",lambda:service.party.respond(leader,offer1,"accept",expected=(1,2,2)),
                            lambda:other.party.respond(leader,offer2,"accept",expected=(1,2,2)))
    async with db.session() as s:
        used=await s.scalar(select(func.sum(PartyMember.seats)).where(PartyMember.lobby_id==lobby))
    record("last_seat",ms,used==2 and sum(v is True for v in values)==1 and all(
        isinstance(v,(bool,DomainError)) for v in values),values)
    # Same player attempts to create two different lobbies.
    values,ms=await together("double_create",lambda:service.party.create(a,730,1,1,"Race A",True),
                            lambda:other.party.create(a,730,1,1,"Race B",True))
    async with db.session() as s:
        members=await s.scalar(select(func.count()).select_from(PartyMember).where(PartyMember.user_id==a))
    record("double_create",ms,members==1 and sum(type(v) is int for v in values)==1 and all(
        type(v) is int or isinstance(v,DomainError) for v in values),values)
    return results


def process_resources():
    values = {sample.name: sample.value for metric in ProcessCollector(registry=None).collect()
              for sample in metric.samples if sample.name == "process_resident_memory_bytes"}
    return {"cpu_seconds": time.process_time(), "rss_bytes": values.get("process_resident_memory_bytes")}


@asynccontextmanager
async def backend(args, schema, token, profile=None, explain=None):
    command = [sys.executable, "-m", "scripts.bench_runtime", "--schema", schema, "--port", str(args.port),
               "--metrics-port", str(args.metrics_port), "--provider-delay", str(args.provider_delay)]
    if args.no_admission:
        command.append("--no-admission")
    if profile:
        command.extend(("--profile", str(profile)))
    if explain:
        command.extend(("--explain", str(explain)))
    if getattr(args, "provider_fault", "none") != "none":
        command.extend(("--provider-fault", args.provider_fault))
    env = {**os.environ, "ALTTAB_BENCH_TOKEN": token, "PYTHONUNBUFFERED": "1"}
    child = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.PIPE, env=env)
    try:
        yield child
    finally:
        child.stdin.close()
        try:
            await asyncio.wait_for(child.wait(), timeout=110)
        except TimeoutError:
            child.kill()
            await child.wait()
            raise RuntimeError("Backend exceeded the graceful shutdown budget") from None
        if child.returncode:
            raise RuntimeError(f"Backend exited with code {child.returncode}")


async def ready(control, child):
    async with asyncio.timeout(45):
        while child.returncode is None:
            try:
                response = await control.get("/__bench/status")
                if response.status_code == 200:
                    return response.json()
            except httpx.TransportError:
                pass
            await asyncio.sleep(.1)
    raise RuntimeError("Backend exited before reporting readiness")


async def observe_resources(control, samples):
    while True:
        if state := await backend_status(control):
            samples.append({"epoch": time.time(), "backend": state["process"], "generator": process_resources()})
        await asyncio.sleep(1)


async def observe_postgres_waits(db, snapshots):
    while True:
        async with db.session() as session:
            rows = (await session.execute(text("""
                SELECT wait_event_type, wait_event, count(*) FROM pg_stat_activity
                WHERE datname = current_database() AND pid <> pg_backend_pid()
                  AND state = 'active' AND wait_event_type IS NOT NULL
                GROUP BY wait_event_type, wait_event
            """))).all()
        snapshots.append({"epoch": time.time(), "active_waits": [list(row) for row in rows]})
        await asyncio.sleep(.2)


def resources(before, after, intermediate, elapsed):
    result = {}
    for who in ("backend", "generator"):
        cpu_seconds = max(0, after[who]["cpu_seconds"] - before[who]["cpu_seconds"]) if after[who] else None
        result[who] = {"cpu_seconds": cpu_seconds,
                       "cpu_percent_one_core": None if cpu_seconds is None else 100 * cpu_seconds / max(.000001, elapsed),
                       "rss_peak_bytes": max((row[who]["rss_bytes"] for row in [before, *intermediate, after]
                                              if row[who] and row[who]["rss_bytes"] is not None), default=None)}
    return result


async def backend_status(control):
    try:
        response = await control.get("/__bench/status")
        if response.status_code in {200, 503}:
            state = response.json()
            if isinstance(state, dict) and {"health", "pool", "process", "runtime"} <= state.keys():
                return state
    except (httpx.HTTPError, ValueError):
        pass
    return None


async def recovery_checks(client, control, health, db, token, actor, required, started, *, timeout=RECOVERY_TIMEOUT,
                          write_index=-1):
    user, telegram = actor
    auth = {telegram: signed(token, telegram)}
    checks = dict.fromkeys(("readiness", "workers", "queues_idle", "pool_idle", "light_read", "heavy_read",
                            "write_ack", "write_in_database", "idle_after_probes"), False)
    samples = []

    async def wait_idle():
        while True:
            state = await backend_status(control)
            try:
                response = await health.get("/health/ready")
                payload = response.json()
                ready_now = response.status_code == 200 and isinstance(payload, dict) and payload.get("ready") is True
            except (httpx.HTTPError, ValueError):
                ready_now = False
            checks["readiness"] = bool(state and ready_now and state["health"].get("ready"))
            checks["workers"] = bool(state and all(state["health"]["workers"].get(name) for name in required))
            checks["pool_idle"] = bool(state and state["pool"].get("checked_out") == 0)
            checks["queues_idle"] = bool(state and (state["runtime"] is None or all(
                lane["active"] == lane["waiting"] == 0 for lane in state["runtime"]["lanes"].values()
            )))
            if all(checks[key] for key in ("readiness", "workers", "pool_idle", "queues_idle")):
                return
            await asyncio.sleep(.1)

    async def probe(route):
        job = Job(write_index, route, telegram, user)
        scheduled = perf_counter()
        try:
            sample = await hit(client, auth, {}, job, scheduled, started, "recovery", 1)
        except asyncio.CancelledError:
            done = perf_counter()
            samples.append(Sample("recovery", 1, len(samples), route, scheduled - started, "timeout",
                                  sent=True, reason="recovery_deadline", uncertain_write=route == "patch", recovery=True,
                                  ms=(done - scheduled) * 1000, scheduled_latency_ms=(done - scheduled) * 1000))
            raise
        sample.recovery = True
        sample.index = len(samples)
        samples.append(sample)
        return sample

    async def read(route):
        while True:
            sample = await probe(route)
            if sample.failure not in {"admission", "rate_limit"}:
                return sample.ok
            await asyncio.sleep(sample.retry_after_seconds or .1)

    failure = None
    try:
        async with asyncio.timeout(max(0, timeout - (perf_counter() - started))):
            await wait_idle()
            checks["light_read"] = await read("me")
            if checks["light_read"]:
                checks["heavy_read"] = await read("feed")
            if checks["heavy_read"]:
                checks["write_ack"] = (await probe("patch")).ok
                # Check the resulting state even if the client cannot determine the write outcome.
                async with db.session() as session:
                    bio = await session.scalar(select(User.bio).where(User.id == user))
                    checks["write_in_database"] = bio == f"Synthetic update {write_index}"
                await wait_idle()
                checks["idle_after_probes"] = True
    except TimeoutError:
        failure = "deadline"
    except SQLAlchemyError:
        failure = "database_check_failed"
    elapsed = perf_counter() - started
    return samples, {"ok": all(checks.values()), "seconds": elapsed, "deadline_seconds": timeout,
                     "checks": checks, "error": failure, "requests": summarize(samples, elapsed, elapsed)}


def commit_sha():
    if sha := os.environ.get("ALTTAB_BENCH_COMMIT"):
        return sha
    return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, check=True, text=True).stdout.strip()


def environment():
    limits = {}
    for name in ("cpu.max", "memory.max", "cpuset.cpus.effective"):
        path = Path("/sys/fs/cgroup") / name
        if path.is_file():
            limits[name] = path.read_text().strip()
    dirty = os.environ.get("ALTTAB_BENCH_DIRTY")
    if dirty is None:
        dirty = bool(subprocess.run(["git", "status", "--porcelain"], check=True, capture_output=True).stdout)
    else:
        dirty = dirty == "1"
    processor = platform.processor()
    cpuinfo = Path("/proc/cpuinfo")
    if not processor and cpuinfo.is_file():
        processor = next((line.partition(":")[2].strip() for line in cpuinfo.read_text().splitlines()
                          if line.startswith("model name")), "")
    return {"commit": commit_sha(), "worktree_dirty": dirty, "platform": platform.platform(), "machine": platform.machine(),
            "processor": processor, "logical_cpus": os.cpu_count(), "python": platform.python_version(),
            "container_limits": limits}


async def seed_options(args):
    source = {}
    if args.schema:
        db = scoped_db(args.schema)
        try:
            source = await manifest(db, args.schema)
        finally:
            await db.engine.dispose()
    users = source["users"] if source else (120 if args.smoke else args.dataset)
    actors = args.actors or source.get("actors", min(2048, max(48, users // 10)))
    if not 6 <= actors <= users - 10:
        raise ValueError("Use at least six load actors and leave at least ten background users")
    return dict(users=users, actors=actors, games=source.get("games", 30),
                lobbies=source.get("lobbies", min(users // 10, (users - actors) // 3)), seed=source.get("seed", args.seed),
                blocks_per_user=source.get("blocks_per_user", 10), reactions=source.get("reactions", 10),
                batch=source.get("batch", 500), as_of=args.as_of or utcnow().replace(microsecond=0))


async def run_case(args, options, scenario, concurrency, number):
    stress = scenario in STRESS_ROUTES
    traffic_profile = getattr(args, "traffic_profile", None)
    schedule = arrival_offsets(traffic_profile) if traffic_profile else None
    if (scenario == "baseline-suite" or stress) and args.as_of is None:
        # Keep the generated TTLs relative to the start of each independent seed on long matrices.
        options = {**options, "as_of": utcnow().replace(microsecond=0)}
    owner = token_hex(10)
    schema = f"partyup_load_run_{owner}"
    data = await create_dataset(argparse.Namespace(**options, schema=schema, owner=owner))
    data.pop("owner")
    db = scoped_db(schema)
    token = "123456789:" + token_urlsafe(32)
    profile = (args.output / f"backend-{number}.prof") if args.profile_cpu else None
    explain = (args.output / f"explain-{number}.json") if args.explain_sql else None
    try:
        await manifest(db, schema)
        async with db.session() as session:
            postgres = await session.scalar(text("SHOW server_version"))
            recovery_actor = (await session.execute(select(User.id, User.telegram_id).where(
                User.telegram_id >= BASE + data["actors"], User.active.is_(True),
            ).order_by(User.telegram_id).limit(1))).one()
        routes = set(STRESS_ROUTES.get(scenario, MIXES.get(scenario, [scenario])))
        if args.explain_sql and scenario in {"party", "party-filter", "party-poll"}:
            # Use the same roster of prepared lobbies as the baseline suite.
            routes.add("party-create")
        fixture_now = utcnow() if traffic_profile else options["as_of"]
        actors, fixtures, acceptances = await prepare(db, data["actors"], routes, fixture_now,
                                                      reserve_first=scenario == "stress-hot")
        if schedule is not None:
            plan = stress_plan(scenario, 1, len(schedule), args.seed)
        else:
            plan = stress_plan(scenario, args.arrival_rate, args.duration, args.seed) if stress else None
        stress_actors = StressActors(actors, fixtures, plan) if stress else None
        origin = f"http://127.0.0.1:{args.port}"
        instance = f"127.0.0.1:{args.metrics_port}"
        telemetry_file = Path("prometheus") / f"case-{number:03d}.json"
        prom_context = (httpx.AsyncClient(base_url=f"http://127.0.0.1:{args.prometheus_port}", timeout=3, trust_env=False)
                        if args.prometheus_port else nullcontext())
        async with backend(args, schema, token, profile, explain) as child, httpx.AsyncClient(
            base_url=origin, timeout=3, trust_env=False,
        ) as control, httpx.AsyncClient(
            base_url=origin, timeout=args.timeout, trust_env=False,
            limits=httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency),
        ) as client, httpx.AsyncClient(base_url=f"http://{instance}", timeout=3, trust_env=False) as health, prom_context as prom:
            initial = await ready(control, child)
            required = {"telegram_polling", "profile_alerts", "party_notifications", "database_probe"}
            if not args.no_admission:
                required.add("runtime_monitor")
            if initial["pid"] == os.getpid() or not all(initial["health"]["workers"].get(name) for name in required):
                raise RuntimeError("Benchmark backend process or worker readiness is invalid")
            phases = []
            index_offset = 0
            baseline_suite = scenario == "baseline-suite"
            workload = Workload(actors, fixtures) if baseline_suite else None
            etags = {} if baseline_suite else None
            warmup = None

            async def measure(name, route, requests=None, choices=None, minimum_window=0):
                nonlocal index_offset
                phase_args = args if requests is None else argparse.Namespace(**{**vars(args), "requests": requests})
                path = (telemetry_file.with_stem(f"{telemetry_file.stem}-{name}") if name else telemetry_file)
                baseline = None
                if prom is not None:
                    try:
                        baseline = await wait_for_scrape(prom, instance, schema)
                    except RuntimeError as error:
                        artifact = args.output / path
                        artifact.parent.mkdir(parents=True, exist_ok=True)
                        artifact.write_text(json.dumps({"phase": schema, "valid": False, "ready_scrape_epoch": None,
                                                        "error": str(error)}), encoding="utf-8")
                        raise
                snapshot = await backend_status(control)
                before = {"epoch": time.time(), "backend": (snapshot or initial)["process"], "generator": process_resources()}
                readings = []
                pg_waits = []
                monitor = asyncio.create_task(observe_resources(control, readings))
                wait_monitor = asyncio.create_task(observe_postgres_waits(db, pg_waits)) if explain else None
                try:
                    samples, stats = await run_load(client, token, actors, fixtures, phase_args, route, concurrency,
                                                    workload=stress_actors or workload, index_offset=index_offset,
                                                    choices=choices, etags=etags, minimum_window=minimum_window,
                                                    plan=plan, schedule=schedule,
                                                    progress_path=(args.output / f"partial-{number:03d}.csv"
                                                                   if traffic_profile else None))
                finally:
                    monitor.cancel()
                    await asyncio.gather(monitor, return_exceptions=True)
                    if wait_monitor is not None:
                        wait_monitor.cancel()
                        await asyncio.gather(wait_monitor, return_exceptions=True)
                index_offset += stats["offered"]
                generator_after = process_resources()
                final = await backend_status(control)
                after = {"epoch": time.time(), "backend": final["process"] if final else None, "generator": generator_after}
                start, end = stats["measurement_started_epoch"], stats["measurement_finished_epoch"]
                stats.update(resources=resources(before, after, readings, end - start), process_samples=[before, *readings, after],
                             runtime=final["runtime"] if final else None, pool=final["pool"] if final else None, phase=name)
                if stress:
                    stats["provider_fault"] = args.provider_fault
                if explain:
                    stats["postgres_wait_samples"] = [sample for sample in pg_waits if start <= sample["epoch"] <= end]
                # Export can wait for scrape ingestion while recovery runs, without including recovery samples.
                finished_at = stats.pop("_finished_at")
                export = export_profile if traffic_profile else export_phase
                exporter = (asyncio.create_task(export(prom, instance, schema, start, end, baseline, args.output / path))
                            if prom is not None else None)
                try:
                    recovery_samples, recovery = await recovery_checks(client, control, health, db, token, recovery_actor,
                                                                       required, finished_at, write_index=-len(phases)-1)
                finally:
                    if exporter is not None:
                        stats["prometheus"] = await exporter
                        stats["prometheus"]["artifact"] = path.as_posix()
                        stats["prometheus_scraping"] = stats["prometheus"]["valid"]
                checks = await verify_writes(db, samples, acceptances)
                phases.append((samples + recovery_samples, stats, recovery, checks))

            if baseline_suite:
                await measure("cold", scenario, len(BASELINE_SUITE), minimum_window=1.25 if prom else 0)
                warmup_args = argparse.Namespace(**{**vars(args), "requests": 2 * len(BASELINE_SUITE)})
                warmup_rows, warmup = await run_load(client, token, actors, fixtures, warmup_args, scenario, concurrency,
                                                      workload=workload, index_offset=index_offset, etags=etags)
                index_offset += warmup["offered"]
                warmup.pop("_finished_at")
                warmup["invariants"] = await verify_writes(db, warmup_rows, acceptances)
                await measure("warm", scenario)
                if args.baseline_mixed_requests:
                    await measure("mixed", "mixed", args.baseline_mixed_requests,
                                  choices=[route for route in MIXES["mixed"] if route != "slow-provider"])
            elif stress:
                # One warm pass with separate identities and no write fixtures or provider calls.
                warmup_routes = ["feed", "me", "party", "party-filter", "party-poll", "bootstrap"] * 2
                warm_options = argparse.Namespace(**{**vars(args), "arrival_rate": None, "duration": None,
                                                     "requests": len(warmup_routes)})
                warmup_rows, warmup = await run_load(client, token, actors[-32:], {}, warm_options, "baseline-suite", 1,
                                                      choices=warmup_routes)
                warmup.pop("_finished_at")
                warmup["invariants"] = {}
                if not all(s.ok for s in warmup_rows):
                    raise RuntimeError("Stress warmup failed")
                fault_users = [user for user, _ in actors]
                if args.provider_fault != "none":
                    fault_state = await account_state(db, fault_users)
                await measure(None, scenario)
                if args.provider_fault != "none":
                    rows, _, _, checks = phases[-1]
                    checks["provider_fault_observed"] = any(row.expected_provider_fault for row in rows)
                    checks["provider_no_write"] = fault_state == await account_state(db, fault_users)
            else:
                await measure(None, scenario)
            races = []
            if args.race_rounds and number == 1:
                other_db = scoped_db(schema)
                try:
                    service, other = Services(db), Services(other_db)
                    for offset in range(0, args.race_rounds, args.race_parallel):
                        races.extend(row for group in await asyncio.gather(*(race(
                            db, other, service, client, token, 900_000_000_000 + 5 * i, i + 1,
                        ) for i in range(offset, min(offset + args.race_parallel, args.race_rounds)))) for row in group)
                finally:
                    await other_db.engine.dispose()
        metadata = {"dataset": data, "pool_admission_settings": initial["settings"], "postgresql": postgres,
                    "backend_pid": initial["pid"], "generator_pid": os.getpid(), "schema": schema,
                    "workers": initial["health"]["workers"], "workers_drained": True}
        if warmup:
            metadata["warmup"] = warmup
        return phases, metadata, races
    finally:
        await db.engine.dispose()
        await cleanup_dataset(schema, owner)


async def main(args):
    if args.output.exists() and (not args.output.is_dir() or any(args.output.iterdir())):
        raise SystemExit("Output directory is not empty; choose a fresh path")
    options = await seed_options(args)
    manifest_data = {**environment(), "source_schema": args.schema, "workload": {
        "scenarios": args.scenarios, "concurrency": args.concurrency, "arrival_rate": args.arrival_rate,
        "requests": args.requests, "duration_seconds": args.duration, "seed": args.seed,
        "hot_user": args.hot_user, "admission_enabled": not args.no_admission, "profile_cpu": args.profile_cpu,
        "explain_sql": args.explain_sql, "repetitions": args.repetitions,
        "baseline_snapshot": args.baseline_snapshot,
        "baseline_mixed_requests": args.baseline_mixed_requests if "baseline-suite" in args.scenarios else 0,
        "provider_delay_seconds": args.provider_delay, "request_timeout_seconds": args.timeout,
        "provider_fault": args.provider_fault, "stress_rates": args.stress_rates, "stress_cases": args.stress_case,
        "traffic_profile": getattr(args, "traffic_profile", None),
        "max_schedule_lag_seconds": args.max_schedule_lag,
        "workload_warmup_requests": (2 * len(BASELINE_SUITE) if "baseline-suite" in args.scenarios else
                                     12 if set(args.scenarios) <= STRESS_ROUTES.keys() else 0),
    }, "cases": []}
    args.output.mkdir(parents=True, exist_ok=True)
    summaries = []
    csv_path = args.output / "samples.csv"
    number = 0
    snapshot = None
    invalid_stress = []

    def checkpoint():
        reports = {"manifest.json": manifest_data}
        if not args.profile_cpu:
            reports["summary.json"] = {"summary": summaries}
        for name, value in reports.items():
            temporary = args.output / f"{name}.tmp"
            temporary.write_text(json.dumps(value, indent=2), encoding="utf-8")
            temporary.replace(args.output / name)

    def checkpoint_case(phases, meta, races, scenario, concurrency, repetition):
        manifest_data["cases"].append({**meta, "scenario": scenario, "concurrency": concurrency, "repetition": repetition, "arrival_rate": args.arrival_rate})
        case_failures = []
        warmup = meta.get("warmup")
        for rows, metrics, recovery, checks in phases:
            capacity = capacity_assessment(metrics)
            failures = []
            if (metrics["unexpected_errors"] or metrics["timeouts"]
                    or metrics.get("unexpected_uncertain_writes", metrics["uncertain_writes"])):
                failures.append("request_failures")
            if not all(checks.values()) or not all(row["ok"] for row in races):
                failures.append("write_invariants")
            if not recovery["ok"]:
                failures.append("recovery_failed")
            if metrics.get("prometheus_scraping") is False:
                failures.append("prometheus_coverage")
            if metrics.get("traffic_profile"):
                observed = metrics.get("prometheus", {})
                bad = observed.get("health_bad_samples", {})
                if any(value for name, value in bad.items() if name != "up"):
                    failures.append("health_during_load")
                if len(observed.get("process_start_times", [])) > 1:
                    failures.append("process_restart")
            if warmup and metrics["phase"] != "cold" and (
                warmup["unexpected_errors"] or warmup["timeouts"] or warmup["uncertain_writes"]
                or not all(warmup["invariants"].values()) or not capacity_assessment(warmup)["valid"]
            ):
                failures.append("warmup_failed")
            if args.smoke and (not capacity["valid"]
                    or not args.arrival_rate and metrics["successful"] != metrics["offered"]
                    or args.arrival_rate and not (metrics["successful"] and sum(metrics["rejected"].values()))):
                failures.append("smoke_expectations")
            capacity["reasons"] = list(dict.fromkeys([*capacity["reasons"], *failures]))
            capacity["valid"] = not capacity["reasons"]
            if scenario in STRESS_ROUTES:
                experiment, backend_checks = assess_stress(capacity, failures, metrics.get("prometheus_scraping"))
                metrics.update(experiment=experiment, backend_checks=backend_checks)
            if scenario in STRESS_ROUTES and not capacity["valid"]:
                invalid_stress.append(f"{scenario} {metrics['arrival_rate']:g} RPS r={repetition}")
            if not args.profile_cpu:
                for sample in rows:
                    sample.phase, sample.repetition = metrics["phase"], repetition
                write_samples(csv_path, rows, Sample, append=True)
                summaries.append({**metrics, "repetition": repetition, "recovery": recovery, "invariants": checks,
                                  "race_checks": races, "capacity": capacity, "check_failures": failures})
            level = f"{metrics['arrival_rate']:g} RPS " if scenario in STRESS_ROUTES else ""
            print(f"{metrics['scenario']} {level}{metrics['phase'] or ''} c={concurrency} r={repetition}: "
                  f"{metrics['successful']}/{metrics['offered']} successful"
                  f"{'; capacity invalid: ' + ', '.join(capacity['reasons']) if not capacity['valid'] else ''}", flush=True)
            case_failures.extend(failures)
        checkpoint()
        return case_failures

    try:
        if args.baseline_snapshot:
            owner = token_hex(10)
            schema = f"partyup_load_seed_{owner}"
            await create_dataset(argparse.Namespace(**options, schema=schema, owner=owner))
            snapshot = (schema, owner)
            options = {**options, "snapshot": snapshot}
        stages = args.stress_case or [(scenario, rate, args.repetitions) for scenario in args.scenarios
                                     for rate in args.stress_rates or [args.arrival_rate]]
        for scenario, rate, repetitions in stages:
            args.arrival_rate = rate
            for concurrency, repetition in ((c, r) for c in args.concurrency for r in range(1, repetitions + 1)):
                number += 1
                phases, meta, races = await run_case(args, options, scenario, concurrency, number)
                case_failures = checkpoint_case(phases, meta, races, scenario, concurrency, repetition)
                if case_failures and scenario not in STRESS_ROUTES and scenario != "baseline-suite":
                    raise RuntimeError(f"Benchmark checks failed for {scenario}; see summary.json")
    finally:
        try:
            checkpoint()
            if not args.profile_cpu and not csv_path.exists():
                write_samples(csv_path, [], Sample)
        finally:
            if snapshot:
                await cleanup_dataset(*snapshot)
    if invalid_stress:
        raise SystemExit(f"Invalid stress cases saved in summary.json: {', '.join(invalid_stress)}")


def stress_case(value):
    scenario, separator, remainder = value.partition(":")
    rate, _, repetitions = remainder.partition(":")
    try:
        rate, repetitions = float(rate), int(repetitions or "1")
    except ValueError as error:
        raise argparse.ArgumentTypeError("Use scenario:RPS[:repetitions]") from error
    if not separator or scenario not in STRESS_ROUTES or not 0 < rate <= 100000 or not 1 <= repetitions <= 10:
        raise argparse.ArgumentTypeError("Invalid stress case")
    return scenario, rate, repetitions


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    dataset = parser.add_mutually_exclusive_group()
    dataset.add_argument("--schema", type=schema_name, help="Use the parameters of an existing seed manifest")
    dataset.add_argument("--dataset", type=int, choices=DATASETS, default=1000)
    request_limit = parser.add_mutually_exclusive_group()
    request_limit.add_argument("--requests", type=int)
    request_limit.add_argument("--duration", type=float, help="Duration of the offer window in seconds")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--concurrency", type=int, nargs="+", default=[1, 8, 16, 32])
    parser.add_argument("--scenarios", nargs="+", choices=[*ROUTES, *MIXES, *STRESS_ROUTES],
                        default=["bootstrap", "feed", "party", "mixed"])
    parser.add_argument("--repetitions", type=int, default=1)
    parser.add_argument("--baseline-mixed-requests", type=int, default=192)
    parser.add_argument("--baseline-snapshot", action="store_true", help="Clone independent schemas from a disposable seed")
    parser.add_argument("--hot-user", action="store_true")
    parser.add_argument("--race-rounds", type=int, default=0)
    parser.add_argument("--race-parallel", type=int, default=2)
    parser.add_argument("--port", type=int, default=8875)
    parser.add_argument("--metrics-port", type=int, default=9464)
    parser.add_argument("--prometheus-port", type=int)
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--actors", type=int)
    parser.add_argument("--as-of", type=as_of)
    parser.add_argument("--profile-cpu", action="store_true", help="Only publish an independent backend profile")
    parser.add_argument("--explain-sql", action="store_true", help="Capture real SELECT plans in a separate diagnostic run")
    parser.add_argument("--no-admission", action="store_true", help="Diagnostic comparison without admission or quotas")
    parser.add_argument("--protection", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--runtime-traffic", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--arrival-rate", type=float, help="Fixed offered requests per second")
    parser.add_argument("--traffic-profile", type=parse_profile, help="Continuous RPS:seconds[,RPS:seconds...]")
    parser.add_argument("--stress-rates", type=float, nargs="+", help="Open-loop levels in one disposable stack")
    parser.add_argument("--stress-case", type=stress_case, action="append", help="Stage as scenario:RPS[:repetitions]")
    parser.add_argument("--max-schedule-lag", type=float, default=.1)
    parser.add_argument("--provider-delay", type=float, default=.5)
    parser.add_argument("--provider-fault", choices=("none", "timeout", "429"), default="none")
    parser.add_argument("--smoke", action="store_true", help="120 profiles and short closed/open-loop verification")
    args = parser.parse_args(argv)
    if args.traffic_profile:
        if (args.requests is not None or args.duration is not None or args.arrival_rate is not None
                or args.stress_rates or args.stress_case or args.scenarios != ["stress-mixed"]
                or args.provider_fault != "none" or args.prometheus_port is None):
            parser.error("Traffic profile requires stress-mixed and Prometheus; do not combine with other schedules")
        args.duration = sum(seconds for _, seconds in args.traffic_profile)
        args.arrival_rate = sum(rate * seconds for rate, seconds in args.traffic_profile) / args.duration
    if args.requests is None and args.duration is None:
        args.requests = 128
    if args.stress_case:
        args.scenarios = list(dict.fromkeys(case[0] for case in args.stress_case))
    ports = [args.port, args.metrics_port] + ([args.prometheus_port] if args.prometheus_port is not None else [])
    stress = set(args.scenarios) <= STRESS_ROUTES.keys()
    rates = ([case[1] for case in args.stress_case] if args.stress_case else args.stress_rates
             or ([args.arrival_rate] if args.arrival_rate is not None else []))
    if (not all(1 <= value <= 512 for value in args.concurrency)
            or not all(1 <= port <= 65535 for port in ports) or len(set(ports)) != len(ports)
            or not all(math.isfinite(value) and value > 0 for value in (args.timeout, args.max_schedule_lag))
            or not math.isfinite(args.provider_delay) or args.provider_delay < 0
            or not 0 <= args.race_rounds <= 1000 or not 1 <= args.race_parallel <= 16
            or args.protection and args.no_admission
            or args.actors is not None and args.actors < 6
            or not 1 <= args.repetitions <= 10 or not 0 <= args.baseline_mixed_requests <= MAX_SAMPLES
            or args.explain_sql and (args.profile_cpu or "baseline-suite" in args.scenarios or args.smoke)
            or args.baseline_snapshot and not (stress or args.scenarios == ["baseline-suite"])
            or bool(set(args.scenarios) & STRESS_ROUTES.keys()) and not stress
            or args.stress_rates and (not stress or args.arrival_rate is not None)
            or args.stress_case and (args.stress_rates or args.arrival_rate is not None
                                    or len({case[:2] for case in args.stress_case}) != len(args.stress_case))
            or args.provider_fault != "none" and args.scenarios != ["stress-providers"]
            or stress and (not rates or not args.duration or args.no_admission or args.hot_user or args.smoke
                           or args.profile_cpu or args.explain_sql or args.race_rounds)
            or "baseline-suite" in args.scenarios and (args.arrival_rate or args.duration or args.hot_user or args.profile_cpu
                or args.requests % len(BASELINE_SUITE) or args.no_admission)
            or args.requests is not None and not 1 <= args.requests <= MAX_SAMPLES
            or args.duration is not None and not (0 < args.duration <= 3600)
            or any(not 0 < rate <= 100000 for rate in rates)
            or args.duration and any(args.duration * rate > MAX_SAMPLES for rate in rates)):
        parser.error("Invalid benchmark settings")
    return args


async def run(args):
    if not args.smoke:
        await main(args)
        return
    original = args.output
    args.concurrency, args.requests, args.duration = [2], 2, None
    args.scenarios = ["bootstrap", "feed", "party", "party-poll", "patch", "react", "party-create", "party-join",
                      "party-accept", "party-leave", "party-resize", "telegram", "slow-provider", "mixed"]
    args.output = original / "closed"
    await main(args)
    args.output, args.arrival_rate, args.concurrency = original / "open", 70, [64]
    args.requests, args.duration, args.scenarios = None, 2.0, ["hot-user"]
    await main(args)


if __name__ == "__main__":
    try:
        asyncio.run(run(parse_args()))
    except DatasetError as error:
        raise SystemExit(str(error)) from None
