from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import RLock

import pytest
from sqlalchemy import select

from app.domain.errors import DomainError
from app.domain.games import FORTNITE_GAME_ID
from app.persistence.models import (
    Block, GameAccount, GameStats, PartyLobby, PartyMember, PartyNotice, PartyOffer, PsnTitle, UserGame, XboxTitle,
)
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


def test_party_state_ranks_lobbies_for_viewer_outside_lobby_using_saved_mode_ranks(service, users):
    viewer, near, far, no_common_mode, no_rank = (users(310 + offset) for offset in range(5))
    game = FORTNITE_GAME_ID
    party = service.party
    near_id = party.create(near.id, game, 3, 2, "", True)
    far_id = party.create(far.id, game, 1, 1, "", True)
    different_id = party.create(no_common_mode.id, game, 1, 1, "", True)
    unknown_id = party.create(no_rank.id, game, 1, 1, "", True)
    with service.db.session.begin() as session:
        for user, mode, rank in ((viewer, "reload", "Gold II"), (near, "reload", "Gold III"),
                                 (far, "reload", "Diamond I"), (no_common_mode, "zero_build", "Gold II")):
            account = GameAccount(user_id=user.id, platform="epic", external_account_id=f"epic-{user.id}")
            session.add(GameStats(account=account, game_id=game, rank=None if user is viewer else rank,
                                  details={"ranks": {mode: {"rank": rank}}}))
    expected = [near_id, far_id, unknown_id, different_id]
    assert [lobby["id"] for lobby in party.state(viewer.id)["lobbies"]] == expected
    assert [lobby["id"] for lobby in party.state(viewer.id, game)["lobbies"]] == expected
    with service.db.session.begin() as session:
        session.add(Block(actor_id=near.id, target_id=viewer.id))
    assert [lobby["id"] for lobby in party.state(viewer.id)["lobbies"]] == expected[1:]


def test_party_expiry_reminder_and_extension_are_idempotent(service, users, monkeypatch):
    user, guest = users(301), users(302)
    now = datetime(2026, 12, 3, 12)
    monkeypatch.setattr("app.services.party_search.utcnow", lambda: now)
    party = service.party
    lobby = party.create(user.id, 730, 1, 2, "", True)
    assert party.create(user.id, 730, 1, 2, "", True) == lobby
    with pytest.raises(DomainError, match="уже состоишь"):
        party.create(user.id, 570, 1, 1, "", True)
    assert not party.manage(user.id, lobby, "extend")
    now += timedelta(minutes=55)
    party.tick()
    party.tick()
    assert party.state(user.id)["mine"]["can_extend"]
    assert [notice["kind"] for notice in party.notices(user.id)] == ["extend"]
    assert party.manage(user.id, lobby, "extend")
    assert not party.manage(user.id, lobby, "extend")
    assert not party.notices(user.id)
    assert not party.take_notice()
    assert party.state(user.id)["mine"]["expires_at"] == "2026-12-03T14:00:00+00:00"
    now = datetime(2026, 12, 3, 13, 55)
    party.tick()
    assert party.take_notice()["kind"] == "extend"
    assert not party.take_notice()
    offer = party.propose(guest.id, lobby, seats=1, consent=True)
    now += timedelta(minutes=5)
    assert not party.respond(user.id, offer, "accept")
    party.tick()
    with service.db.session() as session:
        assert session.get(PartyLobby, lobby) is None
        assert session.get(PartyMember, user.id) is None
        assert session.get(PartyOffer, offer) is None
    assert not party.state(user.id)["mine"]


def test_concurrent_joins_cannot_take_same_places(service, users):
    leader, a, b, viewer = (users(id) for id in range(401, 405))
    party = service.party
    lobby = party.create(leader.id, 730, 3, 2, "3/5", True)
    assert party.state(viewer.id, 570)["lobbies"] == []
    assert party.state(viewer.id, 730)["lobbies"][0]["used"] == 3
    first = party.propose(a.id, lobby, seats=2, consent=True)
    assert party.propose(a.id, lobby, seats=2, consent=True) == first
    second = party.propose(b.id, lobby, seats=2, consent=True)
    assert [notice["kind"] for notice in party.notices(leader.id)] == ["join", "join"]
    assert [offer["ranks"] for offer in party.state(leader.id)["incoming"]] == [[], []]
    with ThreadPoolExecutor(max_workers=2) as threads:
        futures = [
            threads.submit(PartyFinder(service.db, RLock()).respond, leader.id, offer, "accept")
            for offer in (first, second)
        ]
        assert sorted(future.result() for future in futures) == [False, True]
    state = party.state(leader.id)
    assert state["mine"]["used"] == state["mine"]["capacity"] == 5
    assert not state["incoming"]
    assert not party.state(viewer.id)["lobbies"]
    assert [notice["kind"] for notice in party.notices(leader.id)] == ["joined", "full"]
    winner = state["mine"]["members"][1]["id"]
    with pytest.raises(DomainError, match="недостаточно"):
        party.manage(winner, lobby, "resize", seats=3)
    assert party.manage(winner, lobby, "resize", seats=1)
    assert party.state(viewer.id)["lobbies"][0]["used"] == 4
    assert party.manage(leader.id, lobby, "kick", peer_id=winner)
    assert not party.state(winner)["mine"]
    assert party.state(viewer.id)["lobbies"][0]["used"] == 3


def test_merge_rechecks_every_member_and_transfers_leadership(service, users, monkeypatch):
    a, b, c, d, another, viewer = (users(id) for id in range(501, 507))
    now = datetime(2026, 12, 3, 12)
    monkeypatch.setattr("app.services.party_search.utcnow", lambda: now)
    party = service.party
    target = party.create(a.id, 730, 1, 2, "", True, username="leader_a")
    assert party.respond(a.id, party.propose(b.id, target, seats=1, consent=True, username="guest_b"), "accept")
    now += timedelta(minutes=10)
    source = party.create(c.id, 730, 1, 4, "", True, username="leader_c")
    assert party.respond(c.id, party.propose(d.id, source, seats=1, consent=True, discord="shared.d",
                                             share_discord=True), "accept")
    other = party.create(another.id, 730, 1, 3, "", True)
    with pytest.raises(DomainError, match="от 2 до 5"):
        party.propose(c.id, target, capacity=6, consent=True)
    first = party.propose(c.id, target, capacity=5, consent=True)
    extra = party.propose(c.id, other, capacity=4, consent=True)
    assert len(party.state(c.id)["outgoing"]) == 2
    assert party.state(viewer.id)["lobbies"][1]["members"][0]["contact"] is None
    with pytest.raises(DomainError, match="лидер"):
        party.respond(b.id, first, "accept")
    with service.db.session.begin() as session:
        session.add(Block(actor_id=b.id, target_id=d.id))
    assert not party.respond(a.id, first, "accept")
    assert not party.state(a.id)["incoming"]
    assert [offer["id"] for offer in party.state(c.id)["outgoing"]] == [extra]
    with service.db.session.begin() as session:
        session.delete(session.get(Block, (b.id, d.id)))
    second = party.propose(c.id, target, capacity=5, consent=True)
    assert party.manage(d.id, source, "resize", seats=2)
    assert not party.respond(a.id, second, "accept", expected=(2, 4, 5))
    assert party.respond(a.id, second, "accept", expected=(3, 5, 5))
    assert not party.respond(another.id, extra, "accept")
    mine = party.state(c.id)["mine"]
    assert (mine["id"], mine["leader_id"], mine["used"], mine["capacity"]) == (target, a.id, 5, 5)
    assert mine["expires_at"] == "2026-12-03T13:10:00+00:00"
    assert next(m["contact"]["discord"] for m in mine["members"] if m["id"] == d.id) == "shared.d"
    assert next(m["contact"]["telegram"]["url"] for m in mine["members"] if m["id"] == a.id) == "https://t.me/leader_a"
    assert party.manage(a.id, target, "leave")
    assert party.state(b.id)["mine"]["leader_id"] == b.id
    assert party.manage(b.id, target, "leave")
    assert party.state(c.id)["mine"]["leader_id"] == c.id
    assert party.manage(c.id, target, "leave")
    assert party.state(d.id)["mine"]["leader_id"] == d.id
    assert party.manage(d.id, target, "leave")
    assert party.state(d.id)["mine"] is None
    with service.db.session() as session:
        assert session.get(PartyLobby, target) is None
        assert session.get(PartyLobby, source) is None
        assert not session.scalars(select(PartyOffer)).all()


def test_offer_rejection_and_concurrent_merges_are_idempotent(service, users):
    a, b, c, guest = (users(id) for id in range(551, 555))
    party = service.party
    left = party.create(a.id, 730, 1, 2, "", True)
    right = party.create(b.id, 730, 1, 2, "", True)
    source = party.create(c.id, 730, 1, 2, "", True)
    join = party.propose(guest.id, left, seats=1, consent=True, discord="private.discord")
    assert party.respond(a.id, join, "reject")
    assert not party.respond(a.id, join, "reject")
    assert [notice["kind"] for notice in party.notices(guest.id)] == ["rejected"]
    another = party.propose(guest.id, right, seats=1, consent=True)
    assert party.respond(guest.id, another, "withdraw")
    assert not party.state(b.id)["incoming"]
    requests = [(a, party.propose(c.id, left, capacity=2, consent=True)),
                (b, party.propose(c.id, right, capacity=2, consent=True))]
    with ThreadPoolExecutor(max_workers=2) as threads:
        futures = [
            threads.submit(PartyFinder(service.db, RLock()).respond, leader.id, offer, "accept")
            for leader, offer in requests
        ]
        assert sorted(future.result() for future in futures) == [False, True]
    assert party.state(c.id)["mine"]["id"] in (left, right)
    with service.db.session() as session:
        assert session.get(PartyLobby, source) is None
        assert session.get(PartyMember, guest.id) is None
        assert not session.scalars(select(PartyOffer)).all()


def test_queued_contacts_are_resolved_only_for_current_members(service, users, monkeypatch):
    leader, guest = users(571), users(572)
    now = datetime(2026, 12, 3, 12)
    monkeypatch.setattr("app.services.party_search.utcnow", lambda: now)
    party = service.party
    lobby = party.create(leader.id, 730, 1, 3, "", True, username="host571")
    offer = party.propose(guest.id, lobby, seats=1, consent=True, username="guest572")
    assert party.respond(leader.id, offer, "accept")
    joined = party.take_notice()
    assert joined["kind"] == "joined" and joined["contacts"][0]["user_id"] == guest.id
    with service.db.session() as session:
        assert session.get(PartyNotice, joined["id"]).contact_ids == []
    party.retry_notice(joined["id"], 15, [guest.id])
    assert party.manage(guest.id, lobby, "leave")
    accepted = party.take_notice()
    assert accepted["kind"] == "accepted" and not accepted["contacts"]
    assert party.take_notice()["kind"] == "left"
    now += timedelta(seconds=15)
    retried = party.take_notice()
    assert retried["id"] == joined["id"] and not retried["contacts"]
    assert not party.take_notice()
