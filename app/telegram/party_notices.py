import asyncio
import logging
from html import escape

from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.exc import SQLAlchemyError

log = logging.getLogger(__name__)

MESSAGES = {
    "join": "Поступила заявка на вступление.",
    "merge": "Получено предложение объединить лобби.",
    "accepted": "Твоё предложение принято.",
    "rejected": "Твоё предложение отклонено.",
    "joined": "К лобби присоединились игроки.",
    "left": "Участник вышел из лобби. Его места свободны.",
    "removed": "Лидер исключил твою компанию из лобби.",
    "full": "Лобби заполнено.",
    "extend": "До окончания лобби осталось не больше пяти минут. Продлить ещё на 60 минут?",
    "outdated": "Предложение больше недоступно.",
}


def format_contact(contact, limit=32):
    name = contact["name"]
    if len(name) > limit:
        name = name[:limit] + "…"
    url = escape(contact["telegram"]["url"], quote=True)
    discord = f" · Discord: {escape(contact['discord'])}" if contact["discord"] else ""
    return f'<a href="{url}">{escape(name)}</a>{discord}'


def format_rank(ranks):
    if not ranks:
        return "Ранг недоступен"
    return "Ранг: " + escape(" · ".join(ranks)[:160])


async def send_party_notices(bot, party):
    for _ in range(50):
        notice = party.take_notice()
        if notice is None:
            return
        game = escape(notice["game"])
        lobby = notice["lobby_id"]
        rows = []
        text = f"+1 · {game}\n{MESSAGES[notice['kind']]}"
        if notice["kind"] == "join":
            if notice["ranks"] is None:
                continue
            text += "\n" + format_rank(notice["ranks"])
        if notice["kind"] == "extend":
            rows.append([InlineKeyboardButton(text="Продлить на 60 минут", callback_data=f"party:extend:{lobby}")])
        contacts = notice["contacts"]
        if contacts:
            limit = 8 if len(contacts) > 40 else 24
            text += "\n\nКонтакты игроков\n" + "\n".join(format_contact(contact, limit) for contact in contacts)
        if notice["kind"] in {"join", "merge"}:
            rows.append([InlineKeyboardButton(text="Посмотреть заявки", callback_data="party:offers:0")])
        elif notice["kind"] in {"accepted", "joined", "left", "extend", "full"}:
            rows.append([InlineKeyboardButton(text="Открыть лобби", callback_data=f"party:view:{lobby}:0")])
        else:
            rows.append([InlineKeyboardButton(text="Открыть +1", callback_data="party:home")])
        try:
            await bot.send_message(notice["telegram_id"], text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                                   request_timeout=8)
        except TelegramRetryAfter as error:
            party.retry_notice(notice["id"], error.retry_after, [contact["user_id"] for contact in contacts])
            return
        except TelegramForbiddenError:
            pass
        except (TelegramAPIError, TimeoutError) as error:
            log.warning("Party notification delivery failed (%s)", type(error).__name__)


async def party_notifications(bot, party):
    while True:
        party.changed.clear()
        try:
            party.tick()
            await send_party_notices(bot, party)
        except SQLAlchemyError as error:
            log.warning("Party notification worker failed (%s)", type(error).__name__)
        try:
            await asyncio.wait_for(party.changed.wait(), timeout=10)
        except TimeoutError:
            pass
