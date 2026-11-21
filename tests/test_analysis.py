"""Tests for the format-agnostic lock analysis and the replay that uses it."""

from pathlib import Path

import pytest

from rvdebugger import TraceEvent, VisualDebugger, analyze_locks, load_trace, replay_trace
from rvdebugger import events as ev_model

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def span(lane, name, ts, dur):
    return TraceEvent(lane=lane, name=name, ts=ts, dur=dur)


def lock(lane, kind, name, ts, depth=1):
    verb = {ev_model.LOCK_ACQUIRE: "LOCK", ev_model.LOCK_RELEASE: "RELEASE",
            ev_model.LOCK_BLOCKED: "BLOCKED"}[kind]
    return TraceEvent(lane=lane, name=f"{verb} {name}", ts=ts, depth=depth,
                      kind=kind, lock=name)


def opposite_order_deadlock():
    """a holds m1 and waits for m2 while b holds m2 and waits for m1."""
    evs = [
        lock("a", ev_model.LOCK_ACQUIRE, "m1", 0.0),
        lock("b", ev_model.LOCK_ACQUIRE, "m2", 0.1),
        span("a", "take_m2", 0.2, 1.0),
        span("b", "take_m1", 0.3, 1.0),
        lock("a", ev_model.LOCK_BLOCKED, "m2", 1.1),
        lock("b", ev_model.LOCK_BLOCKED, "m1", 1.2),
        lock("a", ev_model.LOCK_RELEASE, "m1", 1.3),
        lock("b", ev_model.LOCK_RELEASE, "m2", 1.4),
    ]
    return evs


def test_lock_holding_and_waits():
    result = analyze_locks(opposite_order_deadlock())
    assert result.holding == set(range(8))  # both lanes hold a lock throughout
    assert result.waits == {4: pytest.approx(0.9), 5: pytest.approx(0.9)}


def test_opposite_order_deadlock_detected():
    assert analyze_locks(opposite_order_deadlock()).deadlocks == [(5, 4)]


def test_no_deadlock_when_waits_do_not_cross():
    evs = [
        lock("a", ev_model.LOCK_ACQUIRE, "m1", 0.0),
        lock("a", ev_model.LOCK_RELEASE, "m1", 0.5),
        span("b", "take_m1", 0.6, 1.0),
        lock("b", ev_model.LOCK_BLOCKED, "m1", 1.0),
        span("a", "work", 1.1, 0.1),
    ]
    result = analyze_locks(evs)
    assert result.deadlocks == []
    assert result.holding == {0, 1}


def test_lock_event_requires_lock_name():
    with pytest.raises(ValueError):
        TraceEvent(lane="a", name="LOCK", ts=0.0, kind=ev_model.LOCK_ACQUIRE)


def test_sample_lock_trace_has_a_deadlock():
    evs = load_trace(EXAMPLES / "demo_lock_trace.json")
    deadlocks = analyze_locks(evs).deadlocks
    assert len(deadlocks) == 1
    later, earlier = deadlocks[0]
    assert evs[later].lane != evs[earlier].lane


def test_replay_places_groups_on_separate_planes():
    evs = [
        TraceEvent(lane="a", name="f", ts=0.0, dur=1.0, group="svc1"),
        TraceEvent(lane="b", name="g", ts=0.5, dur=1.0, group="svc2"),
    ]
    debugger = VisualDebugger(step_delay=0, timeline=None, group_spacing=5.0)
    assert replay_trace(debugger, evs) == 2
    assert [(s.group, s.z) for s in debugger.steps] == [("svc1", 0.0), ("svc2", -5.0)]


def test_replay_accepts_legacy_dict_events():
    legacy = [
        {"thread": "a", "name": "LOCK m1", "ts": 0.0, "dur": 0.0, "depth": 0,
         "vars": None, "counter": False},
        {"thread": "a", "name": "x", "ts": 0.1, "dur": 0.0, "depth": 0,
         "vars": {"n": 1}, "counter": True},
        {"thread": "a", "name": "RELEASE m1", "ts": 0.2, "dur": 0.0, "depth": 0,
         "vars": None, "counter": False},
    ]
    debugger = VisualDebugger(step_delay=0, timeline=None)
    assert replay_trace(debugger, legacy) == 2
    acquire, release = debugger.steps
    assert acquire.lock_acquired and release.lock_released
    assert release.state == {"n": 1}
