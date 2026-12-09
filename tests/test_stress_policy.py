import pytest

from scripts.bench_stress_policy import SLO_MS, assess_stress, expected_fault


@pytest.mark.parametrize("route, configured, injected, status, reason, outcome, expected", [
    ("slow-provider", "429", "429", "409", None, None, True),
    ("slow-provider", "timeout", "timeout", "503", "execution_timeout", "unknown", True),
    ("slow-provider", "429", None, "409", None, None, False),
    ("slow-provider", "timeout", "timeout", "503", "pool_timeout", "unknown", False),
    ("slow-provider", "429", "429", "500", None, None, False),
    ("me", "429", "429", "409", None, None, False),
    ("slow-provider", "none", None, "409", None, None, False),
])
def test_expected_fault_requires_exact_contract(route, configured, injected, status, reason, outcome, expected):
    assert expected_fault(route, configured, injected, status, reason, outcome) is expected


def test_backend_failure_does_not_invalidate_client_measurements():
    experiment, backend = assess_stress({"reasons": ["request_failures", "recovery_failed"]}, [], True)
    assert experiment["valid"] and not backend["ok"]
    assert backend["reasons"] == ["recovery_failed", "request_failures"]


def test_generator_failure_and_missing_telemetry_are_separate():
    experiment, backend = assess_stress({"reasons": ["generator_overload", "prometheus_coverage"]}, [], False)
    assert not experiment["valid"] and not experiment["telemetry_complete"] and backend["ok"]


def test_original_slo():
    assert [SLO_MS[r] for r in ("me", "feed", "react", "party-poll", "patch", "telegram")] == [100, 500, 300, 150, 200, 300]
