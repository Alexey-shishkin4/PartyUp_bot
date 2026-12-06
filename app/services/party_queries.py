from sqlalchemy import case, func, literal, null, or_, select, union
from sqlalchemy.orm import aliased

from app.domain.ranks import MODE_RANK_GAMES
from app.persistence.models import Block, GameAccount, GameStats, PartyLobby, PartyMember, User


def public_rooms(user_id, own_id, now, game_id=None, *, lobby_id=None):
    """Public room IDs and games, before rank comparison or card hydration."""
    audience = select(literal(user_id).label("user_id"))
    if own_id is not None:
        audience = audience.union(select(PartyMember.user_id).where(PartyMember.lobby_id == own_id))
    audience = audience.cte("party_audience")
    blocked = union(
        select(Block.target_id.label("peer")).where(Block.actor_id.in_(select(audience.c.user_id))),
        select(Block.actor_id.label("peer")).where(Block.target_id.in_(select(audience.c.user_id))),
    ).cte("party_blocked")
    member = aliased(PartyMember)
    blocked_room = select(member.user_id).where(
        member.lobby_id == PartyLobby.id, member.user_id.in_(select(blocked.c.peer)),
    ).exists()
    leader = aliased(PartyMember)
    leader_present = select(leader.user_id).join(User, User.id == leader.user_id).where(
        leader.lobby_id == PartyLobby.id, leader.user_id == PartyLobby.leader_id, User.banned.is_(False),
    ).exists()
    used = select(func.sum(member.seats)).where(member.lobby_id == PartyLobby.id).scalar_subquery()
    query = select(PartyLobby.id, PartyLobby.game_id).where(
        PartyLobby.expires_at > now, leader_present, used < PartyLobby.capacity, ~blocked_room,
    )
    if own_id is not None:
        query = query.where(PartyLobby.id != own_id)
    if game_id is not None:
        query = query.where(PartyLobby.game_id == game_id)
    if lobby_id is not None:
        query = query.where(PartyLobby.id == lobby_id)
    return query


def rank_rows():
    modes = case((GameStats.game_id.in_(MODE_RANK_GAMES), GameStats.details["ranks"]), else_=null())
    return select(GameAccount.user_id, GameStats.game_id, GameStats.rank, GameStats.scope, modes.label("modes")).join_from(
        GameAccount, GameStats, GameStats.account_id == GameAccount.id,
    ).where(or_(GameStats.rank.is_not(None), modes.is_not(None)))


def room_rank_rows(rooms, ranked_games):
    ranked = rank_rows().add_columns(rooms.c.id.label("room_id")).join(
        PartyMember, PartyMember.user_id == GameAccount.user_id,
    ).join(User, User.id == PartyMember.user_id).join(
        rooms, (rooms.c.id == PartyMember.lobby_id) & (rooms.c.game_id == GameStats.game_id),
    ).where(GameStats.game_id.in_(ranked_games), User.banned.is_(False)).add_columns(
        GameStats.checked_at, GameStats.id.label("stat_id"),
    ).subquery()
    return select(
        rooms.c.id, rooms.c.game_id, ranked.c.user_id, ranked.c.rank, ranked.c.scope, ranked.c.modes,
    ).outerjoin(ranked, ranked.c.room_id == rooms.c.id).order_by(ranked.c.checked_at.desc(), ranked.c.stat_id)
