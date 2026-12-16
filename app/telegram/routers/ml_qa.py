"""Private, explicitly allowlisted recommendation experiments."""
import asyncio
import contextvars
import logging
import secrets
import sqlite3
from dataclasses import replace

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions

from app.services.ml_qa import (
    MODES, History, Session, WorkerClient, build_run, catalog_stamp, describe, parse_games, preferences,
)

HELP = (
    "🧪 Закрытый тест рекомендаций\n"
    "Используется копия твоей анкеты. Возраст и пол кандидатов синтетические. "
    "Лайки остаются в тесте.\n\n"
    "/mlbio текст — заменить описание копии\n"
    "/mlgames 570=900, 730 — заменить игры копии. Часы необязательны. "
    "Можно указать точные названия из каталога.\n"
    "Минус вместо текста или списка очистит поле. После правок нажми «Пересчитать».\n"
    "/mlqa — продолжить. «Моя анкета» сбрасывает правки и загружает профиль из бота."
)
ERROR = "Расчёт QA недоступен. Проверь окружение ML, веса и каталог. Повтори через /mlqa."


def keyboard(session, *, card=False):
    rows = [[("Только игры", "games"), ("Игры + био", "dual"), ("CatBoost", "catboost")]]
    if card:
        rows.extend([
            [("Лайк", "like"), ("Пропуск", "skip"), ("Скрыть в QA", "block")],
            [("Признаки пары", "features"), ("Скрыть оценки" if session.diagnostics else "Оценки", "toggle")],
        ])
    else:
        rows.append([("Скрыть оценки" if session.diagnostics else "Показывать оценки", "toggle")])
    if session.run:
        rows.append([("Сначала", "reset"), ("Моя анкета", "original")])
    elif session.bio is not None or session.games is not None:
        rows.append([("Моя анкета", "original")])
    rows.append([("Пересчитать" if session.run else "Начать тест", "run")])
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=f"mlqa:{session.token}:{action}")
         for label, action in row] for row in rows
    ])


def build_qa_router(services, settings):
    router = Router(name="ml_qa")
    allowed = {int(value) for value in settings.ml_qa_ids.split(",")}
    worker = WorkerClient(settings.ml_qa_python)
    history = History()
    sessions = {}
    jobs = {}
    locks = {uid: asyncio.Lock() for uid in allowed}

    async def account(uid):
        user = await services.profiles.user_by_telegram(uid)
        if user and user.active and not user.banned and not user.is_test and 18 <= user.age <= 99:
            return user

    async def send(message, text, session=None, card=False):
        await message.answer(text, parse_mode=None, protect_content=True,
                             link_preview_options=LinkPreviewOptions(is_disabled=True),
                             reply_markup=keyboard(session, card=card) if session else None)

    async def deliver(message, user, session, features=False):
        run, mode = session.run, session.mode
        blocked = await asyncio.to_thread(history.blocked, user.id)
        if run.stamp != catalog_stamp():
            session = replace(session, run=None, shown=None)
            await send(message, "Каталог изменился. Пересчитай рекомендации.", session)
            sessions[user.telegram_id] = session
            return
        cursor, item, card = run.current(mode, session.cursors[mode], blocked, preferences(user))
        session.cursors[mode] = cursor
        session.shown = item["user_id"] if item else None
        if not item:
            await send(message, f"{MODES[mode]} · подходящих анкет больше нет.", session)
        else:
            await send(message, describe(run, mode, item, card, session.diagnostics, features), session, True)
        sessions[user.telegram_id] = session
        if item:
            await asyncio.to_thread(history.record, session.token + "-show", run.id, user.id,
                                    session.shown, mode, cursor + 1, "shown")

    async def calculate(message, user, session):
        uid = user.telegram_id
        try:
            run = await build_run(services, worker, history, user, session)
            async with locks[uid]:
                fresh = await account(uid)
                if fresh and fresh.id == session.owner:
                    await deliver(message, fresh, replace(session, run=run, cursors=dict.fromkeys(MODES, 0)))
        except Exception as exc:
            logging.getLogger(__name__).warning("QA failed (%s)", type(exc).__name__)
            await send(message, ERROR)
        finally:
            jobs.pop(uid, None)

    @router.shutdown()
    async def shutdown():
        pending = list(jobs.values())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await worker.close()

    @router.message(Command("mlqa", "mlbio", "mlgames"))
    async def command(message, command):
        uid = message.from_user.id
        if uid not in allowed:
            return await send(message, "Нет доступа.")
        async with locks[uid]:
            if uid in jobs:
                return await send(message, "Расчёт уже идёт.")
            user = await account(uid)
            if not user:
                return await send(message, "Для QA требуется активная анкета 18+.")
            session = sessions.get(uid)
            if not session or session.owner != user.id:
                session = Session(user.id)
            text = (command.args or "").strip()
            if command.command == "mlbio":
                if not 1 <= len(text) <= 500:
                    return await send(message, "Пример: /mlbio Ищу компанию по вечерам. До 500 символов.")
                session = replace(session, bio="" if text == "-" else text)
            elif command.command == "mlgames":
                try:
                    games, manual = parse_games(text, await services.profiles.catalog())
                except ValueError:
                    return await send(message, "Проверь названия и часы. Пример: /mlgames 570=900, 730")
                session = replace(session, games=games, manual=manual)
            session = replace(session, token=secrets.token_hex(8))
            note = HELP if command.command == "mlqa" else "Копия обновлена. Пересчитай, чтобы применить изменения."
            await send(message, note, session)
            sessions[uid] = session

    @router.callback_query(F.data.startswith("mlqa:"))
    async def callback(callback):
        uid = callback.from_user.id
        if uid not in allowed:
            return await callback.answer("Нет доступа.")
        async with locks[uid]:
            session = sessions.get(uid)
            _, token, action = (callback.data.split(":") + ["", ""])[:3]
            if uid in jobs:
                return await callback.answer("Расчёт уже идёт.")
            if not session or session.token != token:
                return await callback.answer("Карточка устарела. Открой /mlqa.")
            user = await account(uid)
            if not user or user.id != session.owner:
                return await callback.answer("Анкета недоступна.")
            await callback.answer()
            message = callback.message
            # Reserve under the per-tester lock. Publish the new cursor only after send succeeds.
            draft = replace(session, token=secrets.token_hex(8), cursors=session.cursors.copy())
            if action in MODES:
                draft.mode = action
            if action == "toggle" and not session.run:
                draft.diagnostics = not draft.diagnostics
                await send(message, HELP, draft)
                sessions[uid] = draft
                return
            if action == "original":
                draft = Session(user.id, mode=session.mode, diagnostics=session.diagnostics)
            if action in ("original", "run") or not session.run:
                await send(message, "Считаю три очереди. Первый запуск может занять минуту.")
                jobs[uid] = asyncio.create_task(calculate(message, user, draft), context=contextvars.Context())
                return
            try:
                if action in ("like", "skip", "block") and session.shown is not None:
                    await asyncio.to_thread(history.record, token, session.run.id, user.id, session.shown,
                                            session.mode, session.cursors[session.mode] + 1, action)
                    draft.cursors[draft.mode] += 1
                elif action == "reset":
                    draft.cursors[draft.mode] = 0
                elif action == "toggle":
                    draft.diagnostics = not draft.diagnostics
                await deliver(message, user, draft, action == "features")
            except (OSError, sqlite3.Error):
                await send(message, ERROR)

    return router
