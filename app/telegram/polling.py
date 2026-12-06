import asyncio
import logging
from contextlib import nullcontext

from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.types import BotCommand, BotCommandScopeChat, MenuButtonCommands, MenuButtonWebApp, WebAppInfo
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.overload import AdmissionRejected

from .party_notices import party_notifications

log = logging.getLogger(__name__)


async def deliver_profile_alert(bot, discovery, user_id, telegram_id):
    if not await discovery.feed(user_id, record_impressions=False, real_only=True, availability_only=True):
        return
    claimed_at = await discovery.claim_profile_alert(user_id)
    if claimed_at is None:
        return
    delivered = False
    try:
        await bot.send_message(
            telegram_id, "В твоём поиске появилась подходящая анкета. Открыть подборку — /find.", request_timeout=8,
        )
        delivered = True
    except TelegramForbiddenError:
        delivered = True
    except (TelegramAPIError, TimeoutError) as error:
        log.info("Could not deliver a discovery notification: %s", type(error).__name__)
    finally:
        await discovery.finish_profile_alert(user_id, claimed_at, delivered=delivered)


async def deliver_profile_alerts(bot, discovery, *, batch_size=32, admit=nullcontext):
    after = 0
    while True:
        async with admit():
            pending = await discovery.pending_profile_alerts(after=after, limit=batch_size)
        for user_id, telegram_id in pending:
            async with admit():
                await deliver_profile_alert(bot, discovery, user_id, telegram_id)
        if len(pending) < batch_size:
            return
        after = pending[-1][0]


async def profile_alerts(bot, discovery, protection=None):
    admit = protection.background_slot if protection else nullcontext
    settings = protection.settings if protection else None
    while True:
        await asyncio.sleep(settings.background_alert_interval if settings else 90)
        try:
            await deliver_profile_alerts(bot, discovery, batch_size=settings.background_batch_size if settings else 32,
                                         admit=admit)
        except AdmissionRejected:
            continue
        except PoolTimeout:
            log.warning("Discovery alerts temporarily unavailable due to pool timeout")


async def run_polling(bot, dispatcher, settings, discovery, *, party=None, protection=None):
    commands = [
        BotCommand(command="find", description="Найти своих"),
        BotCommand(command="play", description="Найти компанию для игры сейчас"),
        BotCommand(command="plusone", description="+1 · Игровые лобби"),
        BotCommand(command="profile", description="Моя анкета"),
        BotCommand(command="photo", description="Добавить или изменить фото анкеты"),
        BotCommand(command="matches", description="Взаимные симпатии"),
        BotCommand(command="steam", description="Подключить Steam"),
        BotCommand(command="games", description="Добавить игры и управлять привязками"),
        BotCommand(command="edit", description="Изменить общие настройки"),
        BotCommand(command="pause", description="Пауза или возобновление"),
        BotCommand(command="privacy", description="Данные и приватность"),
        BotCommand(command="alerts", description="Уведомление о новых анкетах"),
        BotCommand(command="delete", description="Удалить мои данные"),
        BotCommand(command="cancel", description="Вернуться в меню"),
        BotCommand(command="id", description="Мой Telegram ID"),
    ]
    if settings.enable_test_profiles:
        commands.append(BotCommand(command="test", description="Тестовые анкеты с фотографиями"))
    if settings.miniapp_url or settings.miniapp_debug:
        commands.append(BotCommand(command="miniapp", description="Открыть AltTab"))
    if discovery.profiles.contacts.discord_enabled:
        commands.append(BotCommand(command="contacts", description="Способы связи в AltTab"))
    await bot.set_my_commands(commands)
    menu_button = (
        MenuButtonWebApp(text="Открыть AltTab", web_app=WebAppInfo(url=settings.miniapp_url))
        if settings.miniapp_url and not settings.miniapp_debug else MenuButtonCommands()
    )
    await bot.set_chat_menu_button(menu_button=menu_button)
    for developer_id in settings.developers:
        try:
            await bot.set_my_commands(
                [*commands, BotCommand(command="dev", description="Панель разработчика")],
                scope=BotCommandScopeChat(chat_id=developer_id),
            )
        except TelegramAPIError:
            log.warning("Could not set private developer command menu")
    tasks = [asyncio.create_task(profile_alerts(bot, discovery, protection))]
    if party is not None:
        tasks.append(asyncio.create_task(party_notifications(bot, party, protection)))
    if protection is not None:
        tasks.append(asyncio.create_task(protection.monitor(discovery.db)))
    try:
        await dispatcher.start_polling(
            bot, close_bot_session=False, allowed_updates=dispatcher.resolve_used_update_types(),
            tasks_concurrency_limit=settings.telegram_update_concurrency,
        )
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
