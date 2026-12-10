"""Load an isolated AltTab dataset via real aiohttp routes and concurrent services."""
import argparse
import asyncio
import csv
import cProfile
import hashlib
import hmac
import json
import math
import random
import time
from collections import Counter
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from itertools import count
from pathlib import Path
from secrets import randbelow, token_urlsafe
from time import perf_counter
from urllib.parse import urlencode

import httpx
from aiogram import Bot
from aiohttp import web
from sqlalchemy import event, func, insert, select

from app.config import Settings
from app.domain.errors import DomainError
from app.miniapp import create_web_app
from app.overload import OverloadProtection
from app.persistence.models import Event, Match, PartyLobby, PartyMember, Reaction, User, UserGame, utcnow
from app.services.application import Services
from app.telegram.party_notices import party_notifications
from app.telegram.polling import profile_alerts
from scripts.seed_load import BASE, DatasetError, manifest, schema_name, scoped_db, user_row
from tests.telegram.harness import FakeSession, Harness

PREFIX = "/miniapp/api/"
ROUTES = {
    "bootstrap": ("GET", "bootstrap"), "feed": ("GET", "feed"), "me": ("GET", "me"),
    "party": ("GET", "party"), "party-filter": ("GET", "party?game=730"),
    "party-poll": ("GET", "party?catalog=0"),
    "notices": ("GET", "party/notices"), "matches": ("GET", "matches"), "patch": ("PATCH", "me"),
    "party-resize": ("POST", "party/resize/{id}"),
}
REQUEST_METRICS = ContextVar("bench_metrics", default=None)
MIX = ["feed"]*4 + ["party", "party-filter", "bootstrap", "me", "matches", "patch"]
OVERLOAD_MIX = ["party-poll"] * 5 + ["feed"] * 2 + ["notices"] * 3
ADMISSION_MIX = ["feed"] * 5 + ["bootstrap", "party-poll", "notices", "me", "patch", "party-resize"]
MIXES = {"mixed": MIX, "overload-mixed": OVERLOAD_MIX, "admission-mixed": ADMISSION_MIX}
ROUTE_CLASSES = {
    "heavy_read": {"feed", "bootstrap", "party", "party-filter", "party-poll"},
    "light_read": {"notices", "me", "matches"},
    "critical_write": {"patch", "party-resize"},
}


@dataclass
class RequestMetrics:
    sql: int = 0
    sql_ms: float = 0
    acquire_ms: float = 0
    connection_ms: float = 0
    handler_ms: float = 0


def instrument_database(engine):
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
            metrics.sql_ms += (perf_counter() - context.bench_start) * 1000


async def sample_loop_lag(samples, interval=0.01):
    loop = asyncio.get_running_loop()
    while True:
        deadline = loop.time() + interval
        await asyncio.sleep(interval)
        samples.append(max(0, loop.time() - deadline) * 1000)


def signed(token, tg):
    fields = {"auth_date":str(int(time.time())),"user":json.dumps(
        {"id":tg,"first_name":"Bench","username":f"player{tg}"})}
    payload = "\n".join(f"{k}={v}" for k,v in sorted(fields.items()))
    key = hmac.digest(b"WebAppData",token.encode(),"sha256")
    fields["hash"] = hmac.new(key,payload.encode(),hashlib.sha256).hexdigest()
    return {"Authorization":"tma "+urlencode(fields)}


@dataclass
class Sample:
    scenario: str
    concurrency: int
    route: str
    ms: float
    status: str
    ok: bool
    sql: int | None = None
    detail: str | None = None
    sql_ms: float | None = None
    acquire_ms: float | None = None
    connection_ms: float | None = None
    handler_ms: float | None = None
    response_bytes: int | None = None
    reason: str | None = None


def percentile(values,p):
    return round(sorted(values)[max(0,math.ceil(p*len(values))-1)],3) if values else None


async def hit(client,token,tg,route,index,scenario,concurrency,room=None):
    method,path=ROUTES[route]
    payload={"bio":f"Synthetic update {index}"} if method=="PATCH" else None
    if room:
        lobby, seats = room
        path = path.format(id=lobby)
        payload = {"seats": seats}
    t=perf_counter()
    metrics={}
    detail=None
    response_bytes = None
    reason = None
    try:
        response=await client.request(method,PREFIX+path,headers=signed(token,tg),json=payload)
        response_bytes = len(response.content)
        status=str(response.status_code)
        reason = response.headers.get("X-AltTab-Reason")
        if "X-Bench-Metrics" in response.headers:
            metrics = json.loads(response.headers["X-Bench-Metrics"])
        ok=response.status_code==200
        if ok:
            data=response.json()
            ok=(isinstance(data,list) if route in {"feed","matches"} else isinstance(data,dict))
            if route=="patch":
                ok=ok and data.get("saved") is True
            elif route=="bootstrap":
                ok=ok and data.get("profile",{}).get("registered") is True
            elif route=="me":
                ok=ok and data.get("registered") is True
            elif route == "party-resize":
                ok = ok and data.get("ok") is True
            elif route.startswith("party"):
                ok=ok and "lobbies" in data
            if not ok:
                status="bad_payload"
        if not ok:
            detail=response.text[:300]
    except (httpx.HTTPError,ValueError) as e:
        status=type(e).__name__
        ok=False
        detail=str(e)[:300]
    return Sample(scenario,concurrency,route,1000*(perf_counter()-t),status,ok,
                  detail=detail,response_bytes=response_bytes,reason=reason,**metrics)


def latency_breakdown(samples):
    good = [sample.ms for sample in samples if sample.ok]
    rejected = [sample.ms for sample in samples if sample.status in {"429", "503"}]
    return {"attempts": len(samples), "successes": len(good), "rejected": len(rejected),
            "success_pct": round(100 * len(good) / len(samples), 2),
            "errors": dict(Counter(sample.status for sample in samples if not sample.ok)),
            "reasons": dict(Counter(sample.reason or sample.status for sample in samples if not sample.ok)),
            **{f"{prefix}{label}_ms": percentile(latencies, quantile)
               for prefix, latencies in (("", good), ("rejected_", rejected))
               for label, quantile in (("p50", .5), ("p95", .95), ("p99", .99))}}


async def resize_targets(db):
    async with db.session() as session:
        return (await session.execute(select(User.telegram_id, PartyLobby.id, PartyMember.seats)
            .join(PartyLobby, PartyLobby.leader_id == User.id)
            .join(PartyMember, PartyMember.user_id == User.id)
            .where(PartyLobby.capacity >= 3, PartyLobby.expires_at > utcnow(),
                   PartyLobby.id == PartyMember.lobby_id, PartyLobby.id.in_(
                       select(PartyMember.lobby_id).group_by(PartyMember.lobby_id).having(func.count() == 1),
                   )).order_by(PartyLobby.id))).all()


async def run_load(client,token,actors,args,scenario,concurrency,protection=None,*,recovery=False,rooms=()):
    rng=random.Random(args.seed)
    routes = MIXES.get(scenario, [scenario])
    rate = None if recovery else args.arrival_rate
    targets = iter(rooms)
    plan = []
    for i in range(16 if recovery else args.requests):
        route = rng.choice(routes)
        tg = actors[0] if args.hot_user and not recovery else actors[i % len(actors)]
        room = None
        if route == "party-resize":
            target = next(targets, None)
            if target is None:
                raise DatasetError("Not enough live solo lobbies for the resize requests")
            tg, lobby, seats = target
            room = (lobby, 2 if seats == 1 else 1)
        plan.append((route, tg, room))
    # warm up separately, not included in timing
    warmup = await asyncio.gather(*(hit(client,token,tg,route,i,scenario,concurrency)
                                    for i,(route,tg,room) in enumerate(plan[:0 if recovery else min(4,concurrency)])
                                    if room is None))
    if protection:
        for gate in protection.lanes.values():
            gate.peak_waiting = gate.waiting
        rejected_before = protection.rejected.copy()
    next_job=iter(enumerate(plan))
    samples=[]
    skipped = 0
    async def worker():
        for i,(route,tg,room) in next_job:
            samples.append(await hit(client,token,tg,route,i,scenario,concurrency,room))
    async def send(i, route, tg, room):
        samples.append(await hit(client, token, tg, route, i, scenario, concurrency, room))
    start=perf_counter()
    cpu_start = time.process_time()
    lag = []
    lag_task = asyncio.create_task(sample_loop_lag(lag))
    try:
        if rate is None:
            await asyncio.gather(*(worker() for _ in range(min(concurrency, len(plan)))))
        else:
            pending = set()
            async with asyncio.TaskGroup() as arrivals:
                for i, (route, tg, room) in next_job:
                    await asyncio.sleep(max(0, start + i / rate - perf_counter()))
                    if len(pending) >= concurrency:
                        skipped += 1
                        continue
                    task = arrivals.create_task(send(i, route, tg, room))
                    pending.add(task)
                    task.add_done_callback(pending.discard)
    finally:
        lag_task.cancel()
        await asyncio.gather(lag_task, return_exceptions=True)
    elapsed=perf_counter()-start
    cpu_percent = 100 * (time.process_time() - cpu_start) / elapsed
    good=[s.ms for s in samples if s.ok]
    sql=[s.sql for s in samples if s.ok and s.sql is not None]
    breakdown={}
    for route in sorted({s.route for s in samples}):
        subset=[s for s in samples if s.route==route]
        breakdown[route] = latency_breakdown(subset)
    classes = {}
    for category, routes in ROUTE_CLASSES.items():
        subset = [sample for sample in samples if sample.route in routes]
        if subset:
            classes[category] = latency_breakdown(subset)
    summary=dict(scenario=scenario,concurrency=concurrency,requests=len(samples),successes=len(good),
                 errors=dict(Counter(s.status for s in samples if not s.ok)),
                 elapsed_s=round(elapsed,3),rps=round(len(samples)/elapsed,2),
                 successful_rps=round(len(good)/elapsed,2),
                 p50_ms=percentile(good,.5),p95_ms=percentile(good,.95),p99_ms=percentile(good,.99),
                 all_p95_ms=percentile([s.ms for s in samples],.95),
                 mean_sql=round(sum(sql)/len(sql),2) if sql else None,route_breakdown=breakdown,
                 class_breakdown=classes)
    summary.update(
        arrival_rate=rate, recovery=recovery, offered=len(plan), client_skipped=skipped,
        offered_rps=round(len(plan) / (len(plan) / rate if rate else elapsed), 2),
        cpu_percent_one_core=round(cpu_percent, 1),
        cpu_ms_per_request=round(1000 * (time.process_time() - cpu_start) / len(samples), 3),
        loop_lag_p95_ms=percentile(lag, .95),
        loop_lag_max_ms=round(max(lag), 3) if lag else None,
        warmup_errors=dict(Counter(s.status for s in warmup if not s.ok)),
    )
    for metric in ("sql_ms", "acquire_ms", "connection_ms", "handler_ms", "response_bytes"):
        values = [getattr(s, metric) for s in samples if s.ok and getattr(s, metric) is not None]
        summary[f"{metric}_p95"] = percentile(values, .95)
    if protection:
        summary["admission_peak_queue"] = {name: gate.peak_waiting for name, gate in protection.lanes.items()}
        summary["rejection_reasons"] = {"/".join(key): count
                                        for key, count in (protection.rejected - rejected_before).items()}
    print(json.dumps(summary,ensure_ascii=False),flush=True)
    return samples,summary


async def telegram_load(harness, actors, runtime_counts):
    for index in count():
        command = "/plusone" if index % 2 else "/id"
        await harness.update(actors[index % len(actors)], command)
        runtime_counts[command] += 1
        harness.session.calls.clear()
        await asyncio.sleep(.05)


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


async def main(args):
    if any((args.output / name).exists() for name in ("summary.json", "samples.csv", "cpu.prof")):
        raise SystemExit("Output already contains benchmark results; choose a fresh directory")
    db=scoped_db(args.schema)
    other_db=scoped_db(args.schema)
    runner=None
    bot=None
    samples=[]
    summaries=[]
    races=[]
    data={}
    started = False
    runtime_tasks = []
    runtime_counts = Counter()
    benchmark_metrics = {}
    protection = OverloadProtection(Settings(_env_file=None)) if args.protection else None
    profiler = cProfile.Profile() if args.profile_cpu else None
    try:
        data=await manifest(db,args.schema)
        await manifest(other_db,args.schema)
        service=Services(db, protection=protection)
        other=Services(other_db)
        fake=FakeSession()
        token="123456789:"+token_urlsafe(32)
        bot=Bot(token,session=fake)
        instrument_database(db.engine.sync_engine)

        @web.middleware
        async def metrics_middleware(request,handler):
            metrics = RequestMetrics()
            ctx = REQUEST_METRICS.set(metrics)
            start = perf_counter()
            try:
                try:
                    response=await handler(request)
                except web.HTTPException as exc:
                    metrics.handler_ms = (perf_counter() - start) * 1000
                    exc.headers["X-Bench-Metrics"] = json.dumps(asdict(metrics))
                    raise
                metrics.handler_ms = (perf_counter() - start) * 1000
                response.headers["X-Bench-Metrics"] = json.dumps(asdict(metrics))
                return response
            finally:
                REQUEST_METRICS.reset(ctx)

        app=create_web_app(service,bot)
        app.middlewares.insert(0,metrics_middleware)
        runner=web.AppRunner(app,access_log=None,handler_cancellation=True)
        await runner.setup()
        await web.TCPSite(runner,"127.0.0.1",args.port).start()
        args.output.mkdir(parents=True, exist_ok=True)
        started = True
        actors=[BASE+i for i in range(data["actors"])]
        if args.runtime_traffic:
            harness = Harness(service)
            runtime_tasks = [asyncio.create_task(telegram_load(harness, actors, runtime_counts)),
                             asyncio.create_task(party_notifications(bot, service.party, protection)),
                             asyncio.create_task(profile_alerts(bot, service.discovery, protection))]
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{args.port}",timeout=args.timeout,
                limits=httpx.Limits(max_connections=max(args.concurrency),max_keepalive_connections=max(args.concurrency)),
                trust_env=False) as client:
            if profiler:
                profiler.enable()
            try:
                for concurrency in args.concurrency:
                    for scenario in args.scenarios:
                        rooms = await resize_targets(db) if "party-resize" in MIXES.get(scenario, [scenario]) else ()
                        rows,summary=await run_load(client,token,actors,args,scenario,concurrency,protection,rooms=rooms)
                        samples.extend(rows)
                        summaries.append(summary)
                if args.arrival_rate:
                    await asyncio.sleep(1)
                    recovery = "admission-mixed" if "admission-mixed" in args.scenarios else "overload-mixed"
                    rooms = await resize_targets(db) if recovery == "admission-mixed" else ()
                    rows, summary = await run_load(client, token, actors, args, recovery, 1,
                                                   protection, recovery=True, rooms=rooms)
                    samples.extend(rows)
                    summaries.append(summary)
            finally:
                if profiler:
                    profiler.disable()
                for task in runtime_tasks:
                    task.cancel()
                for result in await asyncio.gather(*runtime_tasks, return_exceptions=True):
                    if isinstance(result, Exception):
                        raise result
                benchmark_metrics["pool"] = db.pool_snapshot()
                if protection:
                    benchmark_metrics["protection"] = protection.snapshot()
                    benchmark_metrics["admission_config"] = {
                        name: {"slots": lane.slots, "queue": lane.queue, "wait_s": lane.wait}
                        for name, lane in protection.lanes.items()
                    }
            if args.race_rounds:
                base=900_000_000_000+randbelow(1_000_000_000)*1000
                # Run groups concurrently using bounded independent pools.
                for offset in range(0,args.race_rounds,args.race_parallel):
                    rows=await asyncio.gather(*(asyncio.wait_for(race(db,other,service,client,token,base+5*i,i+1),timeout=args.timeout*4)
                        for i in range(offset,min(offset+args.race_parallel,args.race_rounds))),return_exceptions=True)
                    for i,row in enumerate(rows):
                        if isinstance(row,BaseException):
                            races.append(dict(round=offset+i+1,scenario="setup_or_verification",ok=False,error=type(row).__name__,message=str(row)))
                        else:
                            races.extend(row)
                print(f"Race checks: {sum(r['ok'] for r in races)}/{len(races)} passed",flush=True)
    except DatasetError as error:
        raise SystemExit(str(error)) from None
    finally:
        if runner:
            await runner.cleanup()
        if bot:
            await bot.session.close()
        await other_db.engine.dispose()
        await db.engine.dispose()
        if started:
            if profiler:
                profiler.dump_stats(str(args.output / "cpu.prof"))
            (args.output/"summary.json").write_text(json.dumps({"dataset":data,"schema":args.schema,
                "hot_user":args.hot_user,"route_seed":args.seed,"profile_cpu":args.profile_cpu,
                "summary":summaries,"race_checks":races,"runtime_metrics":benchmark_metrics,
                "telegram_updates":dict(runtime_counts)},ensure_ascii=False,indent=2),encoding="utf-8")
            with (args.output/"samples.csv").open("w",newline="",encoding="utf-8-sig") as f:
                writer=csv.DictWriter(f,fieldnames=list(Sample.__dataclass_fields__))
                writer.writeheader()
                writer.writerows(asdict(s) for s in samples)
    allowed = {"429", "503"} if args.protection else set()
    if (any(not s.ok and s.status not in allowed for s in samples) or any(not r["ok"] for r in races)
            or any(set(row["warmup_errors"]) - allowed or row["client_skipped"]
                   or row["recovery"] and row["errors"] for row in summaries)):
        raise SystemExit(1)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--schema",type=schema_name,required=True)
    p.add_argument("--output",type=Path,required=True)
    p.add_argument("--concurrency",type=int,nargs="+",default=[1,8,16,32])
    p.add_argument("--requests",type=int,default=128,help="Requests per scenario per concurrency level")
    p.add_argument("--scenarios",nargs="*",choices=[*ROUTES,*MIXES],default=["bootstrap","feed","party","party-filter","patch","mixed"])
    p.add_argument("--hot-user",action="store_true",help="All HTTP requests use one user")
    p.add_argument("--race-rounds",type=int,default=8)
    p.add_argument("--race-parallel",type=int,default=2)
    p.add_argument("--port",type=int,default=8875)
    p.add_argument("--timeout",type=float,default=60)
    p.add_argument("--seed",type=int,default=42)
    p.add_argument("--profile-cpu",action="store_true",help="Save cpu.prof; run separately from latency measurements")
    p.add_argument("--protection", action="store_true", help="Enable real HTTP and Telegram admission and quotas")
    p.add_argument("--arrival-rate", type=float, help="Fixed HTTP requests per second, independent of responses")
    p.add_argument("--runtime-traffic", action="store_true", help="Also run Telegram updates and the +1 worker")
    a=p.parse_args()
    if not (a.concurrency and all(1<=n<=512 for n in a.concurrency) and 1<=a.requests<=100000
            and 0<=a.race_rounds<=1000 and 1<=a.race_parallel<=16 and 1<=a.port<=65535 and a.timeout>0
            and (a.arrival_rate is None or math.isfinite(a.arrival_rate) and a.arrival_rate > 0)):
        p.error("Invalid load settings")
    asyncio.run(main(a))
