from asyncio import Event, create_task, gather, wait_for
from datetime import datetime, timedelta

import pytest
from sqlalchemy import event, select

from app.domain.errors import DomainError
from app.domain.games import FORTNITE_GAME_ID
from app.persistence.models import (
    Block, GameAccount, GameStats, PartyLobby, PartyMember, PartyNotice, PartyOffer, PsnTitle, User, UserGame, XboxTitle,
)
from app.services.party_search import PartyFinder
from app.persistence.transactions import lock_key


async def test_party_preview_uses_playtime_from_linked_consoles_only(service, users):
    user = await users(299, game_ids=[730])
    async with service.db.session.begin() as session:
        (await session.get(UserGame, (user.id, 730))).reported_hours = 300
        psn = GameAccount(user_id=user.id, platform="psn", external_account_id="23")
        xbox = GameAccount(user_id=user.id, platform="xbox", external_account_id="45")
        session.add_all([psn, xbox])
        await session.flush()
        session.add_all([
            PsnTitle(account_id=psn.id, title_id="TEST1", name="Fortnite", playtime_seconds=7384),
            XboxTitle(account_id=xbox.id, title_id=42, name="APEX LEGENDS", platforms=["XboxOne"], minutes=91),
        ])
    games = {game["name"]: game["stats"] for game in await service.party.games(user.id)}
    assert games["Fortnite"]["minutes"] == 123
    assert games["Apex Legends"]["minutes"] == 91
    assert games["Counter-Strike 2"] is None


async def test_party_state_ranks_lobbies_for_viewer_outside_lobby_using_saved_mode_ranks(service, users):
    viewer, near, far, no_common_mode, no_rank = [await users(310 + offset) for offset in range(5)]
    game = FORTNITE_GAME_ID
    party = service.party
    near_id = await party.create(near.id, game, 3, 2, "", True)
    far_id = await party.create(far.id, game, 1, 1, "", True)
    different_id = await party.create(no_common_mode.id, game, 1, 1, "", True)
    unknown_id = await party.create(no_rank.id, game, 1, 1, "", True)
    async with service.db.session.begin() as session:
        for user, mode, rank in ((viewer, "reload", "Gold II"), (near, "reload", "Gold III"),
                                 (far, "reload", "Diamond I"), (no_common_mode, "zero_build", "Gold II")):
            account = GameAccount(user_id=user.id, platform="epic", external_account_id=f"epic-{user.id}")
            session.add(GameStats(account=account, game_id=game, rank=None if user is viewer else rank,
                                  details={"ranks": {mode: {"rank": rank}}}))
    expected = [near_id, far_id, unknown_id, different_id]
    assert [lobby["id"] for lobby in (await party.state(viewer.id))["lobbies"]] == expected
    assert [lobby["id"] for lobby in (await party.state(viewer.id, game))["lobbies"]] == expected
    async with service.db.session.begin() as session:
        session.add(Block(actor_id=near.id, target_id=viewer.id))
    assert [lobby["id"] for lobby in (await party.state(viewer.id))["lobbies"]] == expected[1:]


async def test_party_pages_keep_global_rank_order_and_ties(service, users):
    viewer, nearest, far, *others = [await users(i) for i in range(610, 636)]
    party = service.party
    closest = await party.create(nearest.id, 730, 1, 1, "", True)
    distant = await party.create(far.id, 730, 1, 1, "", True)
    unknown = [await party.create(host.id, 730, 1, 1, "", True) for host in others]
    async with service.db.session.begin() as session:
        for user, level in ((viewer, 8), (nearest, 8), (far, 2)):
            linked = GameAccount(user_id=user.id, platform="faceit", external_account_id=str(user.id))
            session.add(linked)
            await session.flush()
            session.add(GameStats(account_id=linked.id, game_id=730, rank=f"FACEIT {level}", source="faceit"))
    expected = [closest, distant, *reversed(unknown)]
    first = await party.state(viewer.id)
    last = await party.state(viewer.id, 730, page=1)
    assert first["pagination"] == {"page": 0, "size": 20, "total": len(expected), "has_next": True}
    assert [room["id"] for room in first["lobbies"] + last["lobbies"]] == expected
    bot_page = await party.state(viewer.id, 730, page=1, size=8, include_offers=False)
    assert [room["id"] for room in bot_page["lobbies"]] == expected[8:16]
    assert (await party.state(viewer.id, page=999))["pagination"]["page"] == 1


async def test_public_page_and_target_reads_enforce_lobby_privacy(service, users):
    viewer, partner, blocked, banned, expired, full, visible = [await users(i) for i in range(640, 647)]
    party = service.party
    own = await party.create(viewer.id, 730, 1, 2, "", True)
    assert await party.respond(viewer.id, await party.propose(partner.id, own, seats=1, consent=True), "accept")
    hidden = {
        host.id: await party.create(host.id, 730, 1, 1, "", True)
        for host in (blocked, banned, expired, full)
    }
    allowed = await party.create(visible.id, 730, 1, 1, "", True)
    filler = await users(647)
    assert await party.respond(full.id, await party.propose(filler.id, hidden[full.id], seats=1, consent=True), "accept")
    async with service.db.session.begin() as session:
        session.add(Block(actor_id=blocked.id, target_id=partner.id))
        (await session.get(User, banned.id)).banned = True
        (await session.get(PartyLobby, hidden[expired.id])).expires_at = datetime(2000, 1, 1)
    state = await party.state(viewer.id)
    assert state["pagination"]["total"] == 1
    assert [room["id"] for room in state["lobbies"]] == [allowed]
    assert state["lobbies"][0]["members"][0]["contact"] is None
    for host_id, room_id in hidden.items():
        assert (await party.lobby_details(viewer.id, room_id))[1] is None
        assert not await party.can_view_photo(viewer.id, room_id, host_id)
    assert await party.can_view_photo(viewer.id, allowed, visible.id)
    async with service.db.session.begin() as session:
        session.add(Block(actor_id=partner.id, target_id=viewer.id))
    own_card, _ = await party.lobby_details(viewer.id, own)
    assert [member["contact"] for member in own_card["members"]] == [None, None]
    assert not await party.can_view_photo(viewer.id, own, partner.id)


async def test_public_page_keeps_snapshot_when_lobby_fills_during_load(service, users, monkeypatch):
    leader, guest, viewer = [await users(i) for i in range(650, 653)]
    party = service.party
    lobby = await party.create(leader.id, 730, 1, 1, "", True)
    offer = await party.propose(guest.id, lobby, seats=1, consent=True)
    cards = party.room_cards
    chosen, resume = Event(), Event()

    async def delayed_cards(*args):
        chosen.set()
        await resume.wait()
        return await cards(*args)

    monkeypatch.setattr(party, "room_cards", delayed_cards)
    read = create_task(party.state(viewer.id))
    try:
        await wait_for(chosen.wait(), timeout=5)
        assert await PartyFinder(service.db).respond(leader.id, offer, "accept")
    finally:
        resume.set()
        snapshot = await wait_for(read, timeout=5)
    assert snapshot["pagination"]["total"] == 1
    assert snapshot["lobbies"][0]["used"] == 1
    assert [member["id"] for member in snapshot["lobbies"][0]["members"]] == [leader.id]
    assert (await party.state(viewer.id))["lobbies"] == []


async def test_offer_reads_batch_eligibility_independently_of_public_list(service, users, monkeypatch):
    leader, *applicants = [await users(i) for i in range(660, 667)]
    party = service.party
    ident = await party.create(leader.id, 730, 1, 2, "", True)
    await party.propose(applicants[0].id, ident, seats=1, consent=True)
    engine = service.db.engine.sync_engine
    queries = []

    def count(conn, cursor, statement, params, context, many):
        queries.append(statement)

    async def counted():
        queries.clear()
        event.listen(engine, "before_cursor_execute", count)
        try:
            data = await party.offers(leader.id)
            return data["incoming"], len(queries)
        finally:
            event.remove(engine, "before_cursor_execute", count)

    async def fail(*args):
        pytest.fail("The offers endpoint must not read public lobbies")

    monkeypatch.setattr(party, "public_page", fail)
    first, query_count = await counted()
    for applicant in applicants[1:]:
        await party.propose(applicant.id, ident, seats=1, consent=True)
    all_offers, same_count = await counted()
    assert len(first) == 1 and len(all_offers) == len(applicants)
    assert query_count == same_count


async def test_offer_limits_are_shared_by_concurrent_requests_and_survive_withdrawal(service, users, monkeypatch):
    sender, *hosts = [await users(i) for i in range(670, 678)]
    party = service.party
    now = datetime(2026, 12, 3, 12)
    monkeypatch.setattr("app.services.party_search.utcnow", lambda: now)
    rooms = [await party.create(host.id, 730, 1, 1, "", True) for host in hosts]
    outcomes = await gather(*(PartyFinder(service.db).propose(sender.id, room, seats=1, consent=True)
                              for room in rooms), return_exceptions=True)
    successful = {room: ident for room, ident in zip(rooms, outcomes, strict=True) if isinstance(ident, int)}
    rejected = [room for room in rooms if room not in successful]
    assert len(successful) == 5
    assert all(isinstance(outcome, DomainError) and "За минуту" in str(outcome)
               for outcome in outcomes if not isinstance(outcome, int))
    duplicate, first = next(iter(successful.items()))
    assert await PartyFinder(service.db).propose(sender.id, duplicate, seats=1, consent=True) == first

    now += timedelta(seconds=60)
    with pytest.raises(DomainError, match="5 активных заявок"):
        await party.propose(sender.id, rejected[0], seats=1, consent=True)
    assert await party.respond(sender.id, first, "withdraw")
    for _ in range(5):
        created = await party.propose(sender.id, rejected[0], seats=1, consent=True)
        assert await party.respond(sender.id, created, "withdraw")
    with pytest.raises(DomainError, match="За минуту"):
        await PartyFinder(service.db).propose(sender.id, rejected[1], seats=1, consent=True)
    now += timedelta(seconds=60)
    assert await party.propose(sender.id, rejected[1], seats=1, consent=True)


async def test_party_tick_only_locks_lobbies_with_invalid_offers_and_throttles_sweep(service, users, monkeypatch):
    leader_a, leader_b, sender_a, sender_b = [await users(i) for i in range(680, 684)]
    party = service.party
    clock = 100.0
    monkeypatch.setattr("app.services.party_search.monotonic", lambda: clock)
    a = await party.create(leader_a.id, 730, 1, 1, "", True)
    b = await party.create(leader_b.id, 730, 1, 1, "", True)
    keep = await party.propose(sender_a.id, a, seats=1, consent=True)
    stale = await party.propose(sender_b.id, b, seats=1, consent=True)
    tick_lobby = party.tick_lobby
    processed = []

    async def record(lobby_id):
        processed.append(lobby_id)
        await tick_lobby(lobby_id)

    monkeypatch.setattr(party, "tick_lobby", record)
    await party.tick()
    assert processed == []
    async with service.db.session.begin() as session:
        session.add(Block(actor_id=leader_b.id, target_id=sender_b.id))
    await party.tick()
    assert processed == []
    clock += 10
    await party.tick()
    assert processed == [b]
    async with service.db.session() as session:
        assert await session.get(PartyOffer, keep) is not None
        assert await session.get(PartyOffer, stale) is None


async def test_party_tick_rechecks_an_offer_that_becomes_valid_before_write(service, users, monkeypatch):
    leader, sender = [await users(i) for i in range(685, 687)]
    party = service.party
    target = await party.create(leader.id, 730, 1, 1, "", True)
    offer = await party.propose(sender.id, target, seats=1, consent=True)
    async with service.db.session.begin() as session:
        session.add(Block(actor_id=leader.id, target_id=sender.id))
    tick_lobby = party.tick_lobby
    processed = []

    async def restore_before_write(lobby_id):
        processed.append(lobby_id)
        async with service.db.session.begin() as session:
            await session.delete(await session.get(Block, (leader.id, sender.id)))
        await tick_lobby(lobby_id)

    monkeypatch.setattr(party, "tick_lobby", restore_before_write)
    await party.tick()
    assert processed == [target]
    async with service.db.session() as session:
        assert await session.get(PartyOffer, offer) is not None


async def test_party_expiry_reminder_and_extension_are_idempotent(service, users, monkeypatch):
    user, guest = await users(301), await users(302)
    now = datetime(2026, 12, 3, 12)
    monkeypatch.setattr("app.services.party_search.utcnow", lambda: now)
    party = service.party
    lobby = await party.create(user.id, 730, 1, 2, "", True)
    assert await party.create(user.id, 730, 1, 2, "", True) == lobby
    with pytest.raises(DomainError, match="уже состоишь"):
        await party.create(user.id, 570, 1, 1, "", True)
    assert not await party.manage(user.id, lobby, "extend")
    now += timedelta(minutes=55)
    await party.tick()
    await party.tick()
    assert (await party.state(user.id))["mine"]["can_extend"]
    assert [notice["kind"] for notice in await party.notices(user.id)] == ["extend"]
    assert await party.manage(user.id, lobby, "extend")
    assert not await party.manage(user.id, lobby, "extend")
    assert not await party.notices(user.id)
    assert not await party.take_notice()
    assert (await party.state(user.id))["mine"]["expires_at"] == "2026-12-03T14:00:00+00:00"
    now = datetime(2026, 12, 3, 13, 55)
    await party.tick()
    assert (await party.take_notice())["kind"] == "extend"
    assert not await party.take_notice()
    offer = await party.propose(guest.id, lobby, seats=1, consent=True)
    now += timedelta(minutes=5)
    assert not await party.respond(user.id, offer, "accept")
    await party.tick()
    async with service.db.session() as session:
        assert await session.get(PartyLobby, lobby) is None
        assert await session.get(PartyMember, user.id) is None
        assert await session.get(PartyOffer, offer) is None
    assert not (await party.state(user.id))["mine"]


async def test_concurrent_joins_cannot_take_same_places(service, users):
    leader, a, b, viewer = [await users(id) for id in range(401, 405)]
    party = service.party
    lobby = await party.create(leader.id, 730, 3, 2, "3/5", True)
    assert (await party.state(viewer.id, 570))["lobbies"] == []
    assert (await party.state(viewer.id, 730))["lobbies"][0]["used"] == 3
    first = await party.propose(a.id, lobby, seats=2, consent=True)
    assert await party.propose(a.id, lobby, seats=2, consent=True) == first
    second = await party.propose(b.id, lobby, seats=2, consent=True)
    assert [notice["kind"] for notice in await party.notices(leader.id)] == ["join", "join"]
    assert [offer["ranks"] for offer in (await party.state(leader.id))["incoming"]] == [[], []]
    results = await gather(*(PartyFinder(service.db).respond(leader.id, offer, "accept") for offer in (first, second)))
    assert sorted(results) == [False, True]
    state = await party.state(leader.id)
    assert state["mine"]["used"] == state["mine"]["capacity"] == 5
    assert not state["incoming"]
    assert not (await party.state(viewer.id))["lobbies"]
    assert [notice["kind"] for notice in await party.notices(leader.id)] == ["joined", "full"]
    winner = state["mine"]["members"][1]["id"]
    with pytest.raises(DomainError, match="недостаточно"):
        await party.manage(winner, lobby, "resize", seats=3)
    assert await party.manage(winner, lobby, "resize", seats=1)
    assert (await party.state(viewer.id))["lobbies"][0]["used"] == 4
    assert await party.manage(leader.id, lobby, "kick", peer_id=winner)
    assert not (await party.state(winner))["mine"]
    assert (await party.state(viewer.id))["lobbies"][0]["used"] == 3


async def test_merge_rechecks_every_member_and_transfers_leadership(service, users, monkeypatch):
    a, b, c, d, another, viewer = [await users(id) for id in range(501, 507)]
    now = datetime(2026, 12, 3, 12)
    monkeypatch.setattr("app.services.party_search.utcnow", lambda: now)
    party = service.party
    target = await party.create(a.id, 730, 1, 2, "", True, username="leader_a")
    assert await party.respond(a.id, await party.propose(b.id, target, seats=1, consent=True, username="guest_b"), "accept")
    now += timedelta(minutes=10)
    source = await party.create(c.id, 730, 1, 4, "", True, username="leader_c")
    assert await party.respond(c.id, await party.propose(d.id, source, seats=1, consent=True), "accept")
    other = await party.create(another.id, 730, 1, 3, "", True)
    with pytest.raises(DomainError, match="от 2 до 5"):
        await party.propose(c.id, target, capacity=6, consent=True)
    first = await party.propose(c.id, target, capacity=5, consent=True)
    extra = await party.propose(c.id, other, capacity=4, consent=True)
    assert len((await party.state(c.id))["outgoing"]) == 2
    assert (await party.state(viewer.id))["lobbies"][1]["members"][0]["contact"] is None
    with pytest.raises(DomainError, match="лидер"):
        await party.respond(b.id, first, "accept")
    async with service.db.session.begin() as session:
        session.add(Block(actor_id=b.id, target_id=d.id))
    assert not await party.respond(a.id, first, "accept")
    assert not (await party.state(a.id))["incoming"]
    assert [offer["id"] for offer in (await party.state(c.id))["outgoing"]] == [extra]
    async with service.db.session.begin() as session:
        await session.delete(await session.get(Block, (b.id, d.id)))
    second = await party.propose(c.id, target, capacity=5, consent=True)
    assert await party.manage(d.id, source, "resize", seats=2)
    assert not await party.respond(a.id, second, "accept", expected=(2, 4, 5))
    assert await party.respond(a.id, second, "accept", expected=(3, 5, 5))
    assert not await party.respond(another.id, extra, "accept")
    mine = (await party.state(c.id))["mine"]
    assert (mine["id"], mine["leader_id"], mine["used"], mine["capacity"]) == (target, a.id, 5, 5)
    assert mine["expires_at"] == "2026-12-03T13:10:00+00:00"
    assert next(m["contact"]["discord"] for m in mine["members"] if m["id"] == d.id) is None
    assert next(m["contact"]["telegram"]["url"] for m in mine["members"] if m["id"] == a.id) == "https://t.me/leader_a"
    assert await party.manage(a.id, target, "leave")
    assert (await party.state(b.id))["mine"]["leader_id"] == b.id
    assert await party.manage(b.id, target, "leave")
    assert (await party.state(c.id))["mine"]["leader_id"] == c.id
    assert await party.manage(c.id, target, "leave")
    assert (await party.state(d.id))["mine"]["leader_id"] == d.id
    assert await party.manage(d.id, target, "leave")
    assert (await party.state(d.id))["mine"] is None
    async with service.db.session() as session:
        assert await session.get(PartyLobby, target) is None
        assert await session.get(PartyLobby, source) is None
        assert not (await session.scalars(select(PartyOffer))).all()


async def test_offer_rejection_and_concurrent_merges_are_idempotent(service, users):
    a, b, c, guest = [await users(id) for id in range(551, 555)]
    party = service.party
    left = await party.create(a.id, 730, 1, 2, "", True)
    right = await party.create(b.id, 730, 1, 2, "", True)
    source = await party.create(c.id, 730, 1, 2, "", True)
    join = await party.propose(guest.id, left, seats=1, consent=True)
    assert await party.respond(a.id, join, "reject")
    assert not await party.respond(a.id, join, "reject")
    assert [notice["kind"] for notice in await party.notices(guest.id)] == ["rejected"]
    another = await party.propose(guest.id, right, seats=1, consent=True)
    assert await party.respond(guest.id, another, "withdraw")
    assert not (await party.state(b.id))["incoming"]
    requests = [(a, await party.propose(c.id, left, capacity=2, consent=True)),
                (b, await party.propose(c.id, right, capacity=2, consent=True))]
    results = await gather(*(
        PartyFinder(service.db).respond(leader.id, offer, "accept") for leader, offer in requests
    ))
    assert sorted(results) == [False, True]
    assert (await party.state(c.id))["mine"]["id"] in (left, right)
    async with service.db.session() as session:
        assert await session.get(PartyLobby, source) is None
        assert await session.get(PartyMember, guest.id) is None
        assert not (await session.scalars(select(PartyOffer))).all()


async def test_two_workers_claim_one_lobby_notice(service, users):
    leader, guest = await users(7401), await users(7402)
    lobby = await service.party.create(leader.id, 730, 1, 1, "", True)
    await service.party.propose(guest.id, lobby, seats=1, consent=True)
    claims = await gather(PartyFinder(service.db).take_notice(), service.party.take_notice())
    assert [notice["kind"] for notice in claims if notice] == ["join"]


async def test_unrelated_lobbies_do_not_wait_for_each_other(service, users):
    a, b = await users(7403), await users(7404)
    party = service.party
    left = await party.create(a.id, 730, 1, 2, "", True)
    right = await party.create(b.id, 730, 1, 2, "", True)
    async with service.db.session.begin() as session:
        await lock_key(session, "party-lobby", left)
        assert await wait_for(PartyFinder(service.db).manage(b.id, right, "resize", seats=2), timeout=3)


async def test_queued_contacts_are_resolved_only_for_current_members(service, users, monkeypatch):
    leader, guest = await users(571), await users(572)
    now = datetime(2026, 12, 3, 12)
    monkeypatch.setattr("app.services.party_search.utcnow", lambda: now)
    party = service.party
    lobby = await party.create(leader.id, 730, 1, 3, "", True, username="host571")
    offer = await party.propose(guest.id, lobby, seats=1, consent=True, username="guest572")
    assert await party.respond(leader.id, offer, "accept")
    joined = await party.take_notice()
    assert joined["kind"] == "joined" and joined["contacts"][0]["user_id"] == guest.id
    async with service.db.session() as session:
        assert (await session.get(PartyNotice, joined["id"])).contact_ids == []
    await party.retry_notice(joined["id"], 15, [guest.id])
    assert await party.manage(guest.id, lobby, "leave")
    accepted = await party.take_notice()
    assert accepted["kind"] == "accepted" and not accepted["contacts"]
    assert (await party.take_notice())["kind"] == "left"
    now += timedelta(seconds=15)
    retried = await party.take_notice()
    assert retried["id"] == joined["id"] and not retried["contacts"]
    assert not await party.take_notice()
