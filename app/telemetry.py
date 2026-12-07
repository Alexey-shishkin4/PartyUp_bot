"""Structured logs, ingress metrics and the private Prometheus listener."""

import asyncio
import json
import logging
import re
import sys
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from time import monotonic
from uuid import uuid4

from aiohttp import web
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from pydantic import SecretStr

log = logging.getLogger("app.telemetry")
correlation_id = ContextVar("correlation_id", default=None)
REQUEST_ID = getattr(web, "RequestKey", str)("correlation_id")
HTTP_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
BUCKETS = (.001, .005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10, 20, 45, 90, 120)
URL = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s<>\"']+", re.I)
CREDENTIAL = re.compile(
    r"\b(?:authorization|cookie|set-cookie|init[_-]?data|(?:[\w-]+[_-])?(?:token|api[_-]?key|password|secret)|npsso)"
    r"[\"']?\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|(?:bearer|basic|tma)\s+[^\s,;]+|[^\s,;]+)", re.I,
)
LOG_FIELDS = ("event", "method", "route", "status", "update_type", "outcome", "duration_ms", "error_type",
              "runtime", "pool")


class JSONFormatter(logging.Formatter):
    def __init__(self, secrets=()):
        super().__init__()
        self.secrets = sorted({secret for secret in secrets if secret}, key=len, reverse=True)

    def format(self, record):
        own = record.name.startswith("app.")
        message = record.getMessage() if own else "Library log"
        for secret in self.secrets:
            message = message.replace(secret, "[redacted]")
        event = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": CREDENTIAL.sub("[redacted]", URL.sub("[url]", message)),
            "correlation_id": correlation_id.get(),
        }
        if own:
            event.update((name, getattr(record, name)) for name in LOG_FIELDS if hasattr(record, name))
        if record.exc_info and record.exc_info[0]:
            event["error_type"] = record.exc_info[0].__name__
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

    def bind_runtime(self, protection, db):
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
            status, error_type = "500", None
            try:
                response = await handler(request)
                status = str(response.status)
                return response
            except web.HTTPException as error:
                status = str(error.status)
                raise
            except asyncio.CancelledError:
                status = "cancelled"
                raise
            except Exception as error:
                error_type = type(error).__name__
                raise
            finally:
                duration = monotonic() - started
                try:
                    self.http_requests.labels(method, route, status).inc()
                    self.http_duration.labels(method, route).observe(duration)
                    log.info("HTTP request", extra={"event": "http_request", "method": method, "route": route,
                                                      "status": status, "duration_ms": round(duration * 1000, 3),
                                                      "error_type": error_type})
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

        app = web.Application()
        app.router.add_get("/metrics", scrape)
        return app

    @asynccontextmanager
    async def serve(self, port):
        if port == 0:
            yield
            return
        runner = web.AppRunner(self.metrics_app(), access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", port).start()
            yield
        finally:
            await runner.cleanup()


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
        if "psn_worker_busy" in runtime:
            yield GaugeMetricFamily("alttab_psn_worker_busy", "Whether the PSN executor is reserved.",
                                    value=runtime["psn_worker_busy"])
            yield CounterMetricFamily("alttab_psn_operation_timeout", "PSN operation deadlines exceeded.",
                                      value=runtime["psn_operation_timeout_total"])
            yield GaugeMetricFamily("alttab_psn_worker_active_seconds", "Age of the active PSN worker reservation.",
                                    value=runtime["psn_worker_active_seconds"])
