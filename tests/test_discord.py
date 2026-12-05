import json
import os
import re
from asyncio import gather
from base64 import urlsafe_b64encode
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer
from playwright.async_api import async_playwright, expect
from pydantic import ValidationError

from app.config import Settings
from app.domain.errors import DomainError
from app.integrations.discord import DiscordOAuth
from app.miniapp import create_web_app
from app.services.application import Services
from app.services.contacts import DiscordIdentity
from app.telegram.party_notices import send_party_notices
from tests.telegram.harness import Harness, register
from tests.test_miniapp import signed

API = "/miniapp/api/"
CALLBACK = "/miniapp/discord/callback"


def discord_settings():
    return Settings(
        _env_file=None, miniapp_url="https://alttab.example/miniapp", discord_enabled=True, discord_client_id="123",
        discord_client_secret="test-client-secret", discord_redirect_uri="https://alttab.example" + CALLBACK,
    )


@pytest.fixture
async def discord_web(service):
    service.contacts.discord_enabled = True
    settings = discord_settings()
    calls = []

    def discord(request):
        assert request.url.host == "discord.com"
        calls.append(request)
        if request.url.path.endswith("/oauth2/token"):
            form = parse_qs(request.content.decode())
            assert form["client_secret"] == ["test-client-secret"]
            if form["code"] == ["bad"]:
                return httpx.Response(400)
            return httpx.Response(200, json={"access_token": "fixture-" + form["code"][0], "refresh_token": "ignored"})
        assert request.url.path == "/api/v10/users/@me"
        ident = request.headers["Authorization"].removeprefix("Bearer fixture-")
        return httpx.Response(200, json={"id": ident, "username": "player." + ident[-3:], "discriminator": "0"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(discord)) as http:
        oauth = DiscordOAuth(http, settings)
        harness = Harness(service, discord_oauth=oauth)
        async with harness.bot.context(), TestClient(TestServer(
            create_web_app(service, harness.bot, discord_oauth=oauth, bot_username="AltTabBot")
        )) as client:
            yield client, harness, oauth, calls


async def authorization(client, headers):
    response = await client.post(API + "discord/start", headers=headers)
    assert response.status == 200
    url = urlsplit((await response.json())["url"])
    assert url.netloc == "discord.com"
    query = {key: values[0] for key, values in parse_qs(url.query).items()}
    assert query["scope"] == "identify" and query["code_challenge_method"] == "S256"
    assert "client_secret" not in query
    return query


async def test_oauth_only_confirms_for_owner_and_preserves_existing_link(discord_web, service, users):
    client, harness, oauth, calls = discord_web
    first, second = await users(1801), await users(1802)
    a, b = [signed(harness.bot.token, user.telegram_id) for user in (first, second)]
    assert (await client.post(API + "discord/start")).status == 401
    assert (await client.put(API + "contact-settings", json={"mode": "discord"}, headers=a)).status == 409
    query = await authorization(client, a)
    state = query["state"]
    assert (await client.get(CALLBACK, params={"state": "x" * 43, "code": "123"})).status == 200
    assert not calls
    snowflake = "123456789012345678"
    page = await client.get(CALLBACK, params={"state": state, "code": snowflake})
    assert "подтверди привязку" in await page.text() and page.headers["Cache-Control"] == "no-store"
    verifier = parse_qs(calls[0].content.decode())["code_verifier"][0]
    assert urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=") == query["code_challenge"]
    assert len(calls) == 2
    await client.get(CALLBACK, params={"state": state, "code": "123"})
    assert len(calls) == 2 and (await service.profiles.user(first.id)).discord_id is None
    assert (await client.post(API + "discord/confirm", json={"id": state}, headers=b)).status == 409
    assert (await (await client.get(API + "contact-settings", headers=b)).json())["pending"] is None
    linked = await client.post(API + "discord/confirm", json={"id": state}, headers=a)
    assert (await linked.json())["account"] == {"id": snowflake, "username": "player.678"}
    assert (await client.post(API + "discord/confirm", json={"id": state}, headers=a)).status == 409

    for reason in ("cancelled", "failed", "expired"):
        replacement = (await authorization(client, a))["state"]
        params = {"state": replacement, "code": "bad"}
        if reason == "cancelled":
            params = {"state": replacement, "error": "access_denied"}
        if reason == "expired":
            oauth.attempt(first.telegram_id).expires = 0
        await client.get(CALLBACK, params=params)
        snapshot = await (await client.get(API + "contact-settings", headers=a)).json()
        assert snapshot["account"]["id"] == snowflake
        assert snapshot["pending"] is None
        assert snapshot["status"] == (None if reason == "expired" else reason)

    duplicate = (await authorization(client, b))["state"]
    await client.get(CALLBACK, params={"state": duplicate, "code": snowflake})
    taken = await client.post(API + "discord/confirm", json={"id": duplicate}, headers=b)
    assert taken.status == 409 and "другой анкете" in await taken.text()
    replacement = (await authorization(client, a))["state"]
    await client.get(CALLBACK, params={"state": replacement, "code": "123456789012345679"})
    await client.delete(API + "discord/pending", headers=a)
    assert (await client.post(API + "discord/confirm", json={"id": replacement}, headers=a)).status == 409
    assert (await service.profiles.user(first.id)).discord_id == int(snowflake)
    assert (await client.put(API + "contact-settings", json={"mode": "discord"}, headers=a)).status == 200
    replacement = (await authorization(client, a))["state"]
    await client.get(CALLBACK, params={"state": replacement, "code": "123456789012345679"})
    changed = await (await client.post(API + "discord/confirm", json={"id": replacement}, headers=a)).json()
    assert changed["mode"] == "discord" and changed["account"]["username"] == "player.679"


@pytest.mark.parametrize("surface", ["bot", "miniapp"])
async def test_discord_can_be_selected_before_publication(discord_web, service, surface):
    client, harness, _, _ = discord_web
    telegram_id = 1803
    auth = signed(harness.bot.token, telegram_id, has_username=False)
    await harness.update(telegram_id, "/start contacts")
    assert harness.sent()[-1].reply_markup.inline_keyboard[0][0].web_app.url.endswith("?view=contacts")
    state = (await authorization(client, auth))["state"]
    await client.get(CALLBACK, params={"state": state, "code": "12345"})
    await client.post(API + "discord/confirm", json={"id": state}, headers=auth)
    assert (await client.put(API + "contact-settings", json={"mode": "discord"}, headers=auth)).status == 200
    assert await service.profiles.user_by_telegram(telegram_id) is None
    if surface == "bot":
        await register(harness, telegram=telegram_id)
        assert "Способы связи" in str(harness.photos_sent()[-1].reply_markup)
    else:
        publication = {"name": "Игрок", "age": 25, "bio": "", "game_ids": [730],
                       "timezone": "Europe/Moscow", "consent": True, "contact_mode": "discord"}
        response = await client.post(API + "me", headers=auth, json=publication)
        assert response.status == 200, await response.text()
    saved = await service.profiles.user_by_telegram(telegram_id)
    assert (saved.discord_id, saved.share_discord, saved.share_username) == (12345, True, False)
    assert (await client.delete(API + "discord", headers=auth)).status == 409
    assert (await client.put(API + "contact-settings", json={"mode": "both"}, headers=auth)).status == 200
    unlinked = await client.delete(API + "discord", headers=auth)
    assert (await unlinked.json())["mode"] == "telegram"
    assert (await service.profiles.user(saved.id)).discord_id is None


async def test_contact_policy_covers_likes_lobby_notifications_and_disabled_flag(discord_web, service, users):
    client, harness, _, _ = discord_web
    a, b, outsider = [await users(number) for number in (1811, 1812, 1813)]
    auth_a, auth_b = [signed(harness.bot.token, user.telegram_id, has_username=(user == b)) for user in (a, b)]
    name = "discord.only"
    await service.contacts.update(a.telegram_id, mode="discord", identity=DiscordIdentity(12345, name))
    harness.session.usernames = {a.telegram_id: "hidden_telegram", b.telegram_id: "allowed_telegram"}
    assert name not in await (await client.get(API + "bootstrap", headers=auth_b)).text()
    await service.discovery.feed(a.id)
    await service.discovery.feed(b.id)
    like = await client.post(API + "react", json={"kind": "like", "target": b.id}, headers=auth_a)
    assert like.status == 200 and not (await like.json())["matched"]
    await harness.update(b.telegram_id, callback=f"react:like:{a.id}", username="allowed_telegram")
    assert any(name in msg.text and "hidden_telegram" not in msg.text for msg in harness.sent())
    match = (await service.discovery.matches(b.id))[0]["id"]
    path = API + f"contact/{match}"
    assert (await (await client.get(path, headers=auth_b)).json()) == {
        "telegram": None, "username": None, "discord": {"id": "12345", "username": name}
    }
    unauthorized = signed(harness.bot.token, outsider.telegram_id)
    assert (await client.get(path, headers=unauthorized)).status == 409
    await service.contacts.update(a.telegram_id, mode="both")
    both = await (await client.get(path, headers=auth_b)).json()
    assert both["telegram"]["label"] == "@hidden_telegram" and both["discord"]["username"] == name
    await service.contacts.update(a.telegram_id, mode="telegram")
    assert (await (await client.get(path, headers=auth_b)).json())["discord"] is None
    await service.contacts.update(a.telegram_id, mode="discord")

    party = service.party
    room = await party.create(b.id, 730, 1, 2, "", True, username="allowed_telegram")
    offer = await party.propose(a.id, room, seats=1, consent=True, username="hidden_telegram")
    assert name not in await (await client.get(API + "party", headers=auth_b)).text()
    assert await party.respond(b.id, offer, "accept")
    members = (await (await client.get(API + "party", headers=auth_b)).json())["mine"]["members"]
    assert members[1]["contact"]["telegram"] is None and members[1]["contact"]["discord"]["username"] == name
    await send_party_notices(harness.bot, party)
    assert any(name in msg.text and "Контакты игроков" in msg.text and "hidden_telegram" not in msg.text
               for msg in harness.sent())
    assert name not in await (await client.get(API + "party", headers=unauthorized)).text()

    beta = Services(service.db)
    async with TestClient(TestServer(create_web_app(beta, harness.bot))) as closed:
        assert (await (await closed.get(API + "bootstrap", headers=auth_b)).json())["features"] == {"discord": False}
        assert (await closed.get(API + "contact-settings", headers=auth_b)).status == 404
        assert (await closed.get(CALLBACK)).status == 404
        assert (await (await closed.get(path, headers=auth_b)).json()) == {"username": "hidden_telegram"}
        assert (await beta.party.state(b.id))["mine"]["members"][1]["contact"]["discord"] is None
    assert (await service.profiles.user(a.id)).share_discord
    await service.discovery.react(a.id, b.id, "block")
    assert (await client.get(path, headers=auth_b)).status == 409
    assert name not in await (await client.get(API + "party", headers=auth_b)).text()
    assert "allowed_telegram" not in await (await client.get(API + "party", headers=auth_a)).text()


def test_discord_configuration_is_required_only_when_enabled():
    assert not Settings(_env_file=None).discord_enabled
    with pytest.raises(ValidationError, match="DISCORD_CLIENT_ID"):
        Settings(_env_file=None, discord_enabled=True)
    with pytest.raises(ValidationError, match=re.escape("/discord/callback")):
        Settings(_env_file=None, discord_enabled=True, discord_client_id="123", discord_client_secret="secret")


async def test_concurrent_discord_links_keep_one_owner(service, users):
    a, b = await users(1851), await users(1852)
    services = [Services(service.db, discord_enabled=True) for _ in range(2)]
    identity = DiscordIdentity(123456789012345680, "one.owner")
    results = await gather(
        *(instance.contacts.update(user.telegram_id, mode="discord", identity=identity)
          for instance, user in zip(services, (a, b))),
        return_exceptions=True,
    )
    errors = [result for result in results if isinstance(result, BaseException)]
    assert len(errors) == 1 and isinstance(errors[0], DomainError)
    assert "другой анкете" in str(errors[0])
    linked = [await service.profiles.user(user.id) for user in (a, b)]
    assert sum(user.discord_id == identity.id for user in linked) == 1


async def test_contact_settings_in_miniapp_link_and_cancel_replacement(discord_web, users):
    client, harness, _, _ = discord_web
    player = await users(1814)
    auth = signed(harness.bot.token, player.telegram_id)["Authorization"].removeprefix("tma ")
    sdk = "window.Telegram = {WebApp: {initData: " + json.dumps(auth) + """,
      ready() {}, expand() {}, isVersionAtLeast() { return false; }, onEvent() {},
      openLink(url) { window.discordAuthorization = url; }
    }};"""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=os.environ.get("PARTYUP_TEST_CHROME") or None)
        try:
            page = await browser.new_page(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
            await page.route("https://telegram.org/**", lambda route: route.fulfill(body=sdk, content_type="text/javascript"))
            await page.goto(str(client.server.make_url("/miniapp?view=contacts")))
            dialog = page.get_by_role("dialog", name="Способы связи")
            for label, icons in (
                ("Только Telegram", ["telegram"]), ("Только Discord", ["discord"]),
                ("Telegram и Discord", ["telegram", "discord"]),
            ):
                for icon in icons:
                    await expect(dialog.get_by_role("button", name=label).locator(f'img[data-platform="{icon}"]')).to_be_visible()
            await page.wait_for_function("""() => [...document.querySelectorAll('#contact-settings [data-contact-mode] img')]
                .every(img => img.complete && img.naturalWidth > 0)""")
            await expect(dialog.get_by_role("button", name="Только Discord")).to_be_disabled()
            await dialog.get_by_role("button", name="Подключить Discord").click()
            await expect(dialog.get_by_role("link", name="Продолжить в Discord").locator('img[data-platform="discord"]')).to_be_visible()
            await dialog.get_by_role("link", name="Продолжить в Discord").click()
            oauth_url = await page.evaluate("window.discordAuthorization")
            state = parse_qs(urlsplit(oauth_url).query)["state"][0]
            await client.get(CALLBACK, params={"state": state, "code": "12345"})
            await expect(dialog.get_by_text("Подтвердить привязку аккаунта player.345?")).to_be_visible(timeout=10000)
            await dialog.get_by_role("button", name="Подтвердить привязку").click()
            await dialog.get_by_role("button", name="Только Discord").click()
            await expect(dialog.get_by_role("button", name="Только Discord")).to_have_attribute("aria-pressed", "true")
            await dialog.get_by_role("button", name="Отвязать Discord").click()
            await expect(dialog.get_by_role("status")).to_contain_text("Сначала выбери Telegram")
            await dialog.get_by_role("button", name="Готово").click()
            await page.locator("#open-settings").click()
            await expect(page.get_by_role("button", name="Как в Telegram").locator('img[data-platform="telegram"]')).to_be_visible()
            await page.get_by_role("button", name="Способы связи").click()
            await expect(dialog.get_by_text("Привязан аккаунт player.345")).to_be_visible()
            await expect(dialog.get_by_role("button", name="Только Discord")).to_have_attribute("aria-pressed", "true")
            await dialog.get_by_role("button", name="Заменить аккаунт").click()
            await dialog.get_by_role("button", name="Отменить авторизацию").click()
            await expect(dialog.get_by_text("Привязан аккаунт player.345")).to_be_visible()
        finally:
            await browser.close()
