from dataclasses import replace
from datetime import UTC, datetime, time, timedelta

import pytest

from nix_aws.worker_selection import (
    BuildRequest,
    OperatingHours,
    Resources,
    Worker,
    simulate_placement,
)

NOW = datetime(2026, 12, 14, 19, 30, tzinfo=UTC)
SMALL = BuildRequest("office", "x86_64-linux", Resources(2, 8, 20), frozenset({"vm"}))
HEAVY = replace(SMALL, required=Resources(8, 100, 150))
A = Worker("a", SMALL.system, frozenset({"office"}), frozenset({"vm"}),
           Resources(8, 48, 150), Resources(8, 48, 150), 1, "enabled", NOW)
B = replace(A, id="b", limit=Resources(16, 128, 250), available=Resources(16, 128, 250),
            mode="draining", hours=OperatingHours("Europe/Sofia", time(22), time(6)))


def simulate(workers, jobs, now=NOW):
    return simulate_placement(workers, jobs, now=now, max_age=timedelta(minutes=3))


def test_heavy_waits_for_b_and_small_runs_on_a():
    heavy, small = simulate([B, A], [HEAVY, SMALL])
    assert heavy.worker_id is None
    assert heavy.skipped == {"a": "above_worker_limit", "b": "draining"}
    assert small.worker_id == "a"
    assert not heavy.cloud_allowed
    assert simulate([replace(B, mode="enabled")], [HEAVY])[0].skipped == {"b": "outside_schedule"}
    later = NOW + timedelta(minutes=30)
    b = replace(B, mode="enabled", observed_at=later)
    assert simulate([b], [HEAVY], now=later)[0].worker_id == "b"


@pytest.mark.parametrize(("overrides", "reason"), [
    ({"observed_at": NOW - timedelta(minutes=4)}, "stale_probe"),
    ({"system": "aarch64-linux"}, "wrong_system"),
    ({"projects": frozenset()}, "project_denied"),
    ({"capabilities": frozenset()}, "missing_capabilities"),
    ({"local_block": "memory_pressure"}, "memory_pressure"),
    ({"mode": "observe"}, "observe"),
    ({"mode": "disabled"}, "disabled"),
    ({"available": Resources(8, 4, 150)}, "insufficient_available_resources"),
])
def test_worker_rejection(overrides, reason):
    result = simulate([replace(A, **overrides)], [SMALL])[0]
    assert result.worker_id is None
    assert result.skipped == {"a": reason}


def test_simultaneous_requests_share_simulated_capacity():
    b = replace(B, mode="enabled", hours=None)
    results = simulate([b, A], [SMALL, SMALL, SMALL])
    assert [r.worker_id for r in results] == ["a", "b", None]
    assert results[-1].skipped == {"a": "no_free_slot", "b": "no_free_slot"}
    assert simulate([A], [SMALL])[0].worker_id == "a"
    two_slots = replace(A, free_slots=2, available=Resources(8, 12, 150))
    assert simulate([two_slots], [SMALL, SMALL])[1].skipped == {
        "a": "insufficient_available_resources",
    }


@pytest.mark.parametrize(("approved", "budget", "allowed"), [
    (True, 0, False), (False, 500, False), (True, 500, True),
])
def test_cloud_policy_requires_budget_and_approval(approved, budget, allowed):
    job = replace(HEAVY, aws_approved=approved, aws_budget_cents=budget)
    assert simulate([A, B], [job])[0].cloud_allowed is allowed
