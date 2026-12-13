import hashlib
import hmac
import json
import re
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from io import BytesIO
from unittest.mock import AsyncMock
from urllib.parse import urlencode
from zlib import decompress

import pytest
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image
from sqlalchemy import event, func, select

from app.domain.faceit import FaceitStats
from app.domain.fortnite import EpicAccount, FortniteSnapshot, Playtime
from app.domain.psn import PsnSnapshot, PsnTitleData
from app.domain.steam import PublicProfile
from app.domain.xbox import XboxSnapshot, XboxTitleData
from app.miniapp import create_web_app
from app.miniapp import miniapp_server
from app.persistence.models import Block, Event, Match, Reaction, User, UserAchievement, UserGame, utcnow
from app.services.application import Services
from app.services.fixtures import seed_test_profiles
from app.services.game_accounts import GameAccounts
from app.telegram.party_notices import send_party_notices
from tests.telegram.harness import Harness, register


def signed(token, user_id, age=0, *, has_username=True):
    fields = {"auth_date": str(int(time.time()) - age),
              "user": json.dumps({"id": user_id, "first_name": "Игрок",
                                  "username": f"player{user_id}" if has_username else None})}
    payload = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    key = hmac.digest(b"WebAppData", token.encode(), "sha256")
    fields["hash"] = hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()
    return {"Authorization": "tma " + urlencode(fields)}


@pytest.fixture
async def web_bot(service):
    harness = Harness(service)
    async with TestClient(TestServer(create_web_app(service, harness.bot))) as client:
        yield client, harness
    await harness.bot.session.close()


@contextmanager
def selected_sql(service):
    statements = []
    engine = service.db.engine.sync_engine

    def collect(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", collect)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", collect)


async def test_bootstrap_batches_visible_profiles_and_reuses_overlapping_cards(web_bot, service, users, monkeypatch):
    client, harness = web_bot
    viewer, mutual, liked, paused, banned, blocked = [await users(i) for i in range(8010, 8016)]
    await service.xbox.save(mutual.id, XboxSnapshot("99", "Player", utcnow(), [
        XboxTitleData(17, "Console exclusive", ["XboxOne"], utcnow(), 90),
    ]), expected=None)
    now = utcnow()
    async with service.db.session.begin() as session:
        first = Match(low_id=viewer.id, high_id=mutual.id)
        session.add_all([first, Reaction(actor_id=viewer.id, target_id=mutual.id, kind="like", created_at=now)])
        await session.flush()
        first_id = first.id

    # The Feed and undo branches are independent of the profile queries under test.
    monkeypatch.setattr(service.discovery, "feed", AsyncMock(return_value=[]))
    monkeypatch.setattr(service.discovery, "can_undo_skip", AsyncMock(return_value=False))
    render = AsyncMock(wraps=service.profiles.public_profile)
    monkeypatch.setattr(service.profiles, "public_profile", render)
    auth = signed(harness.bot.token, viewer.telegram_id)
    path = "/miniapp/api/"

    async def startup():
        render.reset_mock()
        with selected_sql(service) as queries:
            response = await client.get(path + "bootstrap", headers=auth)
            assert response.status == 200
            payload = await response.json()
        assert all("game_accounts.details" not in query and "games.genres" not in query for query in queries)
        assert sum("FROM game_accounts JOIN game_stats" in query for query in queries) == 1
        assert sum("JOIN xbox_titles" in query for query in queries) == 1
        assert all("psn_titles" not in query for query in queries)
        return payload, len(queries)

    initial, single_count = await startup()
    assert initial["matches"][0]["profile"] == initial["likes"][0]
    assert "Console exclusive" in initial["likes"][0]["games"]
    assert Counter(call.args[0].id for call in render.await_args_list) == {viewer.id: 1, mutual.id: 1}

    async with service.db.session.begin() as session:
        session.add_all(Reaction(actor_id=viewer.id, target_id=peer.id, kind="like", created_at=now)
                        for peer in (liked, paused, banned, blocked))
        session.add_all(Match(low_id=viewer.id, high_id=peer.id) for peer in (paused, banned, blocked))
        session.add(Block(actor_id=blocked.id, target_id=viewer.id))
        (await session.get(User, paused.id)).active = False
        (await session.get(User, banned.id)).banned = True

    expanded, expanded_count = await startup()
    assert expanded_count == single_count == 9
    assert [(row["id"], row["profile"]["id"]) for row in expanded["matches"]] == [
        (first_id, mutual.id), (first_id + 1, paused.id),
    ]
    assert [row["id"] for row in expanded["likes"]] == [liked.id, mutual.id]
    assert Counter(call.args[0].id for call in render.await_args_list) == {
        viewer.id: 1, mutual.id: 1, liked.id: 1, paused.id: 1,
    }
    with selected_sql(service) as queries:
        me = await (await client.get(path + "me", headers=auth)).json()
    assert me == expanded["profile"]
    assert len(queries) == 4 and all("game_stats" not in query for query in queries)


async def test_profile_library_projection_and_accounts_response(service, users, steam_library, web_bot):
    client, harness = web_bot
    viewer = await users(8020, game_ids=[105600])
    await steam_library(viewer.id, [{"appid": 570, "name": "Dota 2", "playtime_forever": 120}])
    async with service.db.session.begin() as session:
        session.add_all([UserGame(user_id=viewer.id, app_id=548430),
                         UserGame(user_id=viewer.id, app_id=730, minutes=60)])
    normal = await service.profiles.public_profile(await service.profiles.user(viewer.id))
    async with service.profiles.read_view() as session:
        projected = await service.profiles.profile_viewer(session, viewer.telegram_id)
        assert {row.app_id for row in projected.games} == {570, 730, 105600}
    auth = signed(harness.bot.token, viewer.telegram_id)
    path = "/miniapp/api/"
    with selected_sql(service) as queries:
        me = await (await client.get(path + "me", headers=auth)).json()
    assert all(me[key] == normal[key] for key in ("games", "game_entries", "additional_games", "game_ids"))
    assert len(queries) == 5 and all("xbox_titles" not in sql and "psn_titles" not in sql for sql in queries)
    with selected_sql(service) as queries:
        accounts = await (await client.get(path + "accounts", headers=auth)).json()
    assert [row["provider"] for row in accounts["connected"]] == ["steam"]
    assert len(queries) == 2 and all("user_games" not in query and "game_stats" not in query for query in queries)


async def test_party_poll_omits_catalog_and_validates_etag_after_change(web_bot, service, users):
    client, harness = web_bot
    leader, viewer = await users(597), await users(598)
    auth = signed(harness.bot.token, viewer.telegram_id)
    room = await service.party.create(leader.id, 730, 1, 1, "Открыто", True)
    route = "/miniapp/api/party"
    initial = await client.get(route, headers=auth)
    assert (await initial.json())["games"]
    poll = await client.get(route + "?catalog=0", headers=auth)
    data = await poll.json()
    assert "games" not in data and data["lobbies"][0]["id"] == room
    last_page = await client.get(route + "?catalog=0&page=999999999", headers=auth)
    assert (await last_page.json())["pagination"]["page"] == 0
    cache_headers = {**auth, "If-None-Match": poll.headers["ETag"]}
    unchanged = await client.get(route + "?catalog=0", headers=cache_headers)
    assert unchanged.status == 304 and await unchanged.read() == b""
    assert unchanged.headers["Cache-Control"] == "no-store"
    assert await service.party.manage(leader.id, room, "stop")
    changed = await client.get(route + "?catalog=0", headers=cache_headers)
    assert changed.status == 200 and (await changed.json())["lobbies"] == []


async def test_party_lobby_is_shared_with_bot_and_contacts_require_acceptance(web_bot, service, users, steam_library):
    client, h = web_bot
    first, second, outsider = await users(601), await users(602), await users(603)
    steam = await steam_library(second.id, [])
    await service.steam.save_public_steam(second.id, replace(steam, dota_rank_tier=61, dota_rank_checked=True))
    await service.faceit.save(second.id, FaceitStats(
        "1efd000a-30e6-408b-8aaa-dd8219860b4b", "Guest", 8, 1700, 100, 55, 55,
    ), expected_checked_at=None)
    path = "/miniapp/api/party"
    await h.update(first.telegram_id, "/plusone")
    assert "Игровые лобби" in h.sent()[-1].text
    await h.update(first.telegram_id, callback="party:new")
    await h.update(first.telegram_id, callback="party:game:730")
    await h.update(first.telegram_id, "3 2")
    await h.update(first.telegram_id, "Без рейтинга")
    confirm = h.sent()[-1].reply_markup.inline_keyboard[0][0].callback_data
    await h.update(first.telegram_id, callback=confirm, username="party601")
    assert "Лобби создано" in h.sent()[-1].text

    a, b, c = (signed(h.bot.token, user.telegram_id) for user in (first, second, outsider))
    state = await (await client.get(path, headers=b)).json()
    assert state["max_capacity"] == 5
    lobby = state["lobbies"][0]
    assert (lobby["used"], lobby["capacity"], lobby["description"]) == (3, 5, "Без рейтинга")
    assert lobby["members"][0]["contact"] is None
    target = lobby["id"]
    invalid = await client.post(path, headers=b, json={"game_id": 730, "seats": 4, "wanted": 2, "consent": True})
    assert invalid.status == 409 and "не больше 5" in await invalid.text()
    assert (await client.post(f"{path}/resize/{target}", headers=a, json={"seats": 6})).status == 409
    image = f"/miniapp/api/photo/{first.id}?party={target}&size=thumb"
    assert (await client.get(image, headers=b)).status == 200
    join = f"{path}/join/{target}"
    assert (await client.post(join, headers=b, json={"seats": 2})).status == 409
    assert (await client.post(join, headers=b, json={"seats": 3, "consent": True})).status == 409
    request = {"seats": 2, "consent": True}
    spoofed = await client.post(join, headers=b, json={**request, "discord": "guest.602", "share_discord": True})
    assert spoofed.status == 400
    result = await client.post(join, headers=b, json=request)
    assert result.status == 201
    offer = (await result.json())["id"]
    assert (await client.post(join, headers=b, json=request)).status == 201
    assert (await client.post(f"{path}/accept/{offer}", headers=c)).status == 409
    incoming = (await (await client.get(path, headers=a)).json())["incoming"][0]
    assert incoming["ranks"] == ["FACEIT 8"]
    assert incoming["rank_entries"] == [{"label": "FACEIT 8", "id": "8"}]
    assert "ranks" not in (await (await client.get(path, headers=b)).json())["outgoing"][0]
    assert not (await (await client.get(path, headers=c)).json())["incoming"]
    pending = await (await client.get(f"{path}/notices", headers=a)).json()
    assert pending["unread"] == 1 and pending["notices"][0]["kind"] == "join"
    await send_party_notices(h.bot, service.party)
    assert [item.chat_id for item in h.sent() if "Поступила заявка" in item.text and "Ранг: FACEIT 8" in item.text] == [601]
    assert (await client.post(f"{path}/seen", headers=a, json={"ids": [pending["notices"][0]["id"]]})).status == 200
    await h.update(first.telegram_id, callback="party:offers:0")
    assert "Ранг: FACEIT 8" in h.sent()[-1].text
    accept = h.sent()[-1].reply_markup.inline_keyboard[0][0].callback_data
    await h.update(first.telegram_id, callback=accept)
    assert "Решение сохранено" in h.sent()[-1].text
    assert not (await (await client.post(f"{path}/accept/{offer}", headers=a)).json())["ok"]
    state = await (await client.get(path, headers=b)).json()
    assert state["mine"]["used"] == 5
    assert state["mine"]["members"][0]["contact"]["telegram"]["url"] == "https://t.me/party601"
    own = (await (await client.get(path, headers=a)).json())["mine"]
    assert own["members"][1]["contact"]["discord"] is None
    assert (await client.get(image, headers=c)).status == 404
    assert (await client.get(image, headers=b)).status == 200
    await send_party_notices(h.bot, service.party)
    await send_party_notices(h.bot, service.party)
    sent = {item.chat_id: item.text for item in h.sent() if "Контакты игроков" in item.text}
    assert sorted(sent) == [601, 602]
    assert "https://t.me/player602" in sent[601] and "https://t.me/party601" in sent[602]
    assert len([item for item in h.sent() if "Контакты игроков" in item.text]) == 2
    assert (await client.post(f"{path}/leave/{target}", headers=b)).status == 200
    after = await (await client.get(path, headers=b)).json()
    assert after["mine"] is None and after["lobbies"][0]["members"][0]["contact"] is None
    assert (await client.post(f"{path}/stop/{target}", headers=a)).status == 200
    assert (await client.get(image, headers=b)).status == 404


async def test_registration_combines_launchers_and_saves_reported_playtime(service):
    now = utcnow()

    async def steam(url):
        return PublicProfile("76561198000000001", url, [
            {"appid": 570, "name": "Dota 2", "playtime_forever": 7200},
            {"appid": 1245620, "name": "ELDEN RING", "playtime_forever": 1200},
        ], "library", dota_rank_tier=61, dota_rank_checked=True)

    async def psn(name):
        return PsnSnapshot("22", name, now, [
            PsnTitleData("ELDEN", "Elden Ring", None, now, 720000),
            PsnTitleData("ASTRO", "Astro Bot", None, now, None),
        ])

    async def xbox(name):
        return XboxSnapshot("33", name, now, [XboxTitleData(1, "Halo", ["XboxOne"], now, 9000)])

    harness = Harness(service)
    accounts = GameAccounts(service, psn=psn, xbox=xbox)
    async with harness.bot.context(), TestClient(TestServer(
        create_web_app(service, harness.bot, fetch_steam_profile=steam, accounts=accounts),
    )) as client:
        auth = signed(harness.bot.token, 801)
        path = "/miniapp/api/"
        for provider, identity in (("steam", "https://steamcommunity.com/id/test"),
                                   ("psn", "PlayerPS"), ("xbox", "Player#1234")):
            response = await client.post(path + "registration/" + provider, headers=auth, json={"identity": identity})
            assert response.status == 200
        found = (await response.json())["found"]
        assert [(row["name"], row["minutes"], row["rank"]) for row in found] == [
            ("ELDEN RING", 12000, None), ("Halo", 9000, None), ("Dota 2", 7200, "Властелин I"),
            ("Astro Bot", None, None),
        ]
        with selected_sql(service) as queries:
            draft = await (await client.get(path + "me", headers=auth)).json()
        assert not draft["registered"] and draft["found"] == found
        assert draft["linked"] == ["steam", "xbox", "psn"]
        assert sum("FROM games" in query for query in queries) == 1
        halo_id = found[1]["id"]
        payload = {"name": "Игрок", "age": 25, "bio": "", "game_ids": [halo_id, 1245620],
                   "consent": True, "linked": ["steam", "xbox", "psn"],
                   "reported_playtime": {str(halo_id): {"level": "high"}, "1245620": {"hours": 350}}}
        assert (await client.post(path + "me", headers=auth, json=payload)).status == 200
        user = await service.profiles.user_by_telegram(801)
        assert {account.platform for account in user.accounts} == {"steam", "psn", "xbox"}
        games = {row.app_id: row for row in user.games}
        assert games[1245620].minutes == 1200 and games[1245620].reported_hours == 350
        assert games[halo_id].selected and games[halo_id].playtime_level == "high"
        skipped = {**payload, "game_ids": [], "reported_playtime": {}, "linked": []}
        assert (await client.post(path + "me", headers=signed(harness.bot.token, 802), json=skipped)).status == 200


async def test_game_accounts_uses_saved_profile_and_only_fetches_on_mutations(service, users):
    user, outsider = await users(803), await users(804)
    stale = utcnow() - timedelta(hours=1)
    await service.xbox.save(user.id, XboxSnapshot("33", "Player#1234", stale, []), expected=None)
    await service.psn.save(user.id, PsnSnapshot("22", "PlayerPS", stale, []), expected=None)
    epic = EpicAccount("a" * 32, "Игрок Epic")
    await service.fortnite.save(user.id, FortniteSnapshot(epic, stale, Playtime(60, {}, "osirion")))
    calls = []

    async def xbox(name, *, xuid, previous):
        calls.append(("xbox", name))
        assert xuid == "33" and not previous
        return XboxSnapshot(xuid, name, utcnow(), [])

    async def psn(name, *, account_id):
        calls.append(("psn", name))
        assert account_id is None
        return PsnSnapshot("44", name, utcnow(), [])

    async def steam(url):
        calls.append(("steam", url))
        return PublicProfile("76561198000000001", url, [], "library")

    async def fortnite(name, *, account_id):
        calls.append(("fortnite", name))
        assert account_id == epic.account_id
        return FortniteSnapshot(epic, utcnow(), Playtime(120, {}, "osirion"))

    harness = Harness(service)
    accounts = GameAccounts(service, xbox=xbox, psn=psn, fortnite=fortnite)
    async with harness.bot.context(), TestClient(TestServer(
        create_web_app(service, harness.bot, fetch_steam_profile=steam, accounts=accounts),
    )) as client:
        auth = signed(harness.bot.token, user.telegram_id)
        path = "/miniapp/api/accounts"
        assert (await client.get(path)).status == 401
        assert (await client.get(path, headers=signed(harness.bot.token, 805))).status == 403
        state = await (await client.get(path, headers=auth)).json()
        assert state["available"] == ["steam"]
        assert [row["provider"] for row in state["connected"]] == ["xbox", "psn", "fortnite"]
        assert all(row["checked_at"].endswith("+00:00") for row in state["connected"])
        other = signed(harness.bot.token, outsider.telegram_id)
        assert not (await (await client.get(path, headers=other)).json())["connected"]
        assert (await client.delete(f"{path}/xbox", headers=other)).status == 404
        assert calls == []

        refreshed = await client.post(f"{path}/xbox/refresh", headers=auth)
        assert refreshed.status == 200
        assert (await service.xbox.get(user.id)).checked_at > stale
        assert (await client.post(f"{path}/xbox/refresh", headers=auth)).status == 429
        updated = await client.put(f"{path}/psn", headers=auth, json={"identity": "NewPlayer"})
        assert updated.status == 200
        assert (await updated.json())["connected"][1]["identity"] == "NewPlayer"
        url = "https://steamcommunity.com/profiles/76561198000000001"
        connected = await client.put(f"{path}/steam", headers=auth, json={"identity": url})
        assert connected.status == 200
        assert (await connected.json())["profile"]["linked"] == ["steam", "xbox", "psn", "fortnite"]
        removed = await client.delete(f"{path}/steam", headers=auth)
        assert removed.status == 200
        assert (await removed.json())["profile"]["game_ids"] == [105600, 548430]
        refreshed_epic = await client.post(f"{path}/fortnite/refresh", headers=auth)
        assert refreshed_epic.status == 200
        assert (await service.fortnite.get(user.id)).playtime_minutes == 120
        removed_epic = await client.delete(f"{path}/fortnite", headers=auth)
        assert removed_epic.status == 200
        assert "fortnite" in (await removed_epic.json())["available"]
        assert await service.fortnite.get(user.id) is None
        assert calls == [("xbox", "Player#1234"), ("psn", "NewPlayer"), ("steam", url), ("fortnite", epic.display_name)]


async def test_demo_and_auth(web_bot, users):
    client, h = web_bot
    await users(11)
    for path, script in (("/miniapp", "live.js"), ("/miniapp/demo", "app.js")):
        page = await client.get(path)
        html = await page.text()
        assert page.status == 200 and page.headers["Cache-Control"] == "no-store"
        assets = re.findall(r'"(/miniapp/assets/[0-9a-f]{16}/[^"/]+)"', html)
        assert [asset.rsplit("/", 1)[-1] for asset in assets] == [
            "styles.css", "shared.js", "features.js", script, "rose-ascii.bin",
        ]
        for asset in assets:
            response = await client.get(asset, headers={"Accept-Encoding": "gzip"})
            assert response.status == 200 and "immutable" in response.headers["Cache-Control"]
            if not asset.endswith(".bin"):
                assert response.headers["Content-Encoding"] == "gzip"
                assert response.headers["Vary"] == "Accept-Encoding"
            assert hashlib.sha256(await response.read()).hexdigest().startswith(asset.split("/")[3])
    intro = await client.get("/miniapp/intro")
    assert intro.content_type == "image/webp"
    with Image.open(BytesIO(await intro.read())) as animation:
        assert animation.is_animated and animation.n_frames > 1
        assert animation.info["loop"] == 0
        duration = 0
        has_visible_frame = False
        for frame in range(animation.n_frames):
            animation.seek(frame)
            animation.load()
            transparent, visible = animation.getchannel("A").getextrema()
            assert transparent == 0
            has_visible_frame |= visible > 0
            duration += animation.info["duration"]
        assert has_visible_frame
    packed = await client.get("/static/miniapp/rose-ascii.bin")
    assert packed.status == 200 and decompress(await packed.read()).startswith(b"PUA1")
    assert f'data-duration-ms="{duration}"' in await page.text()
    deck = await (await client.get("/miniapp/deck")).json()
    assert len(deck) == 6 and (await client.get(deck[0]["photo"])).status == 200
    for headers in ({}, signed("anotherKey", 11), signed(h.bot.token, 11, 3700), signed(h.bot.token, 11, -60)):
        assert (await client.get("/miniapp/api/me", headers=headers)).status == 401
    new = await (await client.get("/miniapp/api/me", headers=signed(h.bot.token, 12))).json()
    assert not new["registered"] and new["catalog"]
    assert (await client.get("/miniapp/api/feed", headers=signed(h.bot.token, 12))).status == 403
    await h.update(11, "/miniapp")
    assert "/find" in h.sent()[-1].text
    h.settings.miniapp_url = "https://party.example/miniapp"
    await h.update(11, "/miniapp")
    assert h.sent()[-1].reply_markup.inline_keyboard[0][0].web_app.url == h.settings.miniapp_url


async def test_achievements_use_own_history_and_keep_earned_badges(web_bot, service, users):
    client, h = web_bot
    owner = await users(91)
    peers = [await users(n) for n in range(92, 103)]
    await service.profiles.set_photo(owner.id, "achievement-photo")
    async with service.db.session.begin() as session:
        for peer in peers[:9]:
            session.add(Event(actor_id=owner.id, target_id=peer.id, kind="like"))
        session.add(Event(actor_id=owner.id, target_id=peers[0].id, kind="like"))
        session.add(Event(actor_id=owner.id, target_id=peers[10].id, kind="test_like"))
        session.add(Event(actor_id=owner.id, target_id=peers[0].id, kind="impression"))
        session.add(Event(actor_id=owner.id, target_id=peers[0].id, kind="impression"))
        session.add_all(Match(low_id=owner.id, high_id=peer.id) for peer in peers[:10])

    path = "/miniapp/api/achievements"
    assert (await client.get(path)).status == 401
    own = signed(h.bot.token, owner.telegram_id)
    preview = {item["code"]: item for item in await (await client.get(path, headers=own)).json()}
    assert preview["ten-likes"]["progress"] == 9 and not preview["ten-likes"]["unlocked"]
    async with service.db.session.begin() as session:
        session.add(Reaction(actor_id=owner.id, target_id=peers[9].id, kind="like"))
    badges = {item["code"]: item for item in await (await client.get(path, headers=own)).json()}
    assert len(badges) == 10 and badges["ten-likes"]["unlocked"] and badges["ten-matches"]["unlocked"]
    assert badges["scout"]["progress"] == 1
    assert badges["photo"]["unlocked"]
    await service.profiles.set_photo(owner.id, None)
    assert await (await client.get(path, headers=own)).json() == list(badges.values())
    async with service.db.session() as session:
        rows = await session.scalars(select(UserAchievement.code).where(UserAchievement.user_id == owner.id))
        assert set(rows) == {code for code, badge in badges.items() if badge["unlocked"]}

    own_peer = signed(h.bot.token, peers[10].telegram_id)
    peer_badges = await (await client.get(f"{path}?user_id={owner.id}", headers=own_peer)).json()
    assert not next(item for item in peer_badges if item["code"] == "ten-likes")["unlocked"]
    cards = await (await client.get("/miniapp/api/feed", headers=own_peer)).json()
    assert all("achievements" not in card for card in cards)


async def test_local_debug_keeps_the_api_on_loopback(service, users, unused_tcp_port):
    from aiohttp import ClientSession

    h = Harness(service)
    user = await users(73)
    h.settings.miniapp_port = unused_tcp_port
    h.settings.miniapp_debug_telegram_id = 73
    h.settings.miniapp_debug = True
    h.settings.miniapp_url = "https://party.example/miniapp"
    url = h.settings.miniapp_local_url
    async with miniapp_server(h.settings, service, h.bot), ClientSession() as client:
        async with client.get(url) as r:
            page = await r.text()
            assert 'data-local-debug="true"' in page and "telegram-web-app.js" not in page
        async with client.get(url + "/api/me") as r:
            assert r.status == 401
        debug = {"X-PartyUp-Debug": "1"}
        for forwarded in ({"Host": "party.example"}, {"X-Forwarded-For": "192.0.2.1"},
                          {"Origin": "https://party.example"}):
            async with client.get(url + "/api/me", headers=debug | forwarded) as r:
                assert r.status == 403
        async with client.get(url + "/api/bootstrap", headers=debug) as r:
            assert (await r.json())["profile"]["id"] == user.id
        await h.update(73, "/miniapp")
        assert url in h.sent()[-1].text and h.sent()[-1].reply_markup is None
    await h.bot.session.close()


async def test_miniapp_test_feed_is_scoped_and_supports_skip_undo(service, users):
    await users(71)
    await users(72)
    await seed_test_profiles(service)
    normal = Services(service.db, include_test_profiles=False)
    h = Harness(normal)
    async with TestClient(TestServer(create_web_app(normal, h.bot, test_feed_telegram_id=71))) as client:
        path = "/miniapp/api/"
        tester = signed(h.bot.token, 71)
        other = signed(h.bot.token, 72)
        feed = await (await client.get(path + "feed", headers=tester)).json()
        card = feed[0]
        assert card["is_test"]
        queued = feed[1]
        assert (await client.get(path + f"photo/{queued['id']}", headers=tester)).status == 404
        assert (await client.get(path + f"photo/{queued['id']}?prefetch=1", headers=tester)).status == 200
        assert (await client.get(path + f"photo/{queued['id']}?prefetch=1", headers=other)).status == 404
        assert (await client.post(path + "react", json={"target": queued["id"], "kind": "like"},
                                  headers=tester)).status == 409
        regular_feed = await (await client.get(path + "feed", headers=other)).json()
        assert all(not row["is_test"] for row in regular_feed)
        assert (await client.get(path + f"photo/{card['id']}", headers=tester)).status == 200
        assert (await client.get(path + f"photo/{card['id']}", headers=other)).status == 404
        assert (await client.post(path + "react", json={"target": card["id"], "kind": "skip"}, headers=tester)).status == 200
        assert (await (await client.post(path + "undo", headers=tester)).json())["card"]["id"] == card["id"]
        result = await (await client.post(path + "react", json={"target": card["id"], "kind": "like"}, headers=tester)).json()
        assert not result["matched"]
        assert result["feed"][0]["id"] == feed[1]["id"]
    await h.bot.session.close()


@pytest.mark.parametrize("web_first", [True, False])
async def test_cross_surface_match(web_bot, service, users, web_first):
    client, h = web_bot
    await register(h, telegram=101)
    await register(h, telegram=202)
    a = await service.profiles.user_by_telegram(101)
    b = await service.profiles.user_by_telegram(202)
    auth = signed(h.bot.token, 101)
    h.session.usernames = {101: "current101", 202: "current202"}
    path = "/miniapp/api/"
    profile = await (await client.get(path + "me", headers=auth)).json()
    assert profile["name"] == a.name and profile["game_ids"] == [105600]
    edit = {"name": "Игрок Mini App", "bio": "Хочу в пати", "share_username": True, "game_ids": [105600]}
    assert (await client.put(path + "me", headers=auth, json=edit)).status == 200
    await h.update(101, "/profile")
    assert edit["name"] in h.photos_sent()[-1].caption

    feed = await (await client.get(path + "feed", headers=auth)).json()
    assert feed[0]["id"] == b.id and "username" not in feed[0]
    await h.update(202, "/find")
    reaction = {"target": b.id, "kind": "like"}
    if not web_first:
        await h.update(202, callback=f"react:like:{a.id}", username="current202")
    result = await client.post(path + "react", json=reaction, headers=auth)
    payload = await result.json()
    assert payload["matched"] == (not web_first)
    assert ("match_id" in payload) == (not web_first)
    liked = await (await client.get(path + "likes", headers=auth)).json()
    assert [card["id"] for card in liked] == [b.id]
    assert "username" not in liked[0]
    liked_photo = path + f"photo/{b.id}?liked=1"
    assert (await client.get(liked_photo, headers=auth)).status == 200
    response = await client.get(liked_photo + "&size=thumb", headers=auth)
    assert response.status == 200
    with Image.open(BytesIO(await response.read())) as image:
        assert image.size == (96, 96)
    if web_first:
        assert await (await client.get(path + "matches", headers=auth)).json() == []
        await h.update(202, callback=f"react:like:{a.id}", username="current202")
    assert any(msg.chat_id == 202 and "@current101" in msg.text for msg in h.sent())
    assert (await client.post(path + "react", json=reaction, headers=auth)).status == 409
    async with service.db.session() as session:
        assert await session.scalar(select(func.count()).select_from(Match)) == 1
    matches = await (await client.get(path + "matches", headers=auth)).json()
    startup = await (await client.get(path + "bootstrap", headers=auth)).json()
    assert startup["matches"] == matches and startup["profile"]["id"] == a.id and isinstance(startup["feed"], list)
    assert startup["likes"] == liked
    contact = path + f"contact/{matches[0]['id']}"
    assert await (await client.get(contact, headers=auth)).json() == {"username": "current202"}
    matched_photo = path + f"photo/{b.id}?match={matches[0]['id']}"
    outsider = await users(303)
    assert (await client.get(matched_photo, headers=signed(h.bot.token, outsider.telegram_id))).status == 404
    preview_url = matched_photo + "&size=preview"
    assert (await client.get(preview_url, headers=signed(h.bot.token, outsider.telegram_id))).status == 404
    assert (await client.get(preview_url, headers=auth)).status == 200
    assert (await client.get(path + f"photo/{outsider.id}?match={matches[0]['id']}", headers=auth)).status == 404
    assert (await client.get(path + f"photo/{b.id}?match=foo", headers=auth)).status == 404
    assert (await client.get(matched_photo, headers=auth)).status == 200
    matched_thumb = await client.get(matched_photo + "&size=thumb", headers=auth)
    assert matched_thumb.status == 200
    with Image.open(BytesIO(await matched_thumb.read())) as image:
        assert image.size == (96, 96)
    assert await service.profiles.toggle_active(b.id) is False
    assert (await client.get(liked_photo, headers=auth)).status == 404
    assert (await client.get(matched_photo, headers=auth)).status == 200
    assert await service.profiles.toggle_active(b.id) is True
    await h.update(202, "/matches", username="current202")
    assert any("@current101" in (msg.caption or "") for msg in h.photos_sent())
    h.session.usernames[202] = None
    assert await (await client.get(contact, headers=auth)).json() == {"username": None}
    h.session.usernames[202] = "renamed202"
    await service.profiles.update_telegram_account(202, "old202", share_username=False)
    assert await (await client.get(contact, headers=auth)).json() == {"username": "renamed202"}
    await service.discovery.react(b.id, a.id, "block")
    assert (await client.get(contact, headers=auth)).status == 409
    assert await (await client.get(path + "matches", headers=auth)).json() == []
    assert await (await client.get(path + "likes", headers=auth)).json() == []
    assert (await client.get(matched_photo, headers=auth)).status == 404
    assert (await client.get(matched_photo + "&size=thumb", headers=auth)).status == 404
    assert (await client.get(liked_photo, headers=auth)).status == 404
    assert (await client.get(liked_photo + "&size=thumb", headers=auth)).status == 404


async def test_skip_undo_username_requirement_and_private_photo(web_bot, service, users):
    client, h = web_bot
    a, b = await users(301), await users(302)
    auth = signed(h.bot.token, 301)
    path = "/miniapp/api/"
    assert (await client.get(path + f"photo/{b.id}", headers=auth)).status == 404
    assert (await client.get(path + f"photo/{b.id}?liked=1", headers=auth)).status == 404
    assert (await client.post(path + "react", json={"target": b.id, "kind": "skip"}, headers=auth)).status == 409
    assert (await client.get(path + "feed", headers=auth)).status == 200
    no_username = signed(h.bot.token, 301, has_username=False)
    assert (await client.post(path + "react", json={"target": b.id, "kind": "like"}, headers=no_username)).status == 409
    assert (await client.post(path + "react", json={"target": b.id, "kind": "skip"}, headers=auth)).status == 200
    photo = path + f"photo/{b.id}"
    assert (await client.get(photo, headers=auth)).status == 404
    assert (await client.get(path + "feed", headers=auth)).headers["X-Can-Undo"] == "1"
    restored = await (await client.post(path + "undo", headers=auth)).json()
    assert restored["undone"] and restored["card"]["id"] == b.id
    assert (await client.get(photo, headers=auth)).content_type == "image/png"
    await service.discovery.react(a.id, b.id, "block")
    assert (await client.get(photo, headers=auth)).status == 404


async def test_generated_portraits_are_stable_distinct_and_match_the_thumbnail(web_bot, users):
    client, h = web_bot
    a, b = await users(401), await users(402)
    auth = signed(h.bot.token, 401)
    path = "/miniapp/api/photo/"
    assert a.photo_file_id is b.photo_file_id is None
    assert (await client.get(path + str(b.id), headers=auth)).status == 404
    assert (await client.get("/miniapp/api/feed", headers=auth)).status == 200

    async def image_for(profile_id, query=""):
        response = await client.get(path + str(profile_id) + query, headers=auth)
        assert response.status == 200 and response.content_type == "image/png"
        return await response.read()

    own = await image_for(a.id)
    peer = await image_for(b.id)
    assert peer != own
    assert await image_for(a.id) == own
    thumb = await image_for(b.id, "?size=thumb")
    with Image.open(BytesIO(peer)) as full, Image.open(BytesIO(thumb)) as small:
        assert full.size == (288, 288) and small.size == (96, 96)
        assert full.resize(small.size, Image.Resampling.NEAREST).tobytes() == small.tobytes()


async def test_registration_consent_duplicate_and_photo(web_bot, service):
    client, h = web_bot
    path = "/miniapp/api/me"
    auth = signed(h.bot.token, 66)
    data = {"name": "Первый вход", "age": 21, "timezone": "Europe/Moscow", "purpose": "friends",
            "bio": "", "game_ids": [1245620]}
    assert (await client.post(path, json=data, headers=auth)).status == 400
    data["consent"] = True
    assert (await client.post(path, json={**data, "age": 17}, headers=auth)).status == 400
    assert await service.profiles.user_by_telegram(66) is None
    assert (await client.post(path, json=data, headers=auth)).status == 200
    assert (await client.post(path, json={**data, "name": "Дубликат"}, headers=auth)).status == 409
    user = await service.profiles.user_by_telegram(66)
    assert user.name == data["name"] and user.use_default_avatar and user.share_username
    assert (await client.put(path + "/photo", data=b"bytes", headers=auth)).status == 400
    assert (await client.put(path + "/photo", data=b"photo", headers={**auth, "Content-Type": "image/jpeg"})).status == 200
    assert await service.profiles.photo_file(user.id) and h.photos_sent()[-1].chat_id == 66


async def test_configured_http_server_and_uploaded_photo(service, users, unused_tcp_port, monkeypatch):
    from aiohttp import ClientSession

    h = Harness(service)
    await users(801)
    peer = await users(802)
    await service.profiles.set_photo(peer.id, "uploaded-photo")
    source = BytesIO()
    Image.new("RGB", (1280, 900), "purple").save(source, "JPEG")
    downloads = []

    async def download(bot, file_id, *, timeout):
        downloads.append(file_id)
        return BytesIO(source.getvalue())

    monkeypatch.setattr(type(h.bot), "download", download)
    h.settings.miniapp_url = "https://party.example/miniapp"
    h.settings.miniapp_port = unused_tcp_port
    url = f"http://127.0.0.1:{unused_tcp_port}/miniapp/api"
    auth = signed(h.bot.token, 801)
    async with miniapp_server(h.settings, service, h.bot), ClientSession(headers=auth) as client:
        async with client.get(url + "/feed") as response:
            assert (await response.json())[0]["has_photo"]
        for _ in range(2):
            async with client.get(f"{url}/photo/{peer.id}") as response:
                assert response.content_type == "image/webp"
                with Image.open(BytesIO(await response.read())) as image:
                    assert image.size == (760, 534)
                assert response.headers["Cache-Control"] == "no-store"
        assert downloads == ["uploaded-photo"]
        await service.discovery.react((await service.profiles.user_by_telegram(801)).id, peer.id, "block")
        async with client.get(f"{url}/photo/{peer.id}") as response:
            assert response.status == 404
    await h.bot.session.close()
