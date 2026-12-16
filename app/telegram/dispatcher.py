from functools import partial

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import SimpleEventIsolation

from app.services.game_accounts import GameAccounts, classify_steam
from app.overload import bound_provider
from app.provider_telemetry import observed_fetch

from .api_logging import ObservedTelegramSession, log_telegram_request
from .cards import ProfileCards, profile_text
from .feed import FeedView
from .limits import TelegramAdmission
from .routers.common import build_common_router
from .routers.developer import build_developer_router
from .routers.discovery import build_discovery_router
from .routers.fallback import build_fallback_router
from .routers.game_accounts import GameAccountFlow
from .routers.moderation import build_moderation_router
from .routers.party_search import build_party_router
from .routers.profiles import build_profile_router
from .routers.steam import build_steam_router
from .storage import DatabaseStorage
from .telemetry import ObservedDispatcher
from .ui import menu


def build_bot(
    services, settings, fetch_steam_profile, fetch_fortnite_profile=None, fetch_riot_profile=None,
    *,
    fetch_pubg_profile=None,
    fetch_faceit_profile=None,
    fetch_deadlock_profile=None,
    fetch_xbox_profile=None,
    fetch_psn_profile=None,
    discord_oauth=None,
    telemetry=None,
):
    bot = Bot(settings.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML),
              session=ObservedTelegramSession() if telemetry else None)
    bot.session.middleware.register(partial(log_telegram_request, deadline=settings.telegram_api_timeout))
    dispatcher_options = {"storage": DatabaseStorage(services.db), "events_isolation": SimpleEventIsolation()}
    dispatcher = (ObservedDispatcher(telemetry=telemetry, **dispatcher_options) if telemetry else
                  Dispatcher(**dispatcher_options))
    if services.protection:
        dispatcher.update.outer_middleware.unregister(dispatcher.fsm)
        dispatcher.update.outer_middleware.register(TelegramAdmission(services.protection, dispatcher.fsm))
        dispatcher.update.outer_middleware.register(dispatcher.fsm)
        fetch_steam_profile = bound_provider(fetch_steam_profile, services.protection.settings.provider_timeout)
    if fetch_steam_profile is not None:
        fetch_steam_profile = observed_fetch("steam", fetch_steam_profile, classify=classify_steam)
    cards = ProfileCards(services.profiles)
    feed_view = FeedView(services.discovery, cards)
    game_flow = GameAccountFlow(
        services.profiles,
        GameAccounts(
            services, fortnite=fetch_fortnite_profile, riot=fetch_riot_profile,
            pubg=fetch_pubg_profile, faceit=fetch_faceit_profile, deadlock=fetch_deadlock_profile, xbox=fetch_xbox_profile,
            psn=fetch_psn_profile,
        ),
    )
    dispatcher["registration_accounts"] = game_flow.accounts

    private = Router(name="private")
    private.message.filter(F.chat.type == "private")
    private.callback_query.filter(F.message.chat.type == "private")
    if settings.ml_qa_ids:
        from .routers.ml_qa import build_qa_router
        private.include_router(build_qa_router(services, settings))
    private.include_routers(
        build_developer_router(services, settings, cards.send, profile_text, menu),
        build_common_router(services.profiles, settings, discord_oauth=discord_oauth),
        build_moderation_router(services.moderation, settings),
        build_party_router(services.party, services.profiles),
        build_profile_router(services.profiles, cards, fetch_steam_profile, game_flow, discord_oauth=discord_oauth),
        build_steam_router(services.profiles, services.steam, fetch_steam_profile, game_flow),
        build_discovery_router(services.profiles, services.discovery, cards, feed_view),
        game_flow.build_router(),
        build_fallback_router(),
    )
    dispatcher.include_router(private)
    return bot, dispatcher
