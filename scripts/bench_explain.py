"""Collect representative SELECT plans from an isolated benchmark backend."""

import json
import re

from sqlalchemy.exc import SQLAlchemyError


class ExplainCapture:
    def __init__(self):
        self.queries = {}

    def __call__(self, metrics, statement, parameters, seconds):
        if not statement.lstrip().upper().startswith(("SELECT ", "WITH ")) or re.search(
            r"\bFOR\s+(?:NO\s+KEY\s+)?(?:UPDATE|SHARE)\b|\bFOR\s+KEY\s+SHARE\b", statement, re.I,
        ):
            return
        if not hasattr(metrics, "explain_counts"):
            metrics.explain_counts = {}
        counts = metrics.explain_counts
        counts[statement] = counts.get(statement, 0) + 1
        row = self.queries.setdefault(statement, {"calls": 0, "max_calls_per_request": 0, "slowest_ms": 0})
        row["calls"] += 1
        row["max_calls_per_request"] = max(row["max_calls_per_request"], counts[statement])
        if seconds * 1000 >= row["slowest_ms"]:
            row["slowest_ms"] = seconds * 1000
            row["parameters"] = parameters

    async def save(self, db, path, limit=12):
        queries = sorted(self.queries.items(), key=lambda item: item[1]["slowest_ms"], reverse=True)[:limit]
        plans = []
        for statement, row in queries:
            data = {key: value for key, value in row.items() if key != "parameters"}
            data["sql"] = statement
            try:
                async with db.engine.begin() as conn:
                    await conn.exec_driver_sql("SET TRANSACTION READ ONLY")
                    await conn.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
                    result = await conn.exec_driver_sql(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {statement}", row["parameters"])
                    plan = result.scalar_one()
                    data["plan"] = json.loads(plan) if isinstance(plan, str) else plan
            except SQLAlchemyError as error:
                data["error"] = type(error).__name__
            plans.append(data)
        path.write_text(json.dumps({"captured_query_shapes": len(self.queries), "plans": plans}, indent=2), encoding="utf-8")
