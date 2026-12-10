import asyncio
import logging
from contextlib import nullcontext
from functools import partial
from math import ceil

from aiohttp import ClientSSLError, InvalidURL
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.methods import GetUpdates
from aiogram.types import BotCommand, BotCommandScopeChat, MenuButtonCommands, MenuButtonWebApp, WebAppInfo
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout

from app.health import DB_TIMEOUT, probe_database, temporary_database_error
from app.overload import AdmissionRejected
from app.shutdown import ShutdownBudget

from .party_notices import party_notifications

log = logging.getLogger(__name__)
POLLING_TIMEOUT = 10
UPDATES_SHUTDOWN_TIMEOUT = 25
WORKER_SHUTDOWN_TIMEOUT = 35
STARTUP_ATTEMPTS = 8
STARTUP_MAX_DELAY = 15


class WorkerStopped(RuntimeError):
    pass


async def retry_startup(operation, request):
    delay = 1
    for attempt in range(1, STARTUP_ATTEMPTS + 1):
        try:
            return await request()
        except (TelegramNetworkError, TelegramServerError, TimeoutError) as error:
            if (attempt == STARTUP_ATTEMPTS or isinstance(error, TelegramEntityTooLarge)
                    or isinstance(error.__cause__, (ClientSSLError, InvalidURL))):
                raise
            log.warning("Telegram startup retry operation=%s attempt=%s delay_s=%s error=%s",
                        operation, attempt, delay, type(error).__name__)
        await asyncio.sleep(delay)
        delay = min(delay * 2, STARTUP_MAX_DELAY)


async def record_polling_request(make_request, bot, method, *, worker, settings):
    if not isinstance(method, GetUpdates):
        return await make_request(bot, method)
    with worker.iteration():
        # Aiogram adds the session timeout to its requested long-poll interval.
        worker.checkpoint((method.timeout or 0) + (bot.session.timeout or 0))
        try:
            updates = await make_request(bot, method)
        except Exception:
            # Aiogram owns the retry policy. Keep failed attempts observable and let it retry.
            worker.failed()
            raise
        worker.succeeded()
    # A full batch can wait behind aiogram's update semaphore before the next GetUpdates.
    batches = ceil(len(updates) / settings.telegram_update_concurrency)
    update_budget = max(settings.telegram_update_api_budget, settings.psn_operation_timeout + settings.telegram_api_timeout)
    worker.checkpoint(batches * (update_budget + 2 * settings.admission_wait_timeout + 3))
    return updates


async def run_worker(health, name, runner):
    worker = health.workers[name]
    worker.running = True
    worker.checkpoint()
    try:
        await runner(worker=worker)
    except Exception:
        worker.failed()
        log.exception("Mandatory worker failed: %s", name)
        raise WorkerStopped(f"Mandatory worker failed: {name}") from None
    else:
        if health.phase != "stopping":
            worker.failed()
            log.error("Mandatory worker returned unexpectedly: %s", name)
            raise WorkerStopped(f"Mandatory worker returned unexpectedly: {name}")
    finally:
        worker.running = False


async def stop_telegram(dispatcher, task, started):
    if task.done():
        return
    if started.is_set():
        # Aiogram stops GetUpdates, drains its handlers and closes FSM storage.
        await dispatcher.stop_polling()
    else:
        task.cancel()


def cancel_telegram_polling(dispatcher, task):
    # Cancelling start_polling() after startup can orphan aiogram's GetUpdates task.
    # Signal its internal stop event so it cancels that task and drains active handlers itself.
    if dispatcher._stop_signal is None:
        task.cancel()
    else:
        dispatcher._stop_signal.set()


def collect_shutdown_result(task):
    if not task.cancelled() and (error := task.exception()) is not None and task.get_name() == "telegram_stop":
        log.error("Telegram stop request failed", exc_info=error)


async def drain_workers(tasks, shutdown_telegram, shutdown, *, cancel_polling):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + min(shutdown.remaining(), WORKER_SHUTDOWN_TIMEOUT)
    polling = tasks["telegram_polling"]
    for task in tasks.values():
        if task is not polling and not task.done():
            task.cancel()
    stop = asyncio.create_task(shutdown_telegram(polling), name="telegram_stop")
    pending = {*tasks.values(), stop}
    fallback_requested = False
    try:
        while pending:
            done, pending = await asyncio.wait(pending, timeout=max(0, deadline - loop.time()),
                                               return_when=asyncio.FIRST_COMPLETED)
            if not done:
                break
            for task in done:
                collect_shutdown_result(task)
            if polling in done and not stop.done():
                stop.cancel()
            if stop in done and not polling.done() and (stop.cancelled() or stop.exception() is not None):
                cancel_polling(polling)
                fallback_requested = True
    finally:
        unfinished = [task for task in pending if not task.done()]
        if unfinished:
            shutdown.unfinished_workers = tuple(sorted(task.get_name() for task in unfinished))
            log.error("Unfinished tasks after worker shutdown: %s", ", ".join(shutdown.unfinished_workers))
        for task in pending:
            task.add_done_callback(collect_shutdown_result)
        if not stop.done():
            stop.cancel()
        if not polling.done() and not fallback_requested:
            cancel_polling(polling)
        # A cancellation request does not prove that the receiver exited. Keep its resources
        # alive until aiogram finishes, with the process shutdown watchdog still armed.
        cancelled = None
        while not polling.done():
            try:
                await asyncio.wait((polling,))
            except asyncio.CancelledError as error:
                cancelled = error
        if cancelled is not None:
            raise cancelled


async def supervise_workers(health, runners, *, shutdown_telegram, cancel_polling=asyncio.Task.cancel, shutdown=None):
    shutdown = shutdown if shutdown is not None else ShutdownBudget()
    tasks = {name: asyncio.create_task(run_worker(health, name, run), name=name) for name, run in runners.items()}
    health.phase = "running"
    try:
        done, _ = await asyncio.wait(tasks.values(), return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if task.cancelled():
                name = task.get_name()
                health.workers[name].failed()
                raise WorkerStopped(f"Mandatory worker cancelled unexpectedly: {name}")
            task.result()
    finally:
        health.stop()
        shutdown.begin()
        await drain_workers(tasks, shutdown_telegram, shutdown, cancel_polling=cancel_polling)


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


async def profile_alerts(bot, discovery, protection=None, *, worker):
    admit = partial(worker.admission, protection.background_slot if protection else nullcontext)
    settings = protection.settings if protection else None
    interval = settings.background_alert_interval if settings else 90
    while True:
        worker.checkpoint(interval)
        await asyncio.sleep(interval)
        with worker.iteration():
            try:
                await deliver_profile_alerts(bot, discovery, batch_size=settings.background_batch_size if settings else 32,
                                             admit=admit)
            except AdmissionRejected:
                worker.failed()
            except (OSError, DBAPIError, PoolTimeout) as error:
                if not temporary_database_error(error):
                    raise
                worker.failed()
                log.warning("Discovery alerts temporarily unavailable (%s)", type(error).__name__)
            else:
                worker.succeeded()


async def run_polling(bot, dispatcher, settings, discovery, *, health, shutdown, party=None, protection=None):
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
    await retry_startup("SetMyCommands", partial(bot.set_my_commands, commands))
    menu_button = (
        MenuButtonWebApp(text="Открыть AltTab", web_app=WebAppInfo(url=settings.miniapp_url))
        if settings.miniapp_url and not settings.miniapp_debug else MenuButtonCommands()
    )
    await retry_startup("SetChatMenuButton", partial(bot.set_chat_menu_button, menu_button=menu_button))
    for developer_id in settings.developers:
        try:
            developer_commands = partial(
                bot.set_my_commands,
                [*commands, BotCommand(command="dev", description="Панель разработчика")],
                scope=BotCommandScopeChat(chat_id=developer_id),
            )
            await retry_startup("SetDeveloperCommands", developer_commands)
        except TelegramUnauthorizedError:
            raise
        except (TelegramAPIError, TimeoutError):
            log.warning("Could not set private developer command menu")
    started = asyncio.Event()

    async def telegram_started():
        started.set()

    async def telegram_polling(worker):
        middleware = bot.session.middleware.register(partial(record_polling_request, worker=worker, settings=settings))
        try:
            await dispatcher.start_polling(
                bot, close_bot_session=False, handle_signals=False, polling_timeout=POLLING_TIMEOUT,
                allowed_updates=dispatcher.resolve_used_update_types(),
                tasks_concurrency_limit=settings.telegram_update_concurrency,
                tasks_shutdown_timeout=UPDATES_SHUTDOWN_TIMEOUT,
            )
        finally:
            bot.session.middleware.unregister(middleware)

    dispatcher.startup.register(telegram_started)
    runners = {
        "telegram_polling": telegram_polling,
        "database_probe": partial(probe_database, discovery.db),
        "profile_alerts": partial(profile_alerts, bot, discovery, protection),
    }
    if party is not None:
        runners["party_notifications"] = partial(party_notifications, bot, party, protection)
    if protection is not None:
        runners["runtime_monitor"] = partial(protection.monitor, discovery.db)
    deadlines = {"database_probe": DB_TIMEOUT + 3, "telegram_polling": 15, "runtime_monitor": 3}
    for name in runners:
        health.register(name, stall_after=deadlines.get(name, 45))
    await supervise_workers(health, runners, shutdown_telegram=partial(stop_telegram, dispatcher, started=started),
                            cancel_polling=partial(cancel_telegram_polling, dispatcher), shutdown=shutdown)
