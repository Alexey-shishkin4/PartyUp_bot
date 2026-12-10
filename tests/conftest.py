import os
from uuid import uuid4

import pytest
from sqlalchemy.schema import CreateSchema, DropSchema

from app.domain.profiles import ProfileInput
from app.domain.steam import STEAM_INDIVIDUAL_BASE, PublicProfile
from app.persistence.database import Database
from app.services.application import Services
from app.provider_telemetry import provider_metrics
from app.telemetry import Telemetry


@pytest.fixture
def provider_telemetry():
    telemetry = Telemetry()
    token = provider_metrics.set(telemetry.providers)
    try:
        yield telemetry
    finally:
        provider_metrics.reset(token)


@pytest.fixture
async def postgres_engine():
    url = os.environ.get("PARTYUP_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Укажите PARTYUP_TEST_DATABASE_URL для тестов PostgreSQL")
    engine = Database(url).engine
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def postgres_url(postgres_engine):
    schema = f"partyup_test_{uuid4().hex}"
    async with postgres_engine.begin() as connection:
        await connection.execute(CreateSchema(schema))
    try:
        yield postgres_engine.url.update_query_dict({"search_path": schema})
    finally:
        async with postgres_engine.begin() as connection:
            await connection.execute(DropSchema(schema, cascade=True))


@pytest.fixture
async def service(postgres_url):
    db = Database(postgres_url)
    try:
        await db.initialize()
        yield Services(db, include_test_profiles=True)
    finally:
        await db.engine.dispose()


@pytest.fixture
def steam_library(service):
    async def save(user_id, games, *, coverage="library"):
        steam_id = str(STEAM_INDIVIDUAL_BASE + user_id)
        snapshot = PublicProfile(steam_id, f"https://steamcommunity.com/profiles/{steam_id}", games, coverage)
        await service.steam.save_public_steam(user_id, snapshot)
        return snapshot

    return save


@pytest.fixture
def users(service):
    async def create(telegram, **changes):
        values = {
            "name": f"Игрок {telegram}",
            "age": 25,
            "game_ids": [105600, 548430],
            "timezone": "Asia/Novosibirsk",
            "start_hour": 20,
            "end_hour": 24,
        }
        values.update(changes)
        user_id = await service.profiles.save_profile(
            telegram, ProfileInput(**values), username=f"player{telegram}"
        )
        return await service.profiles.user(user_id)

    return create
