"""SQL execution and transaction metrics scoped to the application's engine."""

import asyncio
import re
from functools import partial, wraps
from time import monotonic

from prometheus_client import Counter, Histogram
from sqlalchemy import event

SQL_VERB = re.compile(r"\s*(select|insert|update|delete|create|alter|drop|truncate|show|set|savepoint|release|rollback)\b",
                      re.IGNORECASE | re.ASCII)
SQLSTATE_REASONS = {
    "40001": "serialization_failure", "40P01": "deadlock", "55P03": "lock_unavailable", "57014": "query_cancelled",
}
RETRY_REASONS = {"40001": "serialization_failure", "40P01": "deadlock"}


def db_error_reason(error, *, disconnected=False):
    if isinstance(error, asyncio.CancelledError):
        return "cancelled"
    if isinstance(error, TimeoutError):
        return "timeout"
    original = getattr(error, "orig", error)
    code = getattr(original, "sqlstate", None) or ""
    if disconnected or getattr(error, "connection_invalidated", False) or code.startswith("08"):
        return "connection_error"
    if code in SQLSTATE_REASONS:
        return SQLSTATE_REASONS[code]
    if code.startswith("23"):
        return "integrity_error"
    if code.startswith("42"):
        return "statement_error"
    return "error"


def sql_operation(context, statement):
    compiled = context.compiled
    if compiled is not None:
        for operation in ("select", "insert", "update", "delete"):
            if getattr(compiled.statement, f"is_{operation}", False):
                return operation
    match = SQL_VERB.match(statement)
    return match[1].lower() if match else "other"


class DatabaseTelemetry:
    def __init__(self, registry, buckets):
        query = ("operation", "mode", "outcome")
        transaction = ("operation", "outcome")
        self.queries = Counter("alttab_db_queries_total", "Completed cursor executions.", query, registry=registry)
        self.query_duration = Histogram("alttab_db_query_duration_seconds", "Cursor execution duration.", query,
                                        buckets=buckets, registry=registry)
        self.transactions = Counter("alttab_db_transactions_total", "Finished root transactions.", transaction,
                                    registry=registry)
        self.transaction_duration = Histogram("alttab_db_transaction_duration_seconds", "Root transaction duration.",
                                              transaction, buckets=buckets, registry=registry)
        self.retries = Counter("alttab_db_transaction_retries_total", "Retry attempts and terminal outcomes.",
                               ("reason", "outcome"), registry=registry)

    def finish_query(self, context, outcome):
        if context is not None and (query := context.__dict__.pop("_alttab_query", None)) is not None:
            operation, mode, started = query
            self.queries.labels(operation, mode, outcome).inc()
            self.query_duration.labels(operation, mode, outcome).observe(monotonic() - started)

    def finish_transaction(self, operation, outcome, started):
        self.transactions.labels(operation, outcome).inc()
        self.transaction_duration.labels(operation, outcome).observe(monotonic() - started)

    def attach(self, engine):
        def before_query(_connection, _cursor, statement, _params, context, executemany):
            context._alttab_query = (sql_operation(context, statement), "batch" if executemany else "single", monotonic())

        def after_query(_connection, _cursor, _statement, _params, context, _executemany):
            self.finish_query(context, "ok")

        def on_error(exception):
            self.finish_query(exception.execution_context,
                              db_error_reason(exception.original_exception, disconnected=exception.is_disconnect))

        def begin(connection):
            connection._alttab_transaction = monotonic()

        # Engine commit/rollback events fire before the driver call. Join them to the driver's
        # completion on this engine's own dialect, excluding connection-pool reset rollbacks.
        def ending(connection, operation):
            started = connection.__dict__.pop("_alttab_transaction", None)
            if started is None:
                return
            if connection.invalidated:
                self.finish_transaction(operation, "connection_error", started)
            else:
                connection.connection._alttab_transaction_end = (operation, started)

        def instrument_finish(driver_call):
            @wraps(driver_call)
            def finish(connection):
                pending = getattr(connection, "_alttab_transaction_end", None)
                if pending is None:
                    return driver_call(connection)
                del connection._alttab_transaction_end
                operation, started = pending
                outcome = "ok"
                try:
                    return driver_call(connection)
                except BaseException as error:
                    outcome = db_error_reason(error)
                    raise
                finally:
                    self.finish_transaction(operation, outcome, started)
            return finish

        for name, listener in (("before_cursor_execute", before_query), ("after_cursor_execute", after_query),
                               ("handle_error", on_error), ("begin", begin),
                               ("commit", partial(ending, operation="commit")),
                               ("rollback", partial(ending, operation="rollback"))):
            event.listen(engine, name, listener)
        engine.dialect.do_commit = instrument_finish(engine.dialect.do_commit)
        engine.dialect.do_rollback = instrument_finish(engine.dialect.do_rollback)
