from sqlalchemy import BigInteger, Integer, Text, and_, case, func, literal, null, or_, select, true, union_all
from sqlalchemy.dialects.postgresql import ARRAY, aggregate_order_by

from app.domain.ranks import MODE_RANK_GAMES
from app.persistence.models import Block, GameAccount, GameStats, PartyLobby, PartyMember, User


def public_rooms(user_id, own_id, now, game_id=None, *, lobby_id=None):
    """Public room IDs and games, before rank comparison or card hydration."""
    audience = select(literal(user_id).label("user_id"))
    if own_id is not None:
        audience = audience.union_all(select(PartyMember.user_id).where(PartyMember.lobby_id == own_id))
    audience = audience.cte("party_audience")
    blocked = union_all(
        select(Block.target_id.label("peer")).where(Block.actor_id.in_(select(audience.c.user_id))),
        select(Block.actor_id.label("peer")).where(Block.target_id.in_(select(audience.c.user_id))),
    ).subquery()
    # A peer has at most one membership. Resolve blocked lobby IDs once for this audience.
    blocked_rooms = select(PartyMember.lobby_id).join(blocked, blocked.c.peer == PartyMember.user_id)
    query = (
        select(PartyLobby.id, PartyLobby.game_id, PartyLobby.leader_id)
        .join(PartyMember, PartyMember.lobby_id == PartyLobby.id)
        .where(PartyLobby.expires_at > now, PartyLobby.leader_id.is_not(None), PartyLobby.id.not_in(blocked_rooms))
        .group_by(PartyLobby.id)
        .having(func.sum(PartyMember.seats) < PartyLobby.capacity,
                func.bool_or(PartyMember.user_id == PartyLobby.leader_id))
    )
    if own_id is not None:
        query = query.where(PartyLobby.id != own_id)
    if game_id is not None:
        query = query.where(PartyLobby.game_id == game_id)
    if lobby_id is not None:
        query = query.where(PartyLobby.id == lobby_id)
    eligible = query.subquery()
    return select(eligible.c.id, eligible.c.game_id).join(User, User.id == eligible.c.leader_id).where(
        User.banned.is_(False),
    )


def public_room_page(rooms, page, size):
    """Count once and read a clamped page from the same eligible room IDs."""
    total = select(func.count().label("total")).select_from(rooms).subquery()
    last_page = func.greatest(0, (total.c.total - 1) // size)
    offset = func.least(literal(page, BigInteger()), last_page) * size
    page_rows = select(rooms.c.id).order_by(rooms.c.id.desc()).limit(size).offset(offset).correlate(total).lateral()
    return select(page_rows.c.id, total.c.total).select_from(total.outerjoin(page_rows, true())).order_by(
        page_rows.c.id.desc(),
    )


def rank_rows():
    modes = case((GameStats.game_id.in_(MODE_RANK_GAMES), GameStats.details["ranks"]), else_=null())
    return select(
        GameAccount.user_id, GameStats.game_id, GameStats.rank, GameStats.scope, modes.label("modes"),
        GameStats.checked_at, GameStats.id.label("stat_id"),
    ).join_from(GameAccount, GameStats, GameStats.account_id == GameAccount.id).where(
        or_(GameStats.rank.is_not(None), modes.is_not(None)),
    )


def room_rank_rows(rooms, viewer):
    modes = GameStats.details["ranks"]
    comparable = [(GameStats.game_id.in_(viewer.keys() - set(MODE_RANK_GAMES))) & GameStats.rank.is_not(None)]
    for game in viewer.keys() & set(MODE_RANK_GAMES):
        comparable.append(and_(GameStats.game_id == game, func.jsonb_typeof(modes) == "object",
                               modes.has_any(literal(list(viewer[game]), ARRAY(Text)))))
    return (rank_rows().add_columns(rooms.c.id.label("room_id"))
            .join(PartyMember, PartyMember.user_id == GameAccount.user_id)
            .join(rooms, (rooms.c.id == PartyMember.lobby_id) & (rooms.c.game_id == GameStats.game_id))
            .join(User, User.id == PartyMember.user_id)
            .where(or_(*comparable), User.banned.is_(False)))


def ranked_room_page(rooms, viewer, *, first_page_size):
    ranked = room_rank_rows(rooms, viewer)
    newest_ids = null()
    if first_page_size:
        newest = select(rooms.c.id).order_by(rooms.c.id.desc()).limit(first_page_size).subquery()
        newest_ids = select(func.array_agg(aggregate_order_by(newest.c.id, newest.c.id.desc()))).scalar_subquery()
    # Return the count and bounded first-page fallback once, even if there are no rank rows.
    metadata = select(*(null() for _ in ranked.selected_columns), func.count(), newest_ids).select_from(rooms)
    return ranked.add_columns(null().label("total"), null().label("newest_ids")).union_all(metadata)


def unranked_room_ids(rooms, ranked_ids, offset, limit):
    query = select(rooms.c.id)
    if ranked_ids:
        finite = select(func.unnest(literal(list(ranked_ids), ARRAY(Integer))))
        query = query.where(rooms.c.id.not_in(finite))
    return query.order_by(rooms.c.id.desc()).offset(offset).limit(limit)
