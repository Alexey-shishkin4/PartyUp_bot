from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from app.config import ROOT
from app.domain.faceit import FaceitStats
from app.persistence.database import Database


async def test_alembic_schema_matches_models_and_initialization_is_idempotent(service, users):
    user = await users(1001)
    stats = FaceitStats("1efd000a-30e6-408b-8aaa-dd8219860b4b", "PartyUp-Test", 9, 1891, 1200, 654, 54.5)
    await service.faceit.save(user.id, stats, expected_checked_at=None)
    await service.db.initialize()

    def check_schema(connection):
        config = Config(str(ROOT / "alembic.ini"))
        config.attributes["connection"] = connection
        command.check(config)
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "0014"
        schema = inspect(connection)
        assert {"user_games", "game_accounts", "game_stats", "games", "users"} <= set(schema.get_table_names())
        assert "coop" not in {column["name"] for column in schema.get_columns("games")}

    async with service.db.engine.begin() as connection:
        await connection.run_sync(check_schema)
    profile = await service.faceit.get(user.id)
    assert profile.account.external_account_id == stats.player_id
    assert profile.details["elo"] == stats.elo


async def test_alembic_upgrade_preserves_the_existing_game_catalog(postgres_url):
    db = Database(postgres_url)
    try:
        def create_initial_catalog(connection):
            config = Config(str(ROOT / "alembic.ini"))
            config.attributes["connection"] = connection
            command.upgrade(config, "0001")
            connection.execute(text(
                "INSERT INTO games (app_id, name, slug, genres, aliases, coop) "
                "VALUES (730, 'Existing CS2 entry', 'counter-strike-2', '[]', '[]', TRUE)"
            ))

        async with db.engine.begin() as connection:
            await connection.run_sync(create_initial_catalog)
        await db.initialize()
        def check_catalog(connection):
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "0014"
            assert connection.scalar(text("SELECT name FROM games WHERE app_id = 730")) == "Existing CS2 entry"

        async with db.engine.connect() as connection:
            await connection.run_sync(check_catalog)
    finally:
        await db.engine.dispose()


async def test_block_index_round_trip_preserves_primary_key_and_data(service, users):
    actor, target = await users(1001), await users(1002)

    def check_round_trip(connection):
        config = Config(str(ROOT / "alembic.ini"))
        config.attributes["connection"] = connection
        connection.execute(
            text("INSERT INTO blocks (actor_id, target_id) VALUES (:actor, :target)"),
            {"actor": actor.id, "target": target.id},
        )
        for revision, migrate in (("0013", command.downgrade), ("0014", command.upgrade)):
            migrate(config, revision)
            schema = inspect(connection)
            indexes = {index["name"]: index["column_names"] for index in schema.get_indexes("blocks")}
            assert schema.get_pk_constraint("blocks")["constrained_columns"] == ["actor_id", "target_id"]
            assert connection.execute(text("SELECT actor_id, target_id FROM blocks")).one() == (actor.id, target.id)
            if revision == "0013":
                assert "ix_blocks_target_actor" not in indexes
            else:
                assert indexes["ix_blocks_target_actor"] == ["target_id", "actor_id"]
        command.check(config)

    async with service.db.engine.begin() as connection:
        await connection.run_sync(check_round_trip)


async def test_upgrade_from_pre_alembic_preserves_profiles_and_game_data(service, users, steam_library):
    db = service.db
    user = await users(1001)
    steam = await steam_library(user.id, [{"appid": 570, "playtime_forever": 240, "playtime_2weeks": 60}])
    def create_legacy_schema(connection):
        config = Config(str(ROOT / "alembic.ini"))
        config.attributes["connection"] = connection
        command.downgrade(config, "0001")
        connection.exec_driver_sql("DROP TABLE game_stats, game_accounts, alembic_version")
        connection.exec_driver_sql("ALTER TABLE games DROP COLUMN slug")
        connection.exec_driver_sql("ALTER TABLE user_games RENAME COLUMN game_id TO app_id")
        connection.exec_driver_sql(
            "ALTER TABLE user_games ALTER COLUMN minutes TYPE INTEGER, "
            "ALTER COLUMN recent_minutes TYPE INTEGER, ALTER COLUMN dota_match_minutes TYPE INTEGER"
        )
        connection.exec_driver_sql(
            "ALTER TABLE users ADD COLUMN steam_id VARCHAR(20), ADD COLUMN steam_checked_at TIMESTAMP, "
            "ADD COLUMN steam_import_status VARCHAR(24) NOT NULL DEFAULT 'not_loaded', "
            "ADD COLUMN dota_rank_tier INTEGER"
        )
        connection.execute(text(
            "UPDATE users SET steam_id = :steam_id, steam_checked_at = CURRENT_TIMESTAMP, "
            "steam_import_status = 'library', dota_rank_tier = 61 WHERE id = :id"
        ), {"id": user.id, "steam_id": steam.steam_id})
        connection.execute(text(
            "UPDATE user_games SET dota_match_minutes = 120 WHERE user_id = :id AND app_id = 570"
        ), {"id": user.id})
        connection.exec_driver_sql(
            "CREATE TABLE riot_profiles (user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, "
            "game VARCHAR(16) NOT NULL, region VARCHAR(8) NOT NULL, game_name VARCHAR(16) NOT NULL, "
            "tag_line VARCHAR(5) NOT NULL, rank VARCHAR(48), match_count INTEGER, match_scope VARCHAR(24) NOT NULL, "
            "source VARCHAR(16) NOT NULL, checked_at TIMESTAMP NOT NULL, PRIMARY KEY (user_id, game))"
        )
        connection.execute(text(
            "INSERT INTO riot_profiles VALUES "
            "(:id, 'lol', 'ru', 'Older', 'RU', 'Gold I', 54, 'RANKED_SOLO_5x5', 'riot', '2026-11-24'), "
            "(:id, 'valorant', 'eu', 'Latest', 'EU', 'Platinum 3', 33, 'ranked_acts', 'henrik', '2026-11-25')"
        ), {"id": user.id})
        connection.execute(text(
            "INSERT INTO fsm_records VALUES ('draft', :telegram, 'Form:games', json_build_object('selected', ARRAY[570]))"
        ), {"telegram": user.telegram_id})

    async with db.engine.begin() as connection:
        await connection.run_sync(create_legacy_schema)

    await db.initialize()
    await db.initialize()

    migrated = await service.profiles.user(user.id)
    assert migrated.name == user.name
    assert migrated.steam_id == steam.steam_id
    assert migrated.game_account("riot").external_account_id == "latest#eu"
    assert migrated.game_account("riot").details["previous_profiles"][0]["match_count"] == 54
    assert set((await service.profiles.public_profile(migrated))["games"]) == {"Dota 2 (Властелин I)", "Valorant (Platinum 3)"}
    def check_legacy_records(connection):
        config = Config(str(ROOT / "alembic.ini"))
        config.attributes["connection"] = connection
        command.check(config)
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "0014"
        assert connection.scalar(text("SELECT data FROM fsm_records WHERE key = 'draft'")) == {"selected": [570]}
        assert connection.execute(text(
            "SELECT minutes, recent_minutes, dota_match_minutes FROM user_games WHERE user_id = :id AND game_id = 570"
        ), {"id": user.id}).one() == (240, 60, 120)
        assert connection.scalar(text("SELECT playtime_minutes FROM game_stats WHERE game_id = 570")) == 120
        assert "riot_profiles" not in inspect(connection).get_table_names()

    async with db.engine.connect() as connection:
        await connection.run_sync(check_legacy_records)


async def test_unknown_unversioned_schema_is_left_untouched(postgres_url):
    db = Database(postgres_url)
    try:
        def create_unknown_schema(connection):
            connection.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY)")
            connection.exec_driver_sql("INSERT INTO users VALUES (17)")

        async with db.engine.begin() as connection:
            await connection.run_sync(create_unknown_schema)
        with pytest.raises(RuntimeError, match="не соответствует поддерживаемой старой схеме"):
            await db.initialize()
        def check_unknown_schema(connection):
            assert connection.scalar(text("SELECT id FROM users")) == 17
            assert inspect(connection).get_table_names() == ["users"]

        async with db.engine.connect() as connection:
            await connection.run_sync(check_unknown_schema)
    finally:
        await db.engine.dispose()


async def test_party_migration_drops_legacy_history_and_preserves_profiles(service, users, steam_library):
    first, second = await users(2001), await users(2002)
    steam = await steam_library(first.id, [{"appid": 730, "playtime_forever": 280}])
    def create_legacy_searches(connection):
        config = Config(str(ROOT / "alembic.ini"))
        config.attributes["connection"] = connection
        command.downgrade(config, "0006")
        ids = [
            connection.scalar(text("""
                INSERT INTO party_searches (user_id, game_id, sizes, description, username, started_at,
                                            expires_at, reminded)
                VALUES (:id, 730, '[1]'::jsonb, 'Test', :username, timezone('UTC', now()),
                        timezone('UTC', now()) + interval '1 hour', FALSE)
                RETURNING id
            """), {"id": user.id, "username": f"player{user.telegram_id}"})
            for user in (first, second)
        ]
        connection.execute(text("""
            INSERT INTO party_pairs (left_id, right_id, matched_at, exchanged_at)
            VALUES (:left, :right, timezone('UTC', now()), timezone('UTC', now()))
        """), {"left": ids[0], "right": ids[1]})
        command.upgrade(config, "0007")
        assert connection.scalar(text("SELECT count(*) FROM party_contacts")) == 2
        connection.execute(text("""
            INSERT INTO fsm_records (key, telegram_id, state, data)
            VALUES ('legacy_party', :telegram, 'PartyForm:sizes', '{}')
        """), {"telegram": first.telegram_id})

    async with service.db.engine.begin() as connection:
        await connection.run_sync(create_legacy_searches)

    await service.db.initialize()
    def check_party_schema(connection):
        tables = set(inspect(connection).get_table_names())
        assert {"party_lobbies", "party_members", "party_offers", "party_lobby_notices"} <= tables
        assert not {"party_searches", "party_pairs", "party_contacts", "party_notices"} & tables
        assert not connection.scalar(text("SELECT count(*) FROM fsm_records WHERE key = 'legacy_party'"))

    async with service.db.engine.connect() as connection:
        await connection.run_sync(check_party_schema)
    assert (await service.profiles.user(first.id)).steam_id == steam.steam_id
    assert (await service.profiles.user(second.id)).name == second.name
    assert await service.party.state(first.id) == {
        "lobbies": [], "mine": None, "incoming": [], "outgoing": [],
        "pagination": {"page": 0, "size": 20, "total": 0, "has_next": False},
    }
    assert not await service.party.take_notice()


async def test_party_capacity_migration_keeps_groups_that_fit(service, users):
    host, leader, member, guest, another = [await users(id) for id in range(2011, 2016)]
    db = service.db
    def create_legacy_lobbies(connection):
        config = Config(str(ROOT / "alembic.ini"))
        config.attributes["connection"] = connection
        command.downgrade(config, "0008")
        lobbies = [
            connection.scalar(text("""
                INSERT INTO party_lobbies (leader_id, game_id, capacity, description, expires_at, reminded)
                VALUES (:leader, 730, 8, '', timezone('UTC', now()) + interval '1 hour', FALSE)
                RETURNING id
            """), {"leader": user.id})
            for user in (host, leader)
        ]
        connection.execute(text("""
            INSERT INTO party_members (user_id, lobby_id, seats, joined_at)
            VALUES (:user, :lobby, 3, timezone('UTC', now()))
        """), [{"user": user.id, "lobby": lobby} for user, lobby in
               ((host, lobbies[0]), (leader, lobbies[1]), (member, lobbies[1]))])
        connection.execute(text("""
            INSERT INTO party_offers (sender_id, target_id, seats, created_at)
            VALUES (:user, :lobby, :seats, timezone('UTC', now()))
        """), [{"user": user.id, "lobby": lobbies[0], "seats": seats} for user, seats in ((guest, 3), (another, 2))])
        return lobbies

    async with db.engine.begin() as connection:
        lobbies = await connection.run_sync(create_legacy_lobbies)

    await db.initialize()
    state = await service.party.state(host.id)
    assert (state["mine"]["used"], state["mine"]["capacity"]) == (3, 5)
    assert [offer["sender"] for offer in state["incoming"]] == [another.name]
    assert (await service.party.state(leader.id))["mine"] is None
    assert (await service.party.state(member.id))["mine"] is None
    assert (await service.profiles.user(member.id)).name == member.name
    def reject_oversize(connection):
        connection.execute(text("UPDATE party_lobbies SET capacity = 6 WHERE id = :id"), {"id": lobbies[0]})

    with pytest.raises(IntegrityError):
        async with db.engine.begin() as connection:
            await connection.run_sync(reject_oversize)
