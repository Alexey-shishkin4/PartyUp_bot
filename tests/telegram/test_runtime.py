from datetime import datetime, timezone

import pytest
from aiogram import Dispatcher
from aiogram.methods import GetMe, SetChatMenuButton, SetMyCommands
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


@pytest.mark.parametrize(("miniapp_url", "serve_miniapp"), [
    ("", True), ("https://party.example/miniapp", True), ("https://party.example/miniapp", False),
])
async def test_entrypoint_registers_commands_and_runs_telegram_polling(
    postgres_url, monkeypatch, miniapp_url, serve_miniapp, unused_tcp_port,
):
    class Session(FakeSession):
        closed = False

        async def close(self):
            self.closed = True

        async def make_request(self, bot, method, timeout=None):
            if isinstance(method, GetMe):
                self.calls.append(method)
                return User(id=bot.id, is_bot=True, first_name="PartyUp", username="partyup_check_bot")
            if isinstance(method, (SetMyCommands, SetChatMenuButton)):
                self.calls.append(method)
                return True
            return await super().make_request(bot, method, timeout)

    session = Session()
    bot_class = telegram_dispatcher.Bot

    def fake_bot(*args, **kwargs):
        return bot_class(*args, **kwargs, session=session)

    async def poll(dispatcher, bot, *, close_bot_session, allowed_updates, tasks_concurrency_limit):
        assert not close_bot_session
        assert tasks_concurrency_limit == 32
        assert {"message", "callback_query"} <= set(allowed_updates)
        private_router = next(router for router in dispatcher.sub_routers if router.name == "private")
        assert {"steam", "game_accounts"} <= {
            router.name for router in private_router.sub_routers
        }
        await dispatcher.feed_update(
            bot,
            Update(
                update_id=1,
                message=Message(
                    message_id=1,
                    date=datetime.now(timezone.utc),
                    chat=Chat(id=1, type="private"),
                    from_user=User(id=1, is_bot=False, first_name="Игрок"),
                    text="/start",
                ),
            ),
        )

    monkeypatch.setattr(telegram_dispatcher, "Bot", fake_bot)
    monkeypatch.setattr(Dispatcher, "start_polling", poll)
    monkeypatch.setattr(Settings, "db_url", property(lambda self: postgres_url))
    if not serve_miniapp:
        def unexpected_server(*args):
            pytest.fail("An external Mini App must not start another local listener")

        monkeypatch.setattr("app.main.miniapp_server", unexpected_server)
    await run(
        Settings(
            _env_file=None,
            bot_token="123456789:local-test-token",
            postgres_password="local-test",
            enable_test_profiles=False,
            miniapp_url=miniapp_url,
            miniapp_port=unused_tcp_port,
        ),
        serve_miniapp=serve_miniapp,
    )

    assert session.closed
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
