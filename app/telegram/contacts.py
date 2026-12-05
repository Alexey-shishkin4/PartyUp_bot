import re
from html import escape

from aiogram.exceptions import TelegramAPIError

from app.domain.errors import DomainError

from .ui import USERNAME_REQUIRED


class ContactUnavailable(DomainError):
    pass


async def current_username(bot, peer):
    username = (await bot.get_chat(peer.telegram_id, request_timeout=5)).username
    return username if re.fullmatch(r"[A-Za-z0-9_]{1,64}", username or "") else None


def like_contact_error(contacts):
    if contacts.discord_enabled:
        return "Добавь @username в Telegram или выбери подтверждённый Discord в способах связи AltTab."
    return USERNAME_REQUIRED


async def match_contacts(bot, contacts, discovery, viewer_id, match_id):
    peer = await discovery.match_peer(viewer_id, match_id)
    username = None
    telegram_failed = False
    if contacts.permits_telegram(peer):
        try:
            username = await current_username(bot, peer)
        except (TelegramAPIError, TimeoutError):
            telegram_failed = True
    peer = await discovery.match_peer(viewer_id, match_id)
    channels = contacts.channels(peer, username)
    if telegram_failed and not channels["discord"]:
        raise ContactUnavailable("Telegram пока не ответил. Попробуй ещё раз.")
    return channels


def format_channels(channels):
    lines = []
    if telegram := channels["telegram"]:
        lines.append(f'Telegram: <a href="{escape(telegram["url"], quote=True)}">{escape(telegram["label"])}</a>')
    if discord := channels["discord"]:
        lines.append(f'Discord: <code>{escape(discord["username"])}</code>')
    return "\n".join(lines)
