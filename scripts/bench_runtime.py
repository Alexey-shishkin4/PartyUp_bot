"""Backend child for load_backend. All external transports are local fakes."""

import argparse
import asyncio
import cProfile
import hashlib
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from threading import Thread
from time import perf_counter

from aiogram.client.session.base import BaseSession
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.methods import GetMe, GetUpdates, SendMessage, SendPhoto
from aiogram.types import Message, Update, User
from aiohttp import web
from prometheus_client import Gauge

from app.config import Settings
from app.domain.errors import DomainError
from app.domain.fortnite import EpicAccount, FortniteSnapshot, Playtime
from app.miniapp import create_web_app
from app.overload import OverloadProtection, ProviderTimeout
from app.persistence.models import utcnow
from app.provider_telemetry import observe_request, provider_metrics
from app.services.application import Services
from app.shutdown import ShutdownBudget
from app.telegram.dispatcher import build_bot
from app.telegram.polling import run_polling
from app.telegram.telemetry import update_outcome
from app.telemetry import Telemetry
from scripts.load_backend import REQUEST_METRICS, RequestMetrics, instrument_database, process_resources
from scripts.bench_prometheus import MARKER
from scripts.bench_explain import ExplainCapture
from scripts.seed_load import manifest, schema_name, scoped_db

class BenchSettings(Settings):
    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings):
        return (init_settings,)


class MockTelegram(BaseSession):
    def __init__(self):
        super().__init__()
        self.updates = asyncio.Queue(maxsize=1024)
        self.results = {}
        self.first_poll = True

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetMe):
            return User(id=bot.id, is_bot=True, first_name="Bench", username="alttab_bench_bot")
        if isinstance(method, GetUpdates):
            if self.first_poll:
                self.first_poll = False
                if self.updates.empty():
                    return []
            try:
                updates = [await asyncio.wait_for(self.updates.get(), method.timeout or 1)]
            except TimeoutError:
                return []
            while len(updates) < 100 and not self.updates.empty():
                updates.append(self.updates.get_nowait())
            return updates
        if isinstance(method, (SendMessage, SendPhoto)):
            return Message.model_validate({
                "message_id": 1, "date": utcnow(), "chat": {"id": method.chat_id, "type": "private"},
            })
        return True

    async def stream_content(self, url, **kwargs):
        raise AssertionError("Benchmark cannot download Telegram media")
        yield b""

    async def inject(self, update):
        if self.updates.full() or update.update_id in self.results:
            return "mock_queue_full"
        result = asyncio.get_running_loop().create_future()
        self.results[update.update_id] = result
        self.updates.put_nowait(update)
        try:
            return await result
        finally:
            self.results.pop(update.update_id, None)


@web.middleware
async def response_metrics(request, handler):
    metrics = RequestMetrics()
    marker = REQUEST_METRICS.set(metrics)
    start = perf_counter()
    try:
        try:
            response = await handler(request)
        except web.HTTPException as response:
            metrics.handler_ms = (perf_counter() - start) * 1000
            response.headers["X-Bench-Metrics"] = json.dumps(asdict(metrics))
            raise
        metrics.handler_ms = (perf_counter() - start) * 1000
        response.headers["X-Bench-Metrics"] = json.dumps(asdict(metrics))
        return response
    finally:
        REQUEST_METRICS.reset(marker)


async def serve(args):
    settings = BenchSettings(bot_token=os.environ["ALTTAB_BENCH_TOKEN"], metrics_port=args.metrics_port,
                             miniapp_port=args.port)
    db = scoped_db(args.schema, settings=settings)
    try:
        await manifest(db, args.schema)
        return await run_backend(args, settings, db)
    finally:
        await db.engine.dispose()


async def run_backend(args, settings, db):
    telemetry = Telemetry()
    Gauge(MARKER, "Identifies this disposable benchmark backend.", ["phase"], registry=telemetry.registry).labels(args.schema).set(1)
    protection = OverloadProtection(settings, telemetry=telemetry)
    telemetry.bind_runtime(protection, db)
    active = None if args.no_admission else protection
    services = Services(db, protection=active)
    explain = ExplainCapture() if args.explain else None
    instrument_database(db.engine.sync_engine, explain)
    marker = provider_metrics.set(telemetry.providers)
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()

    def wait_for_parent():
        sys.stdin.buffer.read(1)
        loop.call_soon_threadsafe(stopped.set)

    async def mock_fortnite(identity, *, account_id=None):
        with observe_request("fortnite-api.com", "stats", log_success=False) as observation:
            await asyncio.sleep(args.provider_delay)
            if args.provider_fault != "none":
                if (metrics := REQUEST_METRICS.get()) is not None:
                    metrics.injected_fault = args.provider_fault
            if args.provider_fault == "429":
                observation.status = 429
                observation.retry_after = 1
                raise DomainError("Профиль Epic не найден или сервис временно недоступен. Проверь ник и попробуй позже.")
            if args.provider_fault == "timeout":
                observation.outcome = "timeout"
                raise ProviderTimeout("Benchmark provider deadline expired")
            observation.status = 200
        identifier = account_id or hashlib.sha256(identity.encode()).hexdigest()[:32]
        return FortniteSnapshot(EpicAccount(identifier, identity), utcnow(),
                                Playtime(6000, {}, "fortnite-api.com"))

    bot, dispatcher = build_bot(services, settings, None, mock_fortnite, telemetry=telemetry)
    fake = MockTelegram()
    for middleware in bot.session.middleware:
        fake.middleware.register(middleware)
    await bot.session.close()
    bot.session = fake

    async def capture_result(handler, event, data):
        outcome = "error"
        try:
            result = await handler(event, data)
            outcome = "ignored" if result is UNHANDLED else update_outcome.get()
            return result
        finally:
            recorded = fake.results.get(event.update_id)
            if recorded is not None and not recorded.done():
                recorded.set_result(outcome)

    middleware = dispatcher.update.outer_middleware
    registered = list(middleware)
    for item in registered:
        middleware.unregister(item)
    for item in [capture_result, *registered]:
        middleware.register(item)

    async def status(request):
        health = telemetry.health.snapshot()
        return web.json_response({
            "health": health, "pool": db.pool_snapshot(), "runtime": protection.snapshot() if active else None,
            "process": process_resources(), "pid": os.getpid(),
            "settings": {name: value for name, value in settings.model_dump(mode="json").items()
                         if name.startswith(("postgres_pool_", "postgres_connect_", "admission_", "user_quota_",
                                             "ingress_", "background_"))
                         or name in {"postgres_max_overflow", "telegram_update_concurrency", "telegram_feedback"}},
        }, status=200 if health["ready"] else 503)

    async def telegram(request):
        update = Update.model_validate(await request.json(), context={"bot": bot})
        outcome = await fake.inject(update)
        status = {"handled": 200, "rejected": 503, "mock_queue_full": 503}.get(outcome, 500)
        headers = {"X-AltTab-Reason": "telegram_admission", "X-AltTab-Outcome": "rejected"} if outcome == "rejected" else {}
        if outcome == "mock_queue_full":
            headers["X-AltTab-Reason"] = outcome
        return web.json_response({"outcome": outcome}, status=status, headers=headers)

    app = create_web_app(services, bot, accounts=dispatcher["registration_accounts"], telemetry=telemetry)
    app.middlewares.insert(0, response_metrics)
    app.router.add_get("/__bench/status", status)
    app.router.add_post("/__bench/telegram", telegram)
    runner = web.AppRunner(app, access_log=None, handler_cancellation=True)
    shutdown = ShutdownBudget()
    profiler = cProfile.Profile() if args.profile else None
    Thread(target=wait_for_parent, daemon=True).start()
    try:
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", args.port).start()
        async with telemetry.serve(args.metrics_port):
            async with asyncio.TaskGroup() as group:
                polling = group.create_task(run_polling(
                    bot, dispatcher, settings, services.discovery, health=telemetry.health,
                    shutdown=shutdown, party=services.party, protection=active,
                ))
                if profiler:
                    profiler.enable()
                try:
                    await stopped.wait()
                finally:
                    if profiler:
                        profiler.disable()
                    polling.cancel()
    finally:
        await runner.cleanup()
        await bot.session.close()
        provider_metrics.reset(marker)
        if profiler:
            profiler.dump_stats(args.profile)
    if shutdown.unfinished_workers:
        raise RuntimeError(f"Unfinished benchmark workers: {shutdown.unfinished_workers}")
    if explain:
        await explain.save(db, args.explain)
    print("Benchmark workers drained", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schema", required=True, type=schema_name)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--metrics-port", required=True, type=int)
    parser.add_argument("--provider-delay", required=True, type=float)
    parser.add_argument("--provider-fault", choices=("none", "timeout", "429"), default="none")
    parser.add_argument("--no-admission", action="store_true")
    parser.add_argument("--profile")
    parser.add_argument("--explain", type=Path)
    asyncio.run(serve(parser.parse_args()))
