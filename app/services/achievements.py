from sqlalchemy import func, or_, select

from app.persistence.models import Event, Match, Reaction, User, UserAchievement


ACHIEVEMENTS = (
    ("profile", "В игре", "Опубликуй анкету", "profile", 1),
    ("photo", "Лицо команды", "Добавь своё фото", "photo", 1),
    ("library", "Моя коллекция", "Выбери пять игр для анкеты", "games", 5),
    ("steam", "Steam на связи", "Подключи профиль Steam", "steam", 1),
    ("first-like", "Первая симпатия", "Поставь лайк игроку", "likes", 1),
    ("ten-likes", "Десять симпатий", "Поставь лайки десяти разным игрокам", "likes", 10),
    ("scout", "Разведчик лобби", "Посмотри 25 разных анкет игроков", "viewed", 25),
    ("first-match", "Это взаимно", "Получи первую взаимность", "matches", 1),
    ("five-matches", "Своя команда", "Получи пять взаимностей", "matches", 5),
    ("ten-matches", "Идеальная десятка", "Получи десять взаимностей", "matches", 10),
)


async def _progress(session, user):
    historical = select(Event.target_id).where(Event.actor_id == user.id, Event.kind == "like")
    current = select(Reaction.target_id).join(User, User.id == Reaction.target_id).where(
        Reaction.actor_id == user.id, Reaction.kind == "like", User.is_test.is_(False),
    )
    liked = historical.union(current).subquery()
    return {
        "profile": 1,
        "photo": int(bool(user.photo_file_id)),
        "games": sum(game.selected for game in user.games),
        "steam": int(bool(user.steam_id)),
        "likes": await session.scalar(select(func.count(liked.c.target_id))),
        "viewed": await session.scalar(select(func.count(func.distinct(Event.target_id))).where(
            Event.actor_id == user.id, Event.kind == "impression",
        )),
        "matches": await session.scalar(select(func.count(Match.id)).where(
            or_(Match.low_id == user.id, Match.high_id == user.id),
        )),
    }


async def achievements_for(db, user_id):
    progress = {}
    unlocked = set()
    if user_id is not None:
        async with db.session.begin() as session:
            user = await session.get(User, user_id, with_for_update=True)
            if user and not user.is_test and not user.banned:
                progress = await _progress(session, user)
                unlocked = set(await session.scalars(select(UserAchievement.code).where(UserAchievement.user_id == user_id)))
                for code, _, _, metric, goal in ACHIEVEMENTS:
                    if code not in unlocked and progress[metric] >= goal:
                        session.add(UserAchievement(user_id=user_id, code=code))
                        unlocked.add(code)
    return [
        {"code": code, "title": title, "description": description, "goal": goal,
         "progress": goal if code in unlocked else min(progress.get(metric, 0), goal), "unlocked": code in unlocked}
        for code, title, description, metric, goal in ACHIEVEMENTS
    ]
