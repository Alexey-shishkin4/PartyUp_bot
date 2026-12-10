import asyncio
import re
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass, field
from datetime import datetime, timezone
from sqlite3 import Error as SQLiteError
from threading import Event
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
from requests.adapters import HTTPAdapter, TimeoutSauce
from requests.exceptions import JSONDecodeError as RequestsJSONDecodeError, RequestException, Timeout as RequestsTimeout
from urllib3.exceptions import HTTPError as UrllibHTTPError
from urllib3.exceptions import TimeoutError as UrllibTimeout

from app.domain.errors import DomainError
from app.domain.psn import PsnSnapshot, PsnTitleData
from app.overload import ProviderTimeout
from app.provider_telemetry import observe_request, retry_after_seconds

from .http import BoundedBody, READ_CHUNK, RejectedBody, api_issue, api_skipped

HISTORY_URL = "https://m.np.playstation.com/api/gamelist/v2/users/{account_id}/titles"
PAGE_SIZE = 200
ACCOUNT_ID = re.compile(r"[0-9]{1,20}")
TITLE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
DURATION = re.compile(
    r"P(?:(\d{1,9})D)?(?:T(?:(\d{1,9})H)?(?:(\d{1,9})M)?(?:(\d{1,9})(?:\.\d+)?S)?)?", re.ASCII,
)
UNAVAILABLE = "PSN временно не отдаёт данные. Попробуй обновить позже."
RATE_LIMITED = "PSN ограничил запросы. Попробуй обновить позже."
PSN_TIMEOUT = 90
PSN_RESPONSE_LIMIT = 6 * 1024 * 1024
PSN_IMPORT_LIMIT = 32 * 1024 * 1024
TIMEOUT_MESSAGE = "PSN не ответил вовремя. Попробуй обновить позже."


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


class PsnImportStopped(TimeoutError):
    def __init__(self, outcome):
        super().__init__()
        self.outcome = outcome


@dataclass
class PsnImport:
    deadline: float
    budget: int = PSN_IMPORT_LIMIT
    stopped: Event = field(default_factory=Event)
    started_at: float = field(default_factory=monotonic, init=False)
    stop_outcome: str = field(default="timeout", init=False)

    def stop(self, outcome):
        # Only the owning event loop requests stop. Publish the cause before waking the worker.
        if not self.stopped.is_set():
            self.stop_outcome = outcome
            self.stopped.set()

    def check_time(self):
        remaining = self.deadline - monotonic()
        if self.stopped.is_set():
            raise PsnImportStopped(self.stop_outcome)
        if remaining <= 0:
            raise PsnImportStopped("timeout")
        return remaining


class PsnAdapter(HTTPAdapter):
    def __init__(self, client):
        super().__init__()
        self.client = client

    def send(self, request, **kwargs):
        job = self.client.current_import
        remaining = job.check_time()
        request.headers["Accept-Encoding"] = "gzip, identity"
        kwargs.update(stream=True, timeout=TimeoutSauce(total=remaining, connect=min(20, remaining),
                                                        read=min(20, remaining)))
        operation = "authorization" if urlsplit(request.url).hostname == "ca.account.sony.com" else self.client.operation
        with observe_request("psn", operation) as attempt:
            try:
                return self.buffer_response(request, job, attempt, **kwargs)
            except RejectedBody as error:
                attempt.outcome = "too_large" if str(error) == "response_too_large" else "invalid_body"
                raise
            except PsnImportStopped as error:
                attempt.outcome = error.outcome
                raise
            except (RequestsTimeout, UrllibTimeout):
                attempt.outcome = "timeout"
                raise
            except (RequestException, UrllibHTTPError):
                attempt.outcome = "transport_error"
                raise

    def buffer_response(self, request, job, attempt, **kwargs):
        with super().send(request, **kwargs) as response:
            attempt.status = response.status_code
            attempt.retry_after = retry_after_seconds(response.headers.get("Retry-After", ""))
            content = b""
            if request.method != "HEAD" and 200 <= response.status_code < 300 and response.status_code not in {204, 205}:
                body = BoundedBody(response.headers, min(PSN_RESPONSE_LIMIT, job.budget))
                while True:
                    job.check_time()
                    chunk = response.raw.read1(READ_CHUNK, decode_content=False)
                    job.check_time()
                    if not chunk:
                        break
                    body.append(chunk)
                content = body.finish()
                job.budget -= max(len(content), body.wire_bytes)
            else:
                # Discard unread bytes before Response.close() releases the pool reservation.
                response.raw.close()
            # Requests has no public setter for a body buffered by a transport adapter.
            response._content = content
            response._content_consumed = True
            return response


class PsnClient:
    def __init__(self, npsso, *, timeout=PSN_TIMEOUT):
        self.npsso = npsso
        self.timeout = timeout
        self.psn = None
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="alttab-psn")
        self.pending = None
        self.current_import = None
        self.operation_timeout_total = 0
        self.closed = False
        self.cooldown_until = 0.0
        self.operation = "profile"

    def update_cooldown(self, response, **_):
        if response.status_code == 429:
            delay = retry_after_seconds(response.headers.get("Retry-After", ""))
            self.cooldown_until = monotonic() + max(delay or 60, 1)

    async def fetch(self, online_id, *, account_id=None):
        if self.closed or self.pending is not None and not self.pending.done():
            api_skipped("psn", "sync", "worker_busy")
            raise DomainError("Предыдущая проверка PSN ещё выполняется. Попробуй чуть позже.")
        job = PsnImport(monotonic() + self.timeout)
        self.current_import = job
        context = copy_context()
        self.pending = work = asyncio.get_running_loop().run_in_executor(
            self.executor, context.run, self.load, online_id, account_id,
        )
        # Keep the executor reservation until the synchronous job exits, even after the caller times out.
        work.add_done_callback(self.finish)
        try:
            async with asyncio.timeout(self.timeout):
                return await asyncio.shield(work)
        except TimeoutError:
            job.stop("timeout")
            self.operation_timeout_total += 1
            api_issue("psn", "sync", "operation_timeout")
            raise ProviderTimeout(TIMEOUT_MESSAGE) from None
        except asyncio.CancelledError:
            job.stop("cancelled")
            raise

    def metrics_snapshot(self):
        busy = self.pending is not None and not self.pending.done()
        return {
            "psn_worker_busy": int(busy),
            "psn_operation_timeout_total": self.operation_timeout_total,
            "psn_worker_active_seconds": round(monotonic() - self.current_import.started_at, 3) if busy else 0,
        }

    def close(self):
        self.closed = True
        if self.current_import is not None:
            self.current_import.stop("cancelled")
        self.executor.shutdown(wait=False, cancel_futures=True)
        if self.pending is None:
            self.close_session()

    def finish(self, work):
        if not work.cancelled():
            work.exception()
        if self.pending is work:
            self.pending = self.current_import = None
            if self.closed:
                self.close_session()

    def close_session(self):
        if self.psn is not None:
            self.psn.authenticator.request_builder.session.close()
            self.psn = None

    def load(self, online_id, account_id):
        if monotonic() < self.cooldown_until:
            api_skipped("psn", "sync", "cooldown")
            raise DomainError(RATE_LIMITED)
        self.operation = "profile"
        try:
            self.current_import.check_time()
            if self.psn is None:
                # PSNAWP 3.1.0 creates its session here and authenticates lazily on the first API call.
                self.psn = PSNAWP(self.npsso)
                session = self.psn.authenticator.request_builder.session
                adapter = PsnAdapter(self)
                session.mount("https://", adapter)
                session.mount("http://", adapter)
                session.hooks["response"].append(self.update_cooldown)
            if account_id is None:
                user = self.psn.user(online_id=online_id)
                account_id = str(user.account_id)
                online_id = user.online_id or online_id
            if not isinstance(account_id, str) or not ACCOUNT_ID.fullmatch(account_id) or not int(account_id):
                raise ValueError
            self.operation = "title_history"
            titles = self.history(account_id)
            self.current_import.check_time()
            return PsnSnapshot(account_id, online_id, datetime.now(timezone.utc).replace(tzinfo=None), titles)
        except PSNAWPNotFoundError:
            message = "PSN Online ID не найден." if self.operation == "profile" else "История игр PSN недоступна."
            raise DomainError(message) from None
        except PSNAWPForbiddenError:
            raise DomainError("PSN закрыл доступ к профилю или истории игр. Проверь настройки приватности.") from None
        except (PSNAWPAuthenticationError, PSNAWPInvalidTokenError, PSNAWPUnauthorizedError):
            api_issue("psn", "authorization", "sdk_error")
            raise DomainError("Серверная авторизация PSN недоступна. Сообщи администратору бота.") from None
        except PSNAWPTooManyRequestsError:
            self.cooldown_until = max(self.cooldown_until, monotonic() + 1)
            raise DomainError(RATE_LIMITED) from None
        except RejectedBody as error:
            api_issue("psn", self.operation, str(error))
            raise DomainError(UNAVAILABLE) from None
        except RequestsJSONDecodeError:
            api_issue("psn", self.operation, "invalid_json")
            raise DomainError(UNAVAILABLE) from None
        except (ValueError, KeyError, TypeError, AttributeError):
            api_issue("psn", self.operation, "unexpected_payload")
            raise DomainError(UNAVAILABLE) from None
        except (PSNAWPError, RequestException, UrllibHTTPError, SQLiteError):
            api_issue("psn", self.operation, "sdk_error")
            raise DomainError(UNAVAILABLE) from None

    def history(self, account_id):
        url = HISTORY_URL.format(account_id=account_id)
        offset, titles = 0, {}
        for _ in range(50):
            self.current_import.check_time()
            response = self.psn.authenticator.get(
                url=url, params={"limit": PAGE_SIZE, "offset": offset}, allow_redirects=False,
            )
            self.current_import.check_time()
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
