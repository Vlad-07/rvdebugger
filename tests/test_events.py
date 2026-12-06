"""Tests for the TraceEvent model and the helpers adapters share."""

import pytest

from rvdebugger import TraceEvent
from rvdebugger import events as ev_model


def test_trace_event_validation_and_normalization():
    with pytest.raises(ValueError, match="unknown event kind"):
        TraceEvent(lane="a", name="x", ts=0.0, kind="bogus")
    with pytest.raises(ValueError, match="needs a lock name"):
        TraceEvent(lane="a", name="LOCK", ts=0.0, kind=ev_model.LOCK_ACQUIRE)
    ev = TraceEvent(lane="a", name="x", ts=1.0, dur=0.5, links=["p"])
    assert ev.links == ("p",) and ev.end == 1.5 and not ev.is_lock
    assert TraceEvent(lane="a", name="x", ts=0, kind=ev_model.LOCK_BLOCKED, lock="m").is_lock


@pytest.mark.parametrize("name, expected", [
    ("LOCK m1", (ev_model.LOCK_ACQUIRE, "m1")),
    ("RELEASE m1", (ev_model.LOCK_RELEASE, "m1")),
    ("BLOCKED a b", (ev_model.LOCK_BLOCKED, "a b")),
    ("LOCK   spaced", (ev_model.LOCK_ACQUIRE, "spaced")),
    ("LOCKED m1", None),
    ("lock m1", None),
    ("LOCK", None),
    ("do LOCK m1", None),
])
def test_lock_marker(name, expected):
    assert ev_model.lock_marker(name) == expected


def test_assign_depths_per_lane_ignores_counters():
    evs = [
        TraceEvent(lane="a", name="outer", ts=0.0, dur=1.0),
        TraceEvent(lane="a", name="inner", ts=0.25, dur=0.25),
        TraceEvent(lane="a", name="inner2", ts=0.5, dur=0.0),  # starts when inner ends
        TraceEvent(lane="b", name="other", ts=0.1, dur=0.1),
        TraceEvent(lane="a", name="sample", ts=0.2, kind=ev_model.COUNTER, depth=7),
        TraceEvent(lane="a", name="after", ts=1.0, dur=0.1),  # starts when outer ends
    ]
    ev_model.assign_depths(evs)
    assert {e.name: e.depth for e in evs} == {
        "outer": 0, "inner": 1, "inner2": 1, "other": 0, "sample": 7, "after": 0}


def test_samples_to_spans_builds_a_flame_chart():
    samples = [(0.00, ["main", "a"]), (0.01, ["main", "a"]), (0.02, ["main", "b"]),
               (0.10, ["main"])]  # gap > 2 * interval closes everything first
    spans = ev_model.samples_to_spans(samples, interval=0.01, lane="t", group="g")
    got = [(s.name, round(s.ts, 3), round(s.end, 3), s.depth) for s in spans]
    assert got == [("main", 0.0, 0.03, 0), ("a", 0.0, 0.02, 1), ("b", 0.02, 0.03, 1),
                   ("main", 0.1, 0.11, 0)]
    assert {(s.lane, s.group, s.kind) for s in spans} == {("t", "g", ev_model.SPAN)}


def test_samples_to_spans_sorts_input_and_handles_recursion():
    samples = [(0.02, ["f", "f"]), (0.00, ["f"]), (0.01, ["f", "f"])]
    spans = ev_model.samples_to_spans(samples, interval=0.01, lane="t")
    assert [(s.name, round(s.ts, 3), round(s.end, 3), s.depth) for s in spans] == [
        ("f", 0.0, 0.03, 0), ("f", 0.01, 0.03, 1)]


def test_samples_to_spans_edge_cases():
    assert ev_model.samples_to_spans([], interval=0.01, lane="t") == []
    one = ev_model.samples_to_spans([(5.0, ["only"])], interval=0.02, lane="t")
    assert [(s.name, s.ts, round(s.dur, 6)) for s in one] == [("only", 5.0, 0.02)]
    # A custom max_gap keeps frames open across a longer pause.
    kept = ev_model.samples_to_spans([(0.0, ["x"]), (0.05, ["x"])], interval=0.01,
                                     lane="t", max_gap=0.1)
    assert len(kept) == 1 and kept[0].dur == pytest.approx(0.06)
