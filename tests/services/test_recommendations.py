from datetime import datetime, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.domain.matching import compatible, schedule_slots, score
from app.domain.profiles import ProfileInput
from app.persistence.models import Block, Event


@pytest.mark.parametrize("values", [
    {"age": 17}, {"age_min": 30, "age_max": 20}, {"timezone": "Mars/Olympus"},
    {"start_hour": 10, "end_hour": 10}, {"game_ids": []}, {"name": "  "},
])
def test_invalid_profiles_rejected(values):
    base = {"name": "Alex", "age": 25, "game_ids": [105600]}
    base.update(values)
    with pytest.raises(ValidationError):
        ProfileInput(**base)


async def test_shared_games_outweigh_timezone_only(service, users):
    actor = await users(1)
    common = await users(2, game_ids=[105600, 548430], timezone="America/New_York")
    different = await users(3, game_ids=[730, 570])
    assert score(actor, common)["score"] > score(actor, different)["score"]


async def test_new_games_content_fallback(service, users):
    a = await users(1, game_ids=[3241660])
    b = await users(2, game_ids=[3241660])
    result = score(a, b)
    assert result["components"]["main_game"] > 0
    assert result["common_games"] == ["R.E.P.O."]


async def test_timezone_and_overnight_are_real_utc_intervals(service, users):
    now = datetime(2026, 11, 17, tzinfo=timezone.utc)
    a = await users(1, timezone="Asia/Novosibirsk", start_hour=22, end_hour=2)
    b = await users(2, timezone="Europe/Moscow", start_hour=18, end_hour=22)
    assert schedule_slots(a, now) == schedule_slots(b, now)
    assert score(a, b, now)["components"]["time"] == 1


async def test_dst_applied_per_date(users):
    berlin = await users(1, timezone="Europe/Berlin", start_hour=19, end_hour=23)
    utc = await users(2, timezone="UTC", start_hour=18, end_hour=22)
    winter = datetime(2026, 11, 17, tzinfo=timezone.utc)
    summer = datetime(2026, 6, 17, tzinfo=timezone.utc)
    assert schedule_slots(berlin, winter) == schedule_slots(utc, winter)
    assert schedule_slots(berlin, summer) != schedule_slots(utc, summer)


async def test_mutual_filters_and_single_purpose_field(users):
    a = await users(1, gender="male", looking_for="female", age_min=20, age_max=30, purpose="romance")
    b = await users(2, gender="female", looking_for="male", age_min=18, age_max=23, purpose="both")
    assert not compatible(a, b)  # b rejects a's age.
    b.age_max = 30
    assert compatible(a, b)
    b.purpose = "friends"
    assert not compatible(a, b)


async def test_empty_library_does_not_match_by_unused_purchases(service, users):
    a, b = await users(1), await users(2)
    for entry in a.games:
        entry.selected = False
        entry.minutes = 0
    result = score(a, b)
    assert result["components"]["games"] == 0
    assert result["components"]["genres"] == 0


async def test_feed_prioritizes_mutual_dota_playtime_and_concentration(service, users, steam_library):
    actor, dedicated, broad, new_player, manual = [
        await users(telegram, game_ids=[570]) for telegram in range(1, 6)
    ]

    async def import_hours(user, games):
        await steam_library(user.id, [{"appid": app_id, "playtime_forever": hours * 60}
                                       for app_id, hours in games.items()])

    await import_hours(actor, {570: 1500, 730: 0})
    await import_hours(dedicated, {570: 1200, 730: 30})
    await import_hours(broad, {570: 1500, 730: 4500})
    await import_hours(new_player, {570: 2})

    rows = await service.discovery.feed(actor.id)
    assert rows[0]["profile"]["id"] == dedicated.id
    by_id = {row["profile"]["id"]: row for row in rows}
    assert by_id[dedicated.id]["score"] > by_id[manual.id]["score"] > by_id[new_player.id]["score"]
    assert by_id[dedicated.id]["score"] > by_id[broad.id]["score"]
    assert by_id[broad.id]["common_games"] == ["Dota 2"]
    assert by_id[broad.id]["components"]["other_games"] == 0


async def test_secondary_shared_game_contributes_with_both_players_hours(service, users, steam_library):
    a, b = await users(1, game_ids=[570]), await users(2, game_ids=[570])
    for user, hours in ((a, 200), (b, 100)):
        await steam_library(user.id, [
            {"appid": 570, "playtime_forever": 600 * 60}, {"appid": 730, "playtime_forever": hours * 60},
        ])
    result = score(await service.profiles.user(a.id), await service.profiles.user(b.id))
    assert result["common_games"] == ["Dota 2", "Counter-Strike 2"]
    assert 0 < result["components"]["other_games"] < result["components"]["main_game"]


async def test_feed_compact_scores_match_full_profiles(service, users, steam_library):
    actor = await users(1, game_ids=[570, 730], timezone="Asia/Novosibirsk", start_hour=22, end_hour=2)
    peer = await users(2, game_ids=[730, 105600], timezone="Europe/Moscow", start_hour=18, end_hour=22)
    await steam_library(actor.id, [{"appid": 105600, "playtime_forever": 20 * 60},
                                  {"appid": 730, "playtime_2weeks": 90}])
    await steam_library(peer.id, [{"appid": 730, "playtime_forever": 45 * 60}])
    now = datetime.now(timezone.utc)
    expected = score(await service.profiles.user(actor.id), await service.profiles.user(peer.id), now)
    row, = await service.discovery.feed(actor.id, record_impressions=False)
    assert {key: row[key] for key in expected} == expected


async def test_feed_rechecks_block_after_candidate_read_and_refills(service, users, monkeypatch):
    actor = await users(1, game_ids=[570])
    blocked = await users(2, game_ids=[570])
    fallback = await users(3, game_ids=[730])
    read_libraries = service.discovery._feed_libraries

    async def libraries_with_concurrent_block(session, user_ids):
        libraries = await read_libraries(session, user_ids)
        async with service.db.session.begin() as writer:
            writer.add(Block(actor_id=blocked.id, target_id=actor.id))
        return libraries

    monkeypatch.setattr(service.discovery, "_feed_libraries", libraries_with_concurrent_block)
    row, = await service.discovery.feed(actor.id, limit=1)
    assert row["profile"]["id"] == fallback.id
    async with service.db.session() as session:
        impressions = await session.scalars(select(Event.target_id).where(Event.actor_id == actor.id))
        assert list(impressions) == [fallback.id]
