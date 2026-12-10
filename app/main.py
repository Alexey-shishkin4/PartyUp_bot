import asyncio
import logging
import signal
from contextlib import nullcontext
from functools import partial

import httpx
from aiogram.exceptions import ClientDecodeError, TelegramAPIError, TelegramUnauthorizedError
from aiogram.utils.token import TokenValidationError, validate_token

from app.config import Settings
from app.health import initialize_database
from app.integrations.deadlock import DeadlockClient
from app.integrations.discord import DiscordOAuth
from app.integrations.faceit import FaceitClient
from app.miniapp import miniapp_server
from app.integrations.fortnite import FortniteClient
from app.integrations.opendota import OpenDotaClient
from app.integrations.psn import PsnClient
from app.integrations.pubg import PubgClient
from app.integrations.riot import RiotClient
from app.integrations.steam import SteamClient
from app.integrations.steam_public import PublicSteamParser
from app.integrations.xbox import XboxClient
from app.integrations.xbox_auth import XboxAuth
from app.persistence.database import Database
from app.provider_telemetry import provider_metrics
from app.overload import OverloadProtection
from app.services.application import Services
from app.services.fixtures import seed_test_profiles
from app.shutdown import ShutdownBudget, force_exit
from app.telemetry import Telemetry, configure_logging
from app.telegram.dispatcher import build_bot
from app.telegram.polling import retry_startup, run_polling

log = logging.getLogger("app.main")


async def run(settings: Settings, *, serve_miniapp=True, shutdown=None):
    settings.bot_token = settings.bot_token.strip()
    if not settings.bot_token:
        raise SystemExit("Укажите BOT_TOKEN в .env. Токен выдаёт @BotFather.")
    try:
        validate_token(settings.bot_token)
    except TokenValidationError:
        raise SystemExit("Некорректный BOT_TOKEN. Скопируйте токен целиком из @BotFather.") from None

    if not settings.postgres_password.get_secret_value():
        raise SystemExit("Укажите POSTGRES_PASSWORD в .env.")
    shutdown = shutdown if shutdown is not None else ShutdownBudget()
    db = Database(settings.db_url, settings=settings)
    telemetry = Telemetry()
    protection = OverloadProtection(settings, telemetry=telemetry)
    telemetry.bind_runtime(protection, db)
    token = provider_metrics.set(telemetry.providers)
    try:
        async with telemetry.serve(settings.metrics_port, host=str(settings.metrics_host)):
            await run_services(settings, db, telemetry, protection, serve_miniapp=serve_miniapp, shutdown=shutdown)
    finally:
        shutdown.begin()
        try:
            await db.engine.dispose()
        finally:
            provider_metrics.reset(token)


async def run_services(settings, db, telemetry, protection, *, serve_miniapp, shutdown):
    psn = None
    try:
        await initialize_database(db)
        discord_enabled = settings.discord_enabled and serve_miniapp
        services = Services(db, include_test_profiles=settings.enable_test_profiles, discord_enabled=discord_enabled,
                            protection=protection)
        if settings.enable_test_profiles or settings.miniapp_test_feed_telegram_id in settings.developers:
            await seed_test_profiles(services)

        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            discord_oauth = DiscordOAuth(client, settings) if discord_enabled else None
            steam = SteamClient(settings.steam_api_key, client, OpenDotaClient(client))
            fetch_steam_profile = partial(steam.fetch_profile, public_steam=PublicSteamParser(client))
            fortnite = FortniteClient(
                client,
                api_fortnite_key=settings.api_fortnite_key.get_secret_value(),
                fortnite_api_key=settings.fortnite_api_key.get_secret_value(),
                daily_limit=settings.api_fortnite_daily_limit,
            )
            riot = RiotClient(
                client,
                ugi_key=settings.ugi_api_key.get_secret_value(),
                henrik_key=settings.henrikdev_api_key.get_secret_value(),
                riot_key=settings.riot_api_key.get_secret_value(),
            )
            pubg = PubgClient(
                client, settings.pubg_api_key.get_secret_value(),
                requests_per_minute=settings.pubg_api_requests_per_minute,
            )
            faceit = FaceitClient(
                client, settings.faceit_api_key.get_secret_value(),
                wok_api_key=settings.wok_api_key.get_secret_value(),
            )
            deadlock = DeadlockClient(client, settings.deadlock_api_key.get_secret_value())
            xbox_ready = (
                settings.xbox_client_id and settings.xbox_client_secret.get_secret_value()
                and settings.xbox_token_file.is_file()
            )
            xbox = XboxClient(client, XboxAuth(client, settings)) if xbox_ready else None
            npsso = settings.psn_npsso.get_secret_value().strip()
            psn = PsnClient(npsso, timeout=settings.psn_operation_timeout) if npsso else None
            if psn is not None:
                protection.psn_metrics = psn.metrics_snapshot
            bot, dispatcher = build_bot(
                services, settings, fetch_steam_profile, fortnite.fetch, riot.fetch,
                fetch_pubg_profile=pubg.fetch,
                fetch_faceit_profile=faceit.fetch,
                fetch_deadlock_profile=deadlock.fetch,
                fetch_xbox_profile=xbox.fetch if xbox else None,
                fetch_psn_profile=psn.fetch if psn else None,
                discord_oauth=discord_oauth,
                telemetry=telemetry,
            )
            try:
                me = await retry_startup("GetMe", bot.me)
                server = miniapp_server(
                    settings, services, bot, fetch_steam_profile=fetch_steam_profile,
                    accounts=dispatcher["registration_accounts"],
                    discord_oauth=discord_oauth, bot_username=me.username,
                    telemetry=telemetry,
                ) if serve_miniapp else nullcontext()
                async with server:
                    try:
                        await run_polling(bot, dispatcher, settings, services.discovery, party=services.party,
                                          protection=protection, health=telemetry.health, shutdown=shutdown)
                    finally:
                        telemetry.health.stop()
                        shutdown.begin()
            except TelegramUnauthorizedError:
                raise SystemExit("Telegram отклонил BOT_TOKEN. Проверьте токен в @BotFather.") from None
            except (TelegramAPIError, ClientDecodeError, TimeoutError) as error:
                raise SystemExit(f"Не удалось запустить Telegram polling ({type(error).__name__}).") from None
            finally:
                telemetry.health.stop()
                shutdown.begin()
                await bot.session.close()
    finally:
        telemetry.health.stop()
        shutdown.begin()
        if psn is not None:
            psn.close()


async def run_process(settings, *, serve_miniapp, shutdown):
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    stopping = False

    def terminate():
        nonlocal stopping
        if not stopping:
            stopping = True
            shutdown.begin()
            task.cancel()

    try:
        loop.add_signal_handler(signal.SIGTERM, terminate)
    except NotImplementedError:
        await run(settings, serve_miniapp=serve_miniapp, shutdown=shutdown)
        return
    try:
        await run(settings, serve_miniapp=serve_miniapp, shutdown=shutdown)
    except asyncio.CancelledError:
        if not stopping:
            raise
        if not shutdown.unfinished_workers:
            log.info("PartyUp остановлен")
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def main(*, serve_miniapp=True):
    shutdown = ShutdownBudget(on_timeout=force_exit)
    try:
        settings = Settings()
        configure_logging(settings)
        asyncio.run(run_process(settings, serve_miniapp=serve_miniapp, shutdown=shutdown))
    except KeyboardInterrupt:
        if not shutdown.unfinished_workers:
            log.info("PartyUp остановлен")
    if shutdown.unfinished_workers:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
