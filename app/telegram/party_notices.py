import asyncio
import logging
from contextlib import nullcontext
from functools import partial
from html import escape

from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeout

from app.health import temporary_database_error
from app.overload import AdmissionRejected

from .contacts import format_channels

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
    channels = format_channels(contact).replace("\n", " · ")
    return f"{escape(name)} · {channels}" if channels else escape(name)


def format_rank(ranks):
    if not ranks:
        return "Ранг недоступен"
    return "Ранг: " + escape(" · ".join(ranks)[:160])


async def send_party_notice(bot, party):
    notice = await party.take_notice()
    if notice is None:
        return False
    game = escape(notice["game"])
    lobby = notice["lobby_id"]
    rows = []
    text = f"+1 · {game}\n{MESSAGES[notice['kind']]}"
    if notice["kind"] == "join":
        if notice["ranks"] is None:
            return True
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
        await party.retry_notice(notice["id"], error.retry_after, [contact["user_id"] for contact in contacts])
        return False
    except TelegramForbiddenError:
        pass
    except (TelegramAPIError, TimeoutError) as error:
        log.warning("Party notification delivery failed (%s)", type(error).__name__)
    return True


async def send_party_notices(bot, party, *, batch_size=50, admit=nullcontext):
    for _ in range(batch_size):
        async with admit():
            if not await send_party_notice(bot, party):
                return


async def party_notifications(bot, party, protection=None, *, worker):
    admit = partial(worker.admission, protection.background_slot if protection else nullcontext)
    settings = protection.settings if protection else None
    interval = settings.background_party_interval if settings else 10
    while True:
        party.changed.clear()
        with worker.iteration():
            try:
                await party.tick(batch_size=settings.background_batch_size if settings else 32, admit=admit)
                await send_party_notices(bot, party, batch_size=settings.background_notice_batch_size if settings else 50,
                                         admit=admit)
            except AdmissionRejected:
                worker.failed()  # The next normal wake-up can take the work.
            except (OSError, DBAPIError, PoolTimeout) as error:
                if not temporary_database_error(error):
                    raise
                worker.failed()
                log.warning("Party notifications temporarily unavailable (%s)", type(error).__name__)
            else:
                worker.succeeded()
        worker.checkpoint(interval)
        try:
            await asyncio.wait_for(party.changed.wait(), timeout=interval)
        except TimeoutError:
            pass
