import logging
from asyncio import Lock, timeout
from time import monotonic
from weakref import WeakValueDictionary

from aiogram.exceptions import TelegramAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.overload import AdmissionRejected, Bucket

log = logging.getLogger(__name__)

MENU_COMMANDS = {
    "🔎 Найти своих": "/find",
    "🎮 Хочу сыграть сейчас": "/play",
    "➕ +1": "/plusone",
    "💜 Совпадения": "/matches",
    "👤 Моя анкета": "/profile",
    "🎮 Steam": "/steam",
    "📷 Фото анкеты": "/photo",
    "➕ Добавить игры": "/games",
}


def update_class(update):
    callback = update.callback_query
    data = (callback.data or "") if callback else ""
    if data.startswith(("react:", "testreact:", "party:submit:", "party:accept:", "party:extend:")):
        return "heavy", "write"
    if data.startswith(("feed:", "focus:", "test:", "party:home", "party:list:", "party:offers:", "party:view:")):
        return "heavy", "heavy"
    if data.startswith(("accounts:", "draftgame:", "registration:steam", "match:list", "match:enable")):
        return "external", "external"
    if callback:
        return "light", "write"
    message = update.message
    text = (message.text or "") if message else ""
    command = text.split(maxsplit=1)[0].split("@", 1)[0] if text.startswith("/") else MENU_COMMANDS.get(text, "")
    if command in {"/find", "/play", "/test", "/plusone"}:
        return "heavy", "heavy"
    # Text/photo without a command can be a provider import. FSM storage is read after admission.
    if (message and not command) or command in {"/steam", "/photo", "/matches"}:
        return "external", "external"
    return "light", "light" if command in {"/id", "/profile", "/privacy", "/miniapp", "/games"} else "write"


class TelegramAdmission:
    def __init__(self, protection):
        self.protection = protection
        self.in_flight = WeakValueDictionary()
        self.feedback = Bucket(16, monotonic())
        self.last_feedback_log = 0

    async def report(self, bot, update, lane, message):
        now = monotonic()
        if self.feedback.take(16, 8, now):
            self.protection.reject("telegram", lane, "feedback_throttled")
            if now - self.last_feedback_log >= 5:
                log.warning("Telegram overload feedback is throttled, see runtime rejection metrics")
                self.last_feedback_log = now
            return
        try:
            if update.callback_query:
                await bot(update.callback_query.answer(message, show_alert=True), request_timeout=3)
            elif update.message:
                await bot(update.message.answer(message), request_timeout=3)
        except (TelegramAPIError, TimeoutError):
            self.protection.reject("telegram", lane, "feedback_failed")
            log.warning("Telegram overload response could not be delivered")

    async def __call__(self, handler, update, data):
        user = data.get("event_from_user")
        chat = data.get("event_chat")
        if user is None or user.is_bot or chat is None or chat.type != "private":
            return
        bot = data["bot"]
        lane, group = update_class(update)
        retry, reason = self.protection.quotas.take(user.id, group)
        if retry:
            self.protection.reject("telegram", lane, reason)
            await self.report(bot, update, lane, f"Слишком много запросов. Попробуй через {retry} с.")
            return

        # The FSM serializes updates for the same user. Wait before taking a shared lane slot.
        lock = self.in_flight.get(user.id)
        if lock is None:
            lock = self.in_flight[user.id] = Lock()
        try:
            async with timeout(self.protection.lanes[lane].wait):
                await lock.acquire()
        except TimeoutError:
            self.protection.reject("telegram", lane, "user_busy")
            await self.report(bot, update, lane, "Предыдущее действие ещё выполняется. Попробуй чуть позже.")
            return
        try:
            try:
                async with self.protection.admit("telegram", lane):
                    return await handler(update, data)
            finally:
                lock.release()
        except AdmissionRejected:
            await self.report(bot, update, lane, "Сервис занят. Действие не началось, отправь его чуть позже.")
        except (PoolTimeout, TimeoutError) as error:
            reason = "pool_timeout" if isinstance(error, PoolTimeout) else "execution_timeout"
            self.protection.reject("telegram", lane, reason)
            await self.report(bot, update, lane, "Сервис временно недоступен. Проверь результат действия перед повтором.")
