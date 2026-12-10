from sqlalchemy import select, update

from app.persistence.models import Report, User


class ModerationService:
    def __init__(self, db):
        self.db = db

    async def pending_reports(self, limit=20):
        async with self.db.session() as session:
            return list(await session.scalars(select(Report).where(Report.resolved.is_(False)).limit(limit)))

    async def set_banned(self, user_id, *, banned: bool):
        async with self.db.session.begin() as session:
            user = await session.get(User, user_id, with_for_update=True)
            if user is None:
                return False
            user.banned = banned
            if banned:
                await session.execute(update(Report).where(Report.target_id == user.id).values(resolved=True))
            return True
