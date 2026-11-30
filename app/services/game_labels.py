from collections import defaultdict

from sqlalchemy import func, or_, select

from app.domain.riot import RiotGame
from app.persistence.models import Game, GameAccount, GameStats, XboxTitle

RIOT_GAME_NAMES = {RiotGame.VALORANT: "Valorant", RiotGame.LEAGUE: "League of Legends"}


def read_game_labels(session, user_ids):
    labels = defaultdict(dict)
    if not user_ids:
        return labels
    query = (
        select(GameAccount.user_id, GameStats.game_id, Game.name, GameStats.rank)
        .join(GameStats, GameStats.account_id == GameAccount.id)
        .join(Game, Game.app_id == GameStats.game_id)
        .where(GameAccount.user_id.in_(user_ids))
        .order_by(GameAccount.user_id, Game.name)
    )
    for user_id, game_id, name, rank in session.execute(query):
        labels[user_id][game_id] = (name, rank)
    xbox = (
        select(GameAccount.user_id, XboxTitle.title_id, XboxTitle.name, func.row_number().over(
            partition_by=GameAccount.user_id,
            order_by=(XboxTitle.last_played.desc().nulls_last(), func.coalesce(XboxTitle.minutes, 0).desc(),
                      XboxTitle.title_id.desc()),
        ).label("position"))
        .join(XboxTitle, XboxTitle.account_id == GameAccount.id)
        .where(
            GameAccount.user_id.in_(user_ids), GameAccount.platform == "xbox",
            or_(XboxTitle.last_played.is_not(None), XboxTitle.minutes > 0),
        )
        .subquery()
    )
    for owner, title_id, name in session.execute(
        select(xbox.c.user_id, xbox.c.title_id, xbox.c.name).where(xbox.c.position <= 5).order_by(xbox.c.position)
    ):
        labels[owner][("xbox", title_id)] = (name, None)
    return labels
