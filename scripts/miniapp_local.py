"""Serve the authenticated Mini App over HTTPS on this developer's PC."""

import argparse
import asyncio
import logging
import ssl
from pathlib import Path

from aiogram import Bot
from aiogram.types import MenuButtonDefault, MenuButtonWebApp, WebAppInfo
from aiohttp import web

from app.config import Settings
from app.miniapp import create_web_app
from app.persistence.database import Database
from app.services.application import Services


log = logging.getLogger(__name__)
LOOPBACK = "127.0.0.1"


async def verify_local_certificate(port):
    _, connection = await asyncio.open_connection(LOOPBACK, port, ssl=ssl.create_default_context())
    connection.close()
    await connection.wait_closed()


def has_menu_url(menu, url):
    return isinstance(menu, MenuButtonWebApp) and menu.web_app.url == url


async def run(settings, args, developer_id):
    async with Bot(settings.bot_token).context() as bot:
        if args.reset:
            await bot.set_chat_menu_button(chat_id=developer_id, menu_button=MenuButtonDefault())
            return

        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(args.certificate, args.private_key)
        url = f"https://{LOOPBACK}:{args.port}/miniapp"
        button = MenuButtonWebApp(text="AltTab · локально", web_app=WebAppInfo(url=url))
        previous = await bot.get_chat_menu_button(chat_id=developer_id)
        if has_menu_url(previous, url):
            previous = MenuButtonDefault()

        db = Database(settings.db_url)
        try:
            services = Services(db, include_test_profiles=settings.enable_test_profiles)
            test_feed_id = settings.miniapp_test_feed_telegram_id
            runner = web.AppRunner(create_web_app(
                services, bot, test_feed_telegram_id=test_feed_id if test_feed_id in settings.developers else None,
            ), access_log=None)
            await runner.setup()
            try:
                await web.TCPSite(runner, LOOPBACK, args.port, ssl_context=tls).start()
                await verify_local_certificate(args.port)
                try:
                    await bot.set_chat_menu_button(chat_id=developer_id, menu_button=button)
                    if not has_menu_url(await bot.get_chat_menu_button(chat_id=developer_id), url):
                        raise RuntimeError("Telegram did not confirm the local menu button")
                    log.info("Local Mini App ready at %s", url)
                    await asyncio.Event().wait()
                finally:
                    if has_menu_url(await bot.get_chat_menu_button(chat_id=developer_id), url):
                        await bot.set_chat_menu_button(chat_id=developer_id, menu_button=previous)
            finally:
                await runner.cleanup()
        finally:
            await db.engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--telegram-id", type=int, help="Developer chat ID. Defaults to MINIAPP_DEBUG_TELEGRAM_ID.")
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--certificate", type=Path)
    parser.add_argument("--private-key", type=Path)
    parser.add_argument("--reset", action="store_true", help="Restore the default menu in the developer chat.")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if not args.reset and (not args.certificate or not args.private_key):
        parser.error("Provide --certificate and --private-key for 127.0.0.1")

    settings = Settings()
    developer_id = args.telegram_id if args.telegram_id is not None else settings.miniapp_debug_telegram_id
    if developer_id not in settings.developers:
        parser.error("Supply the Telegram ID of a configured developer")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run(run(settings, args, developer_id))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
