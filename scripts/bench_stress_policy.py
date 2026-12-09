"""Stage 5.3 measurement policy, independent of production settings."""

import hashlib
import json

SLO_MS = {
    "me": 100, "bootstrap": 500, "feed": 500, "party": 300,
    "party-filter": 300, "party-poll": 150, "react": 300, "patch": 200,
    "party-create": 200, "party-join": 300, "party-accept": 300, "telegram": 300,
    # Provisional targets for routes not specified in the original Stage 5.2 table.
    "notices": 100, "matches": 100, "party-leave": 300, "party-resize": 300,
}
MEASUREMENT_REASONS = frozenset({
    "no_sent_requests", "fixture_exhausted", "sample_limit_reached",
    "generator_overload", "arrival_distribution", "warmup_failed",
})


def expected_fault(route, configured, injected, status, reason, outcome):
    """A fault must have actually been injected, not just configured."""
    if route != "slow-provider" or configured != injected:
        return False
    if configured == "429":
        return status == "409" and reason is None and outcome is None
    if configured == "timeout":
        return (status, reason, outcome) == ("503", "execution_timeout", "unknown")
    return False


def assess_stress(capacity, failures, telemetry_complete):
    reasons = set(capacity["reasons"]) | set(failures)
    measurement = sorted(reasons & MEASUREMENT_REASONS)
    backend = sorted(reasons - MEASUREMENT_REASONS - {"prometheus_coverage"})
    return (
        {"valid": not measurement, "reasons": measurement,
         "telemetry_complete": bool(telemetry_complete)},
        {"ok": not backend, "reasons": backend},
    )


def is_admission_rejection(status, reason, outcome, route):
    reason, outcome = reason or None, outcome or None
    if status == "429":
        return (reason, outcome) in {(None, None), ("rate_limit", "rejected")}
    return status == "503" and outcome == "rejected" and (
        reason in {"queue_full", "admission_timeout", "ingress", "preauth_peer", "preauth_global", "quota_store_full"}
        or route == "telegram" and reason == "telegram_admission"
    )


async def account_state(db, users):
    """Fingerprint account/stat/library rows of synthetic actors, outside measured window."""
    from sqlalchemy import text

    queries = (
        "SELECT to_jsonb(a) FROM game_accounts a "
        "WHERE a.user_id = ANY(CAST(:users AS integer[])) ORDER BY a.id",
        "SELECT to_jsonb(s) FROM game_stats s JOIN game_accounts a ON a.id=s.account_id "
        "WHERE a.user_id = ANY(CAST(:users AS integer[])) ORDER BY s.id",
        "SELECT to_jsonb(g) FROM user_games g "
        "WHERE g.user_id = ANY(CAST(:users AS integer[])) ORDER BY g.user_id, g.game_id",
    )
    digest = hashlib.sha256()
    async with db.session() as session:
        for query in queries:
            digest.update(query.encode())
            rows = await session.scalars(text(query), {"users": list(users)})
            for row in rows:
                digest.update(json.dumps(row, sort_keys=True, ensure_ascii=False, default=str).encode())
                digest.update(b"\n")
    return digest.hexdigest()
