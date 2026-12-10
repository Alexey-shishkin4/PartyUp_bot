from sqlalchemy import BigInteger, case, func, literal, null, or_, select, true, union_all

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
        select(PartyLobby.id, PartyLobby.game_id)
        .join(User, User.id == PartyLobby.leader_id)
        .join(PartyMember, PartyMember.lobby_id == PartyLobby.id)
        .where(PartyLobby.expires_at > now, User.banned.is_(False), PartyLobby.id.not_in(blocked_rooms))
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
    return query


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


def room_rank_rows(rooms, ranked_games):
    members = (select(rooms.c.id.label("room_id"), rooms.c.game_id, PartyMember.user_id)
               .join(PartyMember, PartyMember.lobby_id == rooms.c.id)
               .join(User, User.id == PartyMember.user_id)
               .where(rooms.c.game_id.in_(ranked_games), User.banned.is_(False)).subquery())
    ranked = (rank_rows().add_columns(members.c.room_id)
              .join(members, (members.c.user_id == GameAccount.user_id) & (members.c.game_id == GameStats.game_id))
              .subquery())
    return select(
        rooms.c.id, rooms.c.game_id, ranked.c.user_id, ranked.c.rank, ranked.c.scope, ranked.c.modes,
        ranked.c.checked_at, ranked.c.stat_id,
    ).outerjoin(ranked, ranked.c.room_id == rooms.c.id)
