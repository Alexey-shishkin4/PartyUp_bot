from contextlib import nullcontext
from dataclasses import asdict
from hashlib import sha256

from sqlalchemy import delete, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import async_object_session
from sqlalchemy.orm import load_only, raiseload, selectinload

from app.domain.dota import DOTA_APP_ID
from app.domain.errors import DomainError
from app.domain.game_links_draft import GameLinksDraft
from app.domain.game_media import game_entry
from app.domain.matching import CARD_GAME_LIMIT, steam_card_game_ids
from app.domain.profiles import PHOTO_UNCHANGED, PURPOSES, ProfileInput
from app.domain.registration_games import CONSOLE_GAME_ID_BASE, ReportedPlaytime, registration_games
from app.domain.steam import CS2_APP_ID, DEADLOCK_APP_ID, PUBG_APP_ID
from app.persistence.models import FSMRecord, Game, GameAccount, User, UserGame, utcnow
from app.persistence.transactions import lock_key, retry_transaction

from .deadlock import DeadlockProfiles
from .faceit import FaceitProfiles
from .fixture_catalog import fixture_photo
from .fortnite import FortniteProfiles
from .game_labels import read_game_labels
from .psn import PsnProfiles
from .pubg import PubgProfiles
from .riot import RiotProfiles
from .xbox import XboxProfiles

STEAM_CARD_GAMES = (DOTA_APP_ID, CS2_APP_ID, DEADLOCK_APP_ID, PUBG_APP_ID)
PROFILE_ACCOUNT_COLUMNS = (GameAccount.platform, GameAccount.external_account_id, GameAccount.status,
                           GameAccount.display_name, GameAccount.checked_at)


def public_profile_rows():
    return select(User).options(
        raiseload("*"),
        load_only(User.id, User.telegram_id, User.username, User.name, User.age, User.is_test, User.banned,
                  User.gender, User.looking_for, User.age_min, User.age_max, User.purpose, User.timezone,
                  User.start_hour, User.end_hour, User.schedule_set, User.bio, User.language, User.active,
                  User.use_default_avatar, User.photo_file_id, User.test_photo_override, raiseload=True),
        selectinload(User.games.and_(or_(
            UserGame.selected, UserGame.imported, UserGame.dota_match_minutes != 0,
            UserGame.app_id.in_(STEAM_CARD_GAMES) & or_(UserGame.minutes != 0, UserGame.recent_minutes != 0),
        ))).load_only(
            UserGame.app_id, UserGame.minutes, UserGame.recent_minutes, UserGame.dota_match_minutes,
            UserGame.selected, UserGame.imported, raiseload=True,
        ).joinedload(UserGame.game).load_only(Game.name, raiseload=True),
        selectinload(User.accounts).load_only(*PROFILE_ACCOUNT_COLUMNS, raiseload=True),
    )


class ProfileService:
    def __init__(self, db, steam, contacts=None):
        self.db = db
        self.steam = steam
        self.contacts = contacts
        self.read_engine = db.engine.execution_options(isolation_level="REPEATABLE READ")

    async def catalog(self):
        return await self.db.catalog()

    async def catalog_entries(self, session=None):
        async with self.db.session() if session is None else nullcontext(session) as session:
            return (await session.execute(select(Game.app_id, Game.name, Game.aliases).order_by(Game.name))).all()

    def read_view(self):
        # Checkout remains lazy so HTTP authentication can finish before the first query.
        return self.db.session(bind=self.read_engine)

    @staticmethod
    async def profile_viewer(session, telegram_id):
        return await session.scalar(public_profile_rows().where(User.telegram_id == telegram_id))

    async def user_by_telegram(self, telegram_id: int, *, include_games=True, include_accounts=False):
        async with self.db.session() as session:
            query = select(User).where(User.telegram_id == telegram_id)
            if not include_games:
                query = query.options(raiseload("*"))
                if include_accounts:
                    query = query.options(selectinload(User.accounts).load_only(*PROFILE_ACCOUNT_COLUMNS, raiseload=True))
            return await session.scalar(query)

    async def user(self, user_id: int):
        async with self.db.session() as session:
            return await session.get(User, user_id)

    @retry_transaction
    async def save_profile(
        self,
        telegram_id: int,
        profile: ProfileInput | None,
        username=None,
        photo_file_id=PHOTO_UNCHANGED,
        test_profile=False,
        *,
        share_username=None,
        changes=None,
        steam_profile=None,
        game_links_draft=None,
        reported_playtime=None,
        use_default_avatar=False,
        schedule_set=None,
        allow_empty_games=False,
        test_library=(),
        create_only=False,
        contact_mode=None,
        discord_identity=None,
    ):
        if photo_file_id is not PHOTO_UNCHANGED:
            self.validate_photo(photo_file_id)
        edit_games = changes is None or "game_ids" in changes or steam_profile is not None or reported_playtime is not None
        async with self.db.session.begin() as session:
            if changes is None:
                await lock_key(session, "registration", telegram_id)
            query = select(User).where(User.telegram_id == telegram_id).with_for_update(of=User)
            if not edit_games:
                query = query.options(raiseload("*"))
            elif changes is not None and steam_profile is None:
                query = query.options(selectinload(User.games).raiseload(UserGame.game))
            user = await session.scalar(query)
            if create_only and user:
                raise DomainError("Анкета уже существует. Открой её заново.")
            if user and user.banned:
                raise DomainError("Анкета заблокирована модератором")
            if user and user.is_test != test_profile:
                raise DomainError("Обычные и тестовые анкеты редактируются отдельно")
            if changes is not None:
                if not user:
                    raise DomainError("Анкета недоступна")
                allow_empty = (
                    "game_ids" not in changes or user.game_account("xbox") is not None
                    or user.game_account("psn") is not None
                    or not any(entry.selected for entry in user.games)
                    or any(entry.effective_minutes or entry.recent_minutes for entry in user.games)
                )
                draft = {field: getattr(user, field) for field in ProfileInput.model_fields if field != "game_ids"}
                if "game_ids" not in changes:
                    draft["game_ids"] = sorted(entry.app_id for entry in user.games if entry.selected) if edit_games else list(
                        await session.scalars(select(UserGame.app_id).where(
                            UserGame.user_id == user.id, UserGame.selected.is_(True),
                        ).order_by(UserGame.app_id))
                    )
                profile = ProfileInput.model_validate({**draft, **changes}, context={"allow_empty_games": allow_empty})
            if profile is None:
                raise DomainError("Нет данных анкеты")
            values = profile.model_dump(exclude={"game_ids"})
            creating = user is None
            if creating:
                user = User(telegram_id=telegram_id, is_test=test_profile, games=[], accounts=[], **values)
                session.add(user)
                await session.flush()
            else:
                for key, value in values.items():
                    setattr(user, key, value)
            if steam_profile is not None:
                await self.steam.store(session, user, steam_profile)
            if creating and game_links_draft is not None:
                if game_links_draft.xbox is not None:
                    await XboxProfiles.store(session, user, game_links_draft.xbox)
                if game_links_draft.psn is not None:
                    await PsnProfiles.store(session, user, game_links_draft.psn)
                if game_links_draft.riot is not None:
                    riot = game_links_draft.riot
                    await RiotProfiles.store(session, user, riot.identity, riot.snapshots, checked_at=riot.checked_at)
                if game_links_draft.fortnite is not None:
                    await FortniteProfiles.store(session, user, game_links_draft.fortnite)
                if game_links_draft.pubg is not None:
                    pubg = game_links_draft.pubg
                    await PubgProfiles.store(session, user, pubg.data, checked_at=pubg.checked_at)
                if game_links_draft.faceit is not None:
                    faceit = game_links_draft.faceit
                    await FaceitProfiles.store(session, user, faceit.data, checked_at=faceit.checked_at)
                if game_links_draft.deadlock is not None:
                    steam = user.game_account("steam")
                    if steam is None:
                        raise DomainError("Подключи Steam, чтобы сохранить Deadlock.")
                    deadlock = game_links_draft.deadlock
                    DeadlockProfiles.store(session, steam, deadlock.data, checked_at=deadlock.checked_at)
            if creating and test_profile and test_library:
                await self.steam.store_games(session, user, test_library, complete=True)
            if (
                creating
                and not allow_empty_games
                and not profile.game_ids
                and not (game_links_draft and game_links_draft.has_links)
                and not any(entry.effective_minutes or entry.recent_minutes for entry in user.games)
            ):
                raise DomainError("Выбери хотя бы одну игру или загрузи наигранные часы из Steam")
            if creating and game_links_draft and (game_links_draft.xbox or game_links_draft.psn):
                catalog = list(await session.scalars(select(Game)))
                found = registration_games(catalog, asdict(steam_profile) if steam_profile else {}, game_links_draft)
                console_games = [
                    {"app_id": row["id"], "slug": f"console-{abs(row['id'])}", "name": row["name"],
                     "genres": [], "aliases": []}
                    for row in found if row["id"] <= -CONSOLE_GAME_ID_BASE and row["id"] in profile.game_ids
                ]
                if console_games:
                    await session.execute(insert(Game).values(console_games).on_conflict_do_nothing())
            if edit_games:
                games = list(await session.scalars(select(Game.app_id).where(Game.app_id.in_(profile.game_ids))))
                if len(games) != len(profile.game_ids):
                    raise DomainError("Одна из выбранных игр отсутствует в каталоге")
            user.username = username
            if share_username is not None:
                user.share_username = share_username
            if creating and contact_mode is not None:
                await self.contacts.apply(session, user, mode=contact_mode, identity=discord_identity)
            if photo_file_id is not PHOTO_UNCHANGED:
                user.photo_file_id = photo_file_id
                user.use_default_avatar = use_default_avatar and photo_file_id is None
            if schedule_set is not None:
                user.schedule_set = schedule_set
            elif changes and {"start_hour", "end_hour"} & changes.keys():
                user.schedule_set = True
            user.last_active = utcnow()
            if not edit_games:
                return user.id
            for entry in user.games:
                entry.selected = entry.app_id in profile.game_ids
            existing = {entry.app_id: entry for entry in user.games}
            for app_id in profile.game_ids:
                entry = existing.get(app_id)
                if entry is None:
                    entry = UserGame(app_id=app_id, selected=True)
                    user.games.append(entry)
                if reported_playtime is not None:
                    playtime = ReportedPlaytime.model_validate(reported_playtime.get(str(app_id), {}))
                    entry.reported_hours = playtime.hours
                    entry.playtime_level = playtime.level
            return user.id

    async def registration_games(self, steam, links=None, *, catalog=None):
        if catalog is None:
            catalog = await self.catalog_entries()
        return registration_games(catalog, steam or {}, links or GameLinksDraft())

    async def update_telegram_account(self, telegram_id, username, *, share_username=None):
        async with self.db.session.begin() as session:
            user = await session.scalar(select(User).where(User.telegram_id == telegram_id).with_for_update(of=User))
            if user and not user.banned and not user.is_test:
                user.username = username
                if share_username is not None:
                    user.share_username = share_username
            return user

    @staticmethod
    def validate_photo(file_id):
        if file_id is not None and (
            not isinstance(file_id, str)
            or not 1 <= len(file_id) <= 1024
            or any(char.isspace() for char in file_id)
        ):
            raise DomainError("Некорректная фотография. Отправьте её заново через Telegram")

    async def set_photo(self, user_id: int, file_id: str | None, *, use_default_avatar=False):
        self.validate_photo(file_id)
        async with self.db.session.begin() as session:
            user = await session.get(User, user_id, with_for_update=True, options=(raiseload("*"),))
            if not user or user.banned:
                raise DomainError("Анкета недоступна")
            user.photo_file_id = file_id
            user.use_default_avatar = use_default_avatar and file_id is None
            user.last_active = utcnow()

    async def photo_file(self, user_id: int):
        async with self.db.session() as session:
            return await session.scalar(select(User.photo_file_id).where(User.id == user_id))

    async def test_photo_file(self, user_id: int):
        async with self.db.session() as session:
            row = await session.get(User, user_id)
            return (
                fixture_photo(row.telegram_id)
                if row and row.is_test and not row.test_photo_override
                else None
            )

    async def cache_test_photo(self, user_id, file_id):
        self.validate_photo(file_id)
        async with self.db.session.begin() as session:
            user = await session.get(User, user_id, with_for_update=True)
            if user and user.is_test and not user.test_photo_override:
                user.photo_file_id = file_id

    async def public_profile(self, user: User, *, linked_games=None):
        if linked_games is None:
            session = async_object_session(user)
            if session is not None:
                linked_games = (await read_game_labels(session, refresh_ids=(user.id,)))[user.id]
            else:
                async with self.db.session() as session:
                    linked_games = (await read_game_labels(session, refresh_ids=(user.id,)))[user.id]
        selected, automatic, entries = [], [], {}
        imported_count, dota_estimate = 0, False
        for entry in user.games:
            entries[entry.app_id] = entry
            if entry.selected:
                selected.append(entry)
            if entry.imported or entry.dota_match_minutes:
                automatic.append((entry.app_id, entry.effective_minutes, entry.recent_minutes))
                imported_count += entry.imported
                dota_estimate |= bool(entry.dota_match_minutes and not entry.minutes)
        selected.sort(key=lambda entry: entry.app_id)
        highlights = steam_card_game_ids(automatic)
        card_games = [entries[app_id] for app_id in highlights] or selected[:CARD_GAME_LIMIT]
        visible = {entry.app_id: game_entry(entry.app_id, entry.game.name) for entry in card_games}
        steam = user.game_account("steam")
        steam_connected = bool(steam and steam.external_account_id)
        if steam_connected:
            for app_id in STEAM_CARD_GAMES:
                entry = entries.get(app_id)
                if entry and app_id not in visible and (entry.effective_minutes or entry.recent_minutes):
                    visible[app_id] = game_entry(app_id, entry.game.name)
        visible_names = {game["name"] for game in visible.values()} | {
            name for app_id, (name, _) in linked_games.items() if isinstance(app_id, int)
        } | {entry.game.name for entry in selected}
        for app_id, (name, rank) in linked_games.items():
            if isinstance(app_id, tuple):
                if name in visible_names:
                    continue
                visible_names.add(name)
            visible[app_id] = game_entry(app_id, name, rank)
        extra = [game_entry(entry.app_id, entry.game.name) for entry in selected if entry.app_id not in visible]
        return {
            "id": user.id,
            "name": user.name,
            "age": user.age,
            "is_test": user.is_test,
            "gender": user.gender,
            "looking_for": user.looking_for,
            "age_min": user.age_min,
            "age_max": user.age_max,
            "purpose": user.purpose,
            "purpose_label": PURPOSES[user.purpose],
            "timezone": user.timezone,
            "start_hour": user.start_hour,
            "end_hour": user.end_hour,
            "schedule_set": user.schedule_set,
            "bio": user.bio,
            "language": user.language,
            "active": user.active,
            "use_default_avatar": user.use_default_avatar,
            "has_photo": bool(user.photo_file_id or user.use_default_avatar or (user.is_test and not user.test_photo_override and fixture_photo(user.telegram_id))),
            "photo_revision": sha256(user.photo_file_id.encode()).hexdigest()[:16] if user.photo_file_id else None,
            "steam_connected": steam_connected,
            "steam_import_status": steam.status if steam else "not_loaded",
            "steam_game_count": imported_count,
            "dota_match_estimate": dota_estimate,
            "game_ids": [entry.app_id for entry in selected],
            "games": [f"{game['name']} ({game['rank']['label']})" if game["rank"] else game["name"]
                      for game in visible.values()],
            "additional_games": [game["name"] for game in extra],
            "game_entries": list(visible.values()),
            "additional_game_entries": extra,
            "games_count": len(visible),
        }

    async def toggle_active(self, user_id: int):
        async with self.db.session.begin() as session:
            user = await session.get(User, user_id, with_for_update=True)
            if not user or user.banned:
                raise DomainError("Анкета недоступна")
            user.active = not user.active
            user.last_active = utcnow()
            return user.active

    async def delete_user(self, telegram_id: int):
        async with self.db.session.begin() as session:
            await lock_key(session, "registration", telegram_id)
            user = await session.scalar(select(User).where(User.telegram_id == telegram_id).with_for_update(of=User))
            if user:
                await session.delete(user)
            await session.execute(delete(FSMRecord).where(FSMRecord.telegram_id == telegram_id))
