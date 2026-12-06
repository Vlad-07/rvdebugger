"""Tests for native rvdebugger JSON (load / dump) and the Go converter's sample."""

import json
from pathlib import Path

import pytest

from rvdebugger import TraceEvent, adapters, analyze_locks, load_trace
from rvdebugger import events as ev_model
from rvdebugger.adapters import native

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def _write(tmp_path, data):
    path = tmp_path / "t.rvd.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_roundtrip(tmp_path):
    evs = [
        TraceEvent(lane="G1", name="main", ts=0.0, dur=1.0, id="r1", group="go"),
        TraceEvent(lane="G2", name="LOCK m", ts=0.2, kind=ev_model.LOCK_ACQUIRE, lock="m",
                   depth=1, links=("r1",), vars={"n": 1}),
        TraceEvent(lane="G2", name="wait", ts=0.3, dur=0.1, kind=ev_model.LOCK_BLOCKED,
                   lock="x", owner="G1", depth=1),
    ]
    path = tmp_path / "t.rvd.json"
    native.dump(evs, path, source="test")
    assert adapters.detect(path) == "rvdebugger"
    assert load_trace(path) == evs


def test_dump_omits_defaults_but_keeps_depth(tmp_path):
    path = tmp_path / "t.rvd.json"
    native.dump([TraceEvent(lane="a", name="x", ts=1.0)], path)
    data = json.loads(path.read_text())
    assert data == {"rvdebugger": {"version": 1},
                    "events": [{"lane": "a", "name": "x", "ts": 1.0, "depth": 0}]}


def test_recovers_missing_depths_and_sorts(tmp_path):
    path = _write(tmp_path, {"rvdebugger": {"version": 1}, "events": [
        {"lane": "a", "name": "inner", "ts": 0.25, "dur": 0.25},
        {"lane": "a", "name": "outer", "ts": 0.0, "dur": 1.0},
    ]})
    assert [(e.name, e.depth) for e in load_trace(path)] == [("outer", 0), ("inner", 1)]


def test_explicit_depths_are_kept_and_unknown_keys_ignored(tmp_path):
    path = _write(tmp_path, {"rvdebugger": {}, "events": [
        {"lane": "a", "name": "x", "ts": 0.0, "dur": 1.0, "depth": 4, "color": "red"},
    ]})
    (ev,) = load_trace(path)
    assert ev.depth == 4


@pytest.mark.parametrize("data, message", [
    ({"rvdebugger": {"version": 99}, "events": []}, "newer"),
    ({"rvdebugger": {"version": 1}}, "no events list"),
    ({"rvdebugger": {"version": 1}, "events": [{"lane": "a", "name": "x", "ts": 0,
                                                "kind": "bogus"}]}, "unknown event kind"),
])
def test_errors(tmp_path, data, message):
    with pytest.raises(ValueError, match=message):
        load_trace(_write(tmp_path, data))


def test_missing_required_field(tmp_path):
    with pytest.raises(TypeError):
        load_trace(_write(tmp_path, {"rvdebugger": {}, "events": [{"lane": "a"}]}))


def test_go_sample_goroutines_and_deadlock():
    path = EXAMPLES / "demo_go_trace.rvd.json"
    evs = load_trace(path)
    assert {e.lane for e in evs} == {"G1 main.main", "G7 main.transfer", "G8 main.transfer"}
    assert {e.group for e in evs} == {"go"}
    assert all(e.links == ("g1.r1",) for e in evs if e.name == "main.transfer")
    deadlocks = analyze_locks(evs).deadlocks
    assert [{evs[a].lane, evs[b].lane} for a, b in deadlocks] == [
        {"G7 main.transfer", "G8 main.transfer"}]
