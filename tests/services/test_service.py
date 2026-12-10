from asyncio import CancelledError, Event as Signal, create_task, gather, wait_for
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app.domain.errors import DomainError
from app.persistence.database import Database
from app.persistence.models import Event, FSMRecord, Match, Reaction, User, utcnow
from app.services.application import Services


async def mutual(service, a, b):
    await service.discovery.feed(a.id)
    await service.discovery.feed(b.id)
    await service.discovery.react(a.id, b.id, "like")
    return await service.discovery.react(b.id, a.id, "like")


async def test_mutual_like_is_idempotent_under_concurrency(service, users):
    a, b = await users(1), await users(2)
    other = Services(service.db).discovery
    await gather(service.discovery.feed(a.id), other.feed(b.id))
    both = await gather(
        service.discovery.react(a.id, b.id, "like"),
        other.react(b.id, a.id, "like"),
    )
    assert sum(row["new"] for row in both) == 1
    results = await gather(*(other.react(a.id, b.id, "like") for _ in range(8)))
    assert all(row["matched"] and not row["new"] for row in results)
    assert len(await service.discovery.matches(a.id)) == 1
    assert not await service.discovery.feed(a.id)


async def test_cannot_like_arbitrary_unseen_id(service, users):
    a, b = await users(1), await users(2)
    with pytest.raises(DomainError):
        await service.discovery.react(a.id, b.id, "like")


async def test_concurrent_profile_updates_preserve_distinct_fields(service, users, postgres_url):
    owner = await users(103)
    other_db = Database(postgres_url)
    try:
        profiles = Services(other_db).profiles
        await gather(
            service.profiles.save_profile(owner.telegram_id, None, changes={"bio": "Новое описание"}),
            profiles.save_profile(owner.telegram_id, None, changes={"game_ids": [730]}),
        )
        updated = await profiles.user(owner.id)
        assert updated.bio == "Новое описание"
        assert [game.app_id for game in updated.games if game.selected] == [730]
    finally:
        await other_db.engine.dispose()


async def test_cancelled_transaction_rolls_back_and_releases_user_row(service, users):
    owner = await users(104)
    written = Signal()

    async def hold():
        async with service.db.session.begin() as session:
            user = await session.get(User, owner.id, with_for_update=True)
            user.bio = "Не должно сохраниться"
            await session.flush()
            written.set()
            await Signal().wait()

    task = create_task(hold())
    try:
        await wait_for(written.wait(), timeout=5)
    finally:
        task.cancel()
    with pytest.raises(CancelledError):
        await task
    assert (await service.profiles.user(owner.id)).bio == owner.bio
    assert await service.profiles.toggle_active(owner.id) is False


async def test_blocks_apply_in_both_directions_and_stop_messages(service, users):
    a, b = await users(1), await users(2)
    result = await mutual(service, a, b)
    await service.discovery.react(a.id, b.id, "block")
    assert not await service.discovery.matches(a.id) and not await service.discovery.matches(b.id)
    with pytest.raises(DomainError):
        await service.discovery.match_peer(b.id, result["match_id"])


async def test_report_also_blocks(service, users):
    a, b = await users(1), await users(2)
    await service.discovery.feed(a.id)
    await service.discovery.react(a.id, b.id, "report", "Спам")
    assert not await service.discovery.feed(b.id)


async def test_pause_and_inactive_profiles_are_hidden(service, users):
    a, b = await users(1), await users(2)
    await service.profiles.toggle_active(b.id)
    assert not await service.discovery.feed(a.id)
    await service.profiles.toggle_active(b.id)
    async with service.db.session.begin() as session:
        (await session.get(User, b.id)).last_active = utcnow() - timedelta(days=31)
    assert not await service.discovery.feed(a.id)


async def test_account_deletion_cascades_and_removes_drafts(service, users):
    a, b = await users(1), await users(2)
    await mutual(service, a, b)
    async with service.db.session.begin() as session:
        session.add(FSMRecord(key="test", telegram_id=1, state="draft", data={"name":"test"}))
    await service.profiles.delete_user(a.telegram_id)
    assert await service.profiles.user(a.id) is None
    assert not await service.discovery.matches(b.id)
    async with service.db.session() as session:
        for model in [Event, Match, Reaction, FSMRecord]:
            assert await session.scalar(select(func.count()).select_from(model)) == 0


async def test_import_preserves_manual_choices_and_disconnect_removes_import(service, users, steam_library):
    a = await users(1)
    await steam_library(a.id, [{"appid":105600,"name":"Terraria","playtime_forever":600},
                                {"appid":9999991,"name":"New Game","playtime_forever":500}])
    imported = await service.profiles.user(a.id)
    assert len(imported.games) == 3
    assert next(g for g in imported.games if g.app_id == 105600).selected
    await service.steam.disconnect_steam(a.id)
    after = await service.profiles.user(a.id)
    assert {entry.app_id for entry in after.games} == {105600,548430}
    assert all(entry.minutes == 0 and not entry.imported for entry in after.games)


async def test_postgres_stores_unsigned_steam_app_ids_without_overflow(service, users, steam_library):
    user = await users(1)
    app_id = 2**32 - 1
    await steam_library(user.id, [{"appid": app_id, "name": "New Game", "playtime_forever": 60}])
    await service.discovery.set_current_game(user.id, app_id)
    stored = await service.profiles.user(user.id)
    assert service.discovery.current_game(stored) == app_id
    assert any(game.app_id == app_id and game.minutes == 60 for game in stored.games)


async def test_inflight_import_rejected_after_disconnect(service, users, steam_library):
    a = await users(1)
    snapshot = await steam_library(a.id, [{"appid": 730}])
    await service.steam.disconnect_steam(a.id)
    with pytest.raises(DomainError):
        await service.steam.save_public_steam(a.id, snapshot, expected_steam_id=snapshot.steam_id)


async def test_reaction_limit_applies(service, users):
    a, b = await users(1), await users(2)
    await service.discovery.feed(a.id)
    async with service.db.session.begin() as session:
        for _ in range(120):
            session.add(Event(actor_id=a.id, target_id=b.id, kind="skip", details={}))
    with pytest.raises(DomainError, match="Лимит"):
        await service.discovery.react(a.id, b.id, "like")
