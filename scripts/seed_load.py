"""Create a reproducible synthetic AltTab dataset in a NEW isolated schema."""
import argparse
import asyncio
import json
import os
import random
import re
from datetime import datetime, timedelta

from sqlalchemy import DateTime, insert, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from app.domain.party_search import GAME_IDS
from app.persistence.database import Database
from app.persistence.models import (
    Block, Event, Game, GameAccount, GameStats, Match, PartyLobby, PartyMember, Reaction, User, UserGame, utcnow,
)

BASE = 810_000_000_000
MARKER = "alttab_load_manifest"
DATASETS = (1000, 10000, 50000, 100000)
SEEDED_TABLES = (User, UserGame, GameAccount, GameStats, Block, Reaction, Match, Event, PartyLobby, PartyMember)


class DatasetError(RuntimeError):
    """The selected schema is unavailable or has no completed seed."""


def database_url():
    if not (value := os.environ.get("PARTYUP_BENCH_DATABASE_URL")):
        raise SystemExit("Set PARTYUP_BENCH_DATABASE_URL to your local alttab_bench database")
    url = make_url(value)
    if (url.get_backend_name() != "postgresql" or url.database != "alttab_bench"
            or url.host not in {"127.0.0.1", "localhost", "::1"} or url.query):
        raise SystemExit("Use a dedicated local PostgreSQL database named alttab_bench, without URL query parameters")
    return url


def schema_name(value):
    if not re.fullmatch(r"partyup_load_[a-z0-9_]{1,40}", value):
        raise argparse.ArgumentTypeError("Schema must match partyup_load_[a-z0-9_]{1,40}")
    return value


def scoped_db(schema, *, settings=None):
    return Database(database_url().update_query_dict({"search_path": schema_name(schema)}), settings=settings)


async def manifest(db, schema):
    async with db.session() as session:
        active, marker = (await session.execute(
            text("SELECT current_schema(), to_regclass(:marker)"),
            {"marker": f"{schema}.{MARKER}"},
        )).one()
        if active != schema:
            raise DatasetError(
                f"Schema '{schema}' is missing or inaccessible in alttab_bench (active: {active or 'none'}). "
                f"Check PARTYUP_BENCH_DATABASE_URL and run python -m scripts.seed_load --schema {schema} "
                "with the required dataset size before running the load test."
            )
        if marker is None:
            raise DatasetError(
                f"Schema '{schema}' has no completed seed. Use a fresh schema name for seed_load, "
                "then pass the same name to load_backend."
            )
        result = await session.scalar(text(f"SELECT data FROM {MARKER}"))
        if not isinstance(result, dict):
            raise DatasetError(f"Schema '{schema}' has an invalid load manifest")
        return result


def user_row(tg, **extra):
    return dict(telegram_id=tg, username=f"player{tg}", name=f"Bench {tg}", age=25,
                bio="Синтетическая анкета AltTab", share_username=True, use_default_avatar=True,
                timezone="Europe/Moscow", active=True, banned=False, is_test=False, **extra)


async def seed(db, args):
    rng = random.Random(args.seed)
    now = getattr(args, "as_of", None) or utcnow().replace(microsecond=0)
    async with db.session() as s:
        catalog = list(await s.scalars(select(Game.app_id).order_by(Game.app_id)))
    popular = [g for g in GAME_IDS if g in catalog]
    if not popular:
        raise RuntimeError("Missing supported games")
    all_ids = []
    library_count = stats_count = account_count = 0
    for offset in range(0, args.users, args.batch):
        size = min(args.batch, args.users - offset)
        rows = []
        for i in range(offset, offset + size):
            tg = BASE + i
            row = user_row(tg)
            row.update(age=rng.randint(18, 45), gender=rng.choice(["male", "female", "other"]),
                       language=rng.choices(["ru", "en"], [90, 10])[0],
                       timezone=rng.choice(["Europe/Moscow", "Asia/Novosibirsk", "Europe/Berlin"]),
                       start_hour=rng.randint(16, 20), end_hour=rng.randint(21, 24),
                       last_active=now - timedelta(hours=min(24 * 45, int(rng.expovariate(1 / 150)))),
                       consent_at=now - timedelta(days=60),
                       notify_new_profiles=i % 41 == 0,
                       active=rng.random() >= .08)
            # Keep the first pool of users active, compatible and as load actors.
            if i < args.actors:
                row.update(age=25, language="ru", active=True, last_active=now)
            rows.append(row)
        async with db.session.begin() as s:
            pairs = (await s.execute(insert(User).returning(User.id, User.telegram_id), rows)).all()
            ids = [uid for uid, _ in sorted(pairs, key=lambda x: x[1])]
            all_ids.extend(ids)
            libraries, accounts = [], []
            for uid in ids:
                linked = rng.random() < .75
                choices = set(rng.sample(popular, min(3, len(popular))))
                if len(choices) > args.games:
                    choices = set(rng.sample(sorted(choices), args.games))
                library_size = round(args.games * rng.lognormvariate(0, .8)) if linked else rng.randint(1, 8)
                needed = max(0, min(max(args.games * 4, 3), library_size, len(catalog)) - len(choices))
                # Sample a little extra; the initial popular set is at most three games.
                extra = [g for g in rng.sample(catalog, min(len(catalog), needed + len(choices))) if g not in choices]
                choices.update(extra[:needed])
                games = sorted(choices)
                # Ensure at least one selected title and preserve competitive games in library.
                selected = set(rng.sample(games, min(5, len(games))))
                for g in games:
                    if not linked and g not in selected:
                        continue
                    minutes = int(min(15000, rng.lognormvariate(4.5, 1.65)) * 60) if linked else 0
                    recent = min(minutes, rng.randint(0, 1800)) if linked and rng.random() < .45 else 0
                    libraries.append(dict(user_id=uid, app_id=g, selected=g in selected, imported=linked,
                                          minutes=minutes, recent_minutes=recent))
                if linked:
                    accounts.append(dict(user_id=uid, platform="steam", external_account_id=str(76561197960265728+uid),
                                         checked_at=now, status="linked"))
                if 730 in games and rng.random() < .65:
                    accounts.append(dict(user_id=uid, platform="faceit", external_account_id=f"bench-faceit-{uid}",
                                         display_name=f"Bench{uid}", checked_at=now, status="linked"))
                if 4294967298 in games and rng.random() < .65:
                    accounts.append(dict(user_id=uid, platform="riot", external_account_id=f"bench-riot-{uid}",
                                         display_name=f"Bench{uid}#TEST", checked_at=now, status="linked"))
            if libraries:
                await s.execute(insert(UserGame), libraries)
            library_count += len(libraries)
            if accounts:
                linked_rows = (await s.execute(insert(GameAccount).returning(
                    GameAccount.id, GameAccount.platform, sort_by_parameter_order=True), accounts)).all()
                stats = []
                for aid, platform in linked_rows:
                    if platform == "faceit":
                        stats.append(dict(account_id=aid, game_id=730, rank=f"FACEIT {rng.randint(1,10)}",
                                          source="faceit", scope="lifetime", matches_count=rng.randint(10,3000)))
                    elif platform == "riot":
                        stats.append(dict(account_id=aid, game_id=4294967298,
                                          rank=f"{rng.choice(['Silver','Gold','Platinum','Diamond'])} {rng.randint(1,3)}",
                                          source="henrikdev", scope="ranked", matches_count=rng.randint(10,3000)))
                if stats:
                    await s.execute(insert(GameStats), stats)
                stats_count += len(stats)
                account_count += len(accounts)
        print(f"Profiles: {offset+size}/{args.users}", flush=True)
    # Historical background actions; reciprocal likes always have one match.
    background = all_ids[args.actors:]
    if args.reactions and len(background) >= 2:
        for offset in range(0, len(background), args.batch):
            reactions, matches, events = [], [], []
            for uid in background[offset:offset+args.batch]:
                activity = min(100, int(args.reactions * rng.lognormvariate(-.25, .7)))
                for other in rng.sample(background, min(activity, len(background))):
                    if uid >= other:
                        continue
                    mutual = rng.random() < .15
                    kind = "like" if mutual or rng.random() < .35 else "skip"
                    stamp = now - timedelta(days=rng.randint(1, 25))
                    reactions.append(dict(actor_id=uid,target_id=other,kind=kind,created_at=stamp))
                    events.append(dict(actor_id=uid,target_id=other,kind=kind,created_at=stamp))
                    if mutual:
                        reactions.append(dict(actor_id=other,target_id=uid,kind="like",created_at=stamp))
                        events.append(dict(actor_id=other,target_id=uid,kind="like",created_at=stamp))
                        matches.append(dict(low_id=uid,high_id=other,created_at=stamp))
            async with db.session.begin() as s:
                for model, records in [(Reaction,reactions),(Match,matches),(Event,events)]:
                    if records:
                        await s.execute(insert(model), records)
    if args.reactions and background:
        async with db.session.begin() as s:
            reactions, matches, events = [], [], []
            for uid in all_ids[:args.actors]:
                for peer in rng.sample(background, min(5, len(background))):
                    stamp = now - timedelta(days=2)
                    mutual = rng.random() < .5
                    reactions.append(dict(actor_id=uid,target_id=peer,kind="like",created_at=stamp))
                    events.append(dict(actor_id=uid,target_id=peer,kind="like",created_at=stamp))
                    if mutual:
                        reactions.append(dict(actor_id=peer,target_id=uid,kind="like",created_at=stamp))
                        events.append(dict(actor_id=peer,target_id=uid,kind="like",created_at=stamp))
                        matches.append(dict(low_id=min(uid,peer),high_id=max(uid,peer),created_at=stamp))
            for model, records in [(Reaction,reactions),(Match,matches),(Event,events)]:
                if records:
                    await s.execute(insert(model), records)
    lobby_count = 0
    if args.lobbies:
        async with db.session() as s:
            eligible = list(await s.scalars(select(User.id).where(
                User.telegram_id >= BASE + args.actors, User.telegram_id < BASE + args.users, User.active.is_(True),
            ).order_by(User.id)))
        rng.shuffle(eligible)
        if len(eligible) < 2 * args.lobbies:
            raise ValueError("Not enough active synthetic users for requested lobbies")
        # Reserve two distinct registered players per lobby; some lobbies are solo groups.
        for offset in range(0, args.lobbies, args.batch):
            size = min(args.batch,args.lobbies-offset)
            lobby_rows, member_groups = [], []
            for i in range(offset, offset+size):
                leader, peer = eligible[2*i:2*i+2]
                capacity = rng.randint(2,5)
                group = [(leader,1)]
                if capacity > 2 and rng.random() < .65:
                    group.append((peer,rng.randint(1,capacity-2)))
                lobby_rows.append(dict(leader_id=leader,game_id=rng.choices(
                    popular, weights=[1 / (1 + p / 4) for p in range(len(popular))])[0], capacity=capacity,
                    description="Synthetic open lobby", expires_at=now+timedelta(minutes=rng.randint(10, 60))))
                member_groups.append(group)
            async with db.session.begin() as s:
                ids = list(await s.scalars(insert(PartyLobby).returning(PartyLobby.id, sort_by_parameter_order=True),lobby_rows))
                await s.execute(insert(PartyMember), [dict(user_id=uid,lobby_id=lid,seats=seats,joined_at=now)
                                                       for lid,group in zip(ids,member_groups) for uid,seats in group])
            lobby_count += size
    blocks_per_user = getattr(args, "blocks_per_user", 0)
    block_count = 0
    for offset in range(0, len(all_ids), args.batch):
        blocks = []
        for uid in all_ids[offset:offset+args.batch]:
            count = min(100, int(blocks_per_user * rng.lognormvariate(-.45, .95))) if blocks_per_user else 0
            peers = [other for other in rng.sample(background, min(count + 1, len(background))) if other != uid] if count else []
            blocks.extend(dict(actor_id=uid, target_id=other) for other in peers[:count])
        if blocks:
            async with db.session.begin() as s:
                await s.execute(insert(Block), blocks)
            block_count += len(blocks)
    data = dict(users=args.users, actors=args.actors, games=args.games, library_rows=library_count,
                accounts=account_count, stats=stats_count, lobbies=lobby_count, seed=args.seed,
                blocks=block_count, blocks_per_user=blocks_per_user, reactions=args.reactions, batch=args.batch,
                as_of=now.isoformat(), owner=getattr(args, "owner", None))
    async with db.engine.begin() as c:
        await c.execute(text(f"CREATE TABLE {MARKER} (data jsonb NOT NULL)"))
        await c.execute(text(f"INSERT INTO {MARKER} VALUES (CAST(:data AS jsonb))"), {"data":json.dumps(data)})
        await c.execute(text("ANALYZE"))
    return data


async def clone_seed(db, args):
    source, source_owner = args.snapshot
    source = schema_name(source)
    origin = scoped_db(source)
    try:
        data = await manifest(origin, source)
    finally:
        await origin.engine.dispose()
    if data.get("owner") != source_owner or not source_owner or source == args.schema:
        raise DatasetError("Benchmark snapshot has no matching ownership token")
    now = args.as_of or utcnow().replace(microsecond=0)
    delta = now - datetime.fromisoformat(data["as_of"])
    copied = {**data, "owner": args.owner, "as_of": now.isoformat()}
    async with db.engine.begin() as conn:
        for model in SEEDED_TABLES:
            table = model.__table__
            names = [f'"{column.name}"' for column in table.columns]
            selected = [f"{name} + CAST(:delta AS interval)" if isinstance(column.type, DateTime) else name
                        for column, name in zip(table.columns, names)]
            target = f'"{args.schema}"."{table.name}"'
            await conn.execute(text(f"INSERT INTO {target} ({', '.join(names)}) SELECT {', '.join(selected)} "
                                    f'FROM "{source}"."{table.name}"'), {"delta": delta})
            if "id" in table.c and table.c.id.autoincrement is not False and table.c.id.primary_key:
                await conn.execute(text(f"SELECT setval(pg_get_serial_sequence(:target, 'id'), COALESCE(max(id), 1), "
                                        f"max(id) IS NOT NULL) FROM {target}"), {"target": target})
            await conn.execute(text(f"ANALYZE {target}"))
        await conn.execute(text(f"CREATE TABLE {MARKER} (data jsonb NOT NULL)"))
        await conn.execute(text(f"INSERT INTO {MARKER} VALUES (CAST(:data AS jsonb))"), {"data": json.dumps(copied)})
    return copied


async def create_dataset(args):
    root = Database(database_url())
    db = scoped_db(args.schema)
    created = False
    try:
        async with root.engine.begin() as c:
            await c.execute(CreateSchema(args.schema))
        created = True
        await db.initialize()
        data = await clone_seed(db, args) if getattr(args, "snapshot", None) else await seed(db, args)
        return data
    except BaseException:
        if created:
            await db.engine.dispose()
            async with root.engine.begin() as c:
                await c.execute(DropSchema(args.schema,cascade=True))
        raise
    finally:
        await db.engine.dispose()
        await root.engine.dispose()


async def cleanup_dataset(schema, owner):
    if not owner:
        raise DatasetError("Cleanup requires the benchmark run's ownership token")
    schema = schema_name(schema)
    db = scoped_db(schema)
    try:
        async with db.engine.begin() as conn:
            active, marker = (await conn.execute(text("SELECT current_schema(), to_regclass(:marker)"),
                                                 {"marker": f"{schema}.{MARKER}"})).one()
            if active != schema or marker is None:
                raise DatasetError("Refusing cleanup of a schema without its benchmark manifest")
            data = await conn.scalar(text(f"SELECT data FROM {MARKER} FOR UPDATE"))
            if not isinstance(data, dict) or data.get("owner") != owner:
                raise DatasetError("Refusing cleanup of a schema owned by another run")
            await conn.execute(DropSchema(schema, cascade=True))
    finally:
        await db.engine.dispose()


def as_of(value):
    try:
        return datetime.fromisoformat(value).replace(microsecond=0, tzinfo=None)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use a UTC ISO date/time") from exc


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--schema",type=schema_name,required=True)
    p.add_argument("--users",type=int,default=1000)
    p.add_argument("--actors",type=int,default=64)
    p.add_argument("--games",type=int,default=30)
    p.add_argument("--lobbies",type=int,default=100)
    p.add_argument("--reactions",type=int,default=10)
    p.add_argument("--blocks-per-user",type=int,default=10)
    p.add_argument("--batch",type=int,default=500)
    p.add_argument("--seed",type=int,default=42)
    p.add_argument("--as-of",type=as_of)
    a=p.parse_args()
    if not (10<=a.users<=100000 and 1<=a.actors<a.users and 1<=a.games<=500 and 0<=a.reactions<=100
            and 0<=a.blocks_per_user<=100 and 1<=a.batch<=1000 and 0<=a.lobbies<=(a.users-a.actors)*.4):
        p.error("Invalid dataset size; leave enough users for lobby members")
    print(json.dumps({"schema": a.schema, **asyncio.run(create_dataset(a))}, indent=2))
