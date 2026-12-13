"""HTTP entry points for the Telegram Mini App and its separate fixture preview."""
import json
import time
from asyncio import gather, to_thread, wait_for
from collections import OrderedDict
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict
from datetime import timedelta, timezone
from functools import lru_cache
from hashlib import sha256
from io import BytesIO

from aiogram.exceptions import TelegramAPIError
from aiogram.types import BufferedInputFile
from aiogram.utils.web_app import WebAppUser, safe_parse_webapp_init_data
from aiohttp import web
from PIL import Image, ImageOps
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import TimeoutError as PoolTimeout

from .config import RESOURCES, ROOT
from .domain.errors import DomainError
from .domain.game_links_draft import GameLinksDraft
from .domain.game_media import game_entry, rank_entry
from .domain.party_search import MAX_CAPACITY
from .domain.profiles import ProfileInput
from .domain.registration_games import ReportedPlaytime
from .domain.matching import steam_card_game_ids
from .miniapp_avatar import pixel_avatar
from .miniapp_discord import register_discord_routes
from .miniapp_limits import WEBAPP_USER, http_admission, photo_lane, photo_upload_request, temporary_failure
from .overload import bound_provider, optional_admission
from .provider_telemetry import observed_fetch
from .persistence.game_stats import account_version
from .persistence.models import Event, User
from .services.achievements import achievements_for
from .services.fixture_catalog import fixture_definitions, fixture_photo
from .services.game_accounts import GameAccounts, REFRESH_INTERVAL, classify_steam
from .services.game_labels import read_game_labels
from .services.profiles import public_profile_rows
from .telegram.contacts import ContactUnavailable, format_channels, like_contact_error, match_contacts
from .telegram.ui import MAX_PHOTO_SIZE

STATIC = ROOT / "static/miniapp"
GAME_ARTWORK_CONTENT_TYPES = {".webp": "image/webp", ".svg": "image/svg+xml", ".png": "image/png"}
DECK = ("mira", "nika", "mark", "asya", "artem", "sonya")
ACCOUNT_PLATFORMS = {
    "steam": "steam", "riot": "riot", "xbox": "xbox", "psn": "psn",
    "fortnite": "epic", "pubg": "pubg", "faceit": "faceit",
}
PORTRAIT_SIZE = (760, 1080)
PORTRAIT_PREVIEW_SIZE = (224, 320)
AVATAR_THUMB_SIZE = (96, 96)
MINIAPP_STYLES = ("themes.css", "style.css", "arcade.css", "palette.css", "editorial.css", "night-sky.css", "ambient.css")
MINIAPP_SHARED = (
    "palette.js", "preferences.js", "ascii-intro.js", "startup.js", "swipe.js", "social.js", "zone-picker.js",
    "game-media/index.js", "game-media.js",
)
MINIAPP_FEATURES = (
    "game-accounts.js", "contacts.js", "game-picker.js", "photo-crop.js",
    "edition-date.js", "party-picker.js", "party-search.js", "ambient.js", "city-panorama.js", "tab-motion.js",
)
MINIAPP_ASSETS = {
    "styles.css": (MINIAPP_STYLES, b"\n", "text/css"),
    "shared.js": (MINIAPP_SHARED, b"\n;\n", "application/javascript"),
    "features.js": (MINIAPP_FEATURES, b"\n;\n", "application/javascript"),
    "live.js": (("live.js",), b"", "application/javascript"),
    "app.js": (("app.js",), b"", "application/javascript"),
    "rose-ascii.bin": (("rose-ascii.bin",), b"", "application/octet-stream"),
}


@lru_cache(maxsize=12)
def build_asset(files, separator):
    data = separator.join(path.read_bytes() for path, _ in files)
    return sha256(data).hexdigest()[:16], data


def miniapp_asset(name):
    sources, separator, content_type = MINIAPP_ASSETS[name]
    files = [STATIC / source for source in sources]
    revision, data = build_asset(tuple((path, path.stat().st_mtime_ns) for path in files), separator)
    return revision, data, content_type


def compress_response(response):
    response.enable_compression()
    response.headers["Vary"] = "Accept-Encoding"
    return response


def thumbnail(data, *, square=False, preview=False):
    with Image.open(BytesIO(data)) as source:
        if source.width * source.height > 36_000_000:
            raise ValueError("Photo dimensions exceed the thumbnail limit")
        source.draft("RGB", PORTRAIT_SIZE)
        image = ImageOps.exif_transpose(source).convert("RGB")
        if square:
            image = ImageOps.fit(image, AVATAR_THUMB_SIZE, Image.Resampling.LANCZOS, centering=(.5, .38))
        else:
            image.thumbnail(PORTRAIT_PREVIEW_SIZE if preview else PORTRAIT_SIZE, Image.Resampling.LANCZOS)
        result = BytesIO()
        image.save(result, "WEBP", quality=64 if preview else 81 if square else 86)
        if preview and result.tell() > 6 * 1024:
            image.thumbnail((152, 216), Image.Resampling.LANCZOS)
            result = BytesIO()
            image.save(result, "WEBP", quality=55)
        return result.getvalue()


@lru_cache(maxsize=1)
def deck():
    catalog = {game["app_id"]: game["name"] for game in
               json.loads((RESOURCES / "catalog.json").read_text(encoding="utf-8"))}
    fixtures = {row["slug"]: row for row in fixture_definitions().values()}
    cards = []
    for slug in DECK:
        row = fixtures[slug]
        library = row.get("library", [])
        ranked = steam_card_game_ids((g["app_id"], g["hours"] * 60, g.get("recent_hours", 0) * 60)
                                     for g in library)
        names = {g["app_id"]: g["name"] for g in library if g.get("name")}
        ids = list(dict.fromkeys([*ranked, *row.get("game_ids", [])]))[:5]
        games = [game_entry(i, names.get(i) or catalog.get(i, f"Steam {i}")) for i in ids]
        cards.append({**{k: row[k] for k in ("slug", "name", "age", "timezone", "bio", "start_hour", "end_hour")},
                      "photo": f"/miniapp/portrait/{slug}", "games": [game["name"] for game in games],
                      "game_entries": games,
                      "incoming_like": slug in ("mira", "mark")})
    return cards


async def portrait(request):
    slug = request.match_info["slug"]
    if slug in DECK:
        for identifier, row in fixture_definitions().items():
            if row["slug"] == slug and (photo := fixture_photo(identifier)):
                return web.FileResponse(photo)
    raise web.HTTPNotFound()


def authenticate(request, bot):
    scheme, _, raw = request.headers.get("Authorization", "").partition(" ")
    try:
        if scheme != "tma" or not raw or len(raw) > 8192:
            raise ValueError
        data = safe_parse_webapp_init_data(bot.token, raw)
        if not data.user or data.user.id <= 0 or not -30 <= time.time() - data.auth_date.timestamp() <= 3600:
            raise ValueError
        return data
    except (ValueError, KeyError, OverflowError, OSError):
        raise web.HTTPUnauthorized(text="Открой Mini App заново через Telegram.") from None


@web.middleware
async def headers(request, handler):
    try:
        response = await handler(request)
    except DomainError as error:
        response = web.Response(status=409, text=str(error))
    except ValidationError:
        response = web.Response(status=400, text="Проверь имя (2–40 символов), возраст (18–99), часовой пояс и игры (до 10).")
    except web.HTTPException as error:
        response = web.Response(status=error.status, reason=error.reason, body=error.body, headers=error.headers)
    except PoolTimeout:
        error = temporary_failure("pool_timeout", uncertain=request.method not in {"GET", "HEAD", "OPTIONS"})
        response = web.Response(status=error.status, body=error.body, headers=error.headers)
    response.headers.update({
        "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'self'; script-src 'self' https://telegram.org; "
        "img-src 'self' blob:; style-src 'self'; connect-src 'self'; base-uri 'none'; "
        "frame-ancestors https://web.telegram.org https://*.web.telegram.org",
    })
    response.headers.setdefault("Cache-Control", "no-store")
    if response.status in {429, 503}:
        response.headers.setdefault("Retry-After", "1")
    return response


def create_web_app(
    services=None, bot=None, *, debug=None, test_feed_telegram_id=None, fetch_steam_profile=None, accounts=None,
    discord_oauth=None, bot_username=None, telemetry=None,
):
    @web.middleware
    async def local_only(request, handler):
        if request.remote != "127.0.0.1" or request.headers.get("Host") != f"127.0.0.1:{debug.miniapp_port}":
            raise web.HTTPForbidden()
        if any(key in request.headers for key in ("Forwarded", "X-Forwarded-Host", "X-Forwarded-For", "X-Forwarded-Proto")):
            raise web.HTTPForbidden()
        origin = request.headers.get("Origin")
        if origin and origin != f"http://127.0.0.1:{debug.miniapp_port}":
            raise web.HTTPForbidden()
        response = await handler(request)
        response.headers["X-Frame-Options"] = "DENY"
        return response

    middlewares = [headers, local_only] if debug else [headers]
    app = web.Application(middlewares=middlewares, client_max_size=16 * 1024)
    if telemetry is not None:
        telemetry.install_http(app)
    if services and services.protection:
        writes = set()
        app.middlewares.append(http_admission(services.protection, authenticate, bot, debug, writes=writes))

        async def drain_writes(_app):
            await gather(*writes, return_exceptions=True)

        app.on_cleanup.append(drain_writes)

    async def page(request):
        demo = request.path == "/miniapp/demo"
        html = await to_thread((STATIC / "index.html").read_text, encoding="utf-8")
        sdk = '' if demo or debug else '<script defer src="https://telegram.org/js/telegram-web-app.js"></script>'
        mode = "Демо · 18+" if demo else "Debug · 18+" if debug else "18+"
        protection = services.protection if services else None
        psn_timeout_ms = int((protection.settings.psn_operation_timeout + 10) * 1000) if protection else 30000
        html = (html.replace("<!-- SDK -->", sdk)
                .replace("{{local_debug}}", "true" if debug and not demo else "false")
                .replace("{{psn_timeout_ms}}", str(psn_timeout_ms))
                .replace("{{mode}}", mode))
        for marker, name in (("styles", "styles.css"), ("shared", "shared.js"), ("features", "features.js"),
                             ("scripts", "app.js" if demo else "live.js"),
                             ("intro", "rose-ascii.bin")):
            revision, _, _ = await to_thread(miniapp_asset, name)
            html = html.replace("{{" + marker + "}}", f"/miniapp/assets/{revision}/{name}")
        return compress_response(web.Response(text=html, content_type="text/html"))

    async def asset(request):
        name = request.match_info["asset"]
        if name not in MINIAPP_ASSETS:
            raise web.HTTPNotFound()
        revision, data, content_type = await to_thread(miniapp_asset, name)
        if request.match_info["revision"] != revision:
            raise web.HTTPNotFound()
        response = web.Response(body=data, content_type=content_type,
                                headers={"Cache-Control": "public, max-age=31536000, immutable"})
        return response if name.endswith(".bin") else compress_response(response)

    async def demo_deck(request):
        return web.json_response(await to_thread(deck))

    async def demo_catalog(request):
        return web.FileResponse(RESOURCES / "catalog.json")

    async def avatar(request):
        return web.FileResponse(STATIC / "avatar.webp", headers={"Content-Type": "image/webp"})

    async def brand_art(request):
        return web.FileResponse(STATIC / "alttab.png", headers={"Content-Type": "image/png"})

    async def intro(request):
        return web.FileResponse(STATIC / "rose.webp", headers={
            "Content-Type": "image/webp", "Cache-Control": "public, max-age=86400",
        })

    async def game_artwork(request):
        path = STATIC / "game-media" / request.match_info["filename"]
        if not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={
            "Content-Type": GAME_ARTWORK_CONTENT_TYPES[path.suffix],
            "Cache-Control": "public, max-age=31536000, immutable",
        })

    app.router.add_get("/miniapp", page)
    app.router.add_get("/miniapp/", page)
    app.router.add_get("/miniapp/demo", page)
    app.router.add_get(r"/miniapp/assets/{revision:[a-f0-9]{16}}/{asset}", asset)
    app.router.add_get("/miniapp/deck", demo_deck)
    app.router.add_get("/miniapp/demo/catalog", demo_catalog)
    app.router.add_get("/miniapp/portrait/{slug}", portrait)
    app.router.add_get("/miniapp/avatar", avatar)
    app.router.add_get("/miniapp/art", brand_art)
    app.router.add_get("/miniapp/intro", intro)
    app.router.add_get(r"/static/miniapp/game-media/{filename:(?:platform|game|rank)-[a-z0-9-]+\.[a-f0-9]{12}\.(?:webp|svg|png)}",
                       game_artwork)
    app.router.add_static("/static/miniapp", STATIC)
    if services is None:
        return app
    if services.protection:
        fetch_steam_profile = bound_provider(fetch_steam_profile, services.protection.settings.provider_timeout)
    if fetch_steam_profile is not None:
        fetch_steam_profile = observed_fetch("steam", fetch_steam_profile, classify=classify_steam)

    profiles, discovery = services.profiles, services.discovery
    contacts = services.contacts
    discord_enabled = contacts.discord_enabled and discord_oauth is not None
    accounts = accounts or GameAccounts(services)
    photo_cache = OrderedDict()
    avatar_cache = OrderedDict()
    preview_cache = OrderedDict()
    registration_imports = OrderedDict()
    account_attempts = OrderedDict()
    importing_accounts = set()
    providers = tuple(name for name in accounts.draft_providers if name in ACCOUNT_PLATFORMS)
    if fetch_steam_profile:
        providers = ("steam", *providers)

    def registration_draft(telegram_id):
        created_at, steam, links = registration_imports.get(telegram_id, (0, None, None))
        if time.monotonic() - created_at >= 3600:
            return None, None
        return steam, links

    def draft_providers(steam, links):
        return [name for name in providers if (steam if name == "steam" else links and getattr(links, name))]

    async def registration_payload(steam, links, *, catalog=None):
        games = (await profiles.registration_games(asdict(steam) if steam else None, links, catalog=catalog)
                 if steam or links else [])
        for game in games:
            game["rank_info"] = rank_entry(game["id"], game["rank"])
        return {"providers": providers, "found": games, "linked": draft_providers(steam, links)}

    async def viewer(request, *, allow_new=False, include_games=True, include_accounts=False, profile_session=None):
        if debug:
            if request.headers.get("X-PartyUp-Debug") != "1":
                raise web.HTTPUnauthorized()
            telegram_id = debug.miniapp_debug_telegram_id
        else:
            account = request.get(WEBAPP_USER) or authenticate(request, bot).user
            telegram_id = account.id
        if profile_session is None:
            user = await profiles.user_by_telegram(telegram_id, include_games=include_games,
                                                   include_accounts=include_accounts)
        else:
            user = await profiles.profile_viewer(profile_session, telegram_id)
        if debug:
            account = WebAppUser(id=telegram_id, first_name=user.name if user else "Игрок",
                                 username=user.username if user else None)
        if not user and not allow_new:
            raise web.HTTPForbidden(text="Сначала создай анкету командой /start в боте.")
        if user and (user.banned or user.is_test):
            raise web.HTTPForbidden(text="Анкета недоступна.")
        return user, account

    async def body(request):
        try:
            data = await request.json()
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest(text="Некорректный JSON.") from None
        if not isinstance(data, dict):
            raise web.HTTPBadRequest(text="Ожидался объект.")
        return data

    def card(row):
        return {key: row[key] for key in ("id", "name", "age", "bio", "timezone", "start_hour", "end_hour",
                                           "schedule_set", "games", "additional_games", "game_entries",
                                           "additional_game_entries", "is_test", "has_photo", "photo_revision")}

    def linked_game_accounts(user):
        by_platform = {row.platform: row for row in user.accounts}
        return {provider: by_platform[platform] for provider, platform in ACCOUNT_PLATFORMS.items()
                if platform in by_platform}

    async def registered_profile(user, *, linked_games, linked_accounts=None):
        own = await profiles.public_profile(user, linked_games=linked_games)
        return {**card(own), "registered": True, "purpose": user.purpose, "purpose_label": own["purpose_label"],
                "game_ids": own["game_ids"], "active": user.active,
                "use_default_avatar": own["use_default_avatar"], "steam_connected": own["steam_connected"],
                "linked": list(linked_game_accounts(user) if linked_accounts is None else linked_accounts)}

    async def profile_payload(session, user, account, *, linked_games=None):
        entries = await profiles.catalog_entries(session)
        catalog = [{"id": g.app_id, "name": g.name, "aliases": g.aliases or []} for g in entries]
        if user is None:
            registration = await registration_payload(*registration_draft(account.id), catalog=entries)
            return {"registered": False, "name": account.first_name, "catalog": catalog, **registration}
        if linked_games is None:
            linked_games = (await read_game_labels(session, (user,)))[user.id]
        return {**await registered_profile(user, linked_games=linked_games), "catalog": catalog}

    async def me(request):
        async with profiles.read_view() as session:
            user, account = await viewer(request, allow_new=True, profile_session=session)
            profile = await profile_payload(session, user, account)
        return web.json_response(profile)

    async def account_identity(request):
        identity = (await body(request)).get("identity")
        if not isinstance(identity, str) or not 1 <= len(identity.strip()) <= 250:
            raise web.HTTPBadRequest(text="Укажи ссылку или имя аккаунта.")
        return identity.strip()

    @contextmanager
    def account_operation(telegram_id, provider, *, imports=True):
        attempt = (telegram_id, provider)
        if telegram_id in importing_accounts or (imports and time.monotonic() < account_attempts.get(attempt, 0)):
            raise web.HTTPTooManyRequests(text="Предыдущая проверка ещё идёт или только что завершилась.")
        if imports and len(importing_accounts) >= 16:
            raise web.HTTPServiceUnavailable(text="Слишком много проверок. Попробуй чуть позже.")
        importing_accounts.add(telegram_id)
        try:
            yield
        finally:
            importing_accounts.remove(telegram_id)
            if imports:
                account_attempts[attempt] = time.monotonic() + 8
                account_attempts.move_to_end(attempt)
                if len(account_attempts) > 512:
                    account_attempts.popitem(last=False)

    async def import_registration_account(request):
        user, account = await viewer(request, allow_new=True, include_games=False)
        provider = request.match_info["provider"]
        if user or provider not in providers:
            raise web.HTTPNotFound()
        identity = await account_identity(request)
        with account_operation(account.id, provider):
            steam, prior_links = registration_draft(account.id)
            links = prior_links.model_copy(deep=True) if prior_links else GameLinksDraft()
            if provider == "steam":
                previous = steam
                steam = await fetch_steam_profile(identity)
                if previous and previous.steam_id != steam.steam_id:
                    links.clear_steam_links(previous.steam_id)
                missing = await accounts.sync_draft_steam(links, steam)
            else:
                missing = await accounts.link_draft(links, provider, accounts.parse_identity(provider, identity))
            registration_imports[account.id] = (time.monotonic(), steam, links)
            registration_imports.move_to_end(account.id)
            if len(registration_imports) > 256:
                registration_imports.popitem(last=False)
            registration = await registration_payload(steam, links)
            return web.json_response({**registration, "missing": missing})

    def game_accounts_payload(linked):
        connected = [{"provider": provider, "identity": row.display_name or row.external_account_id,
                      "checked_at": row.checked_at.replace(tzinfo=timezone.utc).isoformat()
                      if row.checked_at else None, "manageable": provider in providers}
                     for provider, row in linked.items()]
        return {"connected": connected, "available": [name for name in providers if name not in linked]}

    async def game_accounts(request):
        user, _ = await viewer(request, include_games=False, include_accounts=True)
        return web.json_response(game_accounts_payload(linked_game_accounts(user)))

    async def sync_steam_account(user, identity, *, refresh):
        interval = timedelta(minutes=1) if user.steam_import_status == "profile_only" else REFRESH_INTERVAL
        if refresh and accounts.fresh(user.steam_checked_at, interval=interval):
            raise DomainError("Данные Steam недавно проверялись. Попробуй позже.")
        snapshot = await fetch_steam_profile(identity)
        await services.steam.save_public_steam(
            user.id, snapshot, expected_steam_id=user.steam_id if refresh else None,
            expected=account_version(user.game_account("steam")),
        )
        if not accounts.fetchers.keys() & {"faceit", "deadlock"}:
            return []
        return await accounts.sync_steam(await profiles.user(user.id))

    async def manage_game_account(request):
        user, account = await viewer(request, include_games=False, include_accounts=True)
        provider = request.match_info["provider"]
        deleting = request.method == "DELETE"
        refresh = request.method == "POST"
        if provider not in ACCOUNT_PLATFORMS:
            raise web.HTTPNotFound(text="Эта платформа недоступна.")
        linked = user.game_account(ACCOUNT_PLATFORMS[provider])
        if (deleting or refresh) and linked is None:
            raise web.HTTPNotFound(text="Аккаунт не подключён.")
        if not deleting and provider not in providers:
            raise web.HTTPConflict(text="Проверка аккаунтов этой платформы пока недоступна.")
        identity = await account_identity(request) if request.method == "PUT" else None
        if provider == "fortnite" and linked and identity and (linked.display_name or "").casefold() == identity.casefold():
            raise DomainError("Этот аккаунт Epic уже подключён. Чтобы проверить статистику, нажми «Обновить».")
        with account_operation(account.id, provider, imports=not deleting):
            missing = []
            if deleting:
                if provider == "steam":
                    await services.steam.disconnect_steam(user.id)
                else:
                    await accounts.disconnect(user, provider)
                message = "Аккаунт отключён."
            elif provider == "steam":
                url = f"https://steamcommunity.com/profiles/{user.steam_id}" if refresh else identity
                missing = await sync_steam_account(user, url, refresh=refresh)
            elif refresh:
                row = await accounts.connected_account(user, provider)
                if row is None:
                    raise DomainError("Статистика отсутствует. Попробуй переподключить аккаунт.")
                missing = await accounts.refresh(user, provider, row)
            else:
                missing = await accounts.link(user, provider, accounts.parse_identity(provider, identity))
            if not deleting:
                message = "Статистика проверена." if refresh else "Аккаунт изменён." if linked else "Аккаунт подключён."
            async with profiles.read_view() as session:
                updated = await session.scalar(public_profile_rows().where(User.id == user.id))
                if updated is None or updated.banned:
                    raise web.HTTPForbidden(text="Анкета недоступна.")
                linked = linked_game_accounts(updated)
                labels = await read_game_labels(session, (updated,))
                profile = await registered_profile(updated, linked_accounts=linked, linked_games=labels[updated.id])
                payload = game_accounts_payload(linked)
            return web.json_response({**payload, "profile": profile,
                                      "message": message, "missing": missing})

    def test_feed(user):
        return user.telegram_id == test_feed_telegram_id

    async def discover(user, **options):
        gallery = test_feed(user)
        return await discovery.feed(user.id, test_only=gallery, allow_test_profiles=gallery, **options)

    async def feed_cards(user, **options):
        return [{**card(r["profile"]), "common_games": r["common_games"],
                 "common_game_entries": [game_entry(ident, name) for ident, name in
                                         zip(r["common_game_ids"], r["common_games"])]}
                for r in await discover(user, limit=2, impression_limit=1, **options)]

    async def match_cards(user_id):
        return [{"id": m["id"], "profile": card(m["profile"])} for m in await discovery.matches(user_id)]

    async def liked_cards(user_id):
        return [card(row) for row in await discovery.outgoing_likes(user_id)]

    async def can_undo(user):
        return await discovery.can_undo_skip(user.id, test_only=test_feed(user))

    async def bootstrap(request):
        async with profiles.read_view() as session:
            user, account = await viewer(request, allow_new=True, profile_session=session)
            labels, matches, likes = await discovery.bootstrap_profiles(session, user) if user else (None, [], [])
            profile = await profile_payload(session, user, account, linked_games=labels)
        cards = {row["id"]: card(row) for row in likes}
        for match in matches:
            row = match["profile"]
            if row["id"] not in cards:
                cards[row["id"]] = card(row)
        return compress_response(web.json_response({
            "profile": profile,
            "feed": await feed_cards(user) if user else [],
            "matches": [{"id": match["id"], "profile": cards[match["profile"]["id"]]} for match in matches],
            "likes": [cards[row["id"]] for row in likes],
            "can_undo": await can_undo(user) if user else False,
            "features": {"discord": discord_enabled},
        }))

    async def edit(request):
        creating = request.method == "POST"
        user, account = await viewer(request, allow_new=creating, include_games=False)
        data = await body(request)
        base = {"name", "bio", "game_ids"}
        if request.method != "PATCH" and not base <= data.keys():
            raise web.HTTPBadRequest(text="Проверь поля анкеты.")
        if data.pop("share_username", True) is not True:
            raise web.HTTPBadRequest(text="Открой Mini App заново. Условия обмена контактами обновились.")
        if creating and data.pop("consent", False) is not True:
            raise web.HTTPBadRequest(text="Подтверди публикацию анкеты.")
        reported_playtime = data.pop("reported_playtime", {}) if creating else {}
        linked = data.pop("linked", []) if creating else []
        contact_mode = data.pop("contact_mode", None) if creating else None
        if data.keys() - {"name", "age", "timezone", "purpose", "bio", "game_ids"}:
            raise web.HTTPBadRequest(text="Неизвестное поле анкеты.")
        if creating:
            if account.id in importing_accounts:
                raise web.HTTPConflict(text="Дождись завершения импорта игр.")
            profile = ProfileInput.model_validate(data, context={"allow_empty_games": True})
            selected = {str(game_id) for game_id in profile.game_ids}
            if not isinstance(reported_playtime, dict) or reported_playtime.keys() - selected:
                raise web.HTTPBadRequest(text="Проверь часы выбранных игр.")
            if not all(isinstance(value, dict) for value in reported_playtime.values()):
                raise web.HTTPBadRequest(text="Проверь часы выбранных игр.")
            for value in reported_playtime.values():
                ReportedPlaytime.model_validate(value)
            steam, links = registration_draft(account.id)
            if linked and linked != draft_providers(steam, links):
                raise web.HTTPConflict(text="Данные импорта изменились. Обнови анкету и проверь аккаунты.")
            discord_identity = None
            if discord_enabled:
                draft_mode, discord_identity = discord_oauth.draft(account.id)
                contact_mode = draft_mode if contact_mode is None else contact_mode
                contacts.validate_mode(contact_mode, discord_identity)
            else:
                contact_mode = None
            await profiles.save_profile(account.id, profile, username=account.username, share_username=True,
                                  photo_file_id=None, use_default_avatar=True, schedule_set=False, create_only=True,
                                  allow_empty_games=True, steam_profile=steam, game_links_draft=links,
                                  reported_playtime=reported_playtime, contact_mode=contact_mode,
                                  discord_identity=discord_identity)
            registration_imports.pop(account.id, None)
            if discord_enabled:
                discord_oauth.clear(account.id)
        else:
            await profiles.save_profile(user.telegram_id, None, username=account.username, changes=data)
        return web.json_response({"saved": True})

    async def update_photo(request):
        user, _ = await viewer(request, include_games=False)
        if request.method == "DELETE":
            await profiles.set_photo(user.id, None, use_default_avatar=True)
        else:
            if request.content_type not in {"image/jpeg", "image/png"}:
                raise web.HTTPBadRequest(text="Выбери фотографию JPEG или PNG.")
            upload = await photo_upload_request(request).read()
            if not upload or len(upload) > MAX_PHOTO_SIZE:
                raise web.HTTPBadRequest(text="Можно загрузить фото до 10 МБ.")
            try:
                msg = await bot.send_photo(user.telegram_id, BufferedInputFile(upload, filename="avatar"),
                                           caption="Фото для твоей анкеты AltTab")
            except (TelegramAPIError, TimeoutError):
                raise web.HTTPBadRequest(text="Telegram не принял фото. Проверь доступ бота к чату и формат файла.") from None
            await profiles.set_photo(user.id, msg.photo[-1].file_id)
        return web.json_response({"saved": True})

    async def feed(request):
        user, _ = await viewer(request, include_games=False)
        return web.json_response(await feed_cards(user), headers={"X-Can-Undo": "1" if await can_undo(user) else "0"})

    async def react(request):
        user, account = await viewer(request)
        data = await body(request)
        if type(data.get("target")) is not int or not 0 < data["target"] < 2**31 or data.get("kind") not in ("like", "skip"):
            raise web.HTTPBadRequest(text="Некорректная реакция.")
        if data["kind"] == "like":
            peer = await profiles.user(data["target"])
            if peer and not peer.is_test and not contacts.can_like(user, account.username):
                raise DomainError(like_contact_error(contacts))
        gallery = test_feed(user)
        result = await discovery.react(user.id, data["target"], data["kind"], fresh=True,
                                 gallery=gallery, allow_test_profiles=gallery)
        if result["new"]:
            message = "💜 У тебя новая взаимность! Открой /matches."
            try:
                channels = await match_contacts(bot, contacts, discovery, data["target"], result["match_id"])
                if links := format_channels(channels):
                    message = f"💜 Взаимная симпатия!\n{links}"
            except DomainError:
                pass
            try:
                peer = await discovery.match_peer(user.id, result["match_id"])
                await bot.send_message(peer.telegram_id, message, request_timeout=5)
            except (DomainError, TelegramAPIError, TimeoutError):
                pass  # The committed match is still available to both users.
        return web.json_response({"matched": result["matched"], "feed": await feed_cards(user), "can_undo": await can_undo(user),
                                  **({"match_id": result["match_id"]} if result["matched"] else {})})

    async def undo(request):
        user, _ = await viewer(request, include_games=False)
        target = await discovery.undo_skip(user.id, test_only=test_feed(user))
        rows = await feed_cards(user, preferred_id=target) if target else []
        if rows:
            rows += [r for r in await feed_cards(user, record_impressions=False) if r["id"] != target][:1]
        return web.json_response({"undone": target is not None, "card": rows[0] if rows else None, "feed": rows})

    async def matches(request):
        user, _ = await viewer(request, include_games=False)
        return web.json_response(await match_cards(user.id))

    async def likes(request):
        user, _ = await viewer(request, include_games=False)
        return web.json_response(await liked_cards(user.id))

    async def achievements(request):
        user, _ = await viewer(request, allow_new=True)
        return web.json_response(await achievements_for(services.db, user.id if user else None))

    async def party_state(request):
        user, _ = await viewer(request, allow_new=True, include_games=False)
        raw_game = request.query.get("game", "")
        game = int(raw_game) if raw_game.isascii() and raw_game.isdecimal() and len(raw_game) <= 10 else None
        raw_page = request.query.get("page", "0")
        if not (raw_page.isascii() and raw_page.isdecimal() and len(raw_page) <= 9):
            raise web.HTTPBadRequest(text="Некорректная страница лобби.")
        include_catalog = request.query.get("catalog") != "0"
        state = await services.party.state(
            user.id, game, page=int(raw_page), catalog=include_catalog, notices=True,
        ) if user else {
            "lobbies": [], "mine": None, "incoming": [], "outgoing": [], "notices": [],
            "pagination": {"page": 0, "size": 20, "total": 0, "has_next": False},
        }
        if include_catalog:
            for item in state.setdefault("games", []):
                if stats := item["stats"]:
                    stats["rank_entries"] = [rank_entry(item["id"], label) for label in stats["ranks"]]
        for lobby in [*state["lobbies"], state["mine"]]:
            if lobby:
                for member in lobby["members"]:
                    stats = member["stats"]
                    stats["rank_entries"] = [rank_entry(lobby["game_id"], label) for label in stats["ranks"]]
        for offer in state["incoming"]:
            offer["rank_entries"] = [rank_entry(offer["game_id"], label) for label in offer["ranks"]]
        response = web.json_response({
            "registered": user is not None, "viewer_id": user.id if user else None, **state,
            "max_capacity": MAX_CAPACITY,
        })
        tag = sha256(response.body).hexdigest()
        if any(match.value == tag or match.value == "*" for match in request.if_none_match or ()):
            response = web.Response(status=304)
        response.etag = tag
        return response

    async def party_unread(request):
        user, _ = await viewer(request, allow_new=True, include_games=False)
        notices = await services.party.notices(user.id) if user else []
        return web.json_response({"unread": len(notices), "notices": notices})

    async def party_start(request):
        user, account = await viewer(request)
        data = await body(request)
        if {"discord", "share_discord"} & data.keys():
            raise web.HTTPBadRequest(text="Способы связи задаются в настройках анкеты.")
        lobby_id = await services.party.create(
            user.id, data.get("game_id"), data.get("seats"), data.get("wanted"), data.get("description", ""),
            data.get("consent"), account.username,
        )
        return web.json_response({"id": lobby_id}, status=201)

    async def party_change(request):
        user, account = await viewer(request)
        ident = int(request.match_info["id"])
        action = request.match_info["action"]
        if action in {"join", "merge", "resize", "kick"}:
            data = await body(request)
        if action in {"join", "merge"}:
            if {"discord", "share_discord"} & data.keys():
                raise web.HTTPBadRequest(text="Способы связи задаются в настройках анкеты.")
            if action == "merge" and type(data.get("capacity")) is not int:
                raise web.HTTPBadRequest(text="Укажи итоговый размер лобби.")
            offer_id = await services.party.propose(
                user.id, ident, seats=data.get("seats"),
                capacity=data.get("capacity") if action == "merge" else None,
                consent=data.get("consent"), username=account.username,
            )
            return web.json_response({"id": offer_id}, status=201)
        if action in {"accept", "reject", "withdraw"}:
            expected = None
            if action == "accept" and await request.read():
                data = await body(request)
                expected = tuple(data.get(field) for field in ("size", "used", "capacity"))
                if any(type(value) is not int or value <= 0 for value in expected):
                    raise web.HTTPBadRequest(text="Проверь состав и число мест предложения.")
            ok = await services.party.respond(user.id, ident, action, expected=expected)
        else:
            if action == "kick" and (type(data.get("peer_id")) is not int or not 0 < data["peer_id"] < 2**31):
                raise web.HTTPBadRequest(text="Укажи участника лобби.")
            ok = await services.party.manage(user.id, ident, action, seats=data.get("seats") if action == "resize" else None,
                                       peer_id=data["peer_id"] if action == "kick" else None)
        return web.json_response({"ok": ok})

    async def party_seen(request):
        user, _ = await viewer(request)
        data = await body(request)
        await services.party.seen(user.id, data.get("ids"))
        return web.json_response({"ok": True})

    async def contact(request):
        user, _ = await viewer(request)
        match_id = int(request.match_info["id"])
        try:
            channels = await match_contacts(bot, contacts, discovery, user.id, match_id)
        except ContactUnavailable as error:
            raise web.HTTPServiceUnavailable(text=str(error)) from None
        telegram = channels["telegram"]
        payload = {"username": telegram["label"].removeprefix("@") if telegram else None}
        return web.json_response({**payload, **channels} if discord_enabled else payload)

    async def photo(request):
        target_id = int(request.match_info["id"])
        size = request.query.get("size")
        small, preview = size == "thumb", size == "preview"
        match = request.query.get("match")
        party = request.query.get("party")
        cache = avatar_cache if small else preview_cache if preview else photo_cache
        visibility_lane = photo_lane(request)

        def remember(key, image):
            if len(image) <= 256 * 1024:
                cache[key] = image
                cache.move_to_end(key)
                if len(cache) > (128 if small else 32):
                    cache.popitem(last=False)

        async def allowed():
            if target_id == user.id:
                return True
            if party is not None:
                return await services.party.can_view_photo(user.id, int(party), target_id)
            if match is not None:
                try:
                    return (await discovery.match_peer(user.id, int(match))).id == target_id
                except DomainError:
                    return False
            if request.query.get("liked") == "1":
                return await discovery.can_view_liked_profile(user.id, target_id)
            if request.query.get("prefetch") == "1":
                return any(r["id"] == target_id for r in await feed_cards(user, record_impressions=False))
            # Serve only previously shown cards that are still eligible for this viewer.
            async with services.db.session() as session:
                shown = await session.scalar(select(Event.id).where(
                    Event.actor_id == user.id, Event.target_id == target_id,
                    Event.kind.in_(("impression", "test_impression")),
                ).limit(1))
            return shown is not None and await discover(
                user, preferred_id=target_id, availability_only=True, record_impressions=False)

        async with optional_admission(services.protection, "http", visibility_lane):
            user, _ = await viewer(request)
            if any(value is not None and (len(value) > 10 or not value.isascii() or not value.isdecimal())
                   for value in (match, party)) or not await allowed():
                raise web.HTTPNotFound()
            fixture = await profiles.test_photo_file(target_id)
            file_id = None if fixture else await profiles.photo_file(target_id)
            key = (fixture, fixture.stat().st_mtime_ns) if fixture else file_id
            if key in cache:
                cache.move_to_end(key)
                return web.Response(body=cache[key], content_type="image/webp")

        async with optional_admission(services.protection, "http", "external"):
            if fixture:
                image = await to_thread(lambda: thumbnail(fixture.read_bytes(), square=small, preview=preview))
            elif file_id:
                try:
                    source = photo_cache.get(file_id) if small or preview else None
                    if source is None:
                        result = await wait_for(bot.download(file_id, timeout=8), timeout=8)
                        source = result.read() if result is not None else None
                    if not source:
                        raise ValueError("Empty photo")
                    image = await to_thread(thumbnail, source, square=small, preview=preview)
                except TimeoutError:
                    if services.protection:
                        services.protection.reject("http", "external", "execution_timeout")
                    raise temporary_failure("execution_timeout", performed=True) from None
                except (TelegramAPIError, Image.DecompressionBombError, OSError, ValueError):
                    raise web.HTTPServiceUnavailable(text="Фото пока недоступно.") from None
            else:
                image = await to_thread(pixel_avatar, target_id, small=small)
                return web.Response(body=image, content_type="image/png")

        async with optional_admission(services.protection, "http", visibility_lane):
            if not await allowed() or (file_id and await profiles.photo_file(target_id) != file_id):
                raise web.HTTPNotFound()
            remember(key, image)
            return web.Response(body=image, content_type="image/webp")

    app.add_routes([
        web.get("/miniapp/api/bootstrap", bootstrap),
        web.get("/miniapp/api/me", me), web.put("/miniapp/api/me", edit),
        web.patch("/miniapp/api/me", edit), web.post("/miniapp/api/me", edit),
        web.post("/miniapp/api/registration/{provider}", import_registration_account),
        web.get("/miniapp/api/accounts", game_accounts),
        web.put("/miniapp/api/accounts/{provider}", manage_game_account),
        web.post("/miniapp/api/accounts/{provider}/refresh", manage_game_account),
        web.delete("/miniapp/api/accounts/{provider}", manage_game_account),
        web.put("/miniapp/api/me/photo", update_photo), web.delete("/miniapp/api/me/photo", update_photo),
        web.get("/miniapp/api/feed", feed), web.post("/miniapp/api/react", react),
        web.post("/miniapp/api/undo", undo), web.get("/miniapp/api/matches", matches),
        web.get("/miniapp/api/likes", likes),
        web.get("/miniapp/api/achievements", achievements),
        web.get("/miniapp/api/party", party_state), web.post("/miniapp/api/party", party_start),
        web.get("/miniapp/api/party/notices", party_unread),
        web.post("/miniapp/api/party/seen", party_seen),
        web.post(r"/miniapp/api/party/{action:join|merge|accept|reject|withdraw|stop|extend|resize|kick|leave}/{id:[0-9]{1,10}}",
                 party_change),
        web.get(r"/miniapp/api/contact/{id:[0-9]{1,10}}", contact),
        web.get(r"/miniapp/api/photo/{id:[0-9]{1,10}}", photo),
    ])
    if discord_enabled:
        register_discord_routes(app, discord_oauth, contacts, viewer, body, bot_username)
    return app


@asynccontextmanager
async def miniapp_server(settings, services, bot, *, fetch_steam_profile=None, accounts=None,
                         discord_oauth=None, bot_username=None, telemetry=None):
    if not settings.miniapp_url and not settings.miniapp_debug:
        yield
        return
    debug = settings if settings.miniapp_debug else None
    test_id = settings.miniapp_test_feed_telegram_id
    runner = web.AppRunner(
        create_web_app(
            services, bot, debug=debug, test_feed_telegram_id=test_id if test_id in settings.developers else None,
            fetch_steam_profile=fetch_steam_profile, accounts=accounts,
            discord_oauth=discord_oauth, bot_username=bot_username,
            telemetry=telemetry,
        ),
        access_log=None, handler_cancellation=True,
    )
    await runner.setup()
    try:
        host = "127.0.0.1" if debug else "0.0.0.0"
        await web.TCPSite(runner, host, settings.miniapp_port).start()
        yield
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    web.run_app(create_web_app(), host="127.0.0.1", port=8871, access_log=None)
