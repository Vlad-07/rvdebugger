"""Tests for replaying TraceEvents onto a VisualDebugger (rvdebugger.trace)."""

from pathlib import Path

import pytest

import rvdebugger.trace as trace_mod
from rvdebugger import TraceEvent, VisualDebugger, load_chrome_trace, load_trace, replay_trace
from rvdebugger import events as ev_model

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def debugger(**kw):
    return VisualDebugger(step_delay=0, timeline=None, **kw)


@pytest.fixture
def drawn_links(monkeypatch):
    links = []
    monkeypatch.setattr(VisualDebugger, "add_link",
                        lambda self, src, dst, **kw: links.append(
                            (src.thread_id, src.function_name, dst.thread_id,
                             dst.function_name)))
    return links


@pytest.fixture
def drawn_deadlocks(monkeypatch):
    pairs = []
    monkeypatch.setattr(trace_mod, "_draw_deadlock",
                        lambda a, b: pairs.append((a.thread_id, b.thread_id)))
    return pairs


def test_replay_places_groups_on_separate_planes():
    evs = [
        TraceEvent(lane="a", name="f", ts=0.0, dur=1.0, group="svc1"),
        TraceEvent(lane="b", name="g", ts=0.5, dur=1.0, group="svc2"),
        TraceEvent(lane="c", name="h", ts=0.6, dur=1.0, group="svc1"),
    ]
    dbg = debugger(group_spacing=5.0)
    assert replay_trace(dbg, evs) == 3
    assert [(s.group, s.z) for s in dbg.steps] == [("svc1", 0.0), ("svc2", -5.0),
                                                    ("svc1", 0.0)]


def test_replay_filters_but_always_keeps_lock_events():
    evs = [
        TraceEvent(lane="a", name="short", ts=0.0, dur=0.0001),
        TraceEvent(lane="a", name="deep", ts=0.1, dur=1.0, depth=3),
        TraceEvent(lane="a", name="LOCK m", ts=0.2, depth=5, kind=ev_model.LOCK_ACQUIRE,
                   lock="m"),
        TraceEvent(lane="a", name="kept", ts=0.3, dur=1.0, depth=1),
    ]
    dbg = debugger()
    assert replay_trace(dbg, evs, min_duration=0.001, max_depth=2) == 2
    assert [s.function_name for s in dbg.steps] == ["lock m", "kept"]
    assert dbg.steps[1].has_lock


def test_counters_ride_along_on_the_next_drawn_step_of_their_lane():
    evs = [
        TraceEvent(lane="a", name="q", ts=0.0, kind=ev_model.COUNTER, vars={"q": 1}),
        TraceEvent(lane="b", name="other", ts=0.1, dur=1.0),
        TraceEvent(lane="a", name="tiny", ts=0.2, dur=0.00001),  # filtered out
        TraceEvent(lane="a", name="q", ts=0.3, kind=ev_model.COUNTER, vars={"q": 2}),
        TraceEvent(lane="a", name="f", ts=0.4, dur=1.0, vars={"x": 9}),
    ]
    dbg = debugger()
    assert replay_trace(dbg, evs, min_duration=0.001) == 2
    assert [(s.thread_id, s.state) for s in dbg.steps] == [
        ("b", None), ("a", {"q": 2, "x": 9})]


def test_label_fn_and_lock_step_labels():
    evs = [
        TraceEvent(lane="a", name="work (/x.py:1)", ts=0.0, dur=1.0),
        TraceEvent(lane="a", name="BLOCKED m", ts=0.5, kind=ev_model.LOCK_BLOCKED, lock="m"),
    ]
    dbg = debugger()
    replay_trace(dbg, evs, label_fn=str.upper)
    assert [s.function_name for s in dbg.steps] == ["WORK (/X.PY:1)", "blocked m"]
    assert dbg.steps[1].duration == pytest.approx(0.5)  # waited since "work" began


def test_replay_draws_cross_lane_links_in_either_order(drawn_links):
    evs = [
        TraceEvent(lane="gpu", name="kernel", ts=0.0, dur=1.0, links=("launch",)),
        TraceEvent(lane="cpu", name="launch", ts=0.5, dur=0.1, id="launch"),
        TraceEvent(lane="cpu", name="same-lane", ts=0.7, dur=0.1, links=("launch",)),
        TraceEvent(lane="gpu", name="after", ts=0.8, dur=0.1, links=("launch", "missing")),
    ]
    replay_trace(debugger(), evs)
    assert drawn_links == [("cpu", "launch", "gpu", "kernel"),
                           ("cpu", "launch", "gpu", "after")]


def test_links_to_filtered_events_are_dropped(drawn_links):
    evs = [
        TraceEvent(lane="cpu", name="launch", ts=0.0, dur=0.00001, id="l"),
        TraceEvent(lane="gpu", name="kernel", ts=0.1, dur=1.0, links=("l",)),
    ]
    assert replay_trace(debugger(), evs, min_duration=0.001) == 1
    assert drawn_links == []


def test_replay_draws_each_detected_deadlock_once(drawn_deadlocks):
    replay_trace(debugger(), load_trace(EXAMPLES / "demo_lock_trace.json"),
                 min_duration=0.001)
    assert len(drawn_deadlocks) == 1 and drawn_deadlocks[0][0] != drawn_deadlocks[0][1]


def test_replay_accepts_legacy_dict_events():
    legacy = [
        {"thread": "a", "name": "LOCK m1", "ts": 0.0, "dur": 0.0, "depth": 0,
         "vars": None, "counter": False},
        {"thread": "a", "name": "x", "ts": 0.1, "dur": 0.0, "depth": 0,
         "vars": {"n": 1}, "counter": True},
        {"thread": "a", "name": "RELEASE m1", "ts": 0.2, "dur": 0.0, "depth": 0,
         "vars": None, "counter": False, "group": "p"},
    ]
    dbg = debugger()
    assert replay_trace(dbg, legacy) == 2
    acquire, release = dbg.steps
    assert acquire.lock_acquired and release.lock_released
    assert release.state == {"n": 1} and release.group == "p"


def test_load_chrome_trace_is_the_chrome_adapter():
    path = EXAMPLES / "demo_trace.json"
    assert load_chrome_trace(path) == load_trace(path, format="chrome")


@pytest.mark.parametrize("name", ["demo_trace.json", "demo_lock_trace.json",
                                  "demo_torch_trace.json", "demo_otel_trace.json",
                                  "demo_jfr.json", "demo_go_trace.rvd.json"])
def test_every_sample_replays_every_non_counter_event(name):
    evs = load_trace(EXAMPLES / name)
    assert replay_trace(debugger(), evs) == sum(e.kind != ev_model.COUNTER for e in evs)
