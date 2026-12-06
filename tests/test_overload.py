import asyncio
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import text

from app.config import Settings
from app.miniapp import authenticate, create_web_app, headers
from app.miniapp_limits import http_admission
from app.overload import AdmissionRejected, OverloadProtection, UserQuotas
from app.persistence.database import Database
from app.services.application import Services
from tests.telegram.harness import Harness
from tests.test_miniapp import signed

TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijk"


def settings(**options):
    return Settings(_env_file=None, **options)


def make_app(protection):
    return web.Application(middlewares=[
        headers, http_admission(protection, authenticate, SimpleNamespace(token=TOKEN), None),
    ])


async def test_admission_is_bounded_and_releases_on_cancellation_and_exception():
    protection = OverloadProtection(settings(admission_heavy_slots=1, admission_heavy_queue=1,
                                             admission_wait_timeout=.08))
    entered = asyncio.Event()
    pending = asyncio.Event()

    async def hold():
        async with protection.admit("http", "heavy"):
            entered.set()
            await asyncio.Future()

    async def queued():
        pending.set()
        async with protection.admit("telegram", "heavy"):
            pytest.fail("Cancelled waiter must not be admitted")

    owner = asyncio.create_task(hold())
    await asyncio.wait_for(entered.wait(), 1)
    waiter = asyncio.create_task(queued())
    await pending.wait()
    assert protection.lanes["heavy"].waiting == 1
    with pytest.raises(AdmissionRejected, match="queue_full"):
        async with protection.admit("http", "heavy"):
            pass
    async with protection.admit("http", "light"):
        assert protection.lanes["light"].active == 1
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    with pytest.raises(AdmissionRejected, match="admission_timeout"):
        async with protection.admit("http", "heavy"):
            pass
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner
    with pytest.raises(RuntimeError, match="handler error"):
        async with protection.admit("http", "heavy"):
            raise RuntimeError("handler error")
    assert protection.lanes["heavy"].active == protection.lanes["heavy"].waiting == 0
    async with protection.admit("http", "heavy"):
        assert protection.lanes["heavy"].peak_waiting == 1


def test_user_limits_isolate_ids_and_groups_and_never_evict_live_limits():
    now = 0
    quotas = UserQuotas(3, clock=lambda: now)
    for _ in range(8):
        assert quotas.take(41, "heavy")[0] == 0
    assert quotas.take(41, "heavy") == (1, "rate_limit")
    assert quotas.take(42, "heavy")[0] == 0
    assert quotas.take(41, "light")[0] == 0
    assert quotas.take(43, "heavy") == (600, "quota_store_full")
    now = .5
    assert quotas.take(41, "heavy")[0] == 0
    now = 601
    assert quotas.take(43, "heavy")[0] == 0
    assert len(quotas.buckets) == 1


async def test_http_auth_limits_and_exceptions_preserve_headers():
    protection = OverloadProtection(settings())
    app = make_app(protection)
    calls = []

    async def react(request):
        calls.append("write")
        return web.json_response({"ok": True})

    async def me(request):
        raise web.HTTPTooManyRequests(headers={"Retry-After": "9", "X-Test": "kept"})

    app.router.add_post("/miniapp/api/react", react)
    app.router.add_get("/miniapp/api/me", me)
    async def asset(request):
        return web.Response(text="asset")

    app.router.add_get("/static/demo", asset)
    async with TestClient(TestServer(app)) as client:
        invalid = await client.post("/miniapp/api/react", headers={
            "Authorization": "tma user=41", "X-Telegram-Id": "41", "X-Forwarded-For": "1.2.3.4",
        })
        assert invalid.status == 401 and calls == [] and not protection.quotas.buckets
        for turn in range(9):
            response = await client.post("/miniapp/api/react", headers={
                **signed(TOKEN, 41), "X-Forwarded-For": f"1.2.3.{turn}",
            })
        assert response.status == 429 and response.headers["Retry-After"]
        assert len(calls) == 8
        assert (await client.post("/miniapp/api/react", headers=signed(TOKEN, 42))).status == 200
        invalid_method = await client.get("/miniapp/api/react")
        assert invalid_method.status == 405 and invalid_method.headers["Allow"] == "POST"
        custom = await client.get("/miniapp/api/me", headers=signed(TOKEN, 41))
        assert custom.headers["Retry-After"] == "9" and custom.headers["X-Test"] == "kept"
        assert custom.headers["X-Content-Type-Options"] == "nosniff"
        protection.authentication["heavy"] = SimpleNamespace(take=lambda *args: 1)
        busy = await client.post("/miniapp/api/react", headers=signed(TOKEN, 42))
        assert busy.status == 503 and busy.headers["X-AltTab-Reason"] == "ingress"
        assert (await client.get("/miniapp/api/me", headers=signed(TOKEN, 42))).headers["Retry-After"] == "9"
        assert (await client.get("/static/demo")).status == 200


async def test_http_distinguishes_execution_timeout_from_uncertain_write():
    protection = OverloadProtection(settings(admission_read_timeout=.03))
    app = make_app(protection)

    async def party_state(request):
        await asyncio.sleep(1)
        return web.json_response({})

    async def edit(request):
        raise TimeoutError

    app.router.add_get("/miniapp/api/party", party_state)
    app.router.add_patch("/miniapp/api/me", edit)
    async with TestClient(TestServer(app)) as client:
        auth = signed(TOKEN, 41)
        read = await client.get("/miniapp/api/party", headers=auth)
        write = await client.patch("/miniapp/api/me", headers=auth)
        assert read.status == write.status == 503
        assert read.headers["X-AltTab-Reason"] == "execution_timeout"
        assert read.headers["X-AltTab-Outcome"] == "timeout"
        assert write.headers["X-AltTab-Outcome"] == "unknown"
        assert protection.lanes["heavy"].active == protection.lanes["light"].active == 0


async def test_real_pool_timeout_returns_503_and_recovers(postgres_url):
    config = settings(postgres_pool_size=1, postgres_max_overflow=0, postgres_pool_timeout=.05)
    db = Database(postgres_url, settings=config)
    protection = OverloadProtection(config)
    app = make_app(protection)

    async def party_state(request):
        async with db.session() as session:
            assert await session.scalar(text("SELECT 1")) == 1
        return web.json_response({"ok": True})

    app.router.add_get("/miniapp/api/party", party_state)
    try:
        async with TestClient(TestServer(app)) as client:
            async with db.engine.connect():
                busy = await client.get("/miniapp/api/party", headers=signed(TOKEN, 45))
                assert busy.status == 503 and busy.headers["X-AltTab-Reason"] == "pool_timeout"
                assert db.pool_snapshot()["checked_out"] == 1 and db.pool_snapshot()["timeouts"] == 1
            assert (await client.get("/miniapp/api/party", headers=signed(TOKEN, 45))).status == 200
            assert db.pool_snapshot()["checked_out"] == 0
    finally:
        await db.engine.dispose()


async def test_http_telegram_and_maintenance_share_budget_before_db(service, users, monkeypatch):
    await users(41)
    await users(42)
    protection = OverloadProtection(settings(admission_heavy_slots=1, admission_heavy_queue=0))
    services = Services(service.db, protection=protection)
    harness = Harness(services)
    entered, release = asyncio.Event(), asyncio.Event()
    state = services.party.state

    async def held(*args, **kwargs):
        entered.set()
        await release.wait()
        return await state(*args, **kwargs)

    monkeypatch.setattr(services.party, "state", held)
    async with TestClient(TestServer(create_web_app(services, harness.bot))) as client:
        auth = signed(harness.bot.token, 41)
        first = asyncio.create_task(client.get("/miniapp/api/party", headers=auth))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert service.db.pool_snapshot()["checked_out"] == 0
            rejected = await client.get("/miniapp/api/party", headers=auth)
            assert rejected.status == 503 and rejected.headers["X-AltTab-Reason"] == "queue_full"
            await harness.update(42, "➕ +1")
            assert "Действие не началось" in harness.sent()[-1].text
            async with protection.admit("background", "background"):
                await services.party.tick()
                assert (await client.get("/miniapp/api/party/notices", headers=auth)).status == 200
        finally:
            release.set()
            response = await first
        assert response.status == 200
        assert (await client.get("/miniapp/api/party", headers=auth)).status == 200
        assert protection.snapshot()["rejected"]["telegram/heavy/queue_full"] == 1


async def test_telegram_fsm_wait_cannot_occupy_a_shared_light_slot(service, users, monkeypatch):
    await users(46)
    await users(47)
    protection = OverloadProtection(settings(admission_light_slots=1, admission_wait_timeout=.05))
    services = Services(service.db, protection=protection)
    harness = Harness(services)
    entered, release = asyncio.Event(), asyncio.Event()
    state = services.party.state

    async def held(*args, **kwargs):
        entered.set()
        await release.wait()
        return await state(*args, **kwargs)

    monkeypatch.setattr(services.party, "state", held)
    async with TestClient(TestServer(create_web_app(services, harness.bot))) as client:
        heavy = asyncio.create_task(harness.update(46, "/plusone"))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            light = asyncio.create_task(harness.update(46, "/id"))
            await asyncio.sleep(0)
            assert protection.lanes["light"].active == 0
            await light
            assert "Предыдущее действие ещё выполняется" in harness.sent()[-1].text
            assert protection.snapshot()["rejected"]["telegram/light/user_busy"] == 1
            auth = signed(harness.bot.token, 47)
            assert (await client.get("/miniapp/api/party/notices", headers=auth)).status == 200
        finally:
            release.set()
            await heavy
