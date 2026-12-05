from dataclasses import asdict

from sqlalchemy import func, select, tuple_
from sqlalchemy.dialects.postgresql import insert

from app.domain.errors import DomainError

from .models import GameAccount, GameStats, User

UNSPECIFIED = object()


def account_version(account):
    return (account.id, account.checked_at) if account is not None else None


async def writable_user(session, user_id):
    user = await session.get(User, user_id, with_for_update=True)
    if not user or user.banned or user.is_test:
        raise DomainError("Анкета недоступна.")
    return user


async def find_stats(session, user_id, platform, game_id):
    return await session.scalar(
        select(GameStats).join(GameStats.account).where(
            GameAccount.user_id == user_id, GameAccount.platform == platform, GameStats.game_id == game_id,
        )
    )


async def replace_account(session, user, platform, external_id, *, replace=False):
    account = user.game_account(platform)
    if account and (account.external_account_id != external_id or replace):
        user.accounts.remove(account)
        await session.flush()
        account = None
    if account is None:
        account = GameAccount(platform=platform, external_account_id=external_id, details={})
        user.accounts.append(account)
    return account


def save_stats(session, account, game_id, current=None):
    if current is not None and current.account is account:
        return current
    row = GameStats(account=account, game_id=game_id, details={})
    session.add(row)
    return row


async def upsert_titles(session, account, table, titles, *, keep_if_missing=()):
    if not titles:
        return
    await session.flush()
    query = insert(table)
    fields = {column.name: query.excluded[column.name] for column in table.columns if not column.primary_key}
    for name in keep_if_missing:
        fields[name] = func.coalesce(fields[name], table.c[name])
    await session.execute(query.on_conflict_do_update(
        index_elements=[table.c.account_id, table.c.title_id],
        set_=fields,
        where=tuple_(*(table.c[name] for name in fields)).is_distinct_from(tuple_(*fields.values())),
    ), [{"account_id": account.id, **asdict(title)} for title in titles])
