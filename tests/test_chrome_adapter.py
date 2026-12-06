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
    other = _write(tmp_path, {"someOtherFormat": []}, name="other.json")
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


def _flow_trace(tmp_path, flow_events):
    return _write(tmp_path, [
        {"ph": "M", "name": "thread_name", "pid": 1, "tid": 1, "args": {"name": "cpu"}},
        {"ph": "M", "name": "thread_name", "pid": 2, "tid": 9, "args": {"name": "gpu"}},
        {"ph": "X", "name": "outer", "pid": 1, "tid": 1, "ts": 0, "dur": 100},
        {"ph": "X", "name": "launch", "pid": 1, "tid": 1, "ts": 10, "dur": 5},
        {"ph": "X", "name": "kernel", "pid": 2, "tid": 9, "ts": 50, "dur": 20},
        {"ph": "X", "name": "copy", "pid": 2, "tid": 9, "ts": 80, "dur": 5},
        *flow_events,
    ])


def test_flow_binds_to_innermost_enclosing_slices(tmp_path):
    evs = {e.name: e for e in load_trace(_flow_trace(tmp_path, [
        {"ph": "s", "id": 1, "cat": "ac2g", "pid": 1, "tid": 1, "ts": 11},
        {"ph": "f", "id": 1, "cat": "ac2g", "pid": 2, "tid": 9, "ts": 50, "bp": "e"},
    ]))}
    assert evs["launch"].id is not None and evs["outer"].id is None
    assert evs["kernel"].links == (evs["launch"].id,)


def test_flow_without_enclosing_slice_binds_to_the_next_one(tmp_path):
    evs = {e.name: e for e in load_trace(_flow_trace(tmp_path, [
        {"ph": "s", "id": 1, "pid": 1, "tid": 1, "ts": 11},
        {"ph": "f", "id": 1, "pid": 2, "tid": 9, "ts": 75},  # between kernel and copy
    ]))}
    assert evs["copy"].links == (evs["launch"].id,)


def test_flow_steps_chain_and_ids_stay_unique(tmp_path):
    evs = {e.name: e for e in load_trace(_flow_trace(tmp_path, [
        {"ph": "s", "id": 1, "pid": 1, "tid": 1, "ts": 11},
        {"ph": "t", "id": 1, "pid": 2, "tid": 9, "ts": 55},
        {"ph": "f", "id": 1, "pid": 2, "tid": 9, "ts": 81},
        # Same id, different category: a separate flow.
        {"ph": "s", "id": 1, "cat": "other", "pid": 1, "tid": 1, "ts": 1},
        {"ph": "f", "id": 1, "cat": "other", "pid": 2, "tid": 9, "ts": 52},
    ]))}
    assert set(evs["kernel"].links) == {evs["launch"].id, evs["outer"].id}
    assert evs["copy"].links == (evs["kernel"].id,)
    ids = [e.id for e in evs.values() if e.id]
    assert len(ids) == len(set(ids)) == 3


def test_dangling_flow_points_are_ignored(tmp_path):
    evs = load_trace(_flow_trace(tmp_path, [
        {"ph": "s", "id": 5, "pid": 1, "tid": 1, "ts": 11},                 # no finish
        {"ph": "f", "id": 6, "pid": 3, "tid": 3, "ts": 1},                  # unknown thread
        {"ph": "s", "id": 7, "pid": 2, "tid": 9, "ts": 99},                 # nothing after
        {"ph": "f", "id": 7, "pid": 2, "tid": 9, "ts": 99},
    ]))
    assert all(e.links == () for e in evs)


def test_instants_uppercase_phase_and_marker_spans(tmp_path):
    path = _write(tmp_path, [
        {"ph": "I", "name": "tick", "pid": 1, "tid": 1, "ts": 1},
        {"ph": "X", "name": "LOCK m", "pid": 1, "tid": 1, "ts": 2, "dur": 3},
        {"ph": "C", "name": "LOCK counter", "pid": 1, "tid": 1, "ts": 3, "args": {"v": 1}},
        {"ph": "C", "name": "mem", "pid": 1, "tid": 1, "ts": 4, "args": {"heap": 1, "rss": 2}},
    ])
    tick, lock_span, counter, mem = load_trace(path)
    assert tick.kind == ev_model.INSTANT
    assert (lock_span.kind, lock_span.lock, lock_span.dur) == (ev_model.LOCK_ACQUIRE, "m", 3e-6)
    assert counter.kind == ev_model.COUNTER and counter.lock is None
    assert mem.vars == {"heap": 1, "rss": 2}


def test_unmatched_end_and_missing_metadata(tmp_path):
    path = _write(tmp_path, [
        {"ph": "E", "pid": 1, "tid": 1, "ts": 5},          # no matching B
        {"ph": "B", "name": "open", "pid": 1, "tid": 1, "ts": 6},  # never closed
        {"ph": "X", "name": "f", "ts": 1, "dur": 1},       # no pid/tid
    ])
    (only,) = load_trace(path)
    assert (only.name, only.lane, only.group) == ("f", "tid-0", "pid-0")


@pytest.mark.parametrize("head, expected", [
    (b'{"traceEvents": []}', True),
    (b'  \n{"displayTimeUnit": "ms", "traceEvents": [', True),
    (b'[{"ph": "X"}]', True),
    (b'[1, 2, 3]', False),
    (b'{"resourceSpans": []}', False),
])
def test_sniff(head, expected):
    from rvdebugger.adapters import chrome
    assert chrome.sniff(head) is expected


def test_rename_dummy_threads():
    from rvdebugger.trace import rename_dummy_threads
    raw = [
        {"ph": "M", "name": "thread_name", "pid": 1, "tid": 1, "args": {"name": "Dummy-1"}},
        {"ph": "M", "name": "thread_name", "pid": 1, "tid": 2, "args": {"name": "Dummy-2"}},
        {"ph": "M", "name": "thread_name", "pid": 1, "tid": 3, "args": {"name": "Dummy-3"}},
        {"ph": "X", "name": "worker (/a.py:3)", "pid": 1, "tid": 1, "ts": 0, "dur": 9},
        {"ph": "X", "name": "run (/lib/threading.py:1)", "pid": 1, "tid": 1, "ts": 0, "dur": 99},
        {"ph": "X", "name": "worker (/a.py:3)", "pid": 1, "tid": 2, "ts": 0, "dur": 9},
    ]
    rename_dummy_threads(raw)
    assert [ev["args"]["name"] for ev in raw[:3]] == ["worker", "worker-2", "Dummy-3"]
