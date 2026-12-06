"""Tests for the format-agnostic lock analysis (rvdebugger.analysis)."""

from pathlib import Path

import pytest

from rvdebugger import TraceEvent, analyze_locks, load_trace
from rvdebugger import events as ev_model
from rvdebugger.analysis import CONTENDED_WAIT

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"

ACQ, REL, BLK = ev_model.LOCK_ACQUIRE, ev_model.LOCK_RELEASE, ev_model.LOCK_BLOCKED


def span(lane, name, ts, dur):
    return TraceEvent(lane=lane, name=name, ts=ts, dur=dur)


def lock(lane, kind, name, ts, dur=0.0, owner=None):
    verb = {ACQ: "LOCK", REL: "RELEASE", BLK: "BLOCKED"}[kind]
    return TraceEvent(lane=lane, name=f"{verb} {name}", ts=ts, dur=dur, depth=1,
                      kind=kind, lock=name, owner=owner)


def opposite_order_deadlock():
    """a holds m1 and waits for m2 while b holds m2 and waits for m1."""
    return [
        lock("a", ACQ, "m1", 0.0),
        lock("b", ACQ, "m2", 0.1),
        span("a", "take_m2", 0.2, 1.0),
        span("b", "take_m1", 0.3, 1.0),
        lock("a", BLK, "m2", 1.1),
        lock("b", BLK, "m1", 1.2),
        lock("a", REL, "m1", 1.3),
        lock("b", REL, "m2", 1.4),
    ]


def test_lock_holding_and_waits():
    result = analyze_locks(opposite_order_deadlock())
    assert result.holding == set(range(8))  # both lanes hold a lock throughout
    assert result.waits == {4: pytest.approx(0.9), 5: pytest.approx(0.9)}


def test_opposite_order_deadlock_detected():
    assert analyze_locks(opposite_order_deadlock()).deadlocks == [(5, 4)]


def test_no_deadlock_when_waits_do_not_cross():
    evs = [
        lock("a", ACQ, "m1", 0.0),
        lock("a", REL, "m1", 0.5),
        span("b", "take_m1", 0.6, 1.0),
        lock("b", BLK, "m1", 1.0),
        span("a", "work", 1.1, 0.1),
    ]
    result = analyze_locks(evs)
    assert result.deadlocks == []
    assert result.holding == {0, 1}


def test_waits_on_the_same_lane_are_never_a_deadlock():
    evs = [
        span("a", "f", 0.0, 1.0),
        lock("a", BLK, "m1", 0.5, owner="a"),
        lock("a", BLK, "m2", 0.6, owner="a"),
    ]
    assert analyze_locks(evs).deadlocks == []


def test_non_overlapping_waits_are_not_a_deadlock():
    evs = [
        lock("a", BLK, "x", 0.0, dur=1.0, owner="b"),
        lock("b", BLK, "y", 2.0, dur=1.0, owner="a"),
    ]
    assert analyze_locks(evs).deadlocks == []


def test_owner_based_deadlock_with_timed_waits():
    evs = [
        lock("a", BLK, "x", 0.0, dur=1.0, owner="b"),
        lock("b", BLK, "y", 0.5, dur=1.0, owner="a"),
    ]
    result = analyze_locks(evs)
    assert result.deadlocks == [(1, 0)]
    assert result.waits == {0: 1.0, 1: 1.0}


def test_owner_of_a_third_lane_is_not_a_deadlock():
    evs = [
        lock("a", BLK, "x", 0.0, dur=1.0, owner="c"),
        lock("b", BLK, "y", 0.5, dur=1.0, owner="a"),
    ]
    assert analyze_locks(evs).deadlocks == []


def test_recorded_owner_overrides_acquire_history():
    # Acquires say b holds m2, but the wait records c as the owner.
    evs = [
        lock("a", ACQ, "m1", 0.0),
        lock("b", ACQ, "m2", 0.0),
        lock("a", BLK, "m2", 0.1, dur=1.0, owner="c"),
        lock("b", BLK, "m1", 0.2, dur=1.0),
    ]
    assert analyze_locks(evs).deadlocks == []


def test_contended_successful_acquire_counts_as_a_wait():
    # a's LOCK m2 succeeded, but only after waiting >= CONTENDED_WAIT in its
    # span while b held m2 and was itself stuck waiting for m1.
    evs = [
        lock("a", ACQ, "m1", 0.0),
        lock("b", ACQ, "m2", 0.0),
        span("a", "take_m2", 0.1, 1.0),
        span("b", "take_m1", 0.1, 1.0),
        lock("b", BLK, "m1", 0.5),
        lock("a", ACQ, "m2", 0.1 + 10 * CONTENDED_WAIT),
    ]
    assert analyze_locks(evs).deadlocks == [(5, 4)]


def test_uncontended_acquire_is_not_a_wait():
    evs = [
        lock("a", ACQ, "m1", 0.0),
        lock("b", ACQ, "m2", 0.0),
        span("b", "take_m1", 0.1, 1.0),
        lock("b", BLK, "m1", 0.5),
        lock("a", ACQ, "m2", 0.6),  # no enclosing span -> waited 0
    ]
    assert analyze_locks(evs).deadlocks == []


def test_timed_acquire_holds_from_the_end_of_its_wait():
    # a waits 0..1 for m1 then holds it; b's wait for m1 at 0.2..0.5 is
    # before a held it, so a is not b's holder.
    evs = [
        lock("b", ACQ, "m2", 0.0),
        lock("a", ACQ, "m1", 0.0, dur=1.0),
        lock("b", BLK, "m1", 0.2, dur=0.3),
        lock("a", BLK, "m2", 0.3, dur=0.3),
    ]
    assert analyze_locks(evs).deadlocks == []


def test_profiler_frames_do_not_count_as_enclosing_spans():
    evs = [
        span("a", "take_lock", 0.0, 1.0),
        span("a", "log_instant (viztracer/main.py:1)", 0.5, 0.2),
        lock("a", BLK, "m1", 0.6),
    ]
    assert analyze_locks(evs).waits == {2: pytest.approx(0.6)}  # from take_lock


def test_counters_are_ignored():
    evs = [
        lock("a", ACQ, "m1", 0.0),
        TraceEvent(lane="a", name="v", ts=0.1, kind=ev_model.COUNTER, vars={"v": 1}),
        span("a", "work", 0.2, 0.1),
    ]
    assert analyze_locks(evs).holding == {0, 2}


def test_sample_lock_trace_has_a_deadlock():
    evs = load_trace(EXAMPLES / "demo_lock_trace.json")
    deadlocks = analyze_locks(evs).deadlocks
    assert len(deadlocks) == 1
    later, earlier = deadlocks[0]
    assert evs[later].lane != evs[earlier].lane
