from asyncio import Event
from collections import defaultdict
from contextlib import contextmanager
from datetime import UTC, timedelta

from sqlalchemy import case, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased, noload

from app.domain.errors import DomainError
from app.domain.party_search import GAME_IDS, REMINDER_WINDOW, SEARCH_TIME, contact_link
from app.domain.registration_games import title_key
from app.persistence.game_stats import writable_user
from app.persistence.models import (
    Block, Game, GameAccount, GameStats, PartyContact, PartyNotice, PartyPair, PartySearch,
    PsnTitle, User, UserGame, XboxTitle, utcnow,
)

from .discovery import DiscoveryService


def active(search, now):
    return search.expires_at > now


def iso(value):
    return value.replace(tzinfo=UTC).isoformat()


def not_blocked(user_id, peer_id):
    return ~select(Block.actor_id).where(or_(
        (Block.actor_id == user_id) & (Block.target_id == peer_id),
        (Block.target_id == user_id) & (Block.actor_id == peer_id),
    )).exists()


class PartyFinder:
    def __init__(self, db, lock):
        self.db, self.lock = db, lock
        self.changed = Event()

    @contextmanager
    def write(self):
        with self.lock, self.db.session.begin() as session:
            session.connection().exec_driver_sql(
                "SELECT pg_advisory_xact_lock(hashtext(current_schema()), hashtext('partyup:+1'))"
            )
            yield session

    def games(self, user_id=None):
        with self.db.session() as session:
            catalog = {game.app_id: game for game in session.scalars(select(Game).where(Game.app_id.in_(GAME_IDS)))}
            statistics = self.statistics(session, (user_id,), catalog, linked_only=True) if user_id is not None else {}
            return [{
                "id": game, "name": catalog[game].name, "aliases": catalog[game].aliases,
                "stats": statistics.get((user_id, game)),
            } for game in GAME_IDS if game in catalog]

    def start(self, user_id, game_id, sizes, description, consent, username=None):
        if type(game_id) is not int or game_id not in GAME_IDS:
            raise DomainError("Выбери игру из списка.")
        if not isinstance(sizes, list) or not 1 <= len(sizes) <= 4 or any(
            type(size) is not int or size not in (1, 2, 3, 4) for size in sizes
        ):
            raise DomainError("Выбери, сколько игроков ищешь, от +1 до +4.")
        if not isinstance(description, str) or len(description.strip()) > 200 or "\x00" in description:
            raise DomainError("Описание должно быть не длиннее 200 символов.")
        if consent is not True:
            raise DomainError("Для запуска поиска нужно согласие на обмен Telegram-контактами.")
        with self.write() as session:
            now = utcnow()
            user = writable_user(session, user_id)
            old = session.scalar(select(PartySearch).where(PartySearch.user_id == user_id))
            if old:
                if active(old, now):
                    raise DomainError("Поиск уже идёт. Сначала заверши его, чтобы начать новый.")
                session.delete(old)
                session.flush()
            if session.get(Game, game_id) is None:
                raise DomainError("Игра недоступна.")
            search = PartySearch(
                user_id=user_id, game_id=game_id, sizes=sorted(set(sizes)), description=description.strip(),
                username=username, started_at=now, expires_at=now + SEARCH_TIME,
            )
            session.add(search)
            session.flush()
            peers = session.execute(select(PartySearch.id, PartySearch.user_id).join(User, User.id == PartySearch.user_id).where(
                PartySearch.game_id == game_id, PartySearch.user_id != user_id,
                PartySearch.expires_at > now, User.banned.is_(False), User.is_test.is_(False),
                not_blocked(user.id, PartySearch.user_id),
            )).all()
            for peer_search, peer_user in peers:
                left, right = sorted((peer_search, search.id))
                pair_id = session.scalar(insert(PartyPair).values(
                    left_id=left, right_id=right, matched_at=now,
                ).on_conflict_do_nothing().returning(PartyPair.id))
                if pair_id is not None:
                    session.add_all(
                        PartyNotice(user_id=owner, peer_id=target, game_id=game_id, search_id=side,
                                    pair_id=pair_id, kind="match", send_after=now)
                        for owner, target, side in ((user_id, peer_user, search.id), (peer_user, user_id, peer_search))
                    )
            search_id = search.id
        self.changed.set()
        return search_id

    def finish_or_extend(self, user_id, search_id, *, extend=False):
        with self.write() as session:
            writable_user(session, user_id)
            now = utcnow()
            search = session.get(PartySearch, search_id)
            if not search or search.user_id != user_id:
                raise DomainError("Заявка недоступна.")
            if extend:
                if not active(search, now):
                    raise DomainError("Поиск уже завершён.")
                if search.expires_at - now > REMINDER_WINDOW:
                    raise DomainError("Продление станет доступно за пять минут до окончания.")
                search.expires_at += SEARCH_TIME
                search.reminded = False
            else:
                session.delete(search)

    @staticmethod
    def pair_for(session, user_id, pair_id):
        pair = session.get(PartyPair, pair_id)
        if pair:
            left, right = (session.get(PartySearch, ident) for ident in (pair.left_id, pair.right_id))
            own, other = (left, right) if left.user_id == user_id else (right, left)
            if own.user_id == user_id and not DiscoveryService.blocked(session, user_id, other.user_id):
                peer = session.get(User, other.user_id)
                if peer and not peer.banned:
                    return pair, own, other, peer
        raise DomainError("Тиммейт недоступен.")

    def choose(self, user_id, pair_id):
        with self.write() as session:
            writable_user(session, user_id)
            now = utcnow()
            pair, own, other, peer = self.pair_for(session, user_id, pair_id)
            if pair.exchanged_at is None:
                if not (active(own, now) and active(other, now)):
                    raise DomainError("Одна из заявок уже закрыта.")
                pair.exchanged_at = now
                for target, source in ((own, other), (other, own)):
                    contact = insert(PartyContact).values(
                        user_id=target.user_id, peer_id=source.user_id, username=source.username, exchanged_at=now,
                    )
                    session.execute(contact.on_conflict_do_update(
                        index_elements=[PartyContact.user_id, PartyContact.peer_id],
                        set_={"username": source.username, "exchanged_at": now},
                    ))
                    session.add(PartyNotice(user_id=target.user_id, peer_id=source.user_id, game_id=own.game_id,
                                            kind="contact", send_after=now))
            contact = contact_link(peer.telegram_id, other.username)
        self.changed.set()
        return contact

    def can_view_photo(self, user_id, pair_id, target_id):
        with self.db.session() as session:
            try:
                _, own, other, peer = self.pair_for(session, user_id, pair_id)
                now = utcnow()
                return peer.id == target_id and active(own, now) and active(other, now)
            except DomainError:
                return False

    @staticmethod
    def statistics(session, users, game_ids, *, linked_only=False):
        stats = defaultdict(lambda: {"ranks": [], "minutes": None, "matches": None})
        if not users:
            return stats
        for user_id, game_id, rank, minutes, matches in session.execute(
            select(GameAccount.user_id, GameStats.game_id, GameStats.rank, GameStats.playtime_minutes, GameStats.matches_count)
            .join(GameStats, GameStats.account_id == GameAccount.id)
            .where(GameAccount.user_id.in_(users), GameStats.game_id.in_(game_ids))
            .order_by(GameStats.checked_at.desc())
        ):
            item = stats[user_id, game_id]
            if rank and rank not in item["ranks"]:
                item["ranks"].append(rank)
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

    def state(self, user_id):
        with self.db.session() as session:
            now = utcnow()
            searches = {
                search.id: (search, name) for search, name in session.execute(
                    select(PartySearch, Game.name).join(Game, Game.app_id == PartySearch.game_id)
                    .where(PartySearch.user_id == user_id, PartySearch.expires_at > now)
                )
            }
            results = {ident: {
                "id": ident, "game_id": search.game_id, "game": name, "sizes": search.sizes, "description": search.description,
                "expires_at": iso(search.expires_at), "active": active(search, now),
                "can_extend": active(search, now) and search.expires_at - now <= REMINDER_WINDOW, "matches": [],
            } for ident, (search, name) in searches.items()}
            if not searches:
                return {"searches": [], "contacts": self.contacts_for(session, user_id)}
            own, other = aliased(PartySearch), aliased(PartySearch)
            candidates = session.execute(
                select(PartyPair, own, other, User)
                .join(own, or_(own.id == PartyPair.left_id, own.id == PartyPair.right_id))
                .join(other, or_(other.id == PartyPair.left_id, other.id == PartyPair.right_id) & (other.id != own.id))
                .join(User, User.id == other.user_id)
                .where(own.user_id == user_id, own.expires_at > now, other.expires_at > now,
                       User.banned.is_(False), not_blocked(user_id, User.id))
                .options(noload(User.games), noload(User.accounts)).order_by(PartyPair.id.desc())
            ).all()
            stats = self.statistics(
                session, {peer.id for _, _, _, peer in candidates}, {own.game_id for _, own, _, _ in candidates},
            )
            for pair, own, other, peer in candidates:
                results[own.id]["matches"].append({
                    "id": pair.id, "player_id": peer.id, "name": peer.name,
                    "sizes": other.sizes, "description": other.description, "stats": stats[peer.id, own.game_id],
                    "available": active(own, now) and active(other, now),
                    "contact": contact_link(peer.telegram_id, other.username) if pair.exchanged_at else None,
                })
            return {"searches": list(results.values()), "contacts": self.contacts_for(session, user_id)}

    @staticmethod
    def contacts_for(session, user_id):
        return [
            {"player_id": ident, "name": name, "contact": contact_link(telegram, username)}
            for ident, name, telegram, username in session.execute(
                select(User.id, User.name, User.telegram_id, PartyContact.username)
                .join(PartyContact, PartyContact.peer_id == User.id)
                .where(PartyContact.user_id == user_id, User.banned.is_(False), not_blocked(user_id, User.id))
                .order_by(PartyContact.exchanged_at.desc(), User.id)
            )
        ]

    def seen(self, user_id, ids):
        if not isinstance(ids, list) or len(ids) > 200 or any(type(item) is not int or not 0 < item < 2**31 for item in ids):
            raise DomainError("Некорректный список уведомлений.")
        with self.db.session.begin() as session:
            session.execute(update(PartyNotice).where(
                PartyNotice.id.in_(ids), PartyNotice.seen_at.is_(None),
                PartyNotice.user_id == user_id,
            ).values(seen_at=utcnow()))

    @staticmethod
    def valid_notices(now):
        other = aliased(PartySearch)
        their_id = case((PartyPair.left_id == PartySearch.id, PartyPair.right_id), else_=PartyPair.left_id)
        peer_visible = User.banned.is_(False) & not_blocked(PartyNotice.user_id, User.id)
        return (
            select(PartyNotice, Game.name).join(Game, Game.app_id == PartyNotice.game_id)
            .outerjoin(PartySearch, PartySearch.id == PartyNotice.search_id)
            .outerjoin(PartyPair, PartyPair.id == PartyNotice.pair_id)
            .outerjoin(other, other.id == their_id)
            .outerjoin(User, User.id == PartyNotice.peer_id)
            .where(or_(
                (PartyNotice.kind == "extend") & (PartyNotice.deadline == PartySearch.expires_at)
                & (PartySearch.expires_at > now),
                (PartyNotice.kind == "match") & peer_visible & (PartySearch.expires_at > now)
                & (other.expires_at > now),
                (PartyNotice.kind == "contact") & peer_visible,
            ))
        )

    def notices(self, user_id):
        with self.db.session() as session:
            rows = session.execute(self.valid_notices(utcnow()).where(
                PartyNotice.user_id == user_id, PartyNotice.seen_at.is_(None),
            ).order_by(PartyNotice.id).limit(200))
            return [{"id": row.id, "kind": row.kind, "game": game} for row, game in rows]

    def tick(self):
        with self.write() as session:
            now = utcnow()
            session.execute(delete(PartySearch).where(PartySearch.expires_at <= now))
            session.execute(delete(PartyNotice).where(
                PartyNotice.kind == "contact", PartyNotice.telegram_at.is_not(None), PartyNotice.seen_at.is_not(None),
            ))
            reminders = session.execute(update(PartySearch).where(
                PartySearch.expires_at <= now + REMINDER_WINDOW, PartySearch.reminded.is_(False),
            ).values(reminded=True).returning(PartySearch))
            session.add_all(PartyNotice(
                user_id=search.user_id, game_id=search.game_id, search_id=search.id, deadline=search.expires_at,
                kind="extend", send_after=now,
            ) for search in reminders.scalars())

    def take_notice(self):
        with self.db.session.begin() as session:
            now = utcnow()
            owner = aliased(User)
            notice = session.execute(self.valid_notices(now).join(owner, owner.id == PartyNotice.user_id).where(
                owner.banned.is_(False),
                PartyNotice.telegram_at.is_(None), PartyNotice.send_after <= now,
            ).order_by(PartyNotice.send_after, PartyNotice.id).limit(1)
                .with_for_update(of=PartyNotice, skip_locked=True)).first()
            if notice is None:
                return None
            row, game = notice
            # Claim before sending so a restart cannot issue the same notification twice.
            row.telegram_at = now
            user = session.get(User, row.user_id)
            peer = session.get(User, row.peer_id) if row.peer_id is not None else None
            contact = session.get(PartyContact, (row.user_id, row.peer_id)) if row.kind == "contact" else None
            return {
                "id": row.id, "telegram_id": user.telegram_id, "kind": row.kind, "search_id": row.search_id,
                "game": game, "peer": peer.name if peer else None, "pair_id": row.pair_id,
                "contact": contact_link(peer.telegram_id, contact.username) if contact else None,
            }

    def retry_notice(self, notice_id, seconds):
        with self.db.session.begin() as session:
            session.execute(update(PartyNotice).where(PartyNotice.id == notice_id).values(
                telegram_at=None, send_after=utcnow() + timedelta(seconds=seconds),
            ))
