"""The provider comparison's arms and activity arithmetic."""

import uuid
from datetime import UTC, datetime, timedelta

from gateway.services.memory._experiment import (
    ActivityGroup,
    assign_arm,
    provider_id_of,
    provider_key,
    summarize_activity,
)

WORKSPACE = uuid.UUID("11111111-1111-1111-1111-111111111111")
STARTED = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
LABELS = [f"s-{index}" for index in range(6_000)]


def _arms(holdout: int, *, compares: bool, started: datetime = STARTED) -> list[str | None]:
    return [assign_arm(WORKSPACE, started, label, holdout, compares_providers=compares) for label in LABELS]


def test_a_comparison_deals_each_session_to_the_same_arm_every_time_and_splits_the_rest_evenly() -> None:
    arms = _arms(0, compares=True)
    assert arms == _arms(0, compares=True)
    assert set(arms) == {"memory", "challenger"}, "no holdout means no control arm"
    assert 0.46 < arms.count("challenger") / len(arms) < 0.54


def test_a_comparison_may_hold_out_a_share_beside_its_two_arms() -> None:
    arms = _arms(20, compares=True)
    assert set(arms) == {"control", "memory", "challenger"}
    assert 0.17 < arms.count("control") / len(arms) < 0.23
    rest = [arm for arm in arms if arm != "control"]
    assert 0.46 < rest.count("challenger") / len(rest) < 0.54


def test_a_memory_experiment_deals_exactly_as_it_did_before_providers() -> None:
    plain = _arms(20, compares=False)
    assert set(plain) == {"control", "memory"}
    held = _arms(20, compares=True)
    assert [a == "control" for a in plain] == [a == "control" for a in held], "the holdout is the same sessions"


def test_restarting_a_comparison_deals_afresh_and_no_experiment_deals_nothing() -> None:
    assert _arms(0, compares=True, started=STARTED + timedelta(seconds=1)) != _arms(0, compares=True)
    assert assign_arm(WORKSPACE, STARTED, "s-1", 0) is None
    assert assign_arm(WORKSPACE, None, "s-1", 0, compares_providers=True) is None
    assert assign_arm(WORKSPACE, STARTED, None, 0, compares_providers=True) is None


def test_a_stored_provider_key_names_a_provider_or_otaris_own_memory() -> None:
    provider = uuid.uuid4()
    assert provider_id_of(provider_key(provider)) == provider
    assert provider_key(None) == "otari" and provider_id_of("otari") is None


def _group(arm: str, op: str, outcome: str, calls: int, *, found: int = 0, state: str | None = None) -> ActivityGroup:
    return ActivityGroup(arm, "p", op, outcome, state, calls, found, calls * 10, 40)


def test_activity_counts_recalls_failures_writes_and_latency_per_arm() -> None:
    groups = [
        _group("memory", "recall", "ok", 8, found=5),
        _group("memory", "recall", "timeout", 2),
        _group("memory", "add", "ok", 3, state="pending"),
        _group("challenger", "recall", "ok", 4, found=4),
        _group("challenger", "recall", "error", 1),
        _group("challenger", "search", "ok", 2, found=1),
        _group("challenger", "add", "ok", 2, state="accepted"),
        _group("challenger", "add", "ok", 1, state="held"),
    ]
    a = summarize_activity("memory", "otari", groups)
    b = summarize_activity("challenger", "everos", groups)

    assert (a.recall.calls, a.recall.with_results, a.recall.timeouts, a.recall.errors) == (10, 5, 2, 0)
    assert a.recall.mean_latency_ms == 10 and a.recall.max_latency_ms == 40
    assert (a.writes_pending, a.writes_accepted, a.writes_held, a.fallbacks) == (3, 0, 0, 2)
    assert (b.recall.calls, b.recall.errors, b.search.with_results, b.fallbacks) == (5, 1, 1, 1)
    assert (b.writes_accepted, b.writes_held) == (2, 1)
    assert b.provider == "p", "the provider the events name wins"
    empty = summarize_activity("memory", "otari", [])
    assert empty.recall.calls == 0 and empty.recall.mean_latency_ms is None and empty.provider == "otari"
