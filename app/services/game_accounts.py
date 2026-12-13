import asyncio
from datetime import datetime, timedelta

from app.domain.errors import DomainError
from app.persistence.game_stats import account_version
from app.domain.faceit import FaceitLookup
from app.domain.game_links_draft import CheckedSnapshot, RiotLinkDraft
from app.domain.psn import parse_online_id
from app.domain.pubg import MODES as PUBG_MODES
from app.domain.pubg import parse_account
from app.domain.riot import RiotGame, RiotId
from app.domain.steam import CS2_APP_ID, DEADLOCK_APP_ID
from app.domain.xbox import parse_gamertag
from app.persistence.models import utcnow
from app.overload import ProviderTimeout, bound_provider
from app.provider_telemetry import observe_import, observed_fetch

from .game_labels import RIOT_GAME_NAMES

REFRESH_INTERVAL = timedelta(minutes=15)
PUBG_PLAYTIME_INTERVAL = timedelta(hours=6)


def section_outcome(*, received, complete):
    if complete:
        return "ok"
    return "partial" if received else "error"


def classify_fortnite(snapshot, **_):
    playtime = snapshot.playtime
    total = playtime is not None and playtime.total_minutes is not None
    activity = snapshot.activity is not None
    ranks = snapshot.ranks is not None
    return section_outcome(
        received=total or (playtime is not None and bool(playtime.modes)) or activity or ranks,
        complete=total and activity and ranks,
    )


def classify_pubg(snapshot, *, need_playtime=True, need_rank=True, **_):
    seconds = snapshot.playtime.mode_seconds if need_playtime and snapshot.playtime is not None else {}
    ranks = need_rank and snapshot.ranking is not None
    return section_outcome(
        received=any(mode in seconds for mode in PUBG_MODES) or ranks,
        complete=(not need_playtime or all(mode in seconds for mode in PUBG_MODES)) and (not need_rank or ranks),
    )


def classify_xbox(snapshot, **_):
    incomplete = snapshot.incomplete_stats or any(
        title.minutes is None and title.minutes_retry_at is not None for title in snapshot.titles
    )
    return "partial" if incomplete else "ok"


def classify_deadlock(snapshot, **_):
    incomplete = snapshot.match_count is None or (snapshot.match_count > 0 and snapshot.match_seconds is None)
    return "partial" if incomplete else "ok"


def classify_faceit(snapshot, **_):
    return "partial" if snapshot.match_count is None else "ok"


def classify_steam(snapshot, **_):
    return "ok" if snapshot.coverage == "library" else "partial"


IMPORT_CLASSIFIERS = {
    "fortnite": classify_fortnite, "pubg": classify_pubg, "xbox": classify_xbox,
    "deadlock": classify_deadlock, "faceit": classify_faceit,
}


class GameAccounts:
    def __init__(self, services, **fetchers):
        self.services = services
        protection = services.protection
        # PSN enforces its own deadline and reserves its worker until the synchronous job stops.
        self.fetchers = {
            name: bound_provider(fetch, protection.settings.provider_timeout) if protection and name != "psn" else fetch
            for name, fetch in fetchers.items() if fetch is not None
        }
        for name, fetch in self.fetchers.items():
            if name != "riot":
                self.fetchers[name] = observed_fetch(name, fetch, classify=IMPORT_CLASSIFIERS.get(name))

    @property
    def draft_providers(self):
        return tuple(
            name for name in ("riot", "fortnite", "pubg", "faceit", "deadlock", "xbox", "psn") if name in self.fetchers
        )

    @staticmethod
    def played(user, app_id):
        return any(
            row.app_id == app_id and row.imported and (row.minutes > 0 or row.recent_minutes > 0)
            for row in user.games
        )

    async def connected(self, user):
        linked = {}
        for name in self.fetchers:
            if row := await self.connected_account(user, name):
                linked[name] = row
        for name in ("xbox", "psn"):
            account = user.game_account(name)
            if name not in self.fetchers and account:
                linked[name] = account
        return linked

    async def connected_account(self, user, name):
        if name == "riot":
            entries = await self.riot_entries(user.id)
            return max((row for row in entries.values() if row), key=lambda row: row.checked_at, default=None)
        if name == "deadlock":
            return await self.services.deadlock.get(user.id, user.steam_id) if user.steam_id else None
        if name == "psn":
            return user.game_account("psn")
        return await getattr(self.services, name).get(user.id)

    async def riot_entries(self, user_id):
        return {game: await self.services.riot.get(user_id, game) for game in RiotGame}

    @staticmethod
    def fresh(checked_at, *, interval=REFRESH_INTERVAL):
        return checked_at is not None and utcnow() - checked_at < interval

    async def sync_steam(self, user):
        jobs = {}
        if "faceit" in self.fetchers and self.played(user, CS2_APP_ID):
            row = await self.services.faceit.get(user.id)
            if not row or row.account.details.get("steam_id") == user.steam_id:
                jobs["FACEIT"] = self.faceit(user, FaceitLookup("steam_id", user.steam_id), from_steam=True)
        if "deadlock" in self.fetchers and self.played(user, DEADLOCK_APP_ID):
            jobs["Deadlock"] = self.deadlock(user)
        return await self.steam_results(jobs)

    async def sync_draft_steam(self, draft, profile, *, check_deadlock=False):
        played = {
            row["appid"] for row in profile.games
            if row.get("playtime_forever", 0) > 0 or row.get("playtime_2weeks", 0) > 0
        }
        jobs = {}
        if "faceit" in self.fetchers and not draft.faceit and CS2_APP_ID in played:
            jobs["FACEIT"] = self.link_draft(draft, "faceit", FaceitLookup("steam_id", profile.steam_id))
        if "deadlock" in self.fetchers and not draft.deadlock and (check_deadlock or DEADLOCK_APP_ID in played):
            jobs["Deadlock"] = self.link_draft(draft, "deadlock", profile.steam_id)
        return await self.steam_results(jobs)

    @staticmethod
    async def steam_results(jobs):
        results = await asyncio.gather(*jobs.values(), return_exceptions=True)
        unavailable = []
        for game, result in zip(jobs, results):
            if isinstance(result, DomainError):
                unavailable.append(game)
            elif isinstance(result, BaseException):
                raise result
        return unavailable

    @staticmethod
    def parse_identity(name, value):
        if name == "riot":
            return RiotId.parse(value)
        if name == "pubg":
            return parse_account(value)
        if name == "faceit":
            return FaceitLookup.parse(value)
        if name == "xbox":
            return parse_gamertag(value)
        if name == "psn":
            return parse_online_id(value)
        nickname = value.strip()
        if not 2 <= len(nickname) <= 32 or not nickname.isprintable() or any(c in nickname for c in "/\\"):
            raise DomainError("Укажи ник Epic Games без ссылки (от 2 до 32 символов).")
        return nickname

    async def link(self, user, name, identity):
        if name == "riot":
            return await self.riot(user, identity)
        if name == "xbox":
            return await self.xbox(user, identity)
        if name == "psn":
            await self.psn(user, identity)
        elif name == "pubg":
            await self.pubg(user, *identity)
        elif name == "faceit":
            await self.faceit(user, identity)
        elif name == "fortnite":
            await self.fortnite(user, identity)
        return []

    async def link_draft(self, draft, name, identity):
        if name == "riot":
            snapshots, errors = await self.fetch_riot(identity, dict.fromkeys(RiotGame))
            draft.riot = RiotLinkDraft(identity, snapshots, utcnow())
            return [RIOT_GAME_NAMES[game] for game in errors]
        if name == "fortnite":
            draft.fortnite = await self.fetchers[name](identity, account_id=None)
        elif name == "xbox":
            draft.xbox = await self.fetchers[name](identity)
            return ["наигрыша Xbox"] if draft.xbox.incomplete_stats else []
        elif name == "psn":
            draft.psn = await self.fetchers[name](identity)
        elif name == "pubg":
            stats = await self.fetchers[name](*identity, account_id=None, need_playtime=True, need_rank=True)
            draft.pubg = CheckedSnapshot(stats, utcnow())
        else:
            stats = await self.fetchers[name](identity)
            setattr(draft, name, CheckedSnapshot(stats, utcnow()))
        return []

    async def refresh(self, user, name, row):
        if name == "riot":
            return await self.riot(user, RiotId.parse(row.account.display_name))
        if name == "xbox":
            return await self.xbox(user, row.display_name, xuid=row.external_account_id)
        if name == "psn":
            await self.psn(user, row.display_name, account_id=row.external_account_id)
        elif name == "pubg":
            await self.pubg(user, row.account.details["shard"], row.account.display_name)
        elif name == "fortnite":
            await self.fortnite(user, row.account.display_name, row.account.external_account_id)
        elif name == "faceit":
            await self.faceit(user, FaceitLookup(
                "player_id", row.account.external_account_id, row.account.details.get("steam_id"),
            ))
        elif name == "deadlock":
            await self.deadlock(user)
        return []

    async def disconnect(self, user, name):
        await getattr(self.services, name).disconnect(user.id)

    async def psn(self, user, online_id, *, account_id=None):
        account = user.game_account("psn")
        if account_id is not None and (account is None or account.external_account_id != account_id):
            raise DomainError("Привязка PSN уже изменилась. Открой «Добавить игры» ещё раз.")
        same = account and (account_id is not None or online_id.casefold() == account.display_name.casefold())
        if same and self.fresh(account.checked_at):
            return
        snapshot = await self.fetchers["psn"](
            online_id, account_id=account.external_account_id if same else None,
        )
        await self.services.psn.save(user.id, snapshot, expected=(account.id, account.checked_at) if account else None)

    async def xbox(self, user, gamertag, *, xuid=None):
        account = await self.services.xbox.get(user.id)
        if xuid is not None and (account is None or account.external_account_id != xuid):
            raise DomainError("Привязка Xbox уже изменилась. Открой «Добавить игры» ещё раз.")
        same = account and (xuid is not None or gamertag.casefold() == account.display_name.casefold())
        if same and self.fresh(account.checked_at):
            return []
        snapshot = await self.fetchers["xbox"](
            account.display_name if same else gamertag, xuid=account.external_account_id if same else None,
            previous=await self.services.xbox.titles(account.id) if same else (),
        )
        await self.services.xbox.save(user.id, snapshot, expected=(account.id, account.checked_at) if account else None)
        return ["наигрыша Xbox"] if snapshot.incomplete_stats else []

    async def riot(self, user, account):
        existing = await self.riot_entries(user.id)
        regions = {}
        for game, row in existing.items():
            same = row and row.account.external_account_id == "#".join(account.normalized)
            if same and self.fresh(row.checked_at):
                continue
            regions[game] = row.details.get("region") if same else None
        snapshots, errors = await self.fetch_riot(account, regions)
        if snapshots:
            expected = {game: row.checked_at if row else None for game, row in existing.items()}
            await self.services.riot.save_account(user.id, account, snapshots, expected)
        return [RIOT_GAME_NAMES[game] for game in errors]

    async def fetch_riot(self, account, regions):
        if not regions:
            return {}, {}
        with observe_import("riot") as import_result:
            jobs = {game: self.fetchers["riot"](game, region, account) for game, region in regions.items()}
            results = await asyncio.gather(*jobs.values(), return_exceptions=True)
            snapshots, errors = {}, {}
            for game, result in zip(jobs, results):
                if isinstance(result, DomainError):
                    errors[game] = result
                elif isinstance(result, BaseException):
                    raise result
                elif result.riot_id.normalized != account.normalized:
                    errors[game] = DomainError("Источник вернул статистику для другого Riot ID.")
                else:
                    snapshots[game] = result
            if import_result is not None:
                if errors and not snapshots:
                    import_result.outcome = "timeout" if all(isinstance(e, ProviderTimeout) for e in errors.values()) else "error"
                elif errors or any(
                    stats.matches is None and (game is RiotGame.VALORANT or stats.rank is not None)
                    for game, stats in snapshots.items()
                ):
                    # League providers can confirm an unranked profile with no ranked match count.
                    import_result.outcome = "partial"
            if len(errors) == len(RiotGame):
                raise DomainError("\n".join(f"{RIOT_GAME_NAMES[game]} · {error}" for game, error in errors.items()))
            return snapshots, errors

    async def pubg(self, user, platform, identity):
        row = await self.services.pubg.get(user.id)
        same = row and row.account.details["shard"] == platform and identity.casefold() in {
            row.account.display_name.casefold(), row.account.external_account_id,
        }
        playtime_at = row.details.get("playtime_at") if same else None
        rank_at = row.details.get("rank_at") if same else None
        need_playtime = not self.fresh(
            datetime.fromisoformat(playtime_at) if playtime_at else None, interval=PUBG_PLAYTIME_INTERVAL,
        )
        need_rank = not self.fresh(datetime.fromisoformat(rank_at) if rank_at else None)
        if need_playtime or need_rank:
            stats = await self.fetchers["pubg"](
                platform, row.account.display_name if same else identity,
                account_id=row.account.external_account_id if same else None,
                need_playtime=need_playtime, need_rank=need_rank,
            )
            await self.services.pubg.save(user.id, stats, expected_checked_at=row.checked_at if row else None)

    async def fortnite(self, user, nickname, account_id=None):
        row = await self.services.fortnite.get(user.id)
        same = row and (
            row.account.external_account_id == account_id or row.account.display_name.casefold() == nickname.casefold()
        )
        if same and self.fresh(row.checked_at):
            return
        previous_id = row.account.external_account_id if same else None
        snapshot = await self.fetchers["fortnite"](nickname, account_id=previous_id)
        if same and snapshot.playtime is None and snapshot.activity is None and snapshot.ranks is None:
            raise DomainError("Fortnite временно не отдал статистику. Сохранённые данные доступны в анкете.")
        await self.services.fortnite.save(
            user.id, snapshot, expected_account_id=previous_id, expected=account_version(row.account if row else None),
        )

    async def faceit(self, user, lookup, *, from_steam=False):
        row = await self.services.faceit.get(user.id)
        same = row and (
            (lookup.kind == "steam_id" and lookup.value == row.account.details.get("steam_id"))
            or (lookup.kind == "player_id" and lookup.value == row.account.external_account_id)
            or (lookup.kind == "nickname" and lookup.value.casefold() == row.account.display_name.casefold())
        )
        if not same or not self.fresh(row.checked_at):
            stats = await self.fetchers["faceit"](lookup)
            await self.services.faceit.save(
                user.id, stats, expected_checked_at=row.checked_at if row else None,
                expected_steam_id=user.steam_id if from_steam else None,
            )

    async def deadlock(self, user):
        if not user.steam_id:
            raise DomainError("Подключи Steam, чтобы добавить Deadlock.")
        row = await self.services.deadlock.get(user.id, user.steam_id)
        interval = timedelta(minutes=1) if row and row.matches_count is None else REFRESH_INTERVAL
        if not row or not self.fresh(row.checked_at, interval=interval):
            stats = await self.fetchers["deadlock"](user.steam_id)
            await self.services.deadlock.save(user.id, user.steam_id, stats, expected_checked_at=row.checked_at if row else None)
