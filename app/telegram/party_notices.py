import asyncio
import logging
from html import escape

from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.exc import SQLAlchemyError

log = logging.getLogger(__name__)


async def send_party_notices(bot, party):
    for _ in range(50):
        notice = party.take_notice()
        if notice is None:
            return
        game = escape(notice["game"])
        search = notice["search_id"]
        rows = []
        if notice["kind"] == "extend":
            text = f"+1 · {game}\nДо окончания поиска осталось меньше пяти минут. Продлить ещё на 60 минут?"
            rows.append([InlineKeyboardButton(text="Продлить на 60 минут", callback_data=f"party:extend:{search}")])
        elif notice["kind"] == "contact":
            text = f"+1 · {game}\nОткрыт Telegram-контакт игрока <b>{escape(notice['peer'])}</b>."
            contact = notice["contact"]
            rows.append([InlineKeyboardButton(text=contact["label"], url=contact["url"])])
        else:
            text = f"+1 · {game}\nНайден тиммейт <b>{escape(notice['peer'])}</b>."
            rows.append([InlineKeyboardButton(text="Посмотреть тиммейта", callback_data=f"party:card:{notice['pair_id']}")])
        if search is None:
            rows.append([InlineKeyboardButton(text="Открытые контакты", callback_data="party:contacts:0")])
        else:
            rows.append([InlineKeyboardButton(text="Открыть +1", callback_data=f"party:board:{search}")])
        try:
            await bot.send_message(notice["telegram_id"], text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                                   request_timeout=8)
        except TelegramRetryAfter as error:
            party.retry_notice(notice["id"], error.retry_after)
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
