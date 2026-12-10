import logging
from asyncio import Lock, timeout
from time import monotonic
from weakref import WeakValueDictionary

from aiogram.exceptions import TelegramAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.overload import AdmissionRejected, Bucket

from .api_logging import update_api_deadline
from .states import Form, GameLink, PartyForm
from .telemetry import mark_update_outcome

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
PARTY_WRITES = {"new", "game", "join", "merge", "resize", "skipdescription", "submit", "accept", "reject",
                "withdraw", "stop", "extend", "kick", "leave"}
FORM_WRITES = {Form.step.state, Form.games.state, PartyForm.count.state, PartyForm.description.state}
PROVIDER_FORMS = {Form.registration_steam.state, Form.registration_game_account.state, Form.steam_link.state,
                  GameLink.identity.state}


def update_class(update):
    callback = update.callback_query
    data = (callback.data or "") if callback else ""
    if data.startswith("party:"):
        action = data.split(":", 2)[1]
        return ("critical", "write") if action in PARTY_WRITES else ("heavy", "heavy")
    if data.startswith(("review:publish", "form:", "game:save", "edit:", "delete:")):
        return "critical", "write"
    if data.startswith(("react:", "testreact:")):
        return "heavy", "write"
    if data.startswith(("feed:", "focus:", "test:")):
        return "heavy", "heavy"
    if data == "accounts:refresh:psn":
        return "psn", "external"
    if data.startswith(("accounts:", "draftgame:", "registration:steam", "match:list", "match:enable", "photo:")):
        return "external", "external"
    if callback:
        return "light", "write"
    message = update.message
    text = (message.text or "") if message else ""
    command = text.split(maxsplit=1)[0].split("@", 1)[0] if text.startswith("/") else MENU_COMMANDS.get(text, "")
    if command in {"/find", "/play", "/test", "/plusone"}:
        return "heavy", "heavy"
    if text and not command:
        return None  # Resolve the current form before taking a slot for the operation.
    if (message and not command) or command in {"/steam", "/photo", "/matches"}:
        return "external", "external"
    if command in {"/edit", "/pause", "/delete", "/start"}:
        return "critical", "write"
    return "light", "light" if command in {"/id", "/profile", "/privacy", "/miniapp", "/games"} else "write"


class TelegramAdmission:
    def __init__(self, protection, fsm):
        self.protection = protection
        self.fsm = fsm
        self.in_flight = WeakValueDictionary()
        self.feedback_policy = protection.settings.telegram_feedback
        self.feedback = Bucket(self.feedback_policy.burst, monotonic())
        self.last_feedback_log = 0

    async def report(self, bot, update, lane, message):
        now = monotonic()
        if self.feedback.take(self.feedback_policy, now):
            self.protection.reject("telegram", lane, "feedback_throttled")
            if now - self.last_feedback_log >= 5:
                log.warning("Telegram overload feedback is throttled, see runtime rejection metrics")
                self.last_feedback_log = now
            return
        try:
            async with timeout(3):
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
            mark_update_outcome("ignored")
            return
        bot = data["bot"]
        operation = update_class(update)
        lane = operation[0] if operation else "light"

        # The FSM serializes updates for the same user. Wait before taking a shared lane slot.
        lock = self.in_flight.get(user.id)
        if lock is None:
            lock = self.in_flight[user.id] = Lock()
        try:
            async with timeout(self.protection.lanes[lane].wait):
                await lock.acquire()
        except TimeoutError:
            self.protection.reject("telegram", lane, "user_busy")
            mark_update_outcome("rejected")
            await self.report(bot, update, lane, "Предыдущее действие ещё выполняется. Попробуй чуть позже.")
            return
        try:
            try:
                if operation is None:
                    async with self.protection.admit("telegram", "light"):
                        context = self.fsm.resolve_event_context(bot, data)
                        state = await context.get_state() if context else None
                        provider_field = {GameLink.identity.state: "account_name",
                                          Form.registration_game_account.state: "draft_provider"}.get(state)
                        provider = (await context.get_data()).get(provider_field) if provider_field else None
                    if provider == "psn":
                        operation = "psn", "external"
                    elif state in PROVIDER_FORMS:
                        operation = "external", "external"
                    elif state in FORM_WRITES:
                        operation = "critical", "write"
                    elif state == Form.focus.state:
                        operation = "heavy", "write"
                    else:
                        operation = "light", "write"
                lane, group = operation
                retry, reason = self.protection.quotas.take(user.id, group)
                if retry:
                    self.protection.reject("telegram", lane, reason)
                    mark_update_outcome("rejected")
                    await self.report(bot, update, lane, f"Слишком много запросов. Попробуй через {retry} с.")
                    return
                async with self.protection.admit("telegram", lane):
                    settings = self.protection.settings
                    budget = settings.telegram_update_api_budget
                    if lane == "psn":
                        budget = max(budget, settings.psn_operation_timeout + settings.telegram_api_timeout)
                    deadline = monotonic() + budget
                    token = update_api_deadline.set(deadline)
                    try:
                        return await handler(update, data)
                    finally:
                        update_api_deadline.reset(token)
            finally:
                lock.release()
        except AdmissionRejected:
            mark_update_outcome("rejected")
            await self.report(bot, update, lane, "Сервис занят. Действие не началось, отправь его чуть позже.")
        except (PoolTimeout, TimeoutError) as error:
            reason = "pool_timeout" if isinstance(error, PoolTimeout) else "execution_timeout"
            self.protection.reject("telegram", lane, reason)
            mark_update_outcome("error")
            await self.report(bot, update, lane, "Сервис временно недоступен. Проверь результат действия перед повтором.")
