import asyncio
from collections import Counter
from datetime import datetime, timezone

import pytest
from aiohttp import ClientSession
from aiogram import Dispatcher
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetMe, GetUpdates, SendMessage, SetChatMenuButton, SetMyCommands
from aiogram.types import Chat, Message, Update, User
from sqlalchemy import select

from app.config import Settings
from app.main import run
from app.persistence.database import Database
from app.persistence.models import FSMRecord, Reaction
from app.persistence.models import User as Profile
from app.services.application import Services
from app.services.fixtures import seed_test_profiles
from app.telegram import dispatcher as telegram_dispatcher
from app.telegram.polling import UPDATES_SHUTDOWN_TIMEOUT

from .harness import FakeSession, Harness


@pytest.mark.parametrize(
    "token, error",
    [
        ("", "Укажите BOT_TOKEN"),
        ("invalid", "Некорректный BOT_TOKEN"),
        ("123456789:local-test-token", "Укажите POSTGRES_PASSWORD"),
    ],
)
async def test_invalid_configuration_stops_before_connecting(monkeypatch, token, error):
    def unexpected_database(url):
        pytest.fail("Database should not be created with invalid configuration")

    monkeypatch.setattr("app.main.Database", unexpected_database)
    settings = Settings(_env_file=None, bot_token=token, postgres_password="")
    with pytest.raises(SystemExit, match=error):
        await run(settings)


@pytest.mark.parametrize(("miniapp_url", "serve_miniapp", "stop_failure"), [
    ("", True, None), ("https://party.example/miniapp", True, None), ("https://party.example/miniapp", False, None),
    ("", True, "error"), ("", True, "hang"),
])
async def test_entrypoint_registers_commands_and_runs_telegram_polling(
    postgres_url, monkeypatch, miniapp_url, serve_miniapp, stop_failure, unused_tcp_port, unused_tcp_port_factory, caplog,
):
    initialize = Database.initialize
    migration_entered, release_migration = asyncio.Event(), asyncio.Event()
    long_poll, poll_cancelled = asyncio.Event(), asyncio.Event()
    reply_started, release_reply = asyncio.Event(), asyncio.Event()
    stop_attempted, stop_waiter_cancelled = asyncio.Event(), asyncio.Event()
    retries = {method: asyncio.Event() for method in (GetMe, SetMyCommands, SetChatMenuButton)} if not serve_miniapp else {}
    attempts = Counter()
    metrics_port = unused_tcp_port_factory()

    async def delayed_initialize(db):
        migration_entered.set()
        await release_migration.wait()
        await initialize(db)

    class Session(FakeSession):
        closed = False
        polled = False

        async def close(self):
            self.closed = True

        async def make_request(self, bot, method, timeout=None):
            kind = type(method)
            if kind in retries:
                attempts[kind] += 1
                if attempts[kind] == 1:
                    retries[kind].set()
                    raise TelegramNetworkError(method, "simulated network error")
            if isinstance(method, SendMessage):
                reply_started.set()
                await release_reply.wait()
            if isinstance(method, GetMe):
                self.calls.append(method)
                return User(id=bot.id, is_bot=True, first_name="PartyUp", username="partyup_check_bot")
            if isinstance(method, (SetMyCommands, SetChatMenuButton)):
                self.calls.append(method)
                return True
            if isinstance(method, GetUpdates):
                if self.polled:
                    long_poll.set()
                    try:
                        await asyncio.Future()
                    finally:
                        poll_cancelled.set()
                self.polled = True
                return [Update(
                    update_id=1,
                    message=Message(
                        message_id=1,
                        date=datetime.now(timezone.utc),
                        chat=Chat(id=1, type="private"),
                        from_user=User(id=1, is_bot=False, first_name="Игрок"),
                        text="/start",
                    ),
                )]
            return await super().make_request(bot, method, timeout)

    session = Session()
    bot_class = telegram_dispatcher.Bot

    def fake_bot(*args, **kwargs):
        kwargs["session"] = session
        return bot_class(*args, **kwargs)

    start_polling = Dispatcher.start_polling

    async def poll(dispatcher, bot, **options):
        assert not options["close_bot_session"] and not options["handle_signals"]
        assert options["tasks_concurrency_limit"] == 32
        assert options["tasks_shutdown_timeout"] == UPDATES_SHUTDOWN_TIMEOUT
        assert {"message", "callback_query"} <= set(options["allowed_updates"])
        private_router = next(router for router in dispatcher.sub_routers if router.name == "private")
        assert {"steam", "game_accounts"} <= {
            router.name for router in private_router.sub_routers
        }
        await start_polling(dispatcher, bot, **options)

    monkeypatch.setattr(telegram_dispatcher, "Bot", fake_bot)
    monkeypatch.setattr(Dispatcher, "start_polling", poll)
    monkeypatch.setattr(Settings, "db_url", property(lambda self: postgres_url))
    monkeypatch.setattr(Database, "initialize", delayed_initialize)
    if stop_failure:
        async def broken_stop(_dispatcher):
            stop_attempted.set()
            if stop_failure == "error":
                raise RuntimeError("stop failed before signalling aiogram")
            try:
                await asyncio.Future()
            finally:
                stop_waiter_cancelled.set()

        monkeypatch.setattr(Dispatcher, "stop_polling", broken_stop)
        if stop_failure == "hang":
            monkeypatch.setattr("app.telegram.polling.WORKER_SHUTDOWN_TIMEOUT", .1)
    if not serve_miniapp:
        def unexpected_server(*args):
            pytest.fail("An external Mini App must not start another local listener")

        monkeypatch.setattr("app.main.miniapp_server", unexpected_server)
    task = asyncio.create_task(run(
        Settings(
            _env_file=None,
            bot_token="123456789:local-test-token",
            postgres_password="local-test",
            enable_test_profiles=False,
            miniapp_url=miniapp_url,
            miniapp_port=unused_tcp_port,
            metrics_port=metrics_port,
        ),
        serve_miniapp=serve_miniapp,
    ))
    async with ClientSession() as client:
        base = f"http://127.0.0.1:{metrics_port}/health"
        try:
            await asyncio.wait_for(migration_entered.wait(), 5)
            async with client.get(f"{base}/live") as response:
                assert response.status == 200 and await response.json() == {"live": True}
            async with client.get(f"{base}/ready") as response:
                assert response.status == 503 and (await response.json())["phase"] == "starting"
            release_migration.set()
            for retry in retries.values():
                await asyncio.wait_for(retry.wait(), 5)
                async with client.get(f"{base}/live") as response:
                    assert response.status == 200
                async with client.get(f"{base}/ready") as response:
                    assert response.status == 503 and (await response.json())["phase"] == "starting"
            await asyncio.wait_for(long_poll.wait(), 10)
            async with asyncio.timeout(5):
                while True:
                    async with client.get(f"{base}/ready") as response:
                        if response.status == 200:
                            assert (await response.json())["polling"]
                            break
                    await asyncio.sleep(.01)
            await asyncio.wait_for(reply_started.wait(), 5)
            task.cancel()
            await asyncio.wait_for(poll_cancelled.wait(), 5)
            assert not session.closed and not task.done()
            if stop_failure:
                assert stop_attempted.is_set()
            async with client.get(f"{base}/ready") as response:
                assert response.status == 503 and (await response.json())["phase"] == "stopping"
        finally:
            if not task.cancelling():
                task.cancel()
            release_reply.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 10)

    assert session.closed and poll_cancelled.is_set()
    if stop_failure == "error":
        assert "Telegram stop request failed" in caplog.text
    elif stop_failure == "hang":
        assert stop_waiter_cancelled.is_set()
        assert "Unfinished tasks after worker shutdown: telegram_polling, telegram_stop" in caplog.text
    assert all(attempts[method] == 2 for method in retries)
    button = next(call.menu_button for call in session.calls if isinstance(call, SetChatMenuButton))
    if miniapp_url:
        assert button.type == "web_app" and button.web_app.url == miniapp_url
    else:
        assert button.type == "commands"
    commands = next(call.commands for call in session.calls if isinstance(call, SetMyCommands))
    assert "find" in {command.command for command in commands}
    assert "test" not in {command.command for command in commands}
    assert ("miniapp" in {command.command for command in commands}) == bool(miniapp_url)
    command_names = {command.command for command in commands}
    assert {"find", "steam", "games"} <= command_names
    assert command_names.isdisjoint({"fortnite", "valorant", "lol", "faceit", "cs2", "deadlock", "pubg"})
    assert "test" not in command_names
    db = Database(postgres_url)
    try:
        async with db.session() as session:
            assert await session.scalar(select(FSMRecord.state).where(FSMRecord.telegram_id == 1)) == "Form:step"
            assert await session.scalar(select(Profile.id).where(Profile.is_test.is_(True)).limit(1)) is None
    finally:
        await db.engine.dispose()


async def test_disabled_testing_hides_existing_fixtures_from_feed_and_old_buttons(service, users):
    actor = await users(1)
    await seed_test_profiles(service)
    fixture = (await service.discovery.feed(actor.id, limit=1, test_only=True))[0]["profile"]
    production = Services(service.db)
    assert await production.discovery.feed(actor.id) == []

    harness = Harness(production)
    try:
        await harness.update(1, "/test")
        assert "Тестовая лента выключена" in harness.sent()[-1].text
        await harness.update(1, callback=f"react:like:{fixture['id']}")
        assert (await service.profiles.user(fixture["id"])).is_test
        async with service.db.session() as db:
            assert await db.get(Reaction, (actor.id, fixture["id"])) is None
    finally:
        await harness.bot.session.close()
