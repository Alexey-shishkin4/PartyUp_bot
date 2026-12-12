from datetime import timedelta, timezone
from itertools import islice

from sqlalchemy import case, delete, func, null, or_, select, union_all, update
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.orm import raiseload

from app.domain.errors import DomainError
from app.domain.matching import Matcher, cached_library_signals, compatible, library_signals
from app.persistence.models import Block, Event, Game, Match, Reaction, Report, User, UserGame, utcnow
from app.persistence.transactions import retry_transaction

from .game_labels import read_game_labels
from .profiles import public_profile_rows

ALERT_LEASE = timedelta(minutes=2)


class DiscoveryService:
    def __init__(self, db, profiles, *, include_test_profiles):
        self.db = db
        self.profiles = profiles
        self.include_test_profiles = include_test_profiles

    @staticmethod
    def current_game(user, now=None):
        if user.looking_until and user.looking_until > (now or utcnow()):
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

    async def pending_profile_alerts(self, *, after=0, limit=32):
        async with self.db.session() as session:
            return (await session.execute(
                select(User.id, User.telegram_id).where(
                    User.id > after,
                    User.notify_new_profiles.is_(True),
                    User.active.is_(True),
                    User.banned.is_(False),
                    User.is_test.is_(False),
                    self.unclaimed_alert(utcnow()),
                ).order_by(User.id).limit(limit)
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

    def _eligible_feed(self, actor, now, *, test_only, real_only, preferred_id, allow_test_profiles):
        reacted = select(Reaction.actor_id).where(
            Reaction.actor_id == actor.id, Reaction.target_id == User.id,
        ).exists()
        query = select(User).where(
            User.active.is_(True), User.banned.is_(False),
            User.id != actor.id, ~reacted, ~self.block_exists(actor.id, User.id),
            User.last_active >= now - timedelta(days=30),
        )
        focus = None if test_only else self.current_game(actor, now)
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
            if focus is not None:
                plays_game = select(UserGame.user_id).where(
                    UserGame.app_id == focus,
                    or_(UserGame.selected.is_(True), UserGame.recent_minutes > 0),
                )
                query = query.where(
                    User.is_test.is_(False),
                    or_(
                        User.id.in_(plays_game),
                        (User.looking_for_game == focus) & (User.looking_until > now),
                    ),
                )
        if real_only or not (self.include_test_profiles or (test_only and allow_test_profiles)):
            query = query.where(User.is_test.is_(False))
        if preferred_id is not None:
            query = query.where(User.id == preferred_id)
        return query, focus

    @staticmethod
    def _can_use_feed(actor, test_only):
        return actor and not actor.banned and not actor.is_test and (actor.active or test_only)

    @staticmethod
    async def _feed_libraries(session, user_ids):
        minutes = func.coalesce(func.nullif(UserGame.minutes, 0), UserGame.dota_match_minutes)
        # A row per user keeps the candidate read compact. Align arrays by game ID.
        columns = (UserGame.app_id, minutes, UserGame.recent_minutes, UserGame.selected)
        query = select(UserGame.user_id, *(
            func.array_agg(aggregate_order_by(column, UserGame.app_id)) for column in columns
        )).where(
            UserGame.user_id.in_(user_ids),
            or_(minutes > 0, UserGame.recent_minutes > 0, UserGame.selected.is_(True)),
        ).group_by(UserGame.user_id)
        return {user_id: columns for user_id, *columns in await session.execute(query)}

    @retry_transaction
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
        options = dict(test_only=test_only, real_only=real_only, preferred_id=preferred_id,
                       allow_test_profiles=allow_test_profiles)
        now = utcnow()
        async with self.db.session() as session:
            actor = await session.get(User, actor_id, options=(raiseload("*"),))
            if not self._can_use_feed(actor, test_only):
                return False if availability_only else []
            query, focus = self._eligible_feed(actor, now, **options)
            if availability_only:
                return bool(await session.scalar(select(query.with_only_columns(User.id).exists())))
            candidates = (await session.execute(query.with_only_columns(
                User.id, User.looking_for_game, User.looking_until, User.schedule_set,
                User.timezone, User.start_hour, User.end_hour,
            ).order_by(User.last_active.desc()).limit(2000))).all()
            libraries = catalog = {}
            if candidates and limit:
                libraries = await self._feed_libraries(session, [actor_id, *(candidate.id for candidate in candidates)])
                catalog = {app_id: (name, genres) for app_id, name, genres in await session.execute(
                    select(Game.app_id, Game.name, Game.genres).where(Game.app_id.in_({
                        app_id for ids, *_ in libraries.values() for app_id in ids
                    }))
                )}

        score_at = now.replace(tzinfo=timezone.utc)
        ranked = []
        if candidates and limit:
            genres = {app_id: frozenset(genres) for app_id, (_, genres) in catalog.items()}

            def signals(user_id):
                columns = libraries.get(user_id)
                if not columns:
                    return {}, {}
                if len(columns[0]) > 200:
                    return library_signals(zip(*columns), genres)
                # Cache only pure computations keyed by freshly read playtime,
                # selections and genres, so edits work across workers immediately.
                return cached_library_signals(tuple(tuple(column) for column in columns),
                                              tuple(genres[app_id] for app_id in columns[0]))

            matcher = Matcher(library=signals(actor_id), schedule=actor, now=score_at)
            for candidate in candidates:
                score = matcher.score(signals(candidate.id), candidate)
                same_game = focus is not None and self.current_game(candidate, now) == focus
                ranked.append((same_game, candidate.id, score))
            ranked.sort(key=lambda row: (not row[0], -row[2].score, -row[2].time, row[1]))
        size = len(ranked[:limit])
        if not size and not record_impressions:
            return []
        names = {app_id: name for app_id, (name, _) in catalog.items()}

        async with self.db.session.begin() as session:
            # Reactions and profile edits also lock the viewer. NO KEY UPDATE
            # lets simultaneous feeds still take the FK locks for impressions.
            actor_current = await session.get(User, actor_id, options=(raiseload("*"),),
                                              with_for_update={"key_share": True} if record_impressions else None)
            if not self._can_use_feed(actor_current, test_only):
                return []
            now = utcnow()
            query, focus = self._eligible_feed(actor_current, now, **options)
            selected = []
            remaining = iter(ranked)
            while len(selected) < size:
                batch = list(islice(remaining, size - len(selected)))
                if not batch:
                    break
                ready = {candidate.id: candidate for candidate in await session.scalars(
                    query.where(User.id.in_([user_id for _, user_id, _ in batch]))
                )}
                selected.extend((ready[user_id], score) for _, user_id, score in batch if user_id in ready)
            labels = await read_game_labels(session, [candidate for candidate, _ in selected])
            if record_impressions:
                actor_current.last_active = utcnow()
            result = []
            for position, (candidate, score) in enumerate(selected):
                row = score.payload(names, score_at, actor.timezone)
                row["same_game_now"] = focus is not None and self.current_game(candidate, now) == focus
                row["profile"] = await self.profiles.public_profile(candidate, linked_games=labels[candidate.id])
                result.append(row)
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
                select(User).where(User.id.in_((actor_id, target_id))).order_by(User.id)
                .with_for_update(of=User, key_share=True)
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
            result = (await session.execute(self._visible_matches(user_id))).all()
            labels = await read_game_labels(session, [peer for _, peer in result])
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
    def _visible_matches(cls, user_id):
        viewer_exists = select(User.id).where(
            User.id == user_id, User.banned.is_(False), User.is_test.is_(False),
        ).correlate(None).exists()
        return cls.matched_users(user_id).where(viewer_exists)

    @classmethod
    def _liked_users(cls, user_id):
        return select(User).join(Reaction, Reaction.target_id == User.id).where(
            Reaction.actor_id == user_id, Reaction.kind == "like",
            User.active.is_(True), User.banned.is_(False), ~cls.block_exists(user_id, User.id),
        )

    async def outgoing_likes(self, user_id):
        async with self.db.session() as session:
            query = self._ordered_likes(user_id)
            peers = (await session.scalars(query)).all()
            labels = await read_game_labels(session, peers)
            return [await self.profiles.public_profile(peer, linked_games=labels[peer.id]) for peer in peers]

    @classmethod
    def _ordered_likes(cls, user_id):
        return cls._liked_users(user_id).order_by(Reaction.created_at.desc(), User.id.desc())

    async def bootstrap_profiles(self, session, user):
        matches = self._visible_matches(user.id).order_by(None).with_only_columns(
            User.id.label("peer_id"), Match.id.label("match_id"), null().label("liked_at"),
        )
        likes = self._liked_users(user.id).with_only_columns(User.id, null(), Reaction.created_at)
        edges = union_all(matches, likes).subquery()
        links = select(
            edges.c.peer_id,
            func.array_agg(edges.c.match_id).filter(edges.c.match_id.is_not(None)).label("match_ids"),
            func.max(edges.c.liked_at).label("liked_at"),
        ).group_by(edges.c.peer_id).subquery()
        rows = (await session.execute(public_profile_rows().add_columns(links.c.match_ids, links.c.liked_at)
                                      .join(links, links.c.peer_id == User.id))).all()
        labels = await read_game_labels(session, (user, *(peer for peer, _, _ in rows)))
        profiles, matches, likes = {}, [], []
        for peer, match_ids, liked_at in rows:
            profiles[peer.id] = await self.profiles.public_profile(peer, linked_games=labels[peer.id])
            matches.extend((match_id, peer.id) for match_id in match_ids or [])
            if liked_at is not None:
                likes.append((liked_at, peer.id))
        return (
            labels[user.id],
            [{"id": match_id, "profile": profiles[peer_id]} for match_id, peer_id in sorted(matches)],
            [profiles[peer_id] for _, peer_id in sorted(likes, reverse=True)],
        )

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
