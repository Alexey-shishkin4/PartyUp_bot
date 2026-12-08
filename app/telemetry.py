"""Structured logs, ingress metrics and the private Prometheus listener."""

import asyncio
import json
import logging
import re
import sys
from collections import deque
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from time import monotonic
from traceback import walk_tb
from uuid import uuid4

from aiohttp import web
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, ProcessCollector, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from pydantic import SecretStr

from app.health import Health
from app.persistence.telemetry import DatabaseTelemetry
from app.provider_telemetry import OPERATIONS, PROVIDERS, REASONS, ProviderTelemetry, bounded_label

log = logging.getLogger("app.telemetry")
correlation_id = ContextVar("correlation_id", default=None)
REQUEST_ID = getattr(web, "RequestKey", str)("correlation_id")
HTTP_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
BUCKETS = (.001, .005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10, 20, 45, 90, 120)
URL = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s<>\"']+", re.I)
COOKIE_HEADER = re.compile(r"\b(?:set-cookie|cookie)[\"']?\s*:\s*[^\r\n]*", re.I)
CREDENTIAL = re.compile(
    r"\b(?:authorization|cookie|set-cookie|init[_-]?data|(?:[\w-]+[_-])?(?:token|api[_-]?key|password|secret)|npsso)"
    r"[\"']?\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|(?:bearer|basic|tma)\s+[^\s,;]+|[^\s,;]+)", re.I,
)
LOG_FIELDS = ("event", "method", "route", "status", "update_type", "outcome", "duration_ms", "error_type",
              "runtime", "pool", "retry_after_s")
PROVIDER_LOG_FIELDS = {"provider": PROVIDERS, "operation": OPERATIONS, "reason": REASONS}
# Emit fixed descriptions of known library events. Their arguments can include IDs, URLs or response bodies.
LIBRARY_MESSAGES = {
    ("aiogram.dispatcher", "Start polling"): "Telegram polling started",
    ("aiogram.dispatcher", "Polling stopped"): "Telegram polling stopped",
    ("aiogram.dispatcher", "Failed to fetch updates - %s: %s"): "Telegram update polling failed",
    ("aiogram.dispatcher", "Sleep for %f seconds and try again... (tryings = %d, bot id = %d)"):
        "Telegram polling retry scheduled",
    ("aiogram.dispatcher", "Connection established (tryings = %d, bot id = %d)"): "Telegram polling recovered",
    ("aiogram.event", "Failed to make answer: %s: %s"): "Telegram update reply failed",
    ("aiohttp.server", "Error handling request from %s"): "HTTP server request handling failed",
    ("aiohttp.server", "Unhandled exception"): "Unhandled HTTP server exception",
    ("alembic.runtime.migration", "Context impl %s."): "Database migration context initialized",
    ("alembic.runtime.migration", "Running %s"): "Database migration step started",
}


def traceback_frames(traceback):
    # Read only code locations, without source lines, paths, local values or exception text.
    return list(deque((
        {"module": frame.f_globals.get("__name__"), "function": frame.f_code.co_name, "line": lineno}
        for frame, lineno in walk_tb(traceback)
    ), maxlen=32))


class JSONFormatter(logging.Formatter):
    def __init__(self, secrets=()):
        super().__init__()
        self.secrets = sorted({secret for secret in secrets if secret}, key=len, reverse=True)

    def format(self, record):
        own = record.name.startswith("app.")
        library_message = None
        if own:
            message = record.getMessage()
            for secret in self.secrets:
                message = message.replace(secret, "[redacted]")
            message = CREDENTIAL.sub("[redacted]", URL.sub("[url]", COOKIE_HEADER.sub("[redacted]", message)))
        else:
            if isinstance(record.msg, str):
                library_message = LIBRARY_MESSAGES.get((record.name, record.msg))
            message = library_message or "Library log"
        event = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": message,
            "correlation_id": correlation_id.get(),
            "location": {"module": record.module, "function": record.funcName, "line": record.lineno},
        }
        if own:
            event.update((name, getattr(record, name)) for name in LOG_FIELDS if hasattr(record, name))
            event.update((name, bounded_label(getattr(record, name), allowed))
                         for name, allowed in PROVIDER_LOG_FIELDS.items() if hasattr(record, name))
        exception, traceback = record.exc_info[1:] if record.exc_info else (None, None)
        if exception is None and library_message and isinstance(record.args, tuple):
            exception = next((arg for arg in record.args if isinstance(arg, BaseException)), None)
            if exception is not None:
                traceback = exception.__traceback__
        if exception is not None:
            event["error_type"] = type(exception).__name__
        if traceback is not None:
            event["traceback"] = frames = traceback_frames(traceback)
            event["error_location"] = frames[-1]
        return json.dumps(event, ensure_ascii=False)


def configure_logging(settings):
    secrets = [settings.bot_token.strip(), settings.steam_api_key]
    secrets.extend(value.get_secret_value() for value in vars(settings).values() if isinstance(value, SecretStr))
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JSONFormatter(secrets))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    for name in ("httpx", "httpcore", "psnawp", "aiogram.event"):
        logging.getLogger(name).setLevel(logging.WARNING)


class Telemetry:
    def __init__(self):
        self.registry = registry = CollectorRegistry()
        ProcessCollector(registry=registry)
        self.providers = ProviderTelemetry(registry, BUCKETS)
        self.database = DatabaseTelemetry(registry, BUCKETS)
        self.http_requests = Counter("alttab_http_requests_total", "Completed HTTP requests.",
                                     ("method", "route", "status"), registry=registry)
        self.http_duration = Histogram("alttab_http_request_duration_seconds", "HTTP handler duration.",
                                       ("method", "route"), buckets=BUCKETS, registry=registry)
        self.telegram_updates = Counter("alttab_telegram_updates_total", "Completed Telegram updates.",
                                        ("update_type", "outcome"), registry=registry)
        self.telegram_duration = Histogram("alttab_telegram_update_duration_seconds", "Telegram dispatch duration.",
                                           ("update_type",), buckets=BUCKETS, registry=registry)
        self.admission_wait = Histogram("alttab_admission_wait_seconds", "Admission wait before allow or reject.",
                                        ("source", "lane"), buckets=BUCKETS, registry=registry)
        self.admission_execution = Histogram("alttab_admission_execution_seconds", "Time holding an admission slot.",
                                             ("source", "lane"), buckets=BUCKETS, registry=registry)
        self.pool_acquisition = Histogram("alttab_db_pool_acquisition_seconds", "Database pool acquisition duration.",
                                          buckets=BUCKETS, registry=registry)
        self.loop_lag = Histogram("alttab_event_loop_lag_seconds", "Delay beyond the monitoring tick interval.",
                                  buckets=BUCKETS, registry=registry)
        worker_duration = Histogram("alttab_worker_iteration_duration_seconds", "Duration of worker iterations.",
                                    ("worker",), buckets=BUCKETS, registry=registry)
        self.health = Health(worker_duration)
        registry.register(HealthCollector(self.health))

    def bind_runtime(self, protection, db):
        if db.telemetry is self.database:
            return
        db.bind_telemetry(self.database)
        self.registry.register(RuntimeCollector(protection, db))
        db.engine.pool.acquisition.observer = self.pool_acquisition.observe

    def install_http(self, app):
        @web.middleware
        async def observe(request, handler):
            request_id = uuid4().hex
            request[REQUEST_ID] = request_id
            token = correlation_id.set(request_id)
            started = monotonic()
            resource = request.match_info.route.resource
            route = resource.canonical if resource is not None else "unmatched"
            method = request.method if request.method in HTTP_METHODS else "OTHER"
            status, error = "500", None
            try:
                response = await handler(request)
                status = str(response.status)
                return response
            except web.HTTPException as response_error:
                status = str(response_error.status)
                raise
            except asyncio.CancelledError:
                status = "cancelled"
                raise
            except Exception as exc:
                error = exc
                raise
            finally:
                duration = monotonic() - started
                try:
                    self.http_requests.labels(method, route, status).inc()
                    self.http_duration.labels(method, route).observe(duration)
                    log.info("HTTP request", exc_info=error, extra={"event": "http_request", "method": method,
                             "route": route, "status": status, "duration_ms": round(duration * 1000, 3)})
                finally:
                    correlation_id.reset(token)

        async def add_request_id(request, response):
            if request_id := request.get(REQUEST_ID):
                response.headers["X-Request-ID"] = request_id

        app.middlewares.insert(0, observe)
        app.on_response_prepare.append(add_request_id)

    def metrics_app(self):
        async def scrape(_request):
            return web.Response(body=generate_latest(self.registry), headers={
                "Content-Type": CONTENT_TYPE_LATEST, "Cache-Control": "no-store",
            })

        async def live(_request):
            return web.json_response({"live": True}, headers={"Cache-Control": "no-store"})

        async def ready(_request):
            state = self.health.snapshot()
            return web.json_response(state, status=200 if state["ready"] else 503,
                                     headers={"Cache-Control": "no-store"})

        app = web.Application()
        app.router.add_get("/metrics", scrape)
        app.router.add_get("/health/live", live)
        app.router.add_get("/health/ready", ready)
        return app

    @asynccontextmanager
    async def serve(self, port, *, host="127.0.0.1"):
        if port == 0:
            yield
            return
        runner = web.AppRunner(self.metrics_app(), access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, host, port).start()
            yield
        finally:
            await runner.cleanup()


class HealthCollector:
    def __init__(self, health):
        self.health = health

    def collect(self):
        state = self.health.snapshot()
        now = self.health.clock()
        yield GaugeMetricFamily("alttab_ready", "Application is ready.", value=int(state["ready"]))
        yield GaugeMetricFamily("alttab_db_up", "The database probe has a fresh successful result.",
                                value=int(state["database"]))
        up = GaugeMetricFamily("alttab_worker_up", "Worker is running and its heartbeat is fresh.", labels=["worker"])
        age = GaugeMetricFamily("alttab_worker_heartbeat_age_seconds", "Time since the last worker checkpoint.",
                                labels=["worker"])
        success = GaugeMetricFamily("alttab_worker_last_success_timestamp_seconds", "Unix time of last successful iteration.",
                                    labels=["worker"])
        failures = CounterMetricFamily("alttab_worker_failures", "Unsuccessful worker iterations and terminal failures.",
                                       labels=["worker"])
        streak = GaugeMetricFamily("alttab_worker_consecutive_failures", "Failures since the last successful iteration.",
                                   labels=["worker"])
        for name, worker in self.health.workers.items():
            up.add_metric([name], int(state["workers"][name]))
            if worker.heartbeat is not None:
                age.add_metric([name], now - worker.heartbeat)
            success.add_metric([name], worker.last_success)
            failures.add_metric([name], worker.failures)
            streak.add_metric([name], worker.consecutive_failures)
        yield up
        yield age
        yield success
        yield failures
        yield streak


class RuntimeCollector:
    def __init__(self, protection, db):
        self.protection = protection
        self.db = db

    def collect(self):
        runtime = self.protection.snapshot()
        pool = self.db.pool_snapshot()
        for state in ("active", "waiting", "peak_waiting"):
            metric = GaugeMetricFamily(f"alttab_admission_{state}", f"Admission lane {state} tasks.", labels=["lane"])
            for lane, values in runtime["lanes"].items():
                metric.add_metric([lane], values[state])
            yield metric
        rejected = CounterMetricFamily("alttab_admission_rejections", "Admission and overload outcomes.",
                                       labels=["source", "lane", "reason"])
        for key, value in runtime["rejected"].items():
            rejected.add_metric(key.split("/"), value)
        yield rejected
        yield GaugeMetricFamily("alttab_user_quota_entries", "User quota entries currently tracked.",
                                value=runtime["quota_entries"])
        for state in ("checked_in", "checked_out", "peak_checked_out"):
            yield GaugeMetricFamily(f"alttab_db_pool_{state}", f"Database pool {state} connections.", value=pool[state])
        yield CounterMetricFamily("alttab_db_pool_timeouts", "Database pool acquisition timeouts.",
                                  value=pool["timeouts"])
        yield GaugeMetricFamily("alttab_db_pool_capacity", "Maximum simultaneous application pool connections.",
                                value=self.db.pool_capacity)
        if "psn_worker_busy" in runtime:
            yield GaugeMetricFamily("alttab_psn_worker_busy", "Whether the PSN executor is reserved.",
                                    value=runtime["psn_worker_busy"])
            yield CounterMetricFamily("alttab_psn_operation_timeout", "PSN operation deadlines exceeded.",
                                      value=runtime["psn_operation_timeout_total"])
            yield GaugeMetricFamily("alttab_psn_worker_active_seconds", "Age of the active PSN worker reservation.",
                                    value=runtime["psn_worker_active_seconds"])
            yield GaugeMetricFamily("alttab_psn_worker_timeout_seconds", "Configured deadline for a PSN import.",
                                    value=self.protection.settings.psn_operation_timeout)
