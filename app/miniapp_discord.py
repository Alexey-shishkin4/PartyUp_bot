from html import escape
from urllib.parse import quote

from aiohttp import web

from .domain.errors import DomainError
from .integrations.discord import CALLBACK_PATH


def register_discord_routes(app, oauth, contacts, viewer, body, bot_username):
    confirming = set()

    def require_idle(telegram_id):
        if telegram_id in confirming:
            raise DomainError("Дождись завершения привязки Discord.")

    def settings(user, telegram_id):
        mode, identity = (contacts.mode(user), contacts.identity(user)) if user else oauth.draft(telegram_id)
        attempt = oauth.attempt(telegram_id)
        return web.json_response({
            "mode": mode,
            "account": identity.payload() if identity else None,
            "status": attempt.status if attempt else None,
            "pending": {"id": attempt.state, "username": attempt.identity.username}
            if attempt and attempt.status == "ready" else None,
        })

    async def get_settings(request):
        user, account = await viewer(request, allow_new=True)
        return settings(user, account.id)

    async def start(request):
        _, account = await viewer(request, allow_new=True)
        require_idle(account.id)
        return web.json_response({"url": oauth.start(account.id)})

    async def callback(request):
        success = await oauth.complete(request.query.get("state"), request.query.get("code"), request.query.get("error"))
        message = ("Вернись в AltTab и подтверди привязку Discord." if success
                   else "Авторизация Discord не завершена. Вернись в AltTab, чтобы попробовать снова.")
        link = (
            f'<p><a href="https://t.me/{quote(bot_username, safe="")}?start=contacts">Открыть бота AltTab</a></p>'
            if bot_username else ""
        )
        return web.Response(content_type="text/html", text=(
            '<!doctype html><html lang="ru"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>AltTab · Discord</title><h1>AltTab · Discord</h1><p>{escape(message)}</p>{link}</html>'
        ))

    async def confirm(request):
        user, account = await viewer(request, allow_new=True)
        data = await body(request)
        require_idle(account.id)
        attempt = oauth.attempt(account.id)
        if not attempt or attempt.status != "ready" or data.get("id") != attempt.state:
            raise DomainError("Подтверждение Discord устарело. Начни авторизацию заново.")
        confirming.add(account.id)
        try:
            if user:
                user = await contacts.update(account.id, identity=attempt.identity)
            else:
                async with contacts.db.session() as session:
                    await contacts.check_available(session, account.id, attempt.identity)
                mode, _ = oauth.draft(account.id)
                oauth.save_draft(account.id, mode, attempt.identity)
            oauth.attempts.pop(account.id, None)
        finally:
            confirming.remove(account.id)
        return settings(user, account.id)

    async def cancel(request):
        user, account = await viewer(request, allow_new=True)
        require_idle(account.id)
        oauth.attempts.pop(account.id, None)
        return settings(user, account.id)

    async def change_mode(request):
        user, account = await viewer(request, allow_new=True)
        mode = (await body(request)).get("mode")
        # A null mode is only valid for a server-side bind that preserves preferences.
        if user:
            contacts.validate_mode(mode, contacts.identity(user))
            user = await contacts.update(account.id, mode=mode)
        else:
            _, identity = oauth.draft(account.id)
            contacts.validate_mode(mode, identity)
            oauth.save_draft(account.id, mode, identity)
        return settings(user, account.id)

    async def unlink(request):
        user, account = await viewer(request, allow_new=True)
        require_idle(account.id)
        if user:
            user = await contacts.update(account.id, unlink=True)
        elif oauth.draft(account.id)[0] == "discord":
            raise DomainError("Сначала выбери Telegram в способах связи.")
        oauth.clear(account.id)
        return settings(user, account.id)

    app.add_routes([
        web.get(CALLBACK_PATH, callback, allow_head=False),
        web.get("/miniapp/api/contact-settings", get_settings),
        web.put("/miniapp/api/contact-settings", change_mode),
        web.post("/miniapp/api/discord/start", start),
        web.post("/miniapp/api/discord/confirm", confirm),
        web.delete("/miniapp/api/discord/pending", cancel),
        web.delete("/miniapp/api/discord", unlink),
    ])
