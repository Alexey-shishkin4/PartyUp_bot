"""Private QA. No production reactions, candidates or notification destinations."""
import asyncio
import json
import secrets
import sqlite3
import sys
import zlib
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select

from app.config import ROOT
from app.domain.games import VALORANT_GAME_ID
from app.domain.registration_games import CONSOLE_GAME_ID_BASE
from app.persistence.models import GameAccount, GameStats
from app.services.ml_profiles import ml_game_id, ml_profile

DATA = ROOT / "backend_data"
SOURCE = DATA / "partyup_3000_backend.csv"
MODES = {"games": "Только игры", "dual": "Игры + био", "catboost": "CatBoost"}


def catalog_stamp():
    stat = SOURCE.stat()
    return stat.st_mtime_ns, stat.st_size


class WorkerClient:
    def __init__(self, executable):
        self.python = executable or sys.executable
        self.lock = asyncio.Lock()
        self.process = None

    async def close(self):
        process, self.process = self.process, None
        if process and process.returncode is None:
            process.kill()
            await process.wait()

    async def calculate(self, viewer, filters, blocked):
        async with self.lock:
            try:
                async with asyncio.timeout(240):
                    if not self.process or self.process.returncode is not None:
                        self.process = await asyncio.create_subprocess_exec(
                            self.python, "-m", "recommendation.qa_worker", cwd=ROOT,
                            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.DEVNULL, limit=64 * 1024 * 1024,
                        )
                    payload = dict(viewer=viewer, filters=filters, blocked=list(blocked))
                    self.process.stdin.write(json.dumps(payload, allow_nan=False).encode() + b"\n")
                    await self.process.stdin.drain()
                    line = await self.process.stdout.readline()
                    response = await asyncio.to_thread(json.loads, line)
                    if "error" in response:
                        raise ValueError("ML calculation failed")
                    return response
            except (Exception, asyncio.CancelledError):
                await self.close()
                raise


class History:
    def __init__(self, path: Path = DATA / "ml_qa.sqlite3"):
        self.path = path

    def blocked(self, owner):
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, owner INTEGER, model TEXT, catalog TEXT,
                    snapshot BLOB, created TEXT DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS events (
                    token TEXT PRIMARY KEY, run TEXT, owner INTEGER, peer INTEGER,
                    mode TEXT, position INTEGER, reaction TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS qa_blocks ON events(owner, reaction);
            """)
            return {row[0] for row in db.execute(
                "SELECT peer FROM events WHERE owner=? AND reaction='block'", (owner,))}

    def save(self, run_id, viewer, filters, result):
        snapshot = zlib.compress(json.dumps([viewer, filters, result], ensure_ascii=False,
                                            allow_nan=False).encode(), 1)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO runs(id,owner,model,catalog,snapshot) VALUES(?,?,?,?,?)",
                       (run_id, viewer["user_id"], result["version"], result["catalog"], snapshot))

    def record(self, token, run, owner, peer, mode, position, reaction):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR IGNORE INTO events(token,run,owner,peer,mode,position,reaction) "
                       "VALUES(?,?,?,?,?,?,?)", (token, run, owner, peer, mode, position, reaction))


@dataclass
class Run:
    data: dict
    stamp: tuple
    id: str = field(default_factory=lambda: secrets.token_hex(8))
    queues: dict = field(default_factory=dict)
    ranks: dict = field(default_factory=dict)

    def __post_init__(self):
        for mode, result in self.data["results"].items():
            queue = list(result["recommendations"])
            for channel in ("tail_bio", "tail_games"):
                for peer in result[channel]:
                    queue.append(dict(user_id=peer, channel=channel, position=len(queue) + 1))
            self.queues[mode] = queue
        self.ranks = {item["user_id"]: item for item in self.data["results"]["catboost"]["recommendations"]}

    def current(self, mode, cursor, blocked, filters):
        queue = self.queues[mode]
        while cursor < len(queue):
            item = queue[cursor]
            peer = item["user_id"]
            card = self.data["cards"].get(str(peer))
            if (card and peer not in blocked and filters["age_min"] <= card["age"] <= filters["age_max"]
                    and filters["looking_for"] in ("any", card["gender"])):
                return cursor, item, card
            cursor += 1
        return cursor, None, None


@dataclass
class Session:
    owner: int
    run: Run | None = None
    mode: str = "games"
    cursors: dict = field(default_factory=lambda: dict.fromkeys(MODES, 0))
    token: str = field(default_factory=lambda: secrets.token_hex(8))
    diagnostics: bool = True
    bio: str | None = None
    games: list | None = None
    manual: list = field(default_factory=list)
    shown: int | None = None


def describe(run, mode, item, card, diagnostics, features=False):
    peer = item["user_id"]
    gender = {"male": "М", "female": "Ж"}.get(card["gender"], "—")
    lines = [f"🧪 QA · {MODES[mode]} · {item['position']}/{len(run.queues[mode])}",
             f"Анкета №{-peer} · {gender}, {card['age']}", card["bio"] or "Без описания"]
    lines.extend(f"• {str(name)[:65]} · {hours:g} ч" for _, name, hours in card["games"])
    if diagnostics or features:
        lines.append(diagnostic_report(run, item, card, features))
    return "\n".join(lines)


def diagnostic_report(run, item, card, features=False):
    peer = item["user_id"]
    lines = []
    lines.append(f"Прогон {run.id} · {run.data['version']}")
    channel = item["channel"]
    if channel.startswith("tail_"):
        lines.append("Продолжение по био" if channel == "tail_bio" else "Продолжение по играм")
        lines.append("В продолжении нет оценки и признаков.")
    else:
        lines.append("Канал · " + ("Игры" if channel == "games" else "Био"))
        score = item["score"]
        if score is not None:
            lines.append(f"Оценка · {score:.5f}")
        ranked = run.ranks.get(peer)
        if ranked:
            lines.append(f"Dual → CatBoost · {ranked['retrieval_position']} → {ranked['position']}"
                         f" · оценка модели {ranked['score']:.5f}")
        visible = {key for key, _, _ in card["games"]}
        names = [str(g["name"])[:50] for g in item["common_games"] if str(g["game_id"]) in visible]
        lines.append("Общие из показанных · " + (", ".join(names) or "нет"))
        if features:
            for key, value in item["features"].items():
                lines.append(key + " = " + ("—" if value is None else f"{value:.5g}"))
    return "\n".join(lines)


def parse_games(text, catalog):
    if text == "-":
        return [], []
    names = {game.name.casefold(): game.app_id for game in catalog}
    games, manual, seen = [], [], set()
    for entry in text.split(","):
        label, separator, hours = entry.strip().partition("=")
        label = label.strip()
        app_id = int(label) if label.isascii() and label.isdecimal() else names.get(label.casefold())
        if not app_id or not 0 < app_id <= VALORANT_GAME_ID or app_id in seen or len(seen) >= 30:
            raise ValueError
        seen.add(app_id)
        key = ml_game_id(app_id)
        if separator:
            amount = float(hours)
            if not 0 < amount <= 1_000_000:
                raise ValueError
            games.append(dict(game_id=key, hours=amount))
        else:
            manual.append(key)
    return games, manual


async def viewer_data(services, user, session):
    async with services.db.session() as db:
        stats = list(await db.scalars(select(GameStats).join(GameAccount).where(GameAccount.user_id == user.id)))
    viewer = ml_profile(user, stats)
    # Console placeholders use synthetic negative IDs outside the ML catalog.
    excluded = {ml_game_id(g.app_id) for g in user.games if g.app_id <= -CONSOLE_GAME_ID_BASE}
    viewer["games"] = [g for g in viewer["games"] if g["game_id"] not in excluded]
    viewer["manual"] = [key for key in viewer["manual"] if key not in excluded]
    if session.bio is not None:
        viewer["bio"] = session.bio
    if session.games is not None:
        viewer.update(games=session.games, manual=session.manual)
    return viewer


def preferences(user):
    return dict(age_min=max(user.age_min, 18), age_max=user.age_max, looking_for=user.looking_for)


async def build_run(services, worker, history, user, session):
    stamp = catalog_stamp()
    filters = preferences(user)
    viewer = await viewer_data(services, user, session)
    blocked = await asyncio.to_thread(history.blocked, user.id)
    data = await worker.calculate(viewer, filters, blocked)
    run = Run(data, stamp)
    await asyncio.to_thread(history.save, run.id, viewer, filters, data)
    return run
