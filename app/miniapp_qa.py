"""Signed Telegram Mini App QA. Only one candidate leaves the server at a time."""
import asyncio
import contextvars
import logging
import secrets

from aiohttp import web

from .services.ml_qa import (
    MODES, History, Session, WorkerClient, build_run, catalog_stamp, diagnostic_report, parse_games, preferences,
)


class MiniAppQA:
    def __init__(self, services, settings, viewer, body):
        self.services = services
        self.viewer = viewer
        self.body = body
        self.worker = WorkerClient(settings.ml_qa_python)
        self.history = History()
        self.locks = {int(uid): asyncio.Lock() for uid in settings.ml_qa_ids.split(",")}
        self.sessions = {}
        self.jobs = {}

    def permits(self, user):
        return user.telegram_id in self.locks and user.active and 18 <= user.age <= 99

    async def close(self, app):
        tasks = list(self.jobs.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.worker.close()

    async def account(self, request):
        user, _ = await self.viewer(request)
        if not self.permits(user):
            raise web.HTTPForbidden(text="Доступ к тесту закрыт.")
        return user

    async def state(self, request):
        user = await self.account(request)
        async with self.locks[user.telegram_id]:
            return await self.result(user)

    async def result(self, user):
        uid = user.telegram_id
        session = self.sessions.get(uid)
        if not session or session.owner != user.id:
            return web.json_response({"status": "idle"})
        if uid in self.jobs:
            return web.json_response({"status": "pending"})
        run = session.run
        if not run:
            return web.json_response({"status": "failed"})
        if not await asyncio.to_thread(self.current_catalog, run):
            return web.json_response({"status": "changed"})
        blocked = await asyncio.to_thread(self.history.blocked, user.id)
        mode = session.mode
        cursor, item, card = run.current(mode, session.cursors[mode], blocked, preferences(user))
        peer = item["user_id"] if item else None
        if peer != session.shown:
            session.token = secrets.token_hex(16)
        session.shown = peer
        session.cursors[mode] = cursor
        payload = dict(status="ready", mode=mode, token=session.token, count=len(run.queues[mode]),
                       run=run.id, model=run.data["version"])
        if item:
            payload.update(card=card, position=cursor + 1, number=-peer,
                           details=diagnostic_report(run, item, card),
                           features=item.get("features"))
            await asyncio.to_thread(self.history.record, session.token + "-show", run.id, user.id,
                                    peer, mode, cursor + 1, "shown")
        return web.json_response(payload)

    @staticmethod
    def current_catalog(run):
        try:
            return catalog_stamp() == run.stamp
        except OSError:
            return False

    async def compute(self, user, session):
        try:
            session.run = await build_run(self.services, self.worker, self.history, user, session)
        except Exception as exc:
            logging.getLogger(__name__).warning("Mini App QA failed (%s)", type(exc).__name__)
        finally:
            self.jobs.pop(user.telegram_id, None)

    async def action(self, request):
        user = await self.account(request)
        uid = user.telegram_id
        data = await self.body(request)
        action = data.get("action")
        async with self.locks[uid]:
            if uid in self.jobs:
                return web.json_response({"status": "pending"})
            if action == "run":
                session = Session(user.id)
                bio, games = data.get("bio"), data.get("games")
                if bio is not None:
                    if not isinstance(bio, str) or len(bio) > 500:
                        raise web.HTTPBadRequest(text="Описание до 500 символов.")
                    session.bio = bio.strip()
                if games is not None:
                    if not isinstance(games, str):
                        raise web.HTTPBadRequest()
                    try:
                        catalog = await self.services.profiles.catalog()
                        session.games, session.manual = parse_games(games.strip(), catalog)
                    except ValueError:
                        raise web.HTTPBadRequest(text="Пример игр и часов — 570=900, 730.") from None
                self.sessions[uid] = session
                self.jobs[uid] = asyncio.create_task(self.compute(user, session), context=contextvars.Context())
                return web.json_response({"status": "pending"})
            session = self.sessions.get(uid)
            if not session or session.owner != user.id or not session.run or data.get("token") != session.token:
                raise web.HTTPConflict(text="Карточка устарела. Обнови тест.")
            if not self.current_catalog(session.run):
                return web.json_response({"status": "changed"})
            if isinstance(action, str) and action in MODES:
                session.mode = action
            elif action == "reset":
                session.cursors[session.mode] = 0
            elif action in ("like", "skip", "block") and session.shown is not None:
                mode = session.mode
                await asyncio.to_thread(self.history.record, session.token, session.run.id, user.id,
                                        session.shown, mode, session.cursors[mode] + 1, action)
                session.cursors[mode] += 1
            else:
                raise web.HTTPBadRequest()
            session.token = secrets.token_hex(16)
            return await self.result(user)
