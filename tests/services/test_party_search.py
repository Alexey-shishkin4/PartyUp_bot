from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import RLock

import pytest
from sqlalchemy import func, select

from app.domain.errors import DomainError
from app.persistence.models import Block, GameAccount, PartyNotice, PartyPair, PartySearch, PsnTitle, UserGame, XboxTitle
from app.services.party_search import PartyFinder


def test_party_preview_uses_playtime_from_linked_consoles_only(service, users):
    user = users(299, game_ids=[730])
    with service.db.session.begin() as session:
        session.get(UserGame, (user.id, 730)).reported_hours = 300
        psn = GameAccount(user_id=user.id, platform="psn", external_account_id="23")
        xbox = GameAccount(user_id=user.id, platform="xbox", external_account_id="45")
        session.add_all([psn, xbox])
        session.flush()
        session.add_all([
            PsnTitle(account_id=psn.id, title_id="TEST1", name="Fortnite", playtime_seconds=7384),
            XboxTitle(account_id=xbox.id, title_id=42, name="APEX LEGENDS", platforms=["XboxOne"], minutes=91),
        ])
    games = {game["name"]: game["stats"] for game in service.party.games(user.id)}
    assert games["Fortnite"]["minutes"] == 123
    assert games["Apex Legends"]["minutes"] == 91
    assert games["Counter-Strike 2"] is None


def test_party_expiry_reminder_and_extension_are_idempotent(service, users, monkeypatch):
    user = users(301)
    now = datetime(2026, 12, 3, 12)
    monkeypatch.setattr("app.services.party_search.utcnow", lambda: now)
    party = service.party
    search_id = party.start(user.id, 730, [1, 2], "", True)
    with pytest.raises(DomainError, match="уже идёт"):
        party.start(user.id, 570, [1], "", True)
    with pytest.raises(DomainError, match="пять минут"):
        party.finish_or_extend(user.id, search_id, extend=True)
    now += timedelta(minutes=55)
    party.tick()
    party.tick()
    first = party.state(user.id)
    assert first["searches"][0]["can_extend"]
    assert [notice["kind"] for notice in party.notices(user.id)] == ["extend"]
    party.finish_or_extend(user.id, search_id, extend=True)
    assert not party.notices(user.id)
    assert not party.take_notice()
    assert party.state(user.id)["searches"][0]["expires_at"] == "2026-12-03T14:00:00+00:00"
    now = datetime(2026, 12, 3, 13, 55)
    party.tick()
    assert party.take_notice()["kind"] == "extend"
    assert not party.take_notice()
    now += timedelta(minutes=5)
    party.tick()
    assert not party.state(user.id)["searches"]
    with service.db.session() as session:
        assert session.get(PartySearch, search_id) is None
    assert party.start(user.id, 570, [4], "", True) != search_id


def test_party_matches_only_game_and_blocks_even_with_concurrent_start(service, users):
    first, second = users(401, age=20), users(402, age=55)
    blocked, other_game = users(403), users(404)
    service.party.start(blocked.id, 730, [1], "", True)
    service.party.start(other_game.id, 570, [1], "", True)
    with service.db.session.begin() as session:
        session.add_all([Block(actor_id=blocked.id, target_id=first.id), Block(actor_id=second.id, target_id=blocked.id)])
    with ThreadPoolExecutor(max_workers=2) as threads:
        a = threads.submit(PartyFinder(service.db, RLock()).start, first.id, 730, [1], "", True)
        b = threads.submit(PartyFinder(service.db, RLock()).start, second.id, 730, [4], "", True)
        a.result()
        b.result()
    state = service.party.state(first.id)["searches"][0]
    assert [match["player_id"] for match in state["matches"]] == [second.id]
    assert not service.party.state(blocked.id)["searches"][0]["matches"]
    with service.db.session.begin() as session:
        assert session.scalar(select(func.count()).select_from(PartyPair)) == 1
        assert session.scalar(select(func.count()).select_from(PartyNotice)) == 2
        session.add(Block(actor_id=first.id, target_id=second.id))
    with pytest.raises(DomainError, match="недоступен"):
        service.party.choose(first.id, state["matches"][0]["id"])
    assert not service.party.state(first.id)["searches"][0]["matches"]
    assert not service.party.take_notice()
