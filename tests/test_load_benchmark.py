import asyncio
import json
from contextlib import asynccontextmanager
from time import perf_counter
from types import SimpleNamespace

import httpx
import pytest

from scripts import bench_prometheus, load_backend, seed_load
from scripts.bench_stress_workload import STRESS_ROUTES, WRITES, StressActors, stress_plan
from scripts.bench_workload import Job, Workload


def sample(status, *, sent=True, completed=True, ok=False, reason=None, outcome=None, uncertain=False):
    return load_backend.Sample("me", 1, 0, "me", 0, status, ok=ok, sent=sent, completed=completed,
                               ms=10 if sent else None, scheduled_latency_ms=18 if sent else None,
                               reason=reason, outcome=outcome, uncertain_write=uncertain)


def test_metrics_distinguish_offered_sent_completed_and_client_drops():
    result = load_backend.summarize([
        sample("200", ok=True), sample("429"), sample("503", reason="queue_full", outcome="rejected"), sample("500"),
        sample("timeout", completed=False), sample("client_drop", sent=False, completed=False, reason="inflight_limit"),
    ], 1, 2)
    assert (result["offered"], result["sent"], result["completed"], result["successful"]) == (6, 5, 4, 1)
    assert (result["offered_rps"], result["sent_rps"], result["completed_rps"], result["successful_rps"]) == (6, 2.5, 2, .5)
    assert result["timeouts"] == 1
    assert result["rejected"] == {"429": 1, "503": 1}
    assert result["unexpected_errors"] == {"500": 1}
    assert result["client_drops"] == {"inflight_limit": 1}
    assert result["latency"]["all_sent"]["from_schedule_ms"]["p99"] == 18
    assert load_backend.summarize([], 1, 1)["latency"]["successful"]["service_ms"]["p50"] is None


def test_infrastructure_503_does_not_count_as_expected_rejection():
    result = load_backend.summarize([
        sample("503", reason="admission_timeout", outcome="rejected"),
        sample("503", reason="pool_timeout", outcome="rejected"),
        sample("503", reason="execution_timeout", outcome="unknown", uncertain=True),
        sample("503"), sample("503", reason="admission_timeout", outcome="unknown", uncertain=True),
        sample("429", reason="rate_limit", outcome="rejected"),
    ], 1, 1)
    assert result["rejected"] == {"429": 1, "503": 1}
    assert result["http_statuses"] == {"503": 5, "429": 1}
    assert result["pool_timeouts"] == result["execution_timeouts"] == 1
    assert result["uncertain_writes"] == 2
    assert result["unexpected_errors"] == {"503": 4}
    assert result["infrastructure_errors"] == {
        "pool_timeout": 1, "execution_timeout": 1, "service_unavailable": 1, "uncertain_write": 1,
    }
    result["sample_limit_reached"] = False
    assert load_backend.capacity_assessment(result)["reasons"] == ["request_failures"]


@pytest.mark.parametrize("failure,uncertain", [(httpx.ReadTimeout, True), (httpx.ConnectTimeout, False)])
async def test_write_transport_timeout_is_uncertain_only_if_it_could_have_reached_backend(failure, uncertain):
    async def answer(request):
        raise failure("test", request=request)

    async with httpx.AsyncClient(base_url="http://127.0.0.1", transport=httpx.MockTransport(answer)) as client:
        start = perf_counter()
        result = await load_backend.hit(client, {2: {}}, {}, Job(1, "patch", 2, 1), start, start, "patch", 1)
    assert result.status == "timeout" and result.uncertain_write is uncertain


def test_capacity_excludes_fixture_exhaustion_sample_cap_and_generator_loss_but_not_user_pacing():
    good = sample("200", ok=True)
    paced = sample("client_drop", sent=False, reason="user_interval")
    exhausted = sample("client_drop", sent=False, reason="fixture_exhausted")
    late = sample("client_drop", sent=False, reason="scheduler_late")
    result = load_backend.summarize([good, *[paced] * 100], 1, 1)
    result["sample_limit_reached"] = False
    assert result["client_pacing"] == 100 and load_backend.capacity_assessment(result)["valid"]
    result = load_backend.summarize([good, paced, exhausted, late], 1, 1)
    result["sample_limit_reached"] = True
    assert load_backend.capacity_assessment(result)["reasons"] == [
        "fixture_exhausted", "sample_limit_reached", "generator_overload",
    ]


def test_stress_capacity_requires_every_planned_arrival_to_be_sent():
    good = sample("200", ok=True)
    paced = sample("client_drop", sent=False, completed=False, reason="user_interval")
    result = load_backend.summarize([good] * 1200 + [paced], 60, 60)
    result.update(sample_limit_reached=False, strict_arrivals=True)
    assert load_backend.capacity_assessment(result)["reasons"] == ["arrival_distribution"]


def test_stress_plan_fits_independent_lobby_fixtures_for_full_duration():
    actors = [(i, i + 100) for i in range(840)]
    fixtures = {route: [(*actor, index) for index, actor in enumerate(actors[:140])]
                for route in WRITES if route != "patch"}
    plan = stress_plan("stress-mixed", 160, 120, 42)
    assert len(plan) == 19_200 and plan == stress_plan("stress-mixed", 160, 120, 42)
    assert set(route for route, _ in plan) == STRESS_ROUTES["stress-mixed"]
    assert sum(route == "party-create" for route, _ in plan) == 96
    StressActors(actors, fixtures, plan)
    with pytest.raises(ValueError, match="independent fixtures"):
        StressActors(actors, {"party-create": fixtures["party-create"][:95]}, plan)


def test_isolation_keeps_two_writes_per_second_and_hot_actor_is_separate():
    for rate in (5, 40, 160):
        plan = stress_plan("stress-isolation", rate, 60, 42)
        assert all(sum(route in WRITES for route, _ in plan[start:start+rate]) == 2
                   for start in range(0, len(plan), rate))
    actors = [(i, i + 100) for i in range(840)]
    plan = stress_plan("stress-hot", 20, 4, 42)
    workload = StressActors(actors, {route: [(*actors[1], 1)] for route in WRITES if route != "patch"}, plan)
    assert sum(audience == "hot" for _, audience in plan) == 20
    for index, (route, audience) in enumerate(plan):
        job, reason = workload.pick(index, route, index / 20)
        assert reason is None and job.audience == audience
        assert (job.actor == actors[0][1]) == (audience == "hot")


def test_stress_cases_can_share_a_snapshot_without_repeating_other_levels(tmp_path):
    args = load_backend.parse_args(["--output", str(tmp_path), "--duration", "60", "--baseline-snapshot",
                                    "--stress-case", "stress-mixed:7.5:3", "--stress-case", "stress-isolation:160"])
    assert args.scenarios == ["stress-mixed", "stress-isolation"]
    assert args.stress_case == [("stress-mixed", 7.5, 3), ("stress-isolation", 160., 1)]


def test_resize_does_not_reuse_consumed_fixture():
    plan = Workload([(1, 2)], {"party-resize": [(1, 2, 5)]})
    job, reason = plan.pick(0, "party-resize", 0)
    assert job.target == 5 and reason is None
    assert plan.pick(1, "party-resize", 1) == (None, "fixture_exhausted")


def series(name, values, **labels):
    return {"metric": {"__name__": name, **labels}, "values": values}


async def test_prometheus_exports_raw_current_phase_scrapes_only(tmp_path):
    rows = [series(bench_prometheus.MARKER, [[10.1, "1"]], phase="previous"),
            series(bench_prometheus.MARKER, [[9.8, "1"], [10.5, "1"], [11.5, "1"], [12.2, "1"]], phase="current"),
            series("up", [[9.8, "1"], [10.1, "1"], [10.5, "1"], [11.5, "1"], [12.2, "1"]]),
            series("process_resident_memory_bytes", [[10.1, "42"], [10.5, "43"], [11.5, "44"], [12.2, "45"]])]

    async def answer(request):
        assert request.url.path == "/api/v1/query" and request.url.params["query"].endswith("[2002ms]")
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "matrix", "result": rows}})

    path = tmp_path / "prometheus" / "case.json"
    async with httpx.AsyncClient(base_url="http://127.0.0.1", transport=httpx.MockTransport(answer)) as client:
        result = await bench_prometheus.export_phase(client, "127.0.0.1:9464", "current", 10, 12, 9.8, path)
    assert result["valid"] and result["fresh_samples"] == 2
    exported = json.loads(path.read_text())["series"]
    assert all(row["metric"].get("phase") != "previous" for row in exported)
    assert all([stamp for stamp, _ in row["values"]] == [10.5, 11.5] for row in exported)


async def test_prometheus_preflight_ignores_previous_backend_and_failed_latest_scrape(monkeypatch):
    monkeypatch.setattr(bench_prometheus.time, "time", lambda: 10)
    rows = [series(bench_prometheus.MARKER, [[9, "1"]], phase="previous"),
            series("alttab_ready", [[9, "1"]]), series("up", [[9, "1"], [9.9, "0"]])]

    async def answer(request):
        if request.url.path == "/-/ready":
            return httpx.Response(200)
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "matrix", "result": rows}})

    async with httpx.AsyncClient(base_url="http://127.0.0.1", transport=httpx.MockTransport(answer)) as client:
        with pytest.raises(RuntimeError, match="current ready backend"):
            await bench_prometheus.wait_for_scrape(client, "127.0.0.1:9464", "current", timeout=.01)
        rows[0]["metric"]["phase"] = "current"
        with pytest.raises(RuntimeError, match="current ready backend"):
            await bench_prometheus.wait_for_scrape(client, "127.0.0.1:9464", "current", timeout=.01)
        rows[-1]["values"].pop()
        assert await bench_prometheus.wait_for_scrape(client, "127.0.0.1:9464", "current", timeout=.1) == 9


@pytest.mark.parametrize("unknown", [False, True])
async def test_recovery_waits_for_idle_checks_both_reads_and_never_retries_write(unknown):
    seen = []
    bio = "before"
    snapshots = 0

    async def answer(request):
        nonlocal bio, snapshots
        path = request.url.path
        if path == "/__bench/status":
            snapshots += 1
            busy = int(snapshots == 1)
            return httpx.Response(200, json={"health": {"ready": True, "workers": {"polling": True}},
                "process": {}, "pool": {"checked_out": busy},
                "runtime": {"lanes": {"heavy": {"active": busy, "waiting": busy}}}})
        if path == "/health/ready":
            return httpx.Response(200, json={"ready": True})
        seen.append((request.method, path))
        assert snapshots >= 2
        if request.method == "PATCH":
            bio = json.loads(request.content)["bio"]
            if unknown:
                return httpx.Response(503, headers={"X-AltTab-Reason": "pool_timeout", "X-AltTab-Outcome": "unknown"})
            return httpx.Response(200, json={"saved": True})
        return httpx.Response(200, json=[] if path.endswith("/feed") else {"registered": True})

    async def read_bio(_):
        return bio

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(scalar=read_bio)

    async with httpx.AsyncClient(base_url="http://127.0.0.1", transport=httpx.MockTransport(answer)) as client:
        rows, report = await load_backend.recovery_checks(client, client, client, SimpleNamespace(session=session),
                                                         "123:fake", (1, 2), {"polling"}, perf_counter(), timeout=2)
    assert seen == [("GET", "/miniapp/api/me"), ("GET", "/miniapp/api/feed"), ("PATCH", "/miniapp/api/me")]
    assert snapshots >= 3 and all(row.recovery for row in rows)
    assert report["checks"]["write_in_database"]
    assert report["ok"] is not unknown
    assert report["requests"]["uncertain_writes"] == int(unknown)


async def test_open_loop_preserves_offered_arrivals_during_slow_response():
    async def answer(_):
        await asyncio.sleep(.1)
        return httpx.Response(200, json={"registered": True})

    args = SimpleNamespace(seed=42, arrival_rate=500, duration=.016, requests=None,
                           hot_user=False, max_schedule_lag=1)
    async with httpx.AsyncClient(base_url="http://127.0.0.1", transport=httpx.MockTransport(answer)) as client:
        rows, result = await load_backend.run_load(client, "123:fake", [(1, 2)], {}, args, "me", 1)
    assert [row.index for row in rows] == list(range(8))
    assert result["offered_rps"] == 500
    assert result["successful"] == 1
    assert result["client_drops"] == {"inflight_limit": 7}
    assert result["latency"]["all_sent"]["from_schedule_ms"]["p95"] >= 100


async def test_backend_context_waits_for_graceful_exit(monkeypatch):
    events = []

    async def wait():
        events.append("wait")
        return 0

    async def start(*_, **kwargs):
        assert kwargs["stdin"] == asyncio.subprocess.PIPE
        return SimpleNamespace(stdin=SimpleNamespace(close=lambda: events.append("close")), wait=wait, returncode=0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    args = SimpleNamespace(port=8875, metrics_port=9464, provider_delay=.1, no_admission=False)
    async with load_backend.backend(args, "partyup_load_test", "123:fake"):
        events.append("requests")
    assert events == ["requests", "close", "wait"]


@pytest.mark.parametrize("url", ["postgresql://u:p@127.0.0.1/production", "postgresql://u:p@db/alttab_bench",
                                 "postgresql://u:p@127.0.0.1/alttab_bench?search_path=public"])
def test_benchmark_database_refuses_unisolated_targets(monkeypatch, url):
    monkeypatch.setenv("PARTYUP_BENCH_DATABASE_URL", url)
    with pytest.raises(SystemExit, match="dedicated local"):
        seed_load.database_url()


@pytest.mark.parametrize("marker, owner", [(None, "mine"), ("present", "different")])
async def test_cleanup_rejects_unmarked_or_foreign_schema(monkeypatch, marker, owner):
    schema = "partyup_load_test"

    async def execute(statement, parameters=None):
        assert not str(statement).startswith("DROP")
        return SimpleNamespace(one=lambda: (schema, marker))

    async def scalar(_):
        return {"owner": owner}

    async def dispose():
        pass

    @asynccontextmanager
    async def begin():
        yield SimpleNamespace(execute=execute, scalar=scalar)

    monkeypatch.setattr(seed_load, "scoped_db", lambda _: SimpleNamespace(engine=SimpleNamespace(begin=begin, dispose=dispose)))
    with pytest.raises(seed_load.DatasetError, match="Refusing cleanup"):
        await seed_load.cleanup_dataset(schema, "mine")
