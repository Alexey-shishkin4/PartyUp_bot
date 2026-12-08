import asyncio
from types import SimpleNamespace

import httpx
import pytest

from scripts import load_backend, seed_load


def sample(status, *, sent=True, completed=True, ok=False, reason=None):
    return load_backend.Sample("me", 1, 0, "me", 0, status, ok=ok, sent=sent, completed=completed,
                               ms=10 if sent else None, scheduled_latency_ms=18 if sent else None, reason=reason)


def test_metrics_distinguish_offered_sent_completed_and_client_drops():
    result = load_backend.summarize([
        sample("200", ok=True), sample("429"), sample("503"), sample("500"),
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
    from contextlib import asynccontextmanager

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
