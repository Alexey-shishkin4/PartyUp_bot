from collections import defaultdict

from sqlalchemy import func, or_, select

from app.domain.riot import RiotGame
from app.persistence.models import Game, GameAccount, GameStats, PsnTitle, XboxTitle

RIOT_GAME_NAMES = {RiotGame.VALORANT: "Valorant", RiotGame.LEAGUE: "League of Legends"}


async def read_game_labels(session, users=(), *, refresh_ids=()):
    labels = defaultdict(dict)
    refresh_ids = set(refresh_ids)
    accounts = defaultdict(set)
    for user in users:
        for account in user.accounts:
            accounts[account.platform].add(user.id)
    user_ids = refresh_ids.union(*accounts.values())
    if not user_ids:
        return labels
    query = (
        select(GameAccount.user_id, GameStats.game_id, Game.name, GameStats.rank)
        .join(GameStats, GameStats.account_id == GameAccount.id)
        .join(Game, Game.app_id == GameStats.game_id)
        .where(GameAccount.user_id.in_(user_ids))
        .order_by(GameAccount.user_id, Game.name)
    )
    for user_id, game_id, name, rank in await session.execute(query):
        labels[user_id][game_id] = (name, rank)
    for platform, title, playtime in (
        ("xbox", XboxTitle, XboxTitle.minutes), ("psn", PsnTitle, PsnTitle.playtime_seconds),
    ):
        platform_users = refresh_ids | accounts[platform]
        if not platform_users:
            continue
        for owner, title_id, name in await read_console_titles(session, platform_users, platform, title, playtime):
            labels[owner][(platform, title_id)] = (name, None)
    return labels


async def read_console_titles(session, user_ids, platform, title, playtime):
    ranked = (
        select(GameAccount.user_id, title.title_id, title.name, func.row_number().over(
            partition_by=GameAccount.user_id,
            order_by=(title.last_played.desc().nulls_last(), func.coalesce(playtime, 0).desc(), title.title_id.desc()),
        ).label("position"))
        .join(title, title.account_id == GameAccount.id)
        .where(
            GameAccount.user_id.in_(user_ids), GameAccount.platform == platform,
            or_(title.last_played.is_not(None), playtime > 0),
        )
        .subquery()
    )
    return await session.execute(
        select(ranked.c.user_id, ranked.c.title_id, ranked.c.name).where(ranked.c.position <= 5).order_by(ranked.c.position)
    )
