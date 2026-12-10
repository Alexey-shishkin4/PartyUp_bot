"""Bounded provider labels and observations in the current application's registry."""

import asyncio
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from time import monotonic

from prometheus_client import Counter, Histogram

from app.overload import ProviderTimeout

log = logging.getLogger("app.api")
provider_metrics = ContextVar("provider_metrics", default=None)
HTTP_OUTCOMES = {"2xx": "ok", "3xx": "redirect", "429": "rate_limited", "4xx": "http_error", "5xx": "http_error"}
PROVIDERS = frozenset({
    "api-fortnite.com", "deadlock", "discord", "external", "faceit", "fortnite", "fortnite-api.com",
    "henrik", "iodid", "opendota", "opgg", "osirion", "psn", "pubg", "pubg_official", "pubg_public",
    "riot", "steam", "steam_community", "steam_web", "telegram", "telegram_polling", "ugi", "wok", "xbox",
})
OPERATIONS = frozenset({
    "account", "account_lookup", "authorization", "body", "close_session", "cs2_stats", "current_user", "identity", "initialize",
    "json", "league_ranked_entries", "league_region", "league_summoner", "library", "lifetime_stats", "lookup",
    "match-history", "minutes", "notifications/initialized", "oauth", "oauth_token", "player", "player_by_id",
    "player_by_nickname", "player_by_steam", "player_search", "profile", "profile_xml", "rank", "ranked_stats",
    "recent_stats", "seasons", "summoner_profile", "summoner_search", "sync", "title_history", "tools/call", "totals",
    "valorant_account", "valorant_match_history", "valorant_mmr", "valorant_rank", "valorant_region",
    "AnswerCallbackQuery", "DeleteMessage", "DownloadFile", "EditMessageMedia", "EditMessageReplyMarkup",
    "EditMessageText", "GetChat", "GetFile", "GetMe", "GetOwnedGames", "GetRecentlyPlayedGames", "GetUpdates",
    "SendMessage", "SendPhoto", "SetChatMenuButton", "SetMyCommands",
})
REASONS = frozenset({
    "cooldown", "incomplete_pagination", "invalid_gzip", "invalid_json", "invalid_lifetime_stats", "invalid_mcp_response",
    "invalid_nickname", "invalid_player_id", "invalid_rank", "invalid_redirect", "invalid_stats", "invalid_steam_id",
    "invalid_titles", "invalid_xml", "login_required", "missing_key", "missing_xuid", "operation_timeout",
    "provider_rejected", "request_budget", "response_too_large", "sdk_error", "too_many_redirects",
    "unexpected_payload", "unexpected_stats_identity", "unsupported_content_encoding", "worker_busy",
})


def bounded_label(value, allowed):
    return value if isinstance(value, str) and value in allowed else "other"


def provider_labels(provider, operation):
    return bounded_label(provider, PROVIDERS), bounded_label(operation, OPERATIONS)


class ProviderTelemetry:
    def __init__(self, registry, buckets):
        request = ("provider", "operation", "status", "outcome")
        event = ("provider", "operation", "reason")
        sync = ("provider", "operation", "outcome")
        self.requests = Counter("alttab_provider_requests_total", "Finished upstream requests.", request,
                                registry=registry)
        self.duration = Histogram("alttab_provider_request_duration_seconds", "Upstream request duration.", request,
                                  buckets=buckets, registry=registry)
        self.issues = Counter("alttab_provider_issues_total", "Upstream payload and SDK issues.", event, registry=registry)
        self.skipped = Counter("alttab_provider_skipped_total", "Upstream requests or imports skipped.", event,
                               registry=registry)
        self.imports = Counter("alttab_provider_imports_total", "Finished logical imports.", sync, registry=registry)
        self.import_duration = Histogram("alttab_provider_import_duration_seconds", "Logical import duration.", sync,
                                         buckets=buckets, registry=registry)


def provider_event(provider, operation, reason, *, skipped=False):
    provider, operation = provider_labels(provider, operation)
    reason = bounded_label(reason, REASONS)
    if metrics := provider_metrics.get():
        (metrics.skipped if skipped else metrics.issues).labels(provider, operation, reason).inc()
    log.log(logging.INFO if skipped else logging.WARNING, "Provider request skipped" if skipped else "Provider issue",
            extra={"provider": provider, "operation": operation, "reason": reason,
                   "outcome": "skipped" if skipped else "issue"})


@dataclass
class RequestObservation:
    status: int | str = "none"
    outcome: str | None = None
    retry_after: int | None = None

    def result(self):
        status = self.status
        if isinstance(status, int):
            status = "429" if status == 429 else f"{status // 100}xx" if 100 <= status <= 599 else "none"
        elif status not in HTTP_OUTCOMES:
            status = "none"
        return status, self.outcome or HTTP_OUTCOMES.get(status, "error")


@contextmanager
def observe_request(provider, operation, *, log_success=True):
    observation = RequestObservation()
    started = monotonic()
    try:
        yield observation
    except (asyncio.CancelledError, GeneratorExit):
        observation.outcome = "cancelled"
        raise
    except TimeoutError:
        if observation.outcome is None:
            observation.outcome = "timeout"
        raise
    finally:
        provider, operation = provider_labels(provider, operation)
        duration = monotonic() - started
        status, outcome = observation.result()
        if metrics := provider_metrics.get():
            metrics.requests.labels(provider, operation, status, outcome).inc()
            metrics.duration.labels(provider, operation, status, outcome).observe(duration)
        level = logging.WARNING if outcome not in {"ok", "redirect", "cancelled"} else (
            logging.INFO if log_success else logging.DEBUG
        )
        log.log(level, "Provider request", extra={"provider": provider, "operation": operation,
                "status": observation.status if isinstance(observation.status, int) else status,
                "outcome": outcome, "duration_ms": round(duration * 1000, 3),
                "retry_after_s": observation.retry_after})


def retry_after_seconds(value):
    return int(value) if 0 < len(value) <= 9 and value.isascii() and value.isdecimal() else None


@contextmanager
def observe_import(provider, operation="sync"):
    metrics = provider_metrics.get()
    if metrics is None:
        yield None
        return
    provider, operation = provider_labels(provider, operation)
    started = monotonic()
    result = RequestObservation(outcome="ok")
    try:
        yield result
    except asyncio.CancelledError:
        result.outcome = "cancelled"
        raise
    except (TimeoutError, ProviderTimeout):
        result.outcome = "timeout"
        raise
    except BaseException:
        if result.outcome == "ok":
            result.outcome = "error"
        raise
    finally:
        duration = monotonic() - started
        metrics.imports.labels(provider, operation, result.outcome).inc()
        metrics.import_duration.labels(provider, operation, result.outcome).observe(duration)
        log.info("Provider import", extra={"provider": provider, "operation": operation,
                 "outcome": result.outcome, "duration_ms": round(duration * 1000, 3)})


def observed_fetch(provider, fetch, *, classify=None):
    @wraps(fetch)
    async def run(*args, **kwargs):
        with observe_import(provider) as result:
            snapshot = await fetch(*args, **kwargs)
            if result is not None and classify is not None:
                result.outcome = classify(snapshot, **kwargs)
            return snapshot
    return run
