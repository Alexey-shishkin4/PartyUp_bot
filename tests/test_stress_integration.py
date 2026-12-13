"""Exercise the modified benchmark code with a fake HTTP response (no real API)."""

import json
from time import perf_counter

import httpx
import pytest

from scripts import load_backend, stress_stage5
from scripts.bench_workload import Job


@pytest.mark.parametrize("fault, injected, status, reason, outcome, expected", [
    ("429", "429", 409, None, None, True),
    ("timeout", "timeout", 503, "execution_timeout", "unknown", True),
    ("timeout", None, 503, "execution_timeout", "unknown", False),
    ("429", None, 409, None, None, False),
    ("429", "429", 500, None, None, False),
    ("429", "429", 200, None, None, False),
    ("429", None, 200, None, None, False),
])
async def test_hit_and_summary_fault_contract(fault, injected, status, reason, outcome, expected):
    async def answer(_):
        headers = {"X-Bench-Metrics": json.dumps({"injected_fault": injected})}
        if reason:
            headers["X-AltTab-Reason"] = reason
        if outcome:
            headers["X-AltTab-Outcome"] = outcome
        return httpx.Response(status, headers=headers, json={"message": "test"})

    async with httpx.AsyncClient(base_url="http://127.0.0.1", transport=httpx.MockTransport(answer)) as client:
        start = perf_counter()
        sample = await load_backend.hit(client, {2: {}}, {}, Job(1, "slow-provider", 2, 1),
                                        start, start, "stress-providers", 1, provider_fault=fault)
    stats = load_backend.summarize([sample], 1, 1)
    assert sample.expected_provider_fault is expected
    assert stats["successful"] == 0  # injected failures must never inflate goodput
    assert stats["expected_provider_failures"] == int(expected)
    assert bool(stats["unexpected_errors"]) is not expected
    if outcome == "unknown":
        assert stats["uncertain_writes"] == 1
        assert stats["unexpected_uncertain_writes"] == int(not expected)


def test_report_retains_measured_backend_failure(monkeypatch, tmp_path):
    sample = {"route": "me", "ok": "False", "sent": "True", "ms": "10"}
    case = {"dataset": 10000, "scenario": "stress-mixed", "arrival_rate": 2.0,
            "provider_fault": "none", "provider_delay": .25, "offer_seconds": 60,
            "concurrency": 512, "experiment": {"valid": True, "telemetry_complete": True},
            "backend_checks": {"ok": False}, "successful": 0, "offered": 1,
            "successful_rps": 0, "recovery": {"seconds": 1}, "unhealthy_samples": {},
            "repetition": 1}
    manifest = {"workload": {"seed": 42}}
    meta = {"dataset": {"actors": 840}}
    monkeypatch.setattr(stress_stage5, "read_cases", lambda _: [(case, [sample], manifest, meta)])
    monkeypatch.setattr(stress_stage5, "environment", lambda *_: {})
    result = stress_stage5.summarize([tmp_path])["groups"][0]
    assert result["valid_repetitions"] == 1
    assert result["backend_failed_repetitions"] == 1
    assert result["median_valid_goodput"] == 0
    assert not result["empirical_slo_met"]
