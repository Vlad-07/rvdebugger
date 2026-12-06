"""Tests for the Java Flight Recorder (`jfr print --json`) adapter."""

import json
from pathlib import Path

import pytest

from rvdebugger import adapters, analyze_locks, load_trace
from rvdebugger import events as ev_model
from rvdebugger.adapters import jfr

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
SAMPLE = EXAMPLES / "demo_jfr.json"
T1 = {"osName": "w1", "osThreadId": 11, "javaName": "worker", "javaThreadId": 1}
T2 = {"osName": "w2", "osThreadId": 12, "javaName": "worker", "javaThreadId": 2}


def _load(tmp_path, events):
    path = tmp_path / "rec.json"
    path.write_text(json.dumps({"recording": {"events": events}}), encoding="utf-8")
    return load_trace(path)


def _frame(cls, method):
    return {"method": {"type": {"name": cls}, "name": method}, "lineNumber": 1}


@pytest.mark.parametrize("text, seconds", [
    ("PT0.02S", 0.02), ("PT1M2.5S", 62.5), ("PT2H", 7200.0), ("PT0S", 0.0),
    ("P1DT1S", 86401.0), ("PT-0.000000001S", -1e-9), ("-PT1S", -1.0),
    (5_000_000, 0.005), (None, 0.0),
])
def test_parse_duration(text, seconds):
    assert jfr.parse_duration(text) == pytest.approx(seconds)


@pytest.mark.parametrize("text, seconds", [
    ("1970-01-01T00:00:01.000000001Z", 1.000000001),
    ("1970-01-01T01:00:02.5+01:00", 2.5),
    ("1970-01-01T00:01Z", 60.0),           # Java omits zero seconds
    ("1970-01-01T00:00:03.123456", 3.123456),  # no zone -> UTC
    (2_000_000_000, 2.0),
])
def test_parse_timestamp(text, seconds):
    assert jfr.parse_timestamp(text) == pytest.approx(seconds)


def test_parse_errors():
    with pytest.raises(ValueError, match="timestamp"):
        jfr.parse_timestamp("yesterday")
    with pytest.raises(ValueError, match="duration"):
        jfr.parse_duration("1 second")


def test_names_from_class_and_frame_structs():
    assert jfr.class_name({"name": {"string": "java/lang/Object"}}) == "java.lang.Object"
    assert jfr.class_name({"name": "a/b/C$D"}, simple=True) == "C$D"
    assert jfr.class_name(None) == "?"
    assert jfr.frame_name(_frame("com/x/Foo", "bar")) == "Foo.bar"
    assert jfr.frame_name({"method": {"type": {"name": {"string": "Q"}},
                                      "name": {"string": "m"}}}) == "Q.m"


def test_sample_samples_waits_and_deadlock():
    assert adapters.detect(SAMPLE) == "jfr"
    evs = load_trace(SAMPLE)
    names = {e.name for e in evs}
    assert {"Thread.run", "Transfer.run", "Ledger.post", "Audit.check", "ThreadSleep"} <= names
    waits = [e for e in evs if e.kind == ev_model.LOCK_BLOCKED]
    assert {(e.lane, e.lock, e.owner) for e in waits} == {
        ("pool-1-thread-1", "Account@0x7f001000", "pool-1-thread-2"),
        ("pool-1-thread-2", "Account@0x7f002000", "pool-1-thread-1"),
        ("main", "ReentrantLock$NonfairSync@0x7f00a0b0", None),
    }
    deadlocks = analyze_locks(evs).deadlocks
    assert [{evs[a].lane, evs[b].lane} for a, b in deadlocks] == [
        {"pool-1-thread-1", "pool-1-thread-2"}]


def test_samples_become_nested_spans_per_thread(tmp_path):
    stack = {"frames": [_frame("A", "leaf"), _frame("A", "root")]}  # innermost first
    evs = _load(tmp_path, [
        {"type": "jdk.ExecutionSample", "values": {
            "startTime": f"1970-01-01T00:00:00.{ms:03d}Z", "sampledThread": T1,
            "stackTrace": stack}} for ms in (0, 10, 20)
    ] + [{"type": "jdk.NativeMethodSample", "values": {
        "startTime": "1970-01-01T00:00:00.005Z", "sampledThread": T2,
        "stackTrace": {"frames": [_frame("N", "read")]}}}])
    spans = [(e.lane, e.name, e.depth, round(e.dur, 3)) for e in evs]
    assert ("worker", "A.root", 0, 0.03) in spans and ("worker", "A.leaf", 1, 0.03) in spans
    assert ("worker-2", "N.read", 0, 0.01) in spans  # same javaName, distinct thread id


def test_other_events_park_and_filtering(tmp_path):
    base = {"startTime": "1970-01-01T00:00:01Z", "eventThread": T1}
    evs = _load(tmp_path, [
        {"type": "jdk.ThreadPark", "values": {**base, "duration": "PT0.5S",
                                              "parkedClass": None, "address": 1}},
        {"type": "jdk.JavaMonitorWait", "values": {**base, "duration": "PT0.2S",
                                                   "monitorClass": {"name": "a/B"},
                                                   "notifier": T2, "timedOut": False,
                                                   "stackTrace": {"frames": []}}},
        {"type": "jdk.ThreadSleep", "values": {**base, "duration": "PT0S"}},   # no duration
        {"type": "jdk.GCPhasePause", "values": {"startTime": base["startTime"],
                                                "duration": "PT0.1S"}},          # no thread
        {"type": "jdk.ThreadStart", "values": {**base}},                       # instant
    ])
    assert [(e.name, e.kind) for e in evs] == [("ThreadPark", ev_model.SPAN),
                                               ("JavaMonitorWait", ev_model.SPAN)]
    wait = evs[1]
    # Nested structs reduce to a readable name; the stack trace is dropped.
    assert wait.vars == {"monitorClass": "a.B", "notifier": "worker", "timedOut": False}


def test_monitor_enter_with_unknown_owner_and_string_address(tmp_path):
    (ev,) = _load(tmp_path, [{"type": "jdk.JavaMonitorEnter", "values": {
        "startTime": "1970-01-01T00:00:01Z", "duration": "PT0.03S", "eventThread": T1,
        "monitorClass": {"name": "java/lang/Object"}, "previousOwner": None,
        "address": "0x10"}}])
    assert (ev.kind, ev.lock, ev.owner, ev.dur) == (ev_model.LOCK_BLOCKED, "Object@0x10",
                                                    None, pytest.approx(0.03))


def test_rejects_non_jfr(tmp_path):
    path = tmp_path / "x.json"
    path.write_text('{"recording": {}}')
    with pytest.raises(ValueError, match="jfr print --json"):
        load_trace(path, format="jfr")


@pytest.mark.parametrize("head, expected", [
    (b'{\n  "recording": {\n    "events": [', True),
    (b'{"traceEvents": []}', False),
])
def test_sniff(head, expected):
    assert jfr.sniff(head) is expected
