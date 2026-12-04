from asyncio import Event
from collections import defaultdict
from contextlib import contextmanager
from datetime import UTC, timedelta
import re

from sqlalchemy import case, delete, func, null, or_, select, update

from app.domain.errors import DomainError
from app.domain.party_ranking import lobby_sort_key
from app.domain.party_search import GAME_IDS, MAX_CAPACITY, REMINDER_WINDOW, SEARCH_TIME, contact_link
from app.domain.ranks import MODE_RANK_GAMES, ranked_positions
from app.domain.registration_games import title_key
from app.persistence.game_stats import writable_user
from app.persistence.models import (
    Block, Game, GameAccount, GameStats, PartyLobby, PartyMember, PartyNotice, PartyOffer,
    PsnTitle, User, UserGame, XboxTitle, utcnow,
)


def number(value, minimum=1):
    if type(value) is not int or not minimum <= value <= MAX_CAPACITY:
        raise DomainError(f"Укажи число от {minimum} до {MAX_CAPACITY}.")
    return value


def identity(consent, username, discord, share_discord):
    if consent is not True:
        raise DomainError("Подтверди согласие на обмен контактами.")
    if share_discord is True:
        if not isinstance(discord, str) or not re.fullmatch(r"[a-zA-Z0-9_.]{2,32}", discord.strip()):
            raise DomainError("Проверь имя пользователя Discord.")
        discord = discord.strip()
    else:
        discord = None
    return username, discord


class PartyFinder:
    def __init__(self, db, lock):
        self.db, self.lock = db, lock
        self.changed = Event()

    @contextmanager
    def write(self, *, wake=True):
        with self.lock, self.db.session.begin() as session:
            session.connection().exec_driver_sql(
                "SELECT pg_advisory_xact_lock(hashtext(current_schema()), hashtext('partyup:+1'))"
            )
            now = utcnow()
            self.clean(session, now)
            yield session, now
            session.flush()
            self.invalidate_offers(session, now)
        if wake:
            self.changed.set()

    def games(self, user_id=None):
        with self.db.session() as session:
            catalog = {game.app_id: game for game in session.scalars(select(Game).where(Game.app_id.in_(GAME_IDS)))}
            statistics = self.statistics(session, (user_id,), catalog, linked_only=True) if user_id is not None else {}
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
    def applicant_ranks(cls, session, users, game_id):
        ranks = defaultdict(list)
        rows = cls.account_stats(users, (game_id,)).with_only_columns(GameAccount.user_id, GameStats.rank)
        for user_id, rank in session.execute(rows.where(GameStats.rank.is_not(None))):
            if rank and rank not in ranks[user_id]:
                ranks[user_id].append(rank)
        return ranks

    @classmethod
    def statistics(cls, session, users, game_ids, *, linked_only=False, rankings=None):
        stats = defaultdict(lambda: {"ranks": [], "minutes": None, "matches": None})
        if not users:
            return stats
        mode_ranks = (case((GameStats.game_id.in_(MODE_RANK_GAMES), GameStats.details["ranks"]))
                      if rankings is not None else null())
        rows = cls.account_stats(users, game_ids).add_columns(GameStats.scope, mode_ranks)
        for user_id, game_id, rank, minutes, matches, scope, modes in session.execute(rows):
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
        rows = select(UserGame).where(UserGame.user_id.in_(users), UserGame.app_id.in_(game_ids))
        if linked_only:
            rows = rows.where(UserGame.user_id.in_(steam))
        for row in session.scalars(rows):
            minutes = row.effective_minutes
            if not linked_only and not minutes:
                minutes = (row.reported_hours or 0) * 60
            if minutes:
                item = stats[row.user_id, row.app_id]
                item["minutes"] = max(minutes, item["minutes"] or 0)
        names = {}
        for game in session.scalars(select(Game).where(Game.app_id.in_(game_ids))):
            for name in (game.name, *(game.aliases or [])):
                names[title_key(name)] = game.app_id
        for title, minutes in ((XboxTitle, XboxTitle.minutes), (PsnTitle, PsnTitle.playtime_seconds // 60)):
            for user_id, name, playtime in session.execute(
                select(GameAccount.user_id, title.name, minutes)
                .join(title, title.account_id == GameAccount.id)
                .where(GameAccount.user_id.in_(users), func.lower(func.btrim(title.name)).in_(names))
            ):
                game_id = names.get(title_key(name))
                if game_id is not None and playtime is not None:
                    item = stats[user_id, game_id]
                    item["minutes"] = max(playtime, item["minutes"] or 0)
        return stats

    @staticmethod
    def members(session, lobby_id):
        return list(session.scalars(select(PartyMember).where(PartyMember.lobby_id == lobby_id)
                                    .order_by(PartyMember.joined_at, PartyMember.user_id)))

    @staticmethod
    def blocked_peers(session, users):
        return {
            target if actor in users else actor for actor, target in session.execute(
                select(Block.actor_id, Block.target_id).where(or_(Block.actor_id.in_(users), Block.target_id.in_(users)))
            )
        }

    @staticmethod
    def notice(session, now, user_ids, kind, lobby, *, offer_id=None, reminder=False, contact_ids=()):
        game = session.get(Game, lobby.game_id).name
        session.add_all(PartyNotice(
            user_id=user_id, game=game, kind=kind, lobby_id=lobby.id, offer_id=offer_id,
            reminder_lobby=lobby.id if reminder else None, send_after=now, created_at=now, contact_ids=list(contact_ids),
        ) for user_id in user_ids)

    def create(self, user_id, game_id, seats, wanted, description, consent, username=None, discord=None,
               share_discord=False):
        seats, wanted = number(seats), number(wanted)
        if seats + wanted > MAX_CAPACITY:
            raise DomainError(f"В лобби может быть не больше {MAX_CAPACITY} игроков.")
        if type(game_id) is not int or game_id not in GAME_IDS:
            raise DomainError("Выбери игру из списка.")
        if not isinstance(description, str) or len(description.strip()) > 200 or "\x00" in description:
            raise DomainError("Описание должно быть не длиннее 200 символов.")
        username, discord = identity(consent, username, discord, share_discord)
        with self.write() as (session, now):
            writable_user(session, user_id)
            existing = session.get(PartyMember, user_id)
            if existing is not None:
                lobby = session.get(PartyLobby, existing.lobby_id)
                if (lobby.leader_id, lobby.game_id, lobby.capacity, lobby.description, existing.seats) == (
                    user_id, game_id, seats + wanted, description.strip(), seats,
                ):
                    return lobby.id
                raise DomainError("Ты уже состоишь в лобби.")
            if session.get(Game, game_id) is None:
                raise DomainError("Игра недоступна.")
            lobby = PartyLobby(leader_id=user_id, game_id=game_id, capacity=seats + wanted,
                               description=description.strip(), expires_at=now + SEARCH_TIME)
            session.add(lobby)
            session.flush()
            session.add(PartyMember(user_id=user_id, lobby_id=lobby.id, seats=seats, username=username,
                                    discord=discord, joined_at=now))
            return lobby.id

    def propose(self, user_id, target_id, *, seats=None, capacity=None, consent=None, username=None,
                discord=None, share_discord=False):
        if capacity is None:
            seats = number(seats)
            username, discord = identity(consent, username, discord, share_discord)
        else:
            capacity = number(capacity, 2)
            if consent is not True:
                raise DomainError("Подтверди согласие на обмен контактами.")
            seats = username = discord = None
        with self.write() as (session, now):
            writable_user(session, user_id)
            member = session.get(PartyMember, user_id)
            if capacity is not None and member is None:
                raise DomainError("Сначала создай своё лобби.")
            offer = PartyOffer(
                sender_id=user_id, source_id=member.lobby_id if capacity is not None else None, target_id=target_id,
                seats=seats, capacity=capacity, username=username, discord=discord, created_at=now,
            )
            if self.compatible_offer(session, offer, now) is None:
                raise DomainError("Предложение недоступно. Проверь игру, состав и количество мест.")
            previous = session.scalar(select(PartyOffer).where(
                PartyOffer.sender_id == user_id, PartyOffer.target_id == target_id,
            ))
            if previous:
                if (previous.capacity, previous.seats, previous.username, previous.discord) == (
                    capacity, seats, username, discord,
                ):
                    return previous.id
                raise DomainError("Сначала отзови текущее предложение этому лобби.")
            session.add(offer)
            session.flush()
            target = session.get(PartyLobby, target_id)
            self.notice(session, now, (target.leader_id,), "merge" if offer.source_id else "join",
                        target, offer_id=offer.id)
            return offer.id

    def compatible_offer(self, session, offer, now):
        target = session.get(PartyLobby, offer.target_id)
        if not target or target.expires_at <= now or target.leader_id is None:
            return None
        target_members = self.members(session, target.id)
        member = session.get(PartyMember, offer.sender_id)
        if offer.source_id is None:
            sender = session.get(User, offer.sender_id)
            if member is not None or not sender or sender.banned:
                return None
            incoming, size, capacity = {offer.sender_id}, offer.seats, target.capacity
        else:
            source = session.get(PartyLobby, offer.source_id)
            if not source or source.expires_at <= now or not member or member.lobby_id != source.id or source.id == target.id:
                return None
            if source.leader_id != offer.sender_id or source.game_id != target.game_id:
                return None
            source_members = self.members(session, source.id)
            incoming = {row.user_id for row in source_members}
            size, capacity = sum(row.seats for row in source_members), offer.capacity
        if capacity > MAX_CAPACITY or sum(row.seats for row in target_members) + size > capacity:
            return None
        if self.blocked_peers(session, incoming).intersection(row.user_id for row in target_members):
            return None
        return target, target_members

    def invalidate_offers(self, session, now):
        for offer in session.scalars(select(PartyOffer)).all():
            if self.compatible_offer(session, offer, now) is None:
                target = session.get(PartyLobby, offer.target_id)
                if target:
                    self.notice(session, now, (offer.sender_id,), "outdated", target)
                session.delete(offer)

    @staticmethod
    def contact(session, member):
        user = session.get(User, member.user_id)
        return {"user_id": user.id, "name": user.name, "telegram": contact_link(user.telegram_id, member.username),
                "discord": member.discord}

    def respond(self, user_id, offer_id, action, *, expected=None):
        if action not in {"accept", "reject", "withdraw"}:
            raise DomainError("Неизвестное действие с предложением.")
        with self.write() as (session, now):
            writable_user(session, user_id)
            offer = session.get(PartyOffer, offer_id)
            if offer is None:
                return False
            target = session.get(PartyLobby, offer.target_id)
            if action == "withdraw":
                if offer.sender_id != user_id:
                    raise DomainError("Это предложение другого игрока.")
                session.delete(offer)
                return True
            if target.leader_id != user_id:
                raise DomainError("Решение принимает лидер лобби.")
            if action == "reject":
                self.notice(session, now, (offer.sender_id,), "rejected", target)
                session.delete(offer)
                return True
            valid = self.compatible_offer(session, offer, now)
            if valid is None:
                self.notice(session, now, (offer.sender_id,), "outdated", target)
                session.delete(offer)
                return False
            target, previous = valid
            before = sum(row.seats for row in previous)
            source = session.get(PartyLobby, offer.source_id) if offer.source_id else None
            incoming = self.members(session, source.id) if source else []
            size = sum(row.seats for row in incoming) if source else offer.seats
            if expected is not None and expected != (size, before + size, offer.capacity or target.capacity):
                return False
            if source:
                target.capacity = offer.capacity
                if source.expires_at > target.expires_at:
                    target.expires_at, target.reminded = source.expires_at, False
                    self.clear_reminder(session, target.id)
                for index, row in enumerate(incoming):
                    row.lobby_id = target.id
                    row.joined_at = now + timedelta(microseconds=index)
                session.flush()
                session.delete(offer)
                session.flush()
                self.remove_lobby(session, now, source)
            else:
                incoming = [PartyMember(user_id=offer.sender_id, lobby_id=target.id, seats=offer.seats,
                                        username=offer.username, discord=offer.discord, joined_at=now)]
                session.add_all(incoming)
                session.delete(offer)
            joined = [row.user_id for row in incoming]
            existing = [row.user_id for row in previous]
            self.notice(session, now, existing, "joined", target, contact_ids=joined)
            self.notice(session, now, joined, "accepted", target, contact_ids=existing)
            self.notify_full(session, now, target, previous + incoming, before)
            return True

    @staticmethod
    def clear_reminder(session, lobby_id):
        session.execute(delete(PartyNotice).where(PartyNotice.reminder_lobby == lobby_id))

    def notify_full(self, session, now, lobby, members, before):
        if before < lobby.capacity and sum(row.seats for row in members) == lobby.capacity:
            self.notice(session, now, (member.user_id for member in members), "full", lobby)

    def remove_lobby(self, session, now, lobby):
        for offer in session.scalars(select(PartyOffer).where(PartyOffer.target_id == lobby.id)):
            self.notice(session, now, (offer.sender_id,), "outdated", lobby)
        session.delete(lobby)
        session.flush()

    def hand_off(self, session, now, lobby):
        members = self.members(session, lobby.id)
        if not members:
            self.remove_lobby(session, now, lobby)
        elif members[0].user_id != lobby.leader_id and not any(row.user_id == lobby.leader_id for row in members):
            old_leader = lobby.leader_id
            lobby.leader_id, lobby.reminded = members[0].user_id, False
            self.clear_reminder(session, lobby.id)
            for offer in session.scalars(select(PartyOffer).where(PartyOffer.target_id == lobby.id)):
                session.execute(delete(PartyNotice).where(PartyNotice.offer_id == offer.id, PartyNotice.user_id == old_leader))
                self.notice(session, now, (lobby.leader_id,), "merge" if offer.source_id else "join",
                            lobby, offer_id=offer.id)

    def manage(self, user_id, lobby_id, action, *, seats=None, peer_id=None):
        if action not in {"stop", "extend", "resize", "leave", "kick"}:
            raise DomainError("Неизвестное действие с лобби.")
        with self.write() as (session, now):
            writable_user(session, user_id)
            lobby = session.get(PartyLobby, lobby_id)
            if lobby is None:
                return False
            member = session.get(PartyMember, user_id)
            if not member or member.lobby_id != lobby.id:
                if action == "leave":
                    return False
                raise DomainError("Ты не состоишь в этом лобби.")
            if action in {"stop", "extend", "kick"} and lobby.leader_id != user_id:
                raise DomainError("Это действие доступно только лидеру.")
            if action == "stop":
                self.remove_lobby(session, now, lobby)
            elif action == "extend":
                if lobby.expires_at - now > REMINDER_WINDOW:
                    return False
                lobby.expires_at += SEARCH_TIME
                lobby.reminded = False
                self.clear_reminder(session, lobby.id)
            elif action == "resize":
                seats = number(seats)
                if seats == member.seats:
                    return False
                members = self.members(session, lobby.id)
                before = sum(row.seats for row in members)
                if before - member.seats + seats > lobby.capacity:
                    raise DomainError("В лобби недостаточно свободных мест.")
                member.seats = seats
                self.notify_full(session, now, lobby, members, before)
            elif action in {"leave", "kick"}:
                if action == "kick":
                    member = session.get(PartyMember, peer_id)
                    if not member or member.lobby_id != lobby.id or member.user_id == user_id:
                        return False
                    self.notice(session, now, (member.user_id,), "removed", lobby)
                session.delete(member)
                session.flush()
                self.notice(session, now, (row.user_id for row in self.members(session, lobby.id)), "left", lobby)
                self.hand_off(session, now, lobby)
            return True

    def clean(self, session, now):
        expired = session.scalars(select(PartyLobby).where(PartyLobby.expires_at <= now)).all()
        for lobby in expired:
            self.remove_lobby(session, now, lobby)
        session.execute(delete(PartyMember).where(
            PartyMember.user_id.in_(select(User.id).where(User.banned.is_(True))),
        ))
        has_leader = select(PartyMember.user_id).where(
            PartyMember.lobby_id == PartyLobby.id, PartyMember.user_id == PartyLobby.leader_id,
        ).exists()
        for lobby in session.scalars(select(PartyLobby).where(~has_leader)).all():
            self.hand_off(session, now, lobby)

    def tick(self):
        with self.write(wake=False) as (session, now):
            session.execute(delete(PartyNotice).where(or_(
                PartyNotice.created_at < now - timedelta(days=1),
                PartyNotice.telegram_at.is_not(None) & PartyNotice.seen_at.is_not(None) & (PartyNotice.contact_ids == []),
            )))
            for lobby in session.scalars(select(PartyLobby).where(
                PartyLobby.expires_at <= now + REMINDER_WINDOW, PartyLobby.reminded.is_(False),
            )):
                lobby.reminded = True
                self.notice(session, now, (lobby.leader_id,), "extend", lobby, reminder=True)

    def state(self, user_id, game_id=None):
        with self.db.session() as session:
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            now = utcnow()
            own = session.get(PartyMember, user_id)
            lobbies = session.execute(select(PartyLobby, Game.name).join(Game, Game.app_id == PartyLobby.game_id)
                                      .where(PartyLobby.expires_at > now).order_by(PartyLobby.id.desc())).all()
            groups = defaultdict(list)
            for member, name in session.execute(
                select(PartyMember, User.name).join(User, User.id == PartyMember.user_id)
                .where(PartyMember.lobby_id.in_([lobby.id for lobby, _ in lobbies]), User.banned.is_(False))
                .order_by(PartyMember.joined_at, PartyMember.user_id)
            ):
                groups[member.lobby_id].append((member, name))
            mine_id = own.lobby_id if own else None
            related = {user_id} | {member.user_id for member, _ in groups[mine_id]}
            blocked = self.blocked_peers(session, related)
            visible, mine = [], None
            rankings = defaultdict(dict)
            stats = self.statistics(session, {user_id} | {m.user_id for group in groups.values() for m, _ in group},
                                    {lobby.game_id for lobby, _ in lobbies}, linked_only=True, rankings=rankings)
            counters = {}
            for lobby, name in lobbies:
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
                    "id": lobby.id, "game_id": lobby.game_id, "game": name, "used": used, "capacity": lobby.capacity,
                    "description": lobby.description, "leader_id": lobby.leader_id,
                    "expires_at": lobby.expires_at.replace(tzinfo=UTC).isoformat(),
                    "can_extend": lobby.leader_id == user_id and lobby.expires_at - now <= REMINDER_WINDOW,
                    "members": [{
                        "id": member.user_id, "name": display, "seats": member.seats,
                        "stats": stats[member.user_id, lobby.game_id],
                        "contact": self.contact(session, member) if own_lobby and member.user_id != user_id
                        and member.user_id not in blocked else None,
                    } for member, display in rows],
                }
                if own_lobby:
                    mine = card
                else:
                    visible.append(card)
            visible.sort(key=lambda lobby: lobby_sort_key(lobby, user_id, rankings))
            incoming, outgoing, applicants = [], [], {}
            game_names = {lobby.game_id: name for lobby, name in lobbies}
            for offer, sender in session.execute(select(PartyOffer, User.name).join(User, User.id == PartyOffer.sender_id)
                .where(or_(PartyOffer.sender_id == user_id,
                            PartyOffer.target_id == mine_id if mine and mine["leader_id"] == user_id else False))
                .order_by(PartyOffer.id.desc())):
                if offer.target_id not in counters or self.compatible_offer(session, offer, now) is None:
                    continue
                size = counters.get(offer.source_id, (offer.seats, None))[0]
                used, capacity = counters[offer.target_id]
                target = session.get(PartyLobby, offer.target_id)
                leader = session.get(User, target.leader_id)
                data = {"id": offer.id, "sender": sender, "target": leader.name, "target_id": offer.target_id,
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
                ranks = self.applicant_ranks(session, applicants, mine["game_id"])
                for applicant, data in applicants.items():
                    data["ranks"] = ranks[applicant]
            return {"lobbies": visible, "mine": mine, "incoming": incoming, "outgoing": outgoing}

    def can_view_photo(self, user_id, lobby_id, target_id):
        with self.db.session() as session:
            lobby = session.get(PartyLobby, lobby_id)
            target = session.get(User, target_id)
            member = session.get(PartyMember, target_id)
            if not lobby or lobby.expires_at <= utcnow() or not target or target.banned:
                return False
            if not member or member.lobby_id != lobby_id:
                return False
            own = session.get(PartyMember, user_id)
            if own and own.lobby_id == lobby_id:
                return target_id not in self.blocked_peers(session, {user_id})
            rows = self.members(session, lobby_id)
            related = {row.user_id for row in self.members(session, own.lobby_id)} if own else {user_id}
            return (sum(row.seats for row in rows) < lobby.capacity
                    and not self.blocked_peers(session, related).intersection(row.user_id for row in rows))

    def seen(self, user_id, ids):
        if not isinstance(ids, list) or len(ids) > 200 or any(type(item) is not int or not 0 < item < 2**31 for item in ids):
            raise DomainError("Некорректный список уведомлений.")
        with self.db.session.begin() as session:
            session.execute(update(PartyNotice).where(
                PartyNotice.id.in_(ids), PartyNotice.seen_at.is_(None), PartyNotice.user_id == user_id,
            ).values(seen_at=utcnow()))

    def notices(self, user_id):
        with self.db.session() as session:
            return [{"id": row.id, "kind": row.kind, "game": row.game}
                    for row in session.scalars(select(PartyNotice).where(
                        PartyNotice.user_id == user_id, PartyNotice.seen_at.is_(None),
                    ).order_by(PartyNotice.id).limit(200))]

    def take_notice(self):
        with self.db.session.begin() as session:
            found = session.execute(select(PartyNotice, User.telegram_id).join(User, User.id == PartyNotice.user_id).where(
                User.banned.is_(False), PartyNotice.telegram_at.is_(None), PartyNotice.send_after <= utcnow(),
            ).order_by(PartyNotice.send_after, PartyNotice.id).limit(1)
                .with_for_update(of=PartyNotice, skip_locked=True)).first()
            if found is None:
                return None
            row, telegram_id = found
            now = utcnow()
            row.telegram_at = now
            ranks = None
            if row.kind == "join":
                offer = session.get(PartyOffer, row.offer_id)
                active = self.compatible_offer(session, offer, now) if offer else None
                if active and active[0].leader_id == row.user_id:
                    ranks = self.applicant_ranks(session, (offer.sender_id,), active[0].game_id)[offer.sender_id]
            contacts = []
            if row.contact_ids:
                member = session.get(PartyMember, row.user_id)
                peers = self.members(session, member.lobby_id) if member else []
                eligible = set(row.contact_ids) - self.blocked_peers(session, {row.user_id})
                contacts = [self.contact(session, peer) for peer in peers if peer.user_id in eligible]
            row.contact_ids = []
            return {"id": row.id, "telegram_id": telegram_id, "kind": row.kind, "game": row.game,
                    "lobby_id": row.lobby_id, "offer_id": row.offer_id,
                    "contacts": contacts, "ranks": ranks}

    def retry_notice(self, notice_id, retry_after, contact_ids):
        with self.db.session.begin() as session:
            values = {"contact_ids": contact_ids,
                "telegram_at": None, "send_after": utcnow() + timedelta(seconds=retry_after),
            }
            session.execute(update(PartyNotice).where(PartyNotice.id == notice_id).values(**values))
