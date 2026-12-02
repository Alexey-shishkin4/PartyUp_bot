import asyncio
import logging
import re
from datetime import datetime, timezone
from sqlite3 import Error as SQLiteError
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from psnawp_api import PSNAWP
from psnawp_api.core.psnawp_exceptions import (
    PSNAWPAuthenticationError,
    PSNAWPError,
    PSNAWPForbiddenError,
    PSNAWPInvalidTokenError,
    PSNAWPNotFoundError,
    PSNAWPTooManyRequestsError,
    PSNAWPUnauthorizedError,
)
from requests.adapters import HTTPAdapter
from requests.exceptions import RequestException

from app.domain.errors import DomainError
from app.domain.psn import PsnSnapshot, PsnTitleData

from .http import api_issue, api_skipped

HISTORY_URL = "https://m.np.playstation.com/api/gamelist/v2/users/{account_id}/titles"
PAGE_SIZE = 200
ACCOUNT_ID = re.compile(r"[0-9]{1,20}")
TITLE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
DURATION = re.compile(
    r"P(?:(\d{1,9})D)?(?:T(?:(\d{1,9})H)?(?:(\d{1,9})M)?(?:(\d{1,9})(?:\.\d+)?S)?)?", re.ASCII,
)
UNAVAILABLE = "PSN временно не отдаёт данные. Попробуй обновить позже."
RATE_LIMITED = "PSN ограничил запросы. Попробуй обновить позже."

log = logging.getLogger("app.api")


def duration_seconds(value):
    match = DURATION.fullmatch(value) if isinstance(value, str) else None
    if match is None or not any(match.groups()):
        return None
    days, hours, minutes, seconds = (int(unit or 0) for unit in match.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def last_played_at(value):
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            return stamp.astimezone(timezone.utc).replace(tzinfo=None) if stamp.tzinfo else stamp
        except (ValueError, OverflowError):
            pass
    return None


def title_data(value):
    if not isinstance(value, dict):
        raise ValueError
    title_id = value.get("titleId")
    name = value.get("name")
    if not isinstance(title_id, str) or not TITLE_ID.fullmatch(title_id) or not isinstance(name, str):
        raise ValueError
    name = name.replace("\x00", "").strip()[:255]
    if not name:
        raise ValueError
    category = value.get("category")
    return PsnTitleData(
        title_id, name, category.replace("\x00", "")[:64] if isinstance(category, str) else None,
        last_played_at(value.get("lastPlayedDateTime")), duration_seconds(value.get("playDuration")),
    )


class TimeoutAdapter(HTTPAdapter):
    def send(self, request, **kwargs):
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = 20
        return super().send(request, **kwargs)


class PsnClient:
    def __init__(self, npsso):
        self.npsso = npsso
        self.psn = None
        self.lock = Lock()
        self.cooldown_until = 0.0
        self.operation = "profile"

    def log_response(self, response, **_):
        url = urlsplit(response.request.url)
        operation = "authorization" if url.hostname == "ca.account.sony.com" else self.operation
        retry_after = response.headers.get("Retry-After", "")
        delay = int(retry_after) if re.fullmatch(r"[0-9]{1,9}", retry_after) else None
        if response.status_code == 429:
            self.cooldown_until = monotonic() + max(delay or 60, 1)
        log.log(
            logging.WARNING if response.status_code >= 400 else logging.INFO,
            "provider=psn operation=%s method=%s status=%d elapsed_ms=%.0f%s",
            operation, response.request.method, response.status_code, response.elapsed.total_seconds() * 1000,
            f" retry_after_s={delay}" if delay is not None else "",
        )

    async def fetch(self, online_id, *, account_id=None):
        return await asyncio.to_thread(self.load, online_id, account_id)

    def load(self, online_id, account_id):
        with self.lock:
            if monotonic() < self.cooldown_until:
                api_skipped("psn", "sync", "cooldown")
                raise DomainError(RATE_LIMITED)
            self.operation = "profile"
            try:
                if self.psn is None:
                    self.psn = PSNAWP(self.npsso)
                    session = self.psn.authenticator.request_builder.session
                    session.mount("https://", TimeoutAdapter())
                    session.hooks["response"].append(self.log_response)
                if account_id is None:
                    user = self.psn.user(online_id=online_id)
                    account_id = str(user.account_id)
                    online_id = user.online_id or online_id
                if not isinstance(account_id, str) or not ACCOUNT_ID.fullmatch(account_id) or not int(account_id):
                    raise ValueError
                self.operation = "title_history"
                titles = self.history(account_id)
                return PsnSnapshot(account_id, online_id, datetime.now(timezone.utc).replace(tzinfo=None), titles)
            except PSNAWPNotFoundError:
                message = "PSN Online ID не найден." if self.operation == "profile" else "История игр PSN недоступна."
                raise DomainError(message) from None
            except PSNAWPForbiddenError:
                raise DomainError("PSN закрыл доступ к профилю или истории игр. Проверь настройки приватности.") from None
            except (PSNAWPAuthenticationError, PSNAWPInvalidTokenError, PSNAWPUnauthorizedError) as error:
                api_issue("psn", "authorization", type(error).__name__)
                raise DomainError("Серверная авторизация PSN недоступна. Сообщи администратору бота.") from None
            except PSNAWPTooManyRequestsError:
                self.cooldown_until = max(self.cooldown_until, monotonic() + 1)
                raise DomainError(RATE_LIMITED) from None
            except (PSNAWPError, RequestException, SQLiteError, ValueError, KeyError, TypeError, AttributeError) as error:
                api_issue("psn", self.operation, type(error).__name__)
                raise DomainError(UNAVAILABLE) from None

    def history(self, account_id):
        url = HISTORY_URL.format(account_id=account_id)
        offset, titles = 0, {}
        for _ in range(50):
            response = self.psn.authenticator.get(
                url=url, params={"limit": PAGE_SIZE, "offset": offset}, allow_redirects=False,
            )
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("titles"), list):
                raise ValueError("Invalid PSN title history")
            for value in payload["titles"]:
                title = title_data(value)
                titles[title.title_id] = title
            next_offset = payload.get("nextOffset")
            if next_offset is None or next_offset == 0:
                return list(titles.values())
            if type(next_offset) is not int or next_offset <= offset:
                break
            offset = next_offset
        api_issue("psn", self.operation, "incomplete_pagination")
        raise DomainError(UNAVAILABLE)
