from asyncio import Event
from collections import defaultdict
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, timedelta
from heapq import nsmallest
from time import monotonic

from sqlalchemy import delete, func, null, or_, select, true, tuple_, union_all, update
from sqlalchemy.orm import load_only, raiseload

from app.domain.errors import DomainError
from app.domain.party_ranking import rank_distance
from app.domain.party_search import GAME_IDS, MAX_CAPACITY, REMINDER_WINDOW, SEARCH_TIME
from app.domain.ranks import RANK_SCALES, ranked_positions
from app.domain.registration_games import title_key
from app.persistence.models import (
    Block, Game, GameAccount, GameStats, PartyLobby, PartyMember, PartyNotice, PartyOffer, PartyOfferActivity,
    PsnTitle, User, UserGame, XboxTitle, utcnow,
)
from app.persistence.transactions import lock_key, retry_transaction

from .contacts import ContactService
from .party_queries import public_room_page, public_rooms, rank_rows, ranked_room_page, unranked_room_ids

ACTIVE_OFFER_LIMIT = 5
NEW_OFFER_LIMIT = 5
OFFER_RATE_WINDOW = timedelta(minutes=1)
OFFER_SWEEP_INTERVAL = 10


def number(value, minimum=1):
    if type(value) is not int or not minimum <= value <= MAX_CAPACITY:
        raise DomainError(f"Укажи число от {minimum} до {MAX_CAPACITY}.")
    return value


def require_consent(consent):
    if consent is not True:
        raise DomainError("Подтверди согласие на обмен контактами.")


class PartyFinder:
    def __init__(self, db, contacts=None):
        self.db = db
        self.contacts = contacts or ContactService()
        self.changed = Event()
        self._next_offer_sweep = 0.0

    @asynccontextmanager
    async def write(self, *, user_id=None, lobby_id=None, offer_id=None, include_own=False, wake=True):
        async with self.db.session.begin() as session:
            lobby_ids = {lobby_id} if lobby_id is not None else set()
            user_ids = {user_id} if user_id is not None else set()
            if offer_id is not None:
                terms = (await session.execute(select(
                    PartyOffer.source_id, PartyOffer.target_id, PartyOffer.sender_id,
                ).where(PartyOffer.id == offer_id))).first()
                if terms:
                    lobby_ids.update(room for room in (terms.source_id, terms.target_id) if room is not None)
                    user_ids.add(terms.sender_id)
            if include_own:
                room = await session.scalar(select(PartyMember.lobby_id).where(PartyMember.user_id == user_id))
                if room is not None:
                    lobby_ids.add(room)
            for room in sorted(lobby_ids):
                await lock_key(session, "party-lobby", room)

            room_members = select(PartyMember.user_id).where(PartyMember.lobby_id.in_(lobby_ids))
            people = dict((await session.execute(select(User.id, User.banned | User.is_test).where(
                or_(User.id.in_(user_ids), User.id.in_(room_members)),
            ).order_by(User.id).with_for_update(of=User))).all())
            if user_id is not None and people.get(user_id, True):
                raise DomainError("Анкета недоступна.")
            now = utcnow()
            if lobby_ids:
                await self.clean(session, now, lobby_ids)
            yield session, now, lobby_ids
            await session.flush()
            if lobby_ids:
                await self.invalidate_offers(session, now, lobby_ids)
        if wake:
            self.changed.set()

    async def games(self, user_id=None):
        async with self.db.session() as session:
            return await self.game_catalog(session, user_id)

    async def game_catalog(self, session, user_id):
        catalog = {game.app_id: game for game in await session.scalars(select(Game).where(Game.app_id.in_(GAME_IDS)))}
        statistics = await self.statistics(
            session, (user_id,), catalog, linked_only=True, catalog=catalog.values(),
        ) if user_id is not None else {}
        return [{
            "id": game, "name": catalog[game].name, "aliases": catalog[game].aliases,
            "stats": statistics.get((user_id, game)),
        } for game in GAME_IDS if game in catalog]

    @staticmethod
    def account_stats(users, game_ids):
        return (
            select(GameAccount.user_id, GameStats.game_id, GameStats.rank, GameStats.playtime_minutes, GameStats.matches_count)
            .join(GameStats, GameStats.account_id == GameAccount.id)
            .where(GameAccount.user_id.in_(users), GameStats.game_id.in_(game_ids))
            .order_by(GameStats.checked_at.desc(), GameStats.id)
        )

    @classmethod
    async def applicant_ranks(cls, session, users, game_id):
        ranks = defaultdict(list)
        rows = cls.account_stats(users, (game_id,)).with_only_columns(GameAccount.user_id, GameStats.rank)
        for user_id, rank in await session.execute(rows.where(GameStats.rank.is_not(None))):
            if rank and rank not in ranks[user_id]:
                ranks[user_id].append(rank)
        return ranks

    @classmethod
    async def statistics(cls, session, users, game_ids, *, linked_only=False, catalog=None,
                         members_by_game=None):
        stats = defaultdict(lambda: {"ranks": [], "minutes": None, "matches": None})
        if not users or not game_ids:
            return stats
        game_stats = cls.account_stats(users, game_ids).order_by(None).add_columns(
            null().label("title"), GameStats.checked_at.label("checked_at"), GameStats.id.label("stat_id"),
        )
        if members_by_game is not None:
            game_stats = game_stats.where(or_(*(
                (GameStats.game_id == game) & GameAccount.user_id.in_(members)
                for game, members in members_by_game.items()
            )))
        minutes = func.coalesce(func.nullif(UserGame.minutes, 0), func.nullif(UserGame.dota_match_minutes, 0))
        if not linked_only:
            minutes = func.coalesce(minutes, func.nullif(UserGame.reported_hours * 60, 0))
        steam = select(GameAccount.user_id).where(GameAccount.user_id.in_(users), GameAccount.platform == "steam")
        steam_stats = select(
            UserGame.user_id, UserGame.app_id, null(), func.greatest(minutes, 0), null(), null(), null(), null(),
        ).where(
            UserGame.user_id.in_(users), UserGame.app_id.in_(game_ids), minutes.is_not(None),
        )
        if members_by_game is not None:
            steam_stats = steam_stats.where(or_(*(
                (UserGame.app_id == game) & UserGame.user_id.in_(members)
                for game, members in members_by_game.items()
            )))
        if linked_only:
            steam_stats = steam_stats.where(UserGame.user_id.in_(steam))
        names = {}
        if catalog is None:
            catalog = await session.scalars(select(Game).where(Game.app_id.in_(game_ids)))
        for game in catalog:
            for name in (game.name, *(game.aliases or [])):
                names[title_key(name)] = game.app_id
        sources = [game_stats, steam_stats]
        for title, playtime in ((XboxTitle, XboxTitle.minutes), (PsnTitle, PsnTitle.playtime_seconds // 60)):
            sources.append(
                select(GameAccount.user_id, null(), null(), playtime, null(), title.name, null(), null())
                .join(title, title.account_id == GameAccount.id)
                .where(GameAccount.user_id.in_(users), func.lower(func.btrim(title.name)).in_(names),
                       playtime.is_not(None))
            )
        combined = union_all(*sources).subquery()
        for user_id, game_id, rank, playtime, matches, title, _, _ in await session.execute(
            select(combined).order_by(combined.c.checked_at.desc(), combined.c.stat_id)
        ):
            if title is not None:
                game_id = names.get(title_key(title))
                if game_id is None or (members_by_game is not None and user_id not in members_by_game[game_id]):
                    continue
            item = stats[user_id, game_id]
            if rank and rank not in item["ranks"]:
                item["ranks"].append(rank)
            for key, value in (("minutes", playtime), ("matches", matches)):
                if value is not None and (item[key] is None or value > item[key]):
                    item[key] = value
        return stats

    @staticmethod
    async def members(session, lobby_id):
        return list(await session.scalars(select(PartyMember).where(PartyMember.lobby_id == lobby_id)
                                    .order_by(PartyMember.joined_at, PartyMember.user_id)))

    @staticmethod
    async def blocked_by_user(session, users):
        blocked = defaultdict(set)
        pairs = await session.execute(
            select(Block.actor_id, Block.target_id).where(or_(Block.actor_id.in_(users), Block.target_id.in_(users)))
        )
        for actor, target in pairs:
            if actor in users:
                blocked[actor].add(target)
            if target in users:
                blocked[target].add(actor)
        return blocked

    @classmethod
    async def blocked_peers(cls, session, users):
        return set().union(*(await cls.blocked_by_user(session, users)).values())

    @staticmethod
    async def notice(session, now, user_ids, kind, lobby, *, offer_id=None, reminder=False, contact_ids=(),
                     game_name=None):
        game = game_name if game_name is not None else (await session.get(Game, lobby.game_id)).name
        session.add_all(PartyNotice(
            user_id=user_id, game=game, kind=kind, lobby_id=lobby.id, offer_id=offer_id,
            reminder_lobby=lobby.id if reminder else None, send_after=now, created_at=now, contact_ids=list(contact_ids),
        ) for user_id in user_ids)

    @retry_transaction
    async def create(self, user_id, game_id, seats, wanted, description, consent, username=None):
        seats, wanted = number(seats), number(wanted)
        if seats + wanted > MAX_CAPACITY:
            raise DomainError(f"В лобби может быть не больше {MAX_CAPACITY} игроков.")
        if type(game_id) is not int or game_id not in GAME_IDS:
            raise DomainError("Выбери игру из списка.")
        if not isinstance(description, str) or len(description.strip()) > 200 or "\x00" in description:
            raise DomainError("Описание должно быть не длиннее 200 символов.")
        require_consent(consent)
        async with self.write(user_id=user_id, include_own=True) as (session, now, _):
            existing = await session.get(PartyMember, user_id)
            if existing is not None:
                lobby = await session.get(PartyLobby, existing.lobby_id)
                if (lobby.leader_id, lobby.game_id, lobby.capacity, lobby.description, existing.seats) == (
                    user_id, game_id, seats + wanted, description.strip(), seats,
                ):
                    return lobby.id
                raise DomainError("Ты уже состоишь в лобби.")
            if await session.get(Game, game_id) is None:
                raise DomainError("Игра недоступна.")
            lobby = PartyLobby(leader_id=user_id, game_id=game_id, capacity=seats + wanted,
                               description=description.strip(), expires_at=now + SEARCH_TIME)
            session.add(lobby)
            await session.flush()
            session.add(PartyMember(user_id=user_id, lobby_id=lobby.id, seats=seats, username=username, joined_at=now))
            return lobby.id

    @retry_transaction
    async def propose(self, user_id, target_id, *, seats=None, capacity=None, consent=None, username=None):
        require_consent(consent)
        if capacity is None:
            seats = number(seats)
        else:
            capacity = number(capacity, 2)
            seats = username = None
        async with self.write(user_id=user_id, lobby_id=target_id, include_own=capacity is not None) as (
            session, now, lobby_ids,
        ):
            member = await session.get(PartyMember, user_id)
            if capacity is not None and member is None:
                raise DomainError("Сначала создай своё лобби.")
            if capacity is not None and member.lobby_id not in lobby_ids:
                raise DomainError("Состав лобби изменился. Открой список заново.")
            offer = PartyOffer(
                sender_id=user_id, source_id=member.lobby_id if capacity is not None else None, target_id=target_id,
                seats=seats, capacity=capacity, username=username, created_at=now,
            )
            if await self.compatible_offer(session, offer, now) is None:
                raise DomainError("Предложение недоступно. Проверь игру, состав и количество мест.")
            previous = await session.scalar(select(PartyOffer).where(
                PartyOffer.sender_id == user_id, PartyOffer.target_id == target_id,
            ))
            if previous:
                if (previous.capacity, previous.seats, previous.username) == (capacity, seats, username):
                    return previous.id
                raise DomainError("Сначала отзови текущее предложение этому лобби.")
            await self.reserve_offer_slot(session, user_id, now)
            session.add(offer)
            await session.flush()
            target = await session.get(PartyLobby, target_id)
            await self.notice(session, now, (target.leader_id,), "merge" if offer.source_id else "join",
                        target, offer_id=offer.id)
            return offer.id

    async def reserve_offer_slot(self, session, user_id, now):
        # write() already holds the sender's row lock across this read and the insert.
        activity = await session.get(PartyOfferActivity, user_id)
        recent = [stamp for stamp in activity.submitted_at if stamp > now - OFFER_RATE_WINDOW] if activity else []
        if len(recent) >= NEW_OFFER_LIMIT:
            raise DomainError(f"За минуту можно отправить до {NEW_OFFER_LIMIT} заявок. Попробуй чуть позже.")
        pending = await session.scalar(select(func.count()).select_from(PartyOffer).where(PartyOffer.sender_id == user_id))
        if pending >= ACTIVE_OFFER_LIMIT:
            raise DomainError(f"У тебя уже {ACTIVE_OFFER_LIMIT} активных заявок. Отзови одну, чтобы отправить новую.")
        if activity is None:
            session.add(PartyOfferActivity(user_id=user_id, submitted_at=[now]))
        else:
            activity.submitted_at = [*recent, now]

    async def compatible_offer(self, session, offer, now):
        _, valid = await self.check_offers(session, [offer], now)
        if terms := valid.get(offer.id):
            return terms[0], terms[1]

    async def check_offers(self, session, offers, now):
        if not offers:
            return {}, {}
        room_ids = {room_id for offer in offers for room_id in (offer.source_id, offer.target_id) if room_id is not None}
        senders = {offer.sender_id for offer in offers}
        rooms = {room.id: room for room in await session.scalars(select(PartyLobby).where(PartyLobby.id.in_(room_ids)))}
        groups, members = defaultdict(list), {}
        for member in await session.scalars(select(PartyMember).where(
            or_(PartyMember.lobby_id.in_(room_ids), PartyMember.user_id.in_(senders)),
        ).order_by(PartyMember.joined_at, PartyMember.user_id)):
            groups[member.lobby_id].append(member)
            members[member.user_id] = member
        applicants = await session.scalars(select(User.id).where(
            User.id.in_(senders - members.keys()), User.banned.is_(False),
        )) if senders - members.keys() else ()
        applicants = set(applicants)
        blocked = await self.blocked_by_user(session, senders | {
            peer.user_id for offer in offers for peer in groups.get(offer.source_id, ())
        })
        valid = {}
        for offer in offers:
            target = rooms.get(offer.target_id)
            if not target or target.expires_at <= now or target.leader_id is None:
                continue
            target_members = groups[target.id]
            source_members = groups.get(offer.source_id, [])
            if offer.source_id is None:
                if offer.sender_id not in applicants:
                    continue
                incoming, size, capacity = {offer.sender_id}, offer.seats, target.capacity
            else:
                source = rooms.get(offer.source_id)
                sender = members.get(offer.sender_id)
                if (not source or source.expires_at <= now or not sender or sender.lobby_id != source.id
                        or source.id == target.id or source.leader_id != offer.sender_id
                        or source.game_id != target.game_id):
                    continue
                incoming = {peer.user_id for peer in source_members}
                size, capacity = sum(peer.seats for peer in source_members), offer.capacity
            if capacity > MAX_CAPACITY or sum(peer.seats for peer in target_members) + size > capacity:
                continue
            if any(blocked[peer].intersection(member.user_id for member in target_members) for peer in incoming):
                continue
            valid[offer.id] = (target, target_members, source_members)
        return rooms, valid

    async def invalidate_offers(self, session, now, lobby_ids):
        offers = select(PartyOffer).where(or_(
            PartyOffer.target_id.in_(lobby_ids), PartyOffer.source_id.in_(lobby_ids),
        )).order_by(PartyOffer.id).with_for_update(skip_locked=True)
        pending = list(await session.scalars(offers))
        rooms, valid = await self.check_offers(session, pending, now)
        outdated = [offer for offer in pending if offer.id not in valid]
        games = {rooms[offer.target_id].game_id for offer in outdated if offer.target_id in rooms}
        names = dict((await session.execute(select(Game.app_id, Game.name).where(Game.app_id.in_(games)))).all()) if games else {}
        for offer in outdated:
            target = rooms.get(offer.target_id)
            if target:
                await self.notice(session, now, (offer.sender_id,), "outdated", target,
                                  game_name=names[target.game_id])
            await session.delete(offer)

    def contact(self, user, member):
        if user.banned or user.is_test:
            return None
        return {
            "user_id": user.id, "name": user.name,
            **self.contacts.channels(user, member.username, lobby=True),
        }

    @retry_transaction
    async def respond(self, user_id, offer_id, action, *, expected=None):
        if action not in {"accept", "reject", "withdraw"}:
            raise DomainError("Неизвестное действие с предложением.")
        async with self.write(user_id=user_id, offer_id=offer_id) as (session, now, lobby_ids):
            offer = await session.get(PartyOffer, offer_id, with_for_update=True)
            if offer is None:
                return False
            if offer.target_id not in lobby_ids:
                return False
            target = await session.get(PartyLobby, offer.target_id)
            if action == "withdraw":
                if offer.sender_id != user_id:
                    raise DomainError("Это предложение другого игрока.")
                await session.delete(offer)
                return True
            if target.leader_id != user_id:
                raise DomainError("Решение принимает лидер лобби.")
            if action == "reject":
                await self.notice(session, now, (offer.sender_id,), "rejected", target)
                await session.delete(offer)
                return True
            valid = await self.compatible_offer(session, offer, now)
            if valid is None:
                await self.notice(session, now, (offer.sender_id,), "outdated", target)
                await session.delete(offer)
                return False
            target, previous = valid
            before = sum(row.seats for row in previous)
            source = await session.get(PartyLobby, offer.source_id) if offer.source_id else None
            incoming = await self.members(session, source.id) if source else []
            size = sum(row.seats for row in incoming) if source else offer.seats
            if expected is not None and expected != (size, before + size, offer.capacity or target.capacity):
                return False
            if source:
                target.capacity = offer.capacity
                if source.expires_at > target.expires_at:
                    target.expires_at, target.reminded = source.expires_at, False
                    await self.clear_reminder(session, target.id)
                for index, row in enumerate(incoming):
                    row.lobby_id = target.id
                    row.joined_at = now + timedelta(microseconds=index)
                await session.flush()
                await session.delete(offer)
                await session.flush()
                await self.remove_lobby(session, now, source)
            else:
                incoming = [PartyMember(user_id=offer.sender_id, lobby_id=target.id, seats=offer.seats,
                                        username=offer.username, joined_at=now)]
                session.add_all(incoming)
                await session.delete(offer)
            joined = [row.user_id for row in incoming]
            existing = [row.user_id for row in previous]
            await self.notice(session, now, existing, "joined", target, contact_ids=joined)
            await self.notice(session, now, joined, "accepted", target, contact_ids=existing)
            await self.notify_full(session, now, target, previous + incoming, before)
            return True

    @staticmethod
    async def clear_reminder(session, lobby_id):
        await session.execute(delete(PartyNotice).where(PartyNotice.reminder_lobby == lobby_id))

    async def notify_full(self, session, now, lobby, members, before):
        if before < lobby.capacity and sum(row.seats for row in members) == lobby.capacity:
            await self.notice(session, now, (member.user_id for member in members), "full", lobby)

    async def remove_lobby(self, session, now, lobby):
        for offer in await session.scalars(select(PartyOffer).where(PartyOffer.target_id == lobby.id)):
            await self.notice(session, now, (offer.sender_id,), "outdated", lobby)
        await session.delete(lobby)
        await session.flush()

    async def hand_off(self, session, now, lobby):
        members = await self.members(session, lobby.id)
        if not members:
            await self.remove_lobby(session, now, lobby)
        elif members[0].user_id != lobby.leader_id and not any(row.user_id == lobby.leader_id for row in members):
            old_leader = lobby.leader_id
            lobby.leader_id, lobby.reminded = members[0].user_id, False
            await self.clear_reminder(session, lobby.id)
            for offer in await session.scalars(select(PartyOffer).where(PartyOffer.target_id == lobby.id)):
                await session.execute(delete(PartyNotice).where(PartyNotice.offer_id == offer.id, PartyNotice.user_id == old_leader))
                await self.notice(session, now, (lobby.leader_id,), "merge" if offer.source_id else "join",
                            lobby, offer_id=offer.id)

    @retry_transaction
    async def manage(self, user_id, lobby_id, action, *, seats=None, peer_id=None):
        if action not in {"stop", "extend", "resize", "leave", "kick"}:
            raise DomainError("Неизвестное действие с лобби.")
        async with self.write(user_id=user_id, lobby_id=lobby_id) as (session, now, _):
            lobby = await session.get(PartyLobby, lobby_id)
            if lobby is None:
                return False
            member = await session.get(PartyMember, user_id)
            if not member or member.lobby_id != lobby.id:
                if action == "leave":
                    return False
                raise DomainError("Ты не состоишь в этом лобби.")
            if action in {"stop", "extend", "kick"} and lobby.leader_id != user_id:
                raise DomainError("Это действие доступно только лидеру.")
            if action == "stop":
                await self.remove_lobby(session, now, lobby)
            elif action == "extend":
                if lobby.expires_at - now > REMINDER_WINDOW:
                    return False
                lobby.expires_at += SEARCH_TIME
                lobby.reminded = False
                await self.clear_reminder(session, lobby.id)
            elif action == "resize":
                seats = number(seats)
                if seats == member.seats:
                    return False
                members = await self.members(session, lobby.id)
                before = sum(row.seats for row in members)
                if before - member.seats + seats > lobby.capacity:
                    raise DomainError("В лобби недостаточно свободных мест.")
                member.seats = seats
                await self.notify_full(session, now, lobby, members, before)
            elif action in {"leave", "kick"}:
                if action == "kick":
                    member = await session.get(PartyMember, peer_id)
                    if not member or member.lobby_id != lobby.id or member.user_id == user_id:
                        return False
                    await self.notice(session, now, (member.user_id,), "removed", lobby)
                await session.delete(member)
                await session.flush()
                await self.notice(session, now, (row.user_id for row in await self.members(session, lobby.id)), "left", lobby)
                await self.hand_off(session, now, lobby)
            return True

    async def clean(self, session, now, lobby_ids):
        expired = await session.scalars(select(PartyLobby).where(
            PartyLobby.id.in_(lobby_ids), PartyLobby.expires_at <= now,
        ))
        for lobby in expired:
            await self.remove_lobby(session, now, lobby)
        await session.execute(delete(PartyMember).where(
            PartyMember.lobby_id.in_(lobby_ids),
            PartyMember.user_id.in_(select(User.id).where(User.banned.is_(True))),
        ))
        has_leader = select(PartyMember.user_id).where(
            PartyMember.lobby_id == PartyLobby.id, PartyMember.user_id == PartyLobby.leader_id,
        ).exists()
        for lobby in await session.scalars(select(PartyLobby).where(PartyLobby.id.in_(lobby_ids), ~has_leader)):
            await self.hand_off(session, now, lobby)

    async def tick(self, *, batch_size=32, admit=nullcontext):
        now = utcnow()
        await self.clean_notices(now, batch_size, admit)
        banned_member = select(PartyMember.user_id).join(User, User.id == PartyMember.user_id).where(
            PartyMember.lobby_id == PartyLobby.id, User.banned.is_(True),
        ).exists()
        candidates = select(PartyLobby.id).where(or_(
            PartyLobby.expires_at <= now,
            (PartyLobby.expires_at <= now + REMINDER_WINDOW) & PartyLobby.reminded.is_(False),
            PartyLobby.leader_id.is_(None), banned_member,
        )).order_by(PartyLobby.id).limit(batch_size)
        after = 0
        while True:
            async with admit(), self.db.session() as session:
                ids = (await session.scalars(candidates.where(PartyLobby.id > after))).all()
            for lobby_id in ids:
                async with admit():
                    await self.tick_lobby(lobby_id)
            if len(ids) < batch_size:
                break
            after = ids[-1]
        if monotonic() >= self._next_offer_sweep:
            self._next_offer_sweep = monotonic() + OFFER_SWEEP_INTERVAL
            try:
                async for lobby_id in self.invalid_offer_targets(batch_size, admit):
                    # The normal write path checks compatibility again under locks.
                    async with admit():
                        await self.tick_lobby(lobby_id)
            except BaseException:
                self._next_offer_sweep = 0.0
                raise

    async def clean_notices(self, now, batch_size, admit):
        async with admit(), self.db.session() as session:
            upper = await session.scalar(select(func.max(PartyNotice.id)))
        if upper is None:
            return
        expired = select(PartyNotice.id).where(PartyNotice.id <= upper, or_(
            PartyNotice.created_at < now - timedelta(days=1),
            PartyNotice.telegram_at.is_not(None) & PartyNotice.seen_at.is_not(None) & (PartyNotice.contact_ids == []),
        )).order_by(PartyNotice.id).limit(batch_size)
        while True:
            async with admit(), self.db.session.begin() as session:
                removed = (await session.scalars(delete(PartyNotice).where(
                    PartyNotice.id.in_(expired),
                ).returning(PartyNotice.id))).all()
            if len(removed) < batch_size:
                return

    async def invalid_offer_targets(self, batch_size, admit):
        async with admit(), self.db.session() as session:
            upper = await session.scalar(select(func.max(PartyOffer.id)))
        after = (0, 0)
        last_target = 0
        while upper is not None:
            async with admit(), self.read_view() as (session, now):
                offers = (await session.scalars(select(PartyOffer).where(
                    tuple_(PartyOffer.target_id, PartyOffer.id) > after, PartyOffer.id <= upper,
                ).order_by(PartyOffer.target_id, PartyOffer.id).limit(batch_size))).all()
                if not offers:
                    break
                _, valid = await self.check_offers(session, offers, now)
                after = (offers[-1].target_id, offers[-1].id)
                targets = sorted({offer.target_id for offer in offers
                                  if offer.target_id > last_target and offer.id not in valid})
            for lobby_id in targets:
                last_target = lobby_id
                yield lobby_id

    @retry_transaction
    async def tick_lobby(self, lobby_id):
        async with self.write(lobby_id=lobby_id, wake=False) as (session, now, _):
            lobby = await session.get(PartyLobby, lobby_id)
            if lobby and not lobby.reminded and lobby.expires_at <= now + REMINDER_WINDOW:
                lobby.reminded = True
                await self.notice(session, now, (lobby.leader_id,), "extend", lobby, reminder=True)

    @asynccontextmanager
    async def read_view(self):
        # The ranking, members and offers must describe the same committed composition.
        async with self.db.session() as session:
            await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            yield session, utcnow()

    @staticmethod
    def own_room(user_id):
        return select(PartyMember.lobby_id).where(PartyMember.user_id == user_id)

    async def rank_context(self, session, user_id, game_id):
        membership = self.own_room(user_id).scalar_subquery()
        games = RANK_SCALES if game_id is None else {game_id} & RANK_SCALES.keys()
        viewer = defaultdict(dict)
        if not games:
            return await session.scalar(self.own_room(user_id)), viewer
        own = select(membership.label("room")).subquery()
        stats = rank_rows().where(GameAccount.user_id == user_id, GameStats.game_id.in_(games)).subquery()
        query = select(own.c.room, stats.c.game_id, stats.c.rank, stats.c.scope, stats.c.modes).select_from(own).outerjoin(
            stats, true(),
        ).order_by(stats.c.checked_at.desc(), stats.c.stat_id)
        own_id = None
        for own_id, game, rank, scope, modes in await session.execute(query):
            if game is not None:
                for mode, position in ranked_positions(game, rank, scope, modes).items():
                    viewer[game].setdefault(mode, position)
        return own_id, viewer

    async def public_page(self, session, user_id, own_id, now, game_id, page, size, viewer):
        rooms = public_rooms(user_id, own_id, now, game_id).cte("public_party_rooms")
        if viewer:
            lobby_games, ranks = {}, defaultdict(lambda: defaultdict(dict))
            for member, game, rank, scope, modes, checked_at, stat_id, room_id, count, newest in await session.execute(
                ranked_room_page(rooms, viewer, first_page_size=size if page == 0 else 0),
            ):
                if room_id is None:
                    total, newest_ids = count, newest or []
                    continue
                lobby_games[room_id] = game
                priority = checked_at, -stat_id
                for mode, position in ranked_positions(game, rank, scope, modes).items():
                    if mode in viewer[game]:
                        current = ranks[room_id][member].get(mode)
                        # The newest valid rank wins per mode, then the smallest stats ID.
                        if current is None or priority > current[0]:
                            ranks[room_id][member][mode] = priority, position

            order = {}
            for room_id, ranked_members in ranks.items():
                game = lobby_games[room_id]
                members = ({mode: entry[1] for mode, entry in modes.items()} for modes in ranked_members.values())
                order[room_id] = rank_distance(game, viewer[game], members), -room_id

            page = min(page, max(0, (total - 1) // size))
            start = page * size
            ids = nsmallest(start + size, order, key=order.__getitem__)[start:]
            needed = min(size, total - start) - len(ids)
            if needed > 0:
                if newest_ids:
                    # Top size by ID contains enough unranked rooms after removing the finite prefix.
                    ids.extend([room_id for room_id in newest_ids if room_id not in order][:needed])
                else:
                    ids.extend(await session.scalars(unranked_room_ids(rooms, order, max(0, start - len(order)), needed)))
        else:
            rows = (await session.execute(public_room_page(rooms, page, size))).all()
            total = rows[0].total
            page = min(page, max(0, (total - 1) // size))
            ids = [row.id for row in rows if row.id is not None]
        return ids, {"page": page, "size": size, "total": total, "has_next": (page + 1) * size < total}

    async def room_cards(self, session, user_id, room_ids, own_id, now):
        if not room_ids:
            return {}
        rooms, members, by_game = {}, defaultdict(list), defaultdict(set)
        for room, game, member, user in await session.execute(
            select(PartyLobby, Game, PartyMember, User).options(
                raiseload("*"), load_only(User.id, User.name, User.telegram_id, User.banned, User.is_test,
                                         User.discord_id, User.discord_username, User.share_discord, User.share_username),
                load_only(Game.app_id, Game.name, Game.aliases),
            ).select_from(PartyLobby).join(Game, Game.app_id == PartyLobby.game_id)
            .join(PartyMember, PartyMember.lobby_id == PartyLobby.id)
            .join(User, User.id == PartyMember.user_id)
            .where(PartyLobby.id.in_(room_ids), PartyLobby.expires_at > now, PartyLobby.leader_id.is_not(None),
                   User.banned.is_(False))
            .order_by(PartyLobby.id, PartyMember.joined_at, PartyMember.user_id)
        ):
            rooms[room.id] = room, game
            members[room.id].append((member, user))
            by_game[room.game_id].add(member.user_id)
        if not rooms:
            return {}
        stats = await self.statistics(
            session, set().union(*by_game.values()), by_game, linked_only=True, members_by_game=by_game,
            catalog={game.app_id: game for _, game in rooms.values()}.values(),
        )
        blocked = await self.blocked_peers(session, {user_id}) if len(members.get(own_id, ())) > 1 else set()
        return {
            room.id: {
                "id": room.id, "game_id": room.game_id, "game": game.name,
                "used": sum(member.seats for member, _ in members[room.id]), "capacity": room.capacity,
                "description": room.description, "leader_id": room.leader_id,
                "expires_at": room.expires_at.replace(tzinfo=UTC).isoformat(),
                "can_extend": room.leader_id == user_id and room.expires_at - now <= REMINDER_WINDOW,
                "members": [{
                    "id": member.user_id, "name": user.name, "seats": member.seats,
                    "stats": stats[member.user_id, room.game_id],
                    "contact": self.contact(user, member)
                    if room.id == own_id and member.user_id != user_id and member.user_id not in blocked else None,
                } for member, user in members[room.id]],
            } for room, game in rooms.values()
        }

    async def offer_lists(self, session, user_id, led_room_id, now):
        offers = list(await session.scalars(select(PartyOffer).where(or_(
            PartyOffer.sender_id == user_id, PartyOffer.target_id == led_room_id if led_room_id is not None else False,
        )).order_by(PartyOffer.id.desc())))
        _, valid = await self.check_offers(session, offers, now)
        if not valid:
            return {"incoming": [], "outgoing": []}
        people = {offer.sender_id for offer in offers if offer.id in valid} | {
            member.user_id for _, target, source in valid.values() for member in (*target, *source)
        }
        names = dict((await session.execute(select(User.id, User.name).where(
            User.id.in_(people), User.banned.is_(False),
        ))).all())
        games = {room.game_id for room, _, _ in valid.values()}
        titles = dict((await session.execute(select(Game.app_id, Game.name).where(Game.app_id.in_(games)))).all())
        incoming, outgoing, senders = [], [], {}
        for offer in offers:
            if offer.id not in valid:
                continue
            room, target, source = valid[offer.id]
            if (room.leader_id not in names or offer.sender_id not in names
                    or not any(member.user_id == room.leader_id for member in target)):
                continue
            size = sum(member.seats for member in source if member.user_id in names) if source else offer.seats
            used = sum(member.seats for member in target if member.user_id in names)
            data = {
                "id": offer.id, "sender": names[offer.sender_id], "target": names[room.leader_id],
                "target_id": room.id, "source_id": offer.source_id, "size": size, "used": used + size,
                "capacity": offer.capacity or room.capacity, "game_id": room.game_id, "game": titles[room.game_id],
            }
            if offer.sender_id == user_id:
                outgoing.append(data)
            else:
                incoming.append(data)
                senders[offer.id] = offer.sender_id
        if incoming:
            ranks = await self.applicant_ranks(session, set(senders.values()), incoming[0]["game_id"])
            for data in incoming:
                data["ranks"] = ranks[senders[data["id"]]]
        return {"incoming": incoming, "outgoing": outgoing}

    async def state(self, user_id, game_id=None, *, page=0, size=20, include_offers=True, catalog=False, notices=False):
        async with self.read_view() as (session, now):
            own_id, viewer = await self.rank_context(session, user_id, game_id)
            ids, pagination = await self.public_page(session, user_id, own_id, now, game_id, page, size, viewer)
            room_ids = ids if own_id is None else [*ids, own_id]
            cards = await self.room_cards(session, user_id, room_ids, own_id, now)
            mine = cards.get(own_id)
            led_room = own_id if mine and mine["leader_id"] == user_id else None
            offers = await self.offer_lists(session, user_id, led_room, now) if include_offers else {}
            result = {"lobbies": [cards[room_id] for room_id in ids], "mine": mine, "pagination": pagination, **offers}
            if catalog:
                result["games"] = await self.game_catalog(session, user_id)
            if notices:
                result["notices"] = await self.unread_notices(session, user_id)
            return result

    async def lobby_details(self, user_id, target_id=None):
        """Read the viewer's lobby and one visible target, in one snapshot."""
        async with self.read_view() as (session, now):
            own_id = await session.scalar(self.own_room(user_id))
            ids = {own_id} if own_id is not None else set()
            if target_id is not None and target_id != own_id:
                visible = await session.scalar(public_rooms(user_id, own_id, now, lobby_id=target_id))
                if visible is not None:
                    ids.add(visible)
            cards = await self.room_cards(session, user_id, ids, own_id, now)
            return cards.get(own_id), cards.get(target_id)

    async def offers(self, user_id):
        async with self.read_view() as (session, now):
            led_room = await session.scalar(select(PartyLobby.id).join(
                PartyMember, PartyMember.lobby_id == PartyLobby.id,
            ).where(PartyMember.user_id == user_id, PartyLobby.leader_id == user_id, PartyLobby.expires_at > now))
            return await self.offer_lists(session, user_id, led_room, now)

    async def can_view_photo(self, user_id, lobby_id, target_id):
        async with self.read_view() as (session, now):
            own_id = await session.scalar(self.own_room(user_id))
            if lobby_id == own_id:
                base = select(PartyLobby.id).where(PartyLobby.id == lobby_id, PartyLobby.expires_at > now)
                if target_id in await self.blocked_peers(session, {user_id}):
                    return False
            else:
                base = public_rooms(user_id, own_id, now, lobby_id=lobby_id)
            visible = base.subquery()
            return bool(await session.scalar(select(select(visible.c.id).where(
                select(PartyMember.user_id).join(User, User.id == PartyMember.user_id).where(
                    PartyMember.lobby_id == visible.c.id, PartyMember.user_id == target_id, User.banned.is_(False),
                ).exists(),
            ).exists())))

    async def seen(self, user_id, ids):
        if not isinstance(ids, list) or len(ids) > 200 or any(type(item) is not int or not 0 < item < 2**31 for item in ids):
            raise DomainError("Некорректный список уведомлений.")
        async with self.db.session.begin() as session:
            await session.execute(update(PartyNotice).where(
                PartyNotice.id.in_(ids), PartyNotice.seen_at.is_(None), PartyNotice.user_id == user_id,
            ).values(seen_at=utcnow()))

    async def notices(self, user_id):
        async with self.db.session() as session:
            return await self.unread_notices(session, user_id)

    @staticmethod
    async def unread_notices(session, user_id):
        rows = await session.execute(select(PartyNotice.id, PartyNotice.kind, PartyNotice.game).where(
            PartyNotice.user_id == user_id, PartyNotice.seen_at.is_(None),
        ).order_by(PartyNotice.id).limit(200))
        return [{"id": ident, "kind": kind, "game": game} for ident, kind, game in rows]

    async def take_notice(self):
        async with self.db.session.begin() as session:
            found = (await session.execute(select(PartyNotice, User.telegram_id).join(User, User.id == PartyNotice.user_id).where(
                User.banned.is_(False), PartyNotice.telegram_at.is_(None), PartyNotice.send_after <= utcnow(),
            ).order_by(PartyNotice.send_after, PartyNotice.id).limit(1)
                .with_for_update(of=PartyNotice, skip_locked=True))).first()
            if found is None:
                return None
            row, telegram_id = found
            now = utcnow()
            row.telegram_at = now
            ranks = None
            if row.kind == "join":
                offer = await session.get(PartyOffer, row.offer_id)
                active = await self.compatible_offer(session, offer, now) if offer else None
                if active and active[0].leader_id == row.user_id:
                    ranks = (await self.applicant_ranks(session, (offer.sender_id,), active[0].game_id))[offer.sender_id]
            contacts = []
            if row.contact_ids:
                member = await session.get(PartyMember, row.user_id)
                eligible = set(row.contact_ids) - await self.blocked_peers(session, {row.user_id})
                if member and eligible:
                    peers = await session.execute(select(PartyMember, User).options(raiseload("*"))
                        .join(User, User.id == PartyMember.user_id).where(
                            PartyMember.lobby_id == member.lobby_id, PartyMember.user_id.in_(eligible),
                        ).order_by(PartyMember.joined_at, PartyMember.user_id))
                    contacts = [contact for peer, user in peers if (contact := self.contact(user, peer)) is not None]
            row.contact_ids = []
            return {"id": row.id, "telegram_id": telegram_id, "kind": row.kind, "game": row.game,
                    "lobby_id": row.lobby_id, "offer_id": row.offer_id,
                    "contacts": contacts, "ranks": ranks}

    async def retry_notice(self, notice_id, retry_after, contact_ids):
        async with self.db.session.begin() as session:
            values = {"contact_ids": contact_ids,
                "telegram_at": None, "send_after": utcnow() + timedelta(seconds=retry_after),
            }
            await session.execute(update(PartyNotice).where(PartyNotice.id == notice_id).values(**values))
