"""Tests for the Chrome Trace Event adapter and format detection."""

import json
from pathlib import Path

import pytest

from rvdebugger import adapters, load_chrome_trace, load_trace
from rvdebugger import events as ev_model

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def _write(tmp_path, data, name="trace.json"):
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_complete_and_begin_end_events_become_spans_with_depth(tmp_path):
    path = _write(tmp_path, {"traceEvents": [
        {"ph": "M", "name": "thread_name", "pid": 1, "tid": 7, "args": {"name": "worker"}},
        {"ph": "M", "name": "process_name", "pid": 1, "args": {"name": "app"}},
        {"ph": "X", "name": "outer", "pid": 1, "tid": 7, "ts": 0, "dur": 100},
        {"ph": "B", "name": "inner", "pid": 1, "tid": 7, "ts": 10},
        {"ph": "E", "pid": 1, "tid": 7, "ts": 30},
    ]})
    outer, inner = load_trace(path)
    assert (outer.lane, outer.group, outer.kind) == ("worker", "app", ev_model.SPAN)
    assert (outer.depth, inner.depth) == (0, 1)
    assert inner.ts == pytest.approx(10e-6)
    assert inner.dur == pytest.approx(20e-6)


def test_lock_markers_counters_and_func_args(tmp_path):
    path = _write(tmp_path, [
        {"ph": "i", "name": "LOCK mutex2", "pid": 1, "tid": 1, "ts": 1},
        {"ph": "i", "name": "BLOCKED mutex1", "pid": 1, "tid": 1, "ts": 2},
        {"ph": "i", "name": "RELEASE mutex2", "pid": 1, "tid": 1, "ts": 3},
        {"ph": "C", "name": "queue", "pid": 1, "tid": 1, "ts": 4, "args": {"len": 3}},
        {"ph": "i", "name": "owner", "pid": 1, "tid": 1, "ts": 5,
         "args": {"object": "'t1'"}},
        {"ph": "X", "name": "f", "pid": 1, "tid": 1, "ts": 6, "dur": 1,
         "args": {"func_args": {"n": "42"}}},
        {"ph": "i", "name": "tick", "pid": 1, "tid": 1, "ts": 8},
    ])
    evs = load_trace(path)
    assert [(e.kind, e.lock) for e in evs[:3]] == [
        (ev_model.LOCK_ACQUIRE, "mutex2"),
        (ev_model.LOCK_BLOCKED, "mutex1"),
        (ev_model.LOCK_RELEASE, "mutex2"),
    ]
    assert (evs[3].kind, evs[3].vars) == (ev_model.COUNTER, {"queue": 3})
    assert (evs[4].kind, evs[4].vars) == (ev_model.COUNTER, {"owner": "t1"})
    assert evs[5].vars == {"n": 42}
    assert evs[6].kind == ev_model.INSTANT
    assert evs[0].lane == "tid-1" and evs[0].group == "pid-1"


def test_duplicate_thread_names_are_disambiguated(tmp_path):
    path = _write(tmp_path, [
        {"ph": "M", "name": "thread_name", "pid": 1, "tid": 1, "args": {"name": "w"}},
        {"ph": "M", "name": "thread_name", "pid": 1, "tid": 2, "args": {"name": "w"}},
        {"ph": "X", "name": "a", "pid": 1, "tid": 1, "ts": 0, "dur": 1},
        {"ph": "X", "name": "b", "pid": 1, "tid": 2, "ts": 0, "dur": 1},
    ])
    assert sorted(e.lane for e in load_trace(path)) == ["w", "w-2"]


def test_detect_and_unknown_format(tmp_path):
    chrome = _write(tmp_path, {"traceEvents": []})
    other = _write(tmp_path, {"resourceSpans": []}, name="otel.json")
    assert adapters.detect(chrome) == "chrome"
    with pytest.raises(ValueError, match="could not detect"):
        load_trace(other)
    with pytest.raises(ValueError, match="unknown trace format"):
        load_trace(chrome, format="nope")
    with pytest.raises(ValueError, match="not Chrome Trace Event JSON"):
        load_trace(other, format="chrome")


@pytest.mark.parametrize("name", ["demo_trace.json", "demo_lock_trace.json"])
def test_committed_samples_load(name):
    evs = load_chrome_trace(EXAMPLES / name)
    assert evs and evs == load_trace(EXAMPLES / name)
    assert [e.ts for e in evs] == sorted(e.ts for e in evs)
    assert not any(e.lane.startswith("Dummy-") for e in evs)
