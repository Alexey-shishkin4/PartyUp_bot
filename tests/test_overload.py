import asyncio
from datetime import timedelta
from functools import partial
from time import monotonic
from types import SimpleNamespace

import pytest
from aiogram.methods import GetUpdates, SendMessage
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from pydantic import ValidationError
from sqlalchemy import text, update

from app.config import Settings
from app.domain.psn import PsnSnapshot
from app.domain.steam import PublicProfile
from app.miniapp import authenticate, create_web_app, headers
from app.miniapp_limits import http_admission
from app.overload import AdmissionRejected, OverloadProtection, UserQuotas
from app.persistence.database import Database
from app.persistence.models import PartyLobby, utcnow
from app.services.application import Services
from app.services.game_accounts import GameAccounts
from app.telegram.api_logging import log_telegram_request, update_api_deadline
from app.telegram.polling import deliver_profile_alerts
from app.telegram.states import GameLink
from tests.telegram.harness import Harness
from tests.test_miniapp import signed

TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijk"


def settings(**options):
    return Settings(_env_file=None, **options)


def make_app(protection):
    return web.Application(middlewares=[
        headers, http_admission(protection, authenticate, SimpleNamespace(token=TOKEN), None),
    ])


async def cancel_request(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_overload_settings_validate_buckets_and_worker_limits():
    with pytest.raises(ValidationError):
        settings(user_quota_write={"burst": 0, "refill": 2})
    with pytest.raises(ValidationError):
        settings(ingress_peer={"burst": 3, "refill": float("inf")})
    with pytest.raises(ValidationError):
        settings(user_quota_ttl=0, background_batch_size=0)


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


async def test_critical_lobby_and_profile_operations_on_http_and_telegram_under_feed_load(service, users, monkeypatch):
    _, leader, guest, editor = [await users(tg) for tg in (801, 802, 803, 804)]
    protection = OverloadProtection(settings(admission_heavy_slots=1, admission_heavy_queue=0))
    services = Services(service.db, protection=protection)
    harness = Harness(services)
    entered, release = asyncio.Event(), asyncio.Event()
    feed = services.discovery.feed

    async def held(*args, **kwargs):
        entered.set()
        await release.wait()
        return await feed(*args, **kwargs)

    monkeypatch.setattr(services.discovery, "feed", held)
    async with TestClient(TestServer(create_web_app(services, harness.bot))) as client:
        actor, host, joiner = [signed(harness.bot.token, tg) for tg in (801, 802, 803)]
        saturated = asyncio.create_task(client.get("/miniapp/api/feed", headers=actor))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            root = "/miniapp/api/party"
            for path in (root, "/miniapp/api/bootstrap", "/miniapp/api/photo/999?prefetch=1",
                         "/miniapp/api/photo/999"):
                refused = await client.get(path, headers=host)
                assert refused.status == 503 and refused.headers["X-AltTab-Reason"] == "queue_full"
            assert (await client.get(root + "/notices", headers=host)).status == 200
            room = await client.post(root, headers=host, json={"game_id": 730, "seats": 1, "wanted": 2, "consent": True})
            assert room.status == 201
            lobby_id = (await room.json())["id"]
            offer = await client.post(f"{root}/join/{lobby_id}", headers=joiner, json={"seats": 1, "consent": True})
            assert offer.status == 201
            offer_id = (await offer.json())["id"]
            accept = f"{root}/accept/{offer_id}"
            stale = await client.post(accept, headers=host, json={"size": 1, "used": 3, "capacity": 3})
            assert stale.status == 200 and not (await stale.json())["ok"]
            accepted = await client.post(accept, headers=host, json={"size": 1, "used": 2, "capacity": 3})
            assert accepted.status == 200 and (await accepted.json())["ok"]
            for action, ident, auth in (("leave", lobby_id, joiner), ("stop", lobby_id, host)):
                response = await client.post(f"{root}/{action}/{ident}", headers=auth)
                assert response.status == 200 and (await response.json())["ok"]
            assert (await client.patch("/miniapp/api/me", headers=host, json={"bio": "Сохранилось под нагрузкой"})).status == 200
            assert (await services.profiles.user(leader.id)).bio == "Сохранилось под нагрузкой"
            assert not (await services.party.lobby_details(guest.id, lobby_id))[1]

            await harness.update(editor.telegram_id, callback="edit:name")
            await harness.update(editor.telegram_id, "Новое имя")
            assert (await services.profiles.user(editor.id)).name == "Новое имя"
            bot_room = await services.party.create(editor.id, 730, 1, 1, "", True)
            await harness.update(editor.telegram_id, callback=f"party:stop:{bot_room}")
            assert not (await services.party.lobby_details(editor.id, bot_room))[1]
            assert protection.snapshot()["execution"]["telegram/critical"]["count"] >= 3
        finally:
            release.set()
            assert (await saturated).status == 200


async def test_disconnected_read_releases_slot_while_admitted_http_write_commits(postgres_url):
    db = Database(postgres_url)
    protection = OverloadProtection(settings(admission_heavy_slots=1, admission_critical_slots=1))
    app = make_app(protection)
    read_started, read_cancelled = asyncio.Event(), asyncio.Event()
    write_started, commit_write, committed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def feed(request):
        read_started.set()
        try:
            await asyncio.Future()
        finally:
            read_cancelled.set()

    async def edit(request):
        async with db.engine.begin() as conn:
            await conn.execute(text("INSERT INTO write_probe VALUES (42)"))
            write_started.set()
            await commit_write.wait()
        committed.set()
        return web.json_response({"saved": True})

    app.router.add_get("/miniapp/api/feed", feed)
    app.router.add_patch("/miniapp/api/me", edit)
    try:
        async with db.engine.begin() as conn:
            await conn.execute(text("CREATE TABLE write_probe (value integer)"))
        async with TestClient(TestServer(app)) as client:
            auth = signed(TOKEN, 66)
            read = asyncio.create_task(client.get("/miniapp/api/feed", headers=auth))
            await asyncio.wait_for(read_started.wait(), 2)
            await cancel_request(read)
            await asyncio.wait_for(read_cancelled.wait(), 2)
            assert protection.lanes["heavy"].active == 0
            write = asyncio.create_task(client.patch("/miniapp/api/me", headers=auth))
            try:
                await asyncio.wait_for(write_started.wait(), 2)
                await cancel_request(write)
                assert protection.lanes["critical"].active == 1
            finally:
                commit_write.set()
            await asyncio.wait_for(committed.wait(), 2)
            async with db.engine.connect() as conn:
                assert await conn.scalar(text("SELECT value FROM write_probe")) == 42
            assert protection.lanes["critical"].active == 0
    finally:
        await db.engine.dispose()


async def test_slow_photo_download_does_not_pin_heavy_slot_and_is_cancelled(service, users, monkeypatch):
    actor = await users(805)
    await service.profiles.set_photo(actor.id, "slow-download")
    protection = OverloadProtection(settings(admission_heavy_slots=1, admission_external_slots=1))
    services = Services(service.db, protection=protection)
    harness = Harness(services)
    entered, stopped = asyncio.Event(), asyncio.Event()

    async def download(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    monkeypatch.setattr(harness.bot, "download", download)
    async with TestClient(TestServer(create_web_app(services, harness.bot))) as client:
        auth = signed(harness.bot.token, actor.telegram_id)
        victim = asyncio.create_task(client.get(f"/miniapp/api/photo/{actor.id}", headers=auth))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert protection.lanes["heavy"].active == 0
            assert protection.lanes["external"].active == 1
            assert (await client.get("/miniapp/api/party", headers=auth)).status == 200
        finally:
            await cancel_request(victim)
        await asyncio.wait_for(stopped.wait(), 2)
        assert protection.lanes["external"].active == 0


async def test_slow_telegram_reply_releases_critical_slot_and_preserves_committed_edit(service, users, monkeypatch):
    actor = await users(806)
    config = settings(telegram_api_timeout=.03, admission_critical_slots=1)
    protection = OverloadProtection(config)
    services = Services(service.db, protection=protection)
    harness = Harness(services)
    await harness.update(actor.telegram_id, callback="edit:name")
    original = harness.session.make_request
    timed_out = asyncio.Event()

    async def slow_once(bot, method, **kwargs):
        if not timed_out.is_set():
            try:
                await asyncio.Future()
            finally:
                timed_out.set()
        return await original(bot, method, **kwargs)

    monkeypatch.setattr(harness.session, "make_request", slow_once)
    harness.session.middleware.register(partial(log_telegram_request, deadline=config.telegram_api_timeout))
    await asyncio.wait_for(harness.update(actor.telegram_id, "Новое имя"), 2)
    assert timed_out.is_set() and protection.lanes["critical"].active == 0
    assert (await services.profiles.user(actor.id)).name == "Новое имя"
    assert "Проверь результат" in harness.sent()[-1].text
    await harness.update(actor.telegram_id, "/id")
    assert str(actor.telegram_id) in harness.sent()[-1].text


async def test_telegram_outbound_budget_stops_further_calls_without_limiting_long_polling():
    calls = []

    async def transport(bot, method):
        calls.append(method)
        return True

    token = update_api_deadline.set(monotonic() - 1)
    try:
        with pytest.raises(TimeoutError):
            await log_telegram_request(transport, None, SendMessage(chat_id=1, text="test"), deadline=8)
        long_poll = GetUpdates(timeout=10)
        assert await log_telegram_request(transport, None, long_poll, deadline=.001)
    finally:
        update_api_deadline.reset(token)
    assert calls == [long_poll]


async def test_preauth_flood_cannot_spend_verified_ingress_quota_or_spoof_peer():
    config = settings(ingress_peer={"burst": 2, "refill": .01}, ingress_unverified={"burst": 6, "refill": .01})
    protection = OverloadProtection(config)
    app = make_app(protection)

    async def me(request):
        return web.json_response({"ok": True})

    route = "/miniapp/api/me"
    app.router.add_get(route, me)
    async with TestClient(TestServer(app)) as client:
        auth = signed(TOKEN, 801)
        invalid = {"Authorization": auth["Authorization"].split("&hash=")[0] + "&hash=" + "0" * 64}
        for _ in range(8):
            assert (await client.get(route)).status == 401
        assert protection.authentication["unverified"].tokens == 6
        assert (await client.get(route, headers=auth)).status == 200
        for attempt in range(3):
            response = await client.get(route, headers={**invalid, "X-Forwarded-For": f"192.0.2.{attempt}"})
        assert response.status == 503 and response.headers["X-AltTab-Reason"] == "preauth_peer"
        assert (await client.get(route, headers=auth)).status == 200
        assert len(protection.uncached_peers.buckets) == 1
        assert len(protection.quotas.buckets) == 1


async def test_exhausted_global_verification_budget_only_blocks_uncached_credentials():
    protection = OverloadProtection(settings(ingress_unverified={"burst": 2, "refill": .01}))
    app = make_app(protection)

    async def me(request):
        return web.json_response({"ok": True})

    route = "/miniapp/api/me"
    app.router.add_get(route, me)
    async with TestClient(TestServer(app)) as client:
        original = signed(TOKEN, 801)
        assert (await client.get(route, headers=original)).status == 200
        fake = original["Authorization"].split("&hash=")[0] + "&hash=" + "0" * 64
        assert (await client.get(route, headers={"Authorization": fake})).status == 401
        denied = await client.get(route, headers=signed(TOKEN, 802))
        assert denied.status == 503 and denied.headers["X-AltTab-Reason"] == "preauth_global"
        assert (await client.get(route, headers=original)).status == 200


async def test_slow_write_body_times_out_before_handler():
    protection = OverloadProtection(settings(admission_body_timeout=.03, admission_critical_slots=1))
    app = make_app(protection)

    async def edit(request):
        pytest.fail("Write started with incomplete body")

    app.router.add_patch("/miniapp/api/me", edit)
    async with TestServer(app) as server:
        reader, writer = await asyncio.open_connection(server.host, server.port)
        try:
            auth = signed(TOKEN, 801)["Authorization"]
            writer.write((f"PATCH /miniapp/api/me HTTP/1.1\r\nHost: {server.host}\r\nAuthorization: {auth}\r\n"
                          "Content-Length: 4\r\n\r\n").encode())
            await writer.drain()
            response = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
            assert response.startswith(b"HTTP/1.1 503")
            assert b"X-AltTab-Outcome: rejected" in response and b"X-AltTab-Reason: body_timeout" in response
            assert protection.lanes["critical"].active == 0
        finally:
            writer.close()
            await writer.wait_closed()


async def test_slow_game_provider_times_out_and_releases_external_slot(service):
    timed_out = asyncio.Event()

    async def steam(identity):
        try:
            await asyncio.Future()
        finally:
            timed_out.set()

    protection = OverloadProtection(settings(provider_timeout=.03, admission_external_slots=1))
    services = Services(service.db, protection=protection)
    harness = Harness(services)
    app = create_web_app(services, harness.bot, fetch_steam_profile=steam)
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/miniapp/api/registration/steam", headers=signed(harness.bot.token, 801),
                                     json={"identity": "https://steamcommunity.com/id/synthetic"})
        assert response.status == 503 and response.headers["X-AltTab-Reason"] == "execution_timeout"
        assert timed_out.is_set() and protection.lanes["external"].active == 0


async def test_protected_photo_upload_preserves_its_body_limit(service, users):
    actor = await users(810)
    config = settings(admission_body_timeout=.03, admission_upload_timeout=2)
    services = Services(service.db, protection=OverloadProtection(config))
    harness = Harness(services)

    async def photo():
        yield b"x" * (16 * 1024)
        await asyncio.sleep(.08)
        yield b"x" * (16 * 1024)

    async with TestClient(TestServer(create_web_app(services, harness.bot))) as client:
        auth = signed(harness.bot.token, actor.telegram_id)
        route = "/miniapp/api/me/photo"
        response = await client.put(route, headers={**auth, "Content-Type": "image/png"}, data=photo())
        assert response.status == 200 and (await response.json())["saved"]
        assert await services.profiles.photo_file(actor.id) == "uploaded-test-photo"


async def test_psn_import_shares_a_separate_budget_between_http_and_telegram(service, users):
    player = await users(901)
    protection = OverloadProtection(settings(admission_external_slots=1, admission_psn_queue=0))
    services = Services(service.db, protection=protection)
    started, release = asyncio.Event(), asyncio.Event()
    psn_calls = []

    async def psn(name, *, account_id=None):
        psn_calls.append(name)
        started.set()
        await release.wait()
        return PsnSnapshot("22", name, utcnow(), [])

    async def steam(_identity):
        return PublicProfile("76561198000000000", "https://steamcommunity.com/profiles/76561198000000000/", [])

    harness = Harness(services, psn=psn)
    context = harness.dp.fsm.get_context(bot=harness.bot, chat_id=player.telegram_id, user_id=player.telegram_id)
    await context.set_state(GameLink.identity)
    await context.set_data({"account_name": "psn"})
    app = create_web_app(services, harness.bot, accounts=GameAccounts(services, psn=psn), fetch_steam_profile=steam)
    async with TestClient(TestServer(app)) as client:
        import_path = "/miniapp/api/registration/"
        first = asyncio.create_task(client.post(import_path + "psn", headers=signed(harness.bot.token, 902),
                                                json={"identity": "PlayerPS"}))
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert protection.lanes["psn"].active == 1 and protection.lanes["external"].active == 0
            await harness.update(player.telegram_id, "AnotherPS")
            assert "Действие не началось" in harness.sent()[-1].text
            assert psn_calls == ["PlayerPS"]
            reply = await client.post(import_path + "steam", headers=signed(harness.bot.token, 903),
                                      json={"identity": "https://steamcommunity.com/id/sample"})
            assert reply.status == 200 and (await reply.json())["linked"] == ["steam"]
        finally:
            release.set()
            assert (await first).status == 200
        async with protection.admit("http", "external"):
            await harness.update(player.telegram_id, "AnotherPS")
        assert psn_calls == ["PlayerPS", "AnotherPS"]
        assert (await services.profiles.user(player.id)).game_account("psn").external_account_id == "22"


async def test_background_alerts_and_lobby_cleanup_take_turns(service, users, monkeypatch):
    hosts = [await users(tg) for tg in (807, 808, 809)]
    await service.discovery.set_profile_alert(hosts[0].id, True)
    for host in hosts:
        await service.party.create(host.id, 730, 1, 1, "", True)
    async with service.db.session.begin() as session:
        await session.execute(update(PartyLobby).values(expires_at=utcnow() - timedelta(minutes=1)))
    protection = OverloadProtection(settings(admission_wait_timeout=.01, background_batch_size=1))
    harness = Harness(service)
    first, continue_cleanup = asyncio.Event(), asyncio.Event()
    ticks = []
    order = []
    tick_lobby = service.party.tick_lobby
    pending = service.discovery.pending_profile_alerts

    async def tick(lobby):
        ticks.append(lobby)
        order.append("cleanup")
        if len(ticks) == 1:
            first.set()
            await continue_cleanup.wait()
        await tick_lobby(lobby)

    async def read_alerts(**kwargs):
        order.append("alerts")
        return await pending(**kwargs)

    monkeypatch.setattr(service.party, "tick_lobby", tick)
    monkeypatch.setattr(service.discovery, "pending_profile_alerts", read_alerts)
    options = {"admit": protection.background_slot, "batch_size": protection.settings.background_batch_size}
    cleanup = asyncio.create_task(service.party.tick(**options))
    await asyncio.wait_for(first.wait(), 2)
    alerts = asyncio.create_task(deliver_profile_alerts(harness.bot, service.discovery, **options))
    try:
        await asyncio.sleep(.03)
        assert protection.lanes["background"].waiting == 1
    finally:
        continue_cleanup.set()
        await asyncio.wait_for(asyncio.gather(cleanup, alerts), 3)
    assert order[:3] == ["cleanup", "alerts", "cleanup"]
    assert len(ticks) == 3 and protection.lanes["background"].active == 0
