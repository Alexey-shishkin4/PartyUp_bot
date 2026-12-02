import asyncio
import re
from collections import deque
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from time import monotonic
from urllib.parse import quote

import httpx

from app.domain.errors import DomainError
from app.domain.xbox import XboxSnapshot, XboxTitleData

from .http import api_issue, api_skipped, read_json, request_api


PROFILE_URL = "https://profile.xboxlive.com/users/gt({tag})/profile/settings"
HISTORY_URL = "https://titlehub.xboxlive.com/users/xuid({xuid})/titles/titlehistory/decoration/scid"
STATS_URL = "https://userstats.xboxlive.com/batch"
HISTORY_HEADERS = {
    "x-xbl-client-name": "XboxApp",
    "x-xbl-client-type": "UWA",
    "x-xbl-client-version": "39.39.22001.0",
    "Accept-Language": "en-US",
}
BATCH = 300
RETRY_BATCH = 25
RETRY_INTERVAL = timedelta(days=1)
WINDOW = 300
LIMITS = {"profile": 30, "minutes": 300}
XUID = re.compile(r"[0-9]{1,20}")
TITLE_ID = re.compile(r"[0-9]{1,10}")
SCID = re.compile(r"00000000-0000-0000-0000-([0-9a-f]{12})", re.IGNORECASE)
UNAVAILABLE = "Xbox временно не отдаёт данные. Попробуй обновить позже."


def timestamp(value):
    if isinstance(value, str):
        try:
            result = datetime.fromisoformat(value)
            if result.tzinfo:
                return result.astimezone(timezone.utc).replace(tzinfo=None)
            return result
        except (ValueError, OverflowError):
            pass
    return None


def retry_delay(value):
    if re.fullmatch(r"[0-9]{1,9}", value):
        return max(1, int(value))
    try:
        return max(1, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return WINDOW


def parse_titles(payload, xuid):
    rows = payload.get("titles")
    if str(payload.get("xuid", xuid)) != xuid or not isinstance(rows, list):
        raise ValueError
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError
        if str(row.get("type", "")).casefold() in {"app", "application"}:
            continue
        title_id = str(row.get("titleId"))
        name = row.get("name")
        if not TITLE_ID.fullmatch(title_id) or not 0 < int(title_id) < 2**32 or not isinstance(name, str):
            raise ValueError
        name = name.strip()[:255]
        if not name:
            continue
        history = row.get("titleHistory")
        devices = row.get("devices")
        yield XboxTitleData(
            int(title_id), name,
            list(dict.fromkeys(device[:32] for device in devices if isinstance(device, str)))
            if isinstance(devices, list) else [],
            timestamp(history.get("lastTimePlayed")) if isinstance(history, dict) else None,
        )


def parse_minutes(payload, requested, xuid):
    groups = payload.get("statlistscollection")
    if not isinstance(groups, list):
        raise ValueError
    requested = set(requested)
    values, conflicts = {}, set()
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("stats"), list):
            continue
        owner = group.get("xuid")
        if owner is None and group.get("arrangebyfield") == "xuid":
            owner = group.get("arrangebyfieldid")
        if owner is not None and str(owner) != xuid:
            continue
        for row in group["stats"]:
            if not isinstance(row, dict) or row.get("name") != "MinutesPlayed" or str(row.get("xuid", owner)) != xuid:
                continue
            raw_id = row.get("titleId", row.get("titleid"))
            if raw_id is None:
                scid = SCID.fullmatch(str(row.get("scid", "")))
                raw_id = int(scid[1], 16) if scid else None
            if not TITLE_ID.fullmatch(str(raw_id)):
                continue
            title_id = int(raw_id)
            raw_value = str(row.get("value"))
            if title_id not in requested or not re.fullmatch(r"[0-9]{1,19}(?:\.0+)?", raw_value):
                continue
            minutes = int(raw_value.partition(".")[0])
            if minutes >= 2**63 or title_id in conflicts:
                continue
            if title_id in values and values[title_id] != minutes:
                conflicts.add(title_id)
                del values[title_id]
            else:
                values[title_id] = minutes
    return values


class XboxClient:
    def __init__(self, http, auth):
        self.http, self.auth = http, auth
        self.lock = asyncio.Lock()
        self.requests = {operation: deque() for operation in LIMITS}
        self.cooldowns = {}

    async def fetch(self, gamertag, *, xuid=None, previous=()):
        async with self.lock:
            authorization = await self.auth.authorization()
            if xuid is None:
                xuid, gamertag = await self.resolve(gamertag, authorization)
            history = await self.history(xuid, authorization)
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            current = {title.title_id: title for title in previous}
            for title_id, title in history.items():
                old = current.get(title_id, title)
                current[title_id] = replace(
                    title, last_played=title.last_played or old.last_played, minutes=old.minutes,
                    minutes_retry_at=old.minutes_retry_at, stats_activity=old.stats_activity,
                )
            pending = [
                title.title_id for title in current.values()
                if title.stats_activity != title.last_played
                or title.minutes_retry_at is not None and title.minutes_retry_at <= now
                or title.minutes is None and title.minutes_retry_at is None
            ]
            values, attempted, incomplete = await self.playtime(xuid, authorization, pending)
            for title_id in attempted:
                title = current[title_id]
                current[title_id] = replace(
                    title, minutes=values.get(title_id, title.minutes), stats_activity=title.last_played,
                    minutes_retry_at=None if title_id in values else now + RETRY_INTERVAL,
                )
            return XboxSnapshot(xuid, gamertag, now, list(current.values()), incomplete)

    async def resolve(self, gamertag, authorization):
        data, _ = await self.request(
            "profile", "GET", PROFILE_URL.format(tag=quote(gamertag, safe="")), authorization, version="3",
            params={"settings": "Gamertag"},
        )
        users = data.get("profileUsers")
        if isinstance(users, list) and len(users) == 1 and isinstance(users[0], dict):
            user = users[0]
            xuid = str(user.get("id"))
            if XUID.fullmatch(xuid) and 0 < int(xuid) < 2**64:
                settings = user.get("settings")
                for setting in settings if isinstance(settings, list) else []:
                    if isinstance(setting, dict) and setting.get("id") == "Gamertag":
                        name = setting.get("value")
                        if isinstance(name, str) and name.strip():
                            gamertag = name.strip()[:80]
                            break
                return xuid, gamertag
        api_issue("xbox", "profile", "missing_xuid")
        raise DomainError("Gamertag Xbox не найден. Проверь имя и суффикс после #.")

    async def history(self, xuid, authorization):
        if not XUID.fullmatch(xuid):
            raise DomainError(UNAVAILABLE)
        params, titles, seen = {"maxItems": 5000}, {}, set()
        for _ in range(10):
            data, headers = await self.request(
                "title_history", "GET", HISTORY_URL.format(xuid=xuid), authorization, version="2",
                extra_headers=HISTORY_HEADERS, params=params,
            )
            try:
                titles.update((title.title_id, title) for title in parse_titles(data, xuid))
            except ValueError:
                api_issue("xbox", "title_history", "invalid_titles")
                raise DomainError(UNAVAILABLE) from None
            token = (
                headers.get("x-ms-continuation") or headers.get("x-xbl-continuation-token")
                or next((part.get("continuationToken") or part.get("continuationtoken")
                         for part in (data, data.get("pagingInfo"), data.get("pagination"), data.get("paging"))
                         if isinstance(part, dict) and (part.get("continuationToken") or part.get("continuationtoken"))),
                        None)
            )
            if not token:
                return titles
            if not isinstance(token, str) or token in seen:
                break
            seen.add(token)
            params["continuationToken"] = token
        api_issue("xbox", "title_history", "incomplete_pagination")
        raise DomainError(UNAVAILABLE)

    async def playtime(self, xuid, authorization, pending):
        values, attempted = {}, set()
        try:
            for offset in range(0, len(pending), BATCH):
                batch = pending[offset:offset + BATCH]
                values.update(await self.batch(xuid, authorization, batch))
                attempted.update(batch)
            missing = [title_id for title_id in pending if title_id not in values]
            for offset in range(0, len(missing), RETRY_BATCH):
                values.update(await self.batch(xuid, authorization, missing[offset:offset + RETRY_BATCH]))
        except DomainError:
            return values, attempted, True
        return values, attempted, False

    async def batch(self, xuid, authorization, title_ids):
        data, _ = await self.request("minutes", "POST", STATS_URL, authorization, version="2", json={
            "arrangebyfield": "xuid", "xuids": [xuid],
            "stats": [{"name": "MinutesPlayed", "titleId": str(title_id)} for title_id in title_ids],
        })
        try:
            return parse_minutes(data, title_ids, xuid)
        except ValueError:
            api_issue("xbox", "minutes", "invalid_stats")
            raise DomainError(UNAVAILABLE) from None

    async def request(self, operation, method, url, authorization, *, version, extra_headers=None, **kwargs):
        now = monotonic()
        if now < self.cooldowns.get(operation, 0):
            api_skipped("xbox", operation, "cooldown")
            raise DomainError("Xbox ограничил запросы. Попробуй обновить позже.")
        requests = self.requests.get(operation)
        if requests is not None:
            while requests and now - requests[0] >= WINDOW:
                requests.popleft()
            if len(requests) >= LIMITS[operation]:
                api_skipped("xbox", operation, "request_budget")
                raise DomainError("Xbox ограничил запросы. Попробуй обновить позже.")
            requests.append(now)
        try:
            response = await request_api(
                self.http, "xbox", operation, method, url, timeout=20, follow_redirects=False,
                headers={"Authorization": authorization, "x-xbl-contract-version": version, **(extra_headers or {})},
                **kwargs,
            )
            if response.status_code == 429:
                self.cooldowns[operation] = monotonic() + retry_delay(response.headers.get("Retry-After", ""))
                raise DomainError("Xbox ограничил запросы. Попробуй обновить позже.")
            if response.status_code == 401:
                self.auth.invalidate()
            if response.status_code == 404 and operation == "profile":
                raise DomainError("Gamertag Xbox не найден. Проверь имя и суффикс после #.")
            if response.status_code == 403:
                raise DomainError("Xbox не предоставил доступ к игровой активности. Проверь настройки приватности.")
            response.raise_for_status()
            return read_json(response, dict), response.headers
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            raise DomainError(UNAVAILABLE) from None
