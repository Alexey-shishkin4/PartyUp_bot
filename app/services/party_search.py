from asyncio import Event
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import UTC, timedelta

from sqlalchemy import case, delete, func, null, or_, select, update
from sqlalchemy.orm import raiseload

from app.domain.errors import DomainError
from app.domain.party_ranking import lobby_sort_key
from app.domain.party_search import GAME_IDS, MAX_CAPACITY, REMINDER_WINDOW, SEARCH_TIME
from app.domain.ranks import MODE_RANK_GAMES, ranked_positions
from app.domain.registration_games import title_key
from app.persistence.models import (
    Block, Game, GameAccount, GameStats, PartyLobby, PartyMember, PartyNotice, PartyOffer,
    PsnTitle, User, UserGame, XboxTitle, utcnow,
)
from app.persistence.transactions import lock_key, retry_transaction

from .contacts import ContactService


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
    async def statistics(cls, session, users, game_ids, *, linked_only=False, rankings=None, catalog=None,
                         members_by_game=None):
        stats = defaultdict(lambda: {"ranks": [], "minutes": None, "matches": None})
        if not users or not game_ids:
            return stats
        mode_ranks = (case((GameStats.game_id.in_(MODE_RANK_GAMES), GameStats.details["ranks"]))
                      if rankings is not None else null())
        rows = cls.account_stats(users, game_ids).add_columns(GameStats.scope, mode_ranks)
        if members_by_game is not None:
            rows = rows.where(or_(*( (GameStats.game_id == game) & GameAccount.user_id.in_(members)
                                    for game, members in members_by_game.items())))
        for user_id, game_id, rank, minutes, matches, scope, modes in await session.execute(rows):
            item = stats[user_id, game_id]
            if rank and rank not in item["ranks"]:
                item["ranks"].append(rank)
            if rankings is not None:
                for mode, position in ranked_positions(game_id, rank, scope, modes).items():
                    rankings[user_id, game_id].setdefault(mode, position)
            for key, value in (("minutes", minutes), ("matches", matches)):
                if value is not None and (item[key] is None or value > item[key]):
                    item[key] = value
        steam = select(GameAccount.user_id).where(GameAccount.user_id.in_(users), GameAccount.platform == "steam")
        rows = select(UserGame.user_id, UserGame.app_id, UserGame.minutes, UserGame.dota_match_minutes,
                      UserGame.reported_hours).where(
            UserGame.user_id.in_(users), UserGame.app_id.in_(game_ids),
        )
        if members_by_game is not None:
            rows = rows.where(or_(*( (UserGame.app_id == game) & UserGame.user_id.in_(members)
                                    for game, members in members_by_game.items())))
        if linked_only:
            rows = rows.where(UserGame.user_id.in_(steam))
        for user_id, game_id, steam_minutes, dota_minutes, reported_hours in await session.execute(rows):
            minutes = steam_minutes or dota_minutes or 0
            if not linked_only and not minutes:
                minutes = (reported_hours or 0) * 60
            if minutes:
                item = stats[user_id, game_id]
                item["minutes"] = max(minutes, item["minutes"] or 0)
        names = {}
        if catalog is None:
            catalog = await session.scalars(select(Game).where(Game.app_id.in_(game_ids)))
        for game in catalog:
            for name in (game.name, *(game.aliases or [])):
                names[title_key(name)] = game.app_id
        for title, minutes in ((XboxTitle, XboxTitle.minutes), (PsnTitle, PsnTitle.playtime_seconds // 60)):
            for user_id, name, playtime in await session.execute(
                select(GameAccount.user_id, title.name, minutes)
                .join(title, title.account_id == GameAccount.id)
                .where(GameAccount.user_id.in_(users), func.lower(func.btrim(title.name)).in_(names))
            ):
                game_id = names.get(title_key(name))
                if (game_id is not None and playtime is not None
                        and (members_by_game is None or user_id in members_by_game[game_id])):
                    item = stats[user_id, game_id]
                    item["minutes"] = max(playtime, item["minutes"] or 0)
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
    async def notice(session, now, user_ids, kind, lobby, *, offer_id=None, reminder=False, contact_ids=()):
        game = (await session.get(Game, lobby.game_id)).name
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
            session.add(offer)
            await session.flush()
            target = await session.get(PartyLobby, target_id)
            await self.notice(session, now, (target.leader_id,), "merge" if offer.source_id else "join",
                        target, offer_id=offer.id)
            return offer.id

    async def compatible_offer(self, session, offer, now):
        target = await session.get(PartyLobby, offer.target_id)
        if not target or target.expires_at <= now or target.leader_id is None:
            return None
        target_members = await self.members(session, target.id)
        member = await session.get(PartyMember, offer.sender_id)
        if offer.source_id is None:
            sender = await session.scalar(select(User.id).where(User.id == offer.sender_id, User.banned.is_(False)))
            if member is not None or not sender:
                return None
            incoming, size, capacity = {offer.sender_id}, offer.seats, target.capacity
        else:
            source = await session.get(PartyLobby, offer.source_id)
            if not source or source.expires_at <= now or not member or member.lobby_id != source.id or source.id == target.id:
                return None
            if source.leader_id != offer.sender_id or source.game_id != target.game_id:
                return None
            source_members = await self.members(session, source.id)
            incoming = {row.user_id for row in source_members}
            size, capacity = sum(row.seats for row in source_members), offer.capacity
        if capacity > MAX_CAPACITY or sum(row.seats for row in target_members) + size > capacity:
            return None
        if (await self.blocked_peers(session, incoming)).intersection(row.user_id for row in target_members):
            return None
        return target, target_members

    async def invalidate_offers(self, session, now, lobby_ids):
        offers = select(PartyOffer).where(or_(
            PartyOffer.target_id.in_(lobby_ids), PartyOffer.source_id.in_(lobby_ids),
        )).order_by(PartyOffer.id).with_for_update(skip_locked=True)
        for offer in await session.scalars(offers):
            if await self.compatible_offer(session, offer, now) is None:
                target = await session.get(PartyLobby, offer.target_id)
                if target:
                    await self.notice(session, now, (offer.sender_id,), "outdated", target)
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

    async def tick(self):
        now = utcnow()
        async with self.db.session.begin() as session:
            await session.execute(delete(PartyNotice).where(or_(
                PartyNotice.created_at < now - timedelta(days=1),
                PartyNotice.telegram_at.is_not(None) & PartyNotice.seen_at.is_not(None) & (PartyNotice.contact_ids == []),
            )))
            banned_member = select(PartyMember.user_id).join(User, User.id == PartyMember.user_id).where(
                PartyMember.lobby_id == PartyLobby.id, User.banned.is_(True),
            ).exists()
            has_offer = select(PartyOffer.id).where(PartyOffer.target_id == PartyLobby.id).exists()
            ids = (await session.scalars(select(PartyLobby.id).where(or_(
                PartyLobby.expires_at <= now,
                (PartyLobby.expires_at <= now + REMINDER_WINDOW) & PartyLobby.reminded.is_(False),
                PartyLobby.leader_id.is_(None), banned_member, has_offer,
            )).order_by(PartyLobby.id))).all()
        for lobby_id in ids:
            await self.tick_lobby(lobby_id)

    @retry_transaction
    async def tick_lobby(self, lobby_id):
        async with self.write(lobby_id=lobby_id, wake=False) as (session, now, _):
            lobby = await session.get(PartyLobby, lobby_id)
            if lobby and not lobby.reminded and lobby.expires_at <= now + REMINDER_WINDOW:
                lobby.reminded = True
                await self.notice(session, now, (lobby.leader_id,), "extend", lobby, reminder=True)

    async def state(self, user_id, game_id=None):
        async with self.db.session() as session:
            await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            now = utcnow()
            query = select(PartyLobby, Game).join(Game, Game.app_id == PartyLobby.game_id).where(
                PartyLobby.expires_at > now,
            )
            if game_id is not None:
                own_lobby = select(PartyMember.lobby_id).where(PartyMember.user_id == user_id).scalar_subquery()
                outgoing = select(PartyOffer.target_id).where(PartyOffer.sender_id == user_id)
                incoming = select(PartyOffer.source_id).where(PartyOffer.target_id == own_lobby)
                query = query.where(or_(
                    PartyLobby.game_id == game_id, PartyLobby.id == own_lobby,
                    PartyLobby.id.in_(outgoing), PartyLobby.id.in_(incoming),
                ))
            lobbies = (await session.execute(query.order_by(PartyLobby.id.desc()))).all()
            if not lobbies:
                return {"lobbies": [], "mine": None, "incoming": [], "outgoing": []}
            own = await session.get(PartyMember, user_id)
            groups = defaultdict(list)
            for member, user in await session.execute(
                select(PartyMember, User).options(raiseload("*")).join(User, User.id == PartyMember.user_id)
                .where(PartyMember.lobby_id.in_([lobby.id for lobby, _ in lobbies]), User.banned.is_(False))
                .order_by(PartyMember.joined_at, PartyMember.user_id)
            ):
                groups[member.lobby_id].append((member, user))
            mine_id = own.lobby_id if own else None
            related = {user_id} | {member.user_id for member, _ in groups[mine_id]}
            blocked_by_user = await self.blocked_by_user(session, related)
            blocked = set().union(*blocked_by_user.values())
            blocked_contacts = blocked_by_user[user_id]
            visible, mine = [], None
            rankings = defaultdict(dict)
            members_by_game = defaultdict(lambda: {user_id})
            for lobby, _ in lobbies:
                members_by_game[lobby.game_id].update(member.user_id for member, _ in groups[lobby.id])
            stats = await self.statistics(
                session, set().union(*members_by_game.values()), members_by_game,
                linked_only=True, rankings=rankings, members_by_game=members_by_game,
                catalog={game.app_id: game for _, game in lobbies}.values(),
            )
            counters = {}
            for lobby, game in lobbies:
                rows = groups[lobby.id]
                used = sum(member.seats for member, _ in rows)
                counters[lobby.id] = (used, lobby.capacity)
                if not rows or lobby.leader_id is None:
                    continue
                own_lobby = lobby.id == mine_id
                if not own_lobby and (
                    used >= lobby.capacity or (game_id is not None and lobby.game_id != game_id)
                    or blocked.intersection(member.user_id for member, _ in rows)
                ):
                    continue
                card = {
                    "id": lobby.id, "game_id": lobby.game_id, "game": game.name, "used": used, "capacity": lobby.capacity,
                    "description": lobby.description, "leader_id": lobby.leader_id,
                    "expires_at": lobby.expires_at.replace(tzinfo=UTC).isoformat(),
                    "can_extend": lobby.leader_id == user_id and lobby.expires_at - now <= REMINDER_WINDOW,
                    "members": [{
                        "id": member.user_id, "name": user.name, "seats": member.seats,
                        "stats": stats[member.user_id, lobby.game_id],
                        "contact": self.contact(user, member) if own_lobby and member.user_id != user_id
                        and member.user_id not in blocked_contacts else None,
                    } for member, user in rows],
                }
                if own_lobby:
                    mine = card
                else:
                    visible.append(card)
            visible.sort(key=lambda lobby: lobby_sort_key(lobby, user_id, rankings))
            incoming, outgoing, applicants = [], [], {}
            game_names = {game.app_id: game.name for _, game in lobbies}
            for offer, sender in await session.execute(select(PartyOffer, User.name).join(User, User.id == PartyOffer.sender_id)
                .where(or_(PartyOffer.sender_id == user_id,
                            PartyOffer.target_id == mine_id if mine and mine["leader_id"] == user_id else False))
                .order_by(PartyOffer.id.desc())):
                if offer.target_id not in counters or await self.compatible_offer(session, offer, now) is None:
                    continue
                size = counters.get(offer.source_id, (offer.seats, None))[0]
                used, capacity = counters[offer.target_id]
                target = await session.get(PartyLobby, offer.target_id)
                leader = next((user.name for _, user in groups[target.id] if user.id == target.leader_id), None)
                if leader is None:
                    continue
                data = {"id": offer.id, "sender": sender, "target": leader, "target_id": offer.target_id,
                        "source_id": offer.source_id, "size": size, "used": used + size,
                        "capacity": offer.capacity or capacity, "game_id": target.game_id,
                        "game": game_names[target.game_id]}
                if offer.sender_id == user_id:
                    outgoing.append(data)
                else:
                    incoming.append(data)
                    if offer.source_id is None:
                        applicants[offer.sender_id] = data
                    else:
                        data["ranks"] = stats[offer.sender_id, target.game_id]["ranks"]
            if applicants:
                ranks = await self.applicant_ranks(session, applicants, mine["game_id"])
                for applicant, data in applicants.items():
                    data["ranks"] = ranks[applicant]
            return {"lobbies": visible, "mine": mine, "incoming": incoming, "outgoing": outgoing}

    async def can_view_photo(self, user_id, lobby_id, target_id):
        async with self.db.session() as session:
            lobby = await session.get(PartyLobby, lobby_id)
            target = await session.get(User, target_id)
            member = await session.get(PartyMember, target_id)
            if not lobby or lobby.expires_at <= utcnow() or not target or target.banned:
                return False
            if not member or member.lobby_id != lobby_id:
                return False
            own = await session.get(PartyMember, user_id)
            if own and own.lobby_id == lobby_id:
                return target_id not in await self.blocked_peers(session, {user_id})
            rows = await self.members(session, lobby_id)
            related = {row.user_id for row in await self.members(session, own.lobby_id)} if own else {user_id}
            return (sum(row.seats for row in rows) < lobby.capacity
                    and not (await self.blocked_peers(session, related)).intersection(row.user_id for row in rows))

    async def seen(self, user_id, ids):
        if not isinstance(ids, list) or len(ids) > 200 or any(type(item) is not int or not 0 < item < 2**31 for item in ids):
            raise DomainError("Некорректный список уведомлений.")
        async with self.db.session.begin() as session:
            await session.execute(update(PartyNotice).where(
                PartyNotice.id.in_(ids), PartyNotice.seen_at.is_(None), PartyNotice.user_id == user_id,
            ).values(seen_at=utcnow()))

    async def notices(self, user_id):
        async with self.db.session() as session:
            return [{"id": row.id, "kind": row.kind, "game": row.game}
                    for row in await session.scalars(select(PartyNotice).where(
                        PartyNotice.user_id == user_id, PartyNotice.seen_at.is_(None),
                    ).order_by(PartyNotice.id).limit(200))]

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
