from datetime import datetime, timedelta, timezone

from sqlalchemy import case, delete, func, or_, select, update
from sqlalchemy.orm import raiseload

from app.domain.errors import DomainError
from app.domain.matching import compatible, score
from app.persistence.models import Block, Event, Game, Match, Reaction, Report, User, UserGame, utcnow
from app.persistence.transactions import retry_transaction

from .game_labels import read_game_labels

ALERT_LEASE = timedelta(minutes=2)


class DiscoveryService:
    def __init__(self, db, profiles, *, include_test_profiles):
        self.db = db
        self.profiles = profiles
        self.include_test_profiles = include_test_profiles

    @staticmethod
    def current_game(user):
        if user.looking_until and user.looking_until > utcnow():
            return user.looking_for_game
        return None

    async def current_game_name(self, app_id):
        async with self.db.session() as session:
            return await session.scalar(select(Game.name).where(Game.app_id == app_id))

    async def set_current_game(self, user_id, app_id):
        async with self.db.session.begin() as session:
            user = await session.get(User, user_id, with_for_update=True)
            if not user or user.banned or user.is_test:
                raise DomainError("Анкета недоступна")
            game = await session.get(Game, app_id) if app_id is not None else None
            if app_id is not None and game is None:
                raise DomainError("Игра не найдена")
            user.looking_for_game = app_id
            user.looking_until = utcnow() + timedelta(hours=4) if game else None
            return game.name if game else None

    async def set_profile_alert(self, user_id, enabled):
        async with self.db.session.begin() as session:
            user = await session.get(User, user_id, with_for_update=True)
            if user and not user.banned and not user.is_test:
                user.notify_new_profiles = enabled
                user.profile_alert_claimed_at = None

    @staticmethod
    def unclaimed_alert(now):
        return or_(User.profile_alert_claimed_at.is_(None), User.profile_alert_claimed_at <= now - ALERT_LEASE)

    async def pending_profile_alerts(self):
        async with self.db.session() as session:
            return (await session.execute(
                select(User.id, User.telegram_id).where(
                    User.notify_new_profiles.is_(True),
                    User.active.is_(True),
                    User.banned.is_(False),
                    User.is_test.is_(False),
                    self.unclaimed_alert(utcnow()),
                )
            )).tuples().all()

    async def claim_profile_alert(self, user_id):
        now = utcnow()
        async with self.db.session.begin() as session:
            return await session.scalar(update(User).where(
                User.id == user_id, User.notify_new_profiles.is_(True), User.active.is_(True),
                User.banned.is_(False), User.is_test.is_(False), self.unclaimed_alert(now),
            ).values(profile_alert_claimed_at=now).returning(User.profile_alert_claimed_at))

    async def finish_profile_alert(self, user_id, claimed_at, *, delivered):
        async with self.db.session.begin() as session:
            await session.execute(update(User).where(
                User.id == user_id, User.profile_alert_claimed_at == claimed_at,
            ).values(profile_alert_claimed_at=None, notify_new_profiles=not delivered))

    @staticmethod
    def block_exists(left, right):
        return select(Block.actor_id).where(or_(
            (Block.actor_id == left) & (Block.target_id == right),
            (Block.actor_id == right) & (Block.target_id == left),
        )).exists()

    @classmethod
    async def blocked(cls, session, left: int, right: int):
        return await session.scalar(select(cls.block_exists(left, right)))

    async def feed(
        self,
        actor_id: int,
        limit=10,
        test_only=False,
        record_impressions=True,
        *,
        real_only=False,
        availability_only=False,
        preferred_id=None,
        allow_test_profiles=False,
        impression_limit=None,
    ):
        async with self.db.session.begin() as session:
            actor = await session.get(User, actor_id)
            if not actor or actor.banned or actor.is_test or (not actor.active and not test_only):
                return False if availability_only else []
            reacted = select(Reaction.actor_id).where(
                Reaction.actor_id == actor_id, Reaction.target_id == User.id,
            ).exists()
            query = select(User).where(
                User.active.is_(True),
                User.banned.is_(False),
                User.id != actor_id, ~reacted, ~self.block_exists(actor_id, User.id),
                User.last_active >= utcnow() - timedelta(days=30),
            )
            focus = None
            if test_only:
                query = query.where(User.is_test.is_(True))
            else:
                query = query.where(
                    User.age.between(actor.age_min, actor.age_max), User.language == actor.language,
                    User.age_min <= actor.age, User.age_max >= actor.age,
                    or_(User.looking_for == "any", User.looking_for == actor.gender),
                )
                if actor.looking_for != "any":
                    query = query.where(User.gender == actor.looking_for)
                if actor.purpose != "both":
                    query = query.where(User.purpose.in_((actor.purpose, "both")))
                focus = self.current_game(actor)
                if focus is not None:
                    plays_game = select(UserGame.user_id).where(
                        UserGame.app_id == focus,
                        or_(UserGame.selected.is_(True), UserGame.recent_minutes > 0),
                    )
                    query = query.where(
                        User.is_test.is_(False),
                        or_(
                            User.id.in_(plays_game),
                            (User.looking_for_game == focus) & (User.looking_until > utcnow()),
                        ),
                    )
            if real_only or not (self.include_test_profiles or (test_only and allow_test_profiles)):
                query = query.where(User.is_test.is_(False))
            if preferred_id is not None:
                query = query.where(User.id == preferred_id)
            if availability_only:
                return bool(await session.scalar(select(query.with_only_columns(User.id).exists())))
            candidates = await session.scalars(query.order_by(User.last_active.desc()).limit(2000))
            now = datetime.now(timezone.utc)
            ranked = [
                dict(
                    candidate=candidate,
                    **score(actor, candidate, now),
                    same_game_now=focus is not None and self.current_game(candidate) == focus,
                )
                for candidate in candidates
                if test_only or compatible(actor, candidate)
            ]
            ranked.sort(
                key=lambda row: (
                    not row["same_game_now"],
                    -row["score"],
                    -row["components"]["time"],
                    row["candidate"].id,
                )
            )
            result = ranked[:limit]
            labels = await read_game_labels(session, [row["candidate"].id for row in result])
            if record_impressions:
                actor.last_active = utcnow()
            for position, row in enumerate(result):
                candidate = row.pop("candidate")
                row["profile"] = await self.profiles.public_profile(candidate, linked_games=labels[candidate.id])
                if record_impressions and (impression_limit is None or position < impression_limit):
                    session.add(
                        Event(
                            actor_id=actor_id,
                            target_id=row["profile"]["id"],
                            kind="test_impression" if row["profile"]["is_test"] else "impression",
                            details={
                                "position": position,
                                "algorithm": row["algorithm"],
                                "model": row["model"],
                                "score": row["score"],
                            },
                        )
                    )
            return result

    async def reset_test_reactions(self, user_id):
        async with self.db.session.begin() as session:
            await session.scalar(select(User.id).where(User.id == user_id).with_for_update())
            targets = select(User.id).where(User.is_test.is_(True))
            await session.execute(
                delete(Reaction).where(Reaction.actor_id == user_id, Reaction.target_id.in_(targets))
            )
            await session.execute(delete(Event).where(Event.actor_id == user_id, Event.kind.like("test_%")))

    async def _latest_skip(self, session, actor_id, test_only):
        kinds = (
            ("test_like", "test_skip")
            if test_only
            else ("like", "skip", "block", "report", "test_like", "test_skip")
        )
        latest = await session.scalar(
            select(Event)
            .where(
                Event.actor_id == actor_id,
                Event.kind.in_(kinds),
                Event.details["gallery"].as_boolean().is_(True)
                if test_only else Event.details["gallery"].as_boolean().is_not(True),
            )
            .order_by(Event.id.desc())
            .limit(1)
        )
        if latest and latest.kind in {"skip", "test_skip"}:
            reaction = await session.get(Reaction, (actor_id, latest.target_id))
            if reaction and reaction.kind == "skip":
                return reaction
        return None

    async def can_undo_skip(self, actor_id, *, test_only=False):
        async with self.db.session() as session:
            return await self._latest_skip(session, actor_id, test_only) is not None

    async def undo_skip(self, actor_id, *, test_only=False):
        async with self.db.session.begin() as session:
            await session.scalar(select(User.id).where(User.id == actor_id).with_for_update())
            reaction = await self._latest_skip(session, actor_id, test_only)
            if reaction:
                await session.delete(reaction)
                return reaction.target_id
        return None

    @retry_transaction
    async def react(self, actor_id: int, target_id: int, kind: str, reason="Другое", *, fresh=False, gallery=False,
              allow_test_profiles=False):
        if kind not in {"like", "skip", "block", "report"}:
            raise DomainError("Неизвестное действие")
        async with self.db.session.begin() as session:
            users = {user.id: user for user in await session.scalars(
                select(User).where(User.id.in_((actor_id, target_id))).order_by(User.id).with_for_update(of=User)
            )}
            actor, target = users.get(actor_id), users.get(target_id)
            if (
                not actor
                or not target
                or actor_id == target_id
                or actor.banned
                or actor.is_test
                or (gallery and not target.is_test)
                or (target.is_test and not (self.include_test_profiles or (gallery and allow_test_profiles)))
            ):
                raise DomainError("Анкета недоступна")
            shown = await session.scalar(
                select(Event.id)
                .where(
                    Event.actor_id == actor_id,
                    Event.target_id == target_id,
                    Event.kind == ("test_impression" if target.is_test else "impression"),
                )
                .limit(1)
            )
            matched = await session.scalar(
                select(Match.id).where(
                    Match.low_id == min(actor_id, target_id), Match.high_id == max(actor_id, target_id)
                )
            )
            if shown is None and matched is None:
                raise DomainError("Сначала откройте анкету в подборке")
            if target.is_test and kind not in {"like", "skip"}:
                raise DomainError("В тестовых анкетах доступны лайк и пропуск")
            if kind in {"like", "skip"} and (
                not target.active
                or target.banned
                or await self.blocked(session, actor_id, target_id)
                or (not target.is_test and not compatible(actor, target))
                or (not gallery and not actor.active)
            ):
                raise DomainError("Анкета больше недоступна")
            count = await session.scalar(
                select(func.count())
                .select_from(Event)
                .where(
                    Event.actor_id == actor_id,
                    Event.kind.in_(["like", "skip", "block", "report", "test_like", "test_skip"]),
                    Event.created_at >= utcnow() - timedelta(hours=1),
                )
            )
            if count >= 120:
                raise DomainError("Лимит действий за час. Вернитесь чуть позже")
            existing = await session.get(Reaction, (actor_id, target_id))
            if fresh and existing and kind in {"like", "skip"}:
                raise DomainError("Реакция уже сохранена. Открой поиск заново")
            if existing:
                existing.kind = kind
            else:
                session.add(Reaction(actor_id=actor_id, target_id=target_id, kind=kind))
            session.add(
                Event(
                    actor_id=actor_id,
                    target_id=target_id,
                    kind="test_" + kind if target.is_test else kind,
                    details={"gallery": gallery},
                )
            )
            if target.is_test:
                return {"matched": False, "new": False, "test_profile": True}
            if kind in {"block", "report"}:
                if await session.get(Block, (actor_id, target_id)) is None:
                    session.add(Block(actor_id=actor_id, target_id=target_id))
                if kind == "report":
                    session.add(Report(actor_id=actor_id, target_id=target_id, reason=reason[:500]))
                return {"matched": False, "new": False}
            reverse = await session.get(Reaction, (target_id, actor_id))
            if kind == "like" and reverse and reverse.kind == "like":
                match = await session.scalar(
                    select(Match).where(
                        Match.low_id == min(actor_id, target_id), Match.high_id == max(actor_id, target_id)
                    )
                )
                created = match is None
                if created:
                    match = Match(low_id=min(actor_id, target_id), high_id=max(actor_id, target_id))
                    session.add(match)
                    await session.flush()
                return {"matched": True, "new": created, "match_id": match.id}
            return {"matched": False, "new": False}

    async def matches(self, user_id: int):
        async with self.db.session() as session:
            if not await session.scalar(select(User.id).where(
                User.id == user_id, User.banned.is_(False), User.is_test.is_(False),
            )):
                return []
            result = (await session.execute(self.matched_users(user_id))).all()
            labels = await read_game_labels(session, [peer.id for _, peer in result])
            return [
                {"id": match_id, "profile": await self.profiles.public_profile(peer, linked_games=labels[peer.id])}
                for match_id, peer in result
            ]

    @classmethod
    def matched_users(cls, user_id):
        peer = case((Match.low_id == user_id, Match.high_id), else_=Match.low_id)
        return select(Match.id, User).join(User, User.id == peer).where(
            or_(Match.low_id == user_id, Match.high_id == user_id),
            User.banned.is_(False), User.is_test.is_(False), ~cls.block_exists(user_id, User.id),
        ).order_by(Match.id)

    @classmethod
    def _liked_users(cls, user_id):
        return select(User).join(Reaction, Reaction.target_id == User.id).where(
            Reaction.actor_id == user_id, Reaction.kind == "like",
            User.active.is_(True), User.banned.is_(False), ~cls.block_exists(user_id, User.id),
        )

    async def outgoing_likes(self, user_id):
        async with self.db.session() as session:
            query = self._liked_users(user_id).order_by(Reaction.created_at.desc(), User.id.desc())
            peers = (await session.scalars(query)).all()
            labels = await read_game_labels(session, [peer.id for peer in peers])
            return [await self.profiles.public_profile(peer, linked_games=labels[peer.id]) for peer in peers]

    async def can_view_liked_profile(self, user_id, peer_id):
        async with self.db.session() as session:
            query = self._liked_users(user_id).where(User.id == peer_id).with_only_columns(User.id)
            return await session.scalar(query) is not None

    async def match_peer(self, user_id: int, match_id: int):
        async with self.db.session() as session:
            actor = await session.scalar(select(User.id).where(
                User.id == user_id, User.banned.is_(False), User.is_test.is_(False),
            ))
            if actor:
                query = self.matched_users(user_id).where(Match.id == match_id).options(raiseload("*"))
                row = (await session.execute(query)).first()
                if row:
                    return row[1]
        raise DomainError("Совпадение недоступно или пользователь заблокирован")
