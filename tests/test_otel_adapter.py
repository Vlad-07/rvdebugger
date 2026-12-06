"""Tests for the OpenTelemetry (OTLP JSON) adapter."""

import json
from pathlib import Path

import pytest

from rvdebugger import adapters, analyze_locks, load_trace
from rvdebugger import events as ev_model
from rvdebugger.adapters import otel

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
SAMPLE = EXAMPLES / "demo_otel_trace.json"


def _doc(spans, service="svc", scope_key="scopeSpans"):
    attrs = [{"key": "service.name", "value": {"stringValue": service}}] if service else []
    return {"resourceSpans": [{"resource": {"attributes": attrs},
                               scope_key: [{"spans": spans}]}]}


def _span(sid, name="op", start=1, end=2, **extra):
    return {"spanId": sid, "name": name, "startTimeUnixNano": str(start * 10**9),
            "endTimeUnixNano": str(end * 10**9), **extra}


def _load(tmp_path, doc):
    path = tmp_path / "t.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return load_trace(path)


def test_sample_services_links_and_deadlock():
    evs = load_trace(SAMPLE)
    assert adapters.detect(SAMPLE) == "otel"
    assert {e.group for e in evs} == {"frontend", "checkout", "inventory"}
    place = next(e for e in evs if e.name == "PlaceOrder")
    assert place.links == ("a000000000000001",)      # remote parent in frontend
    assert place.vars["status"] == "ERROR" and place.vars["order.items"] == 2
    assert place.vars["status.message"] == "stock reservation timed out"
    render = next(e for e in evs if e.name == "render cart")
    assert render.depth == 1 and render.links == ()  # local parent: depth, no link
    exc = next(e for e in evs if e.name == "exception")
    assert exc.kind == ev_model.INSTANT and exc.vars == {"exception.type": "TimeoutError"}
    assert exc.depth == place.depth + 1
    deadlocks = analyze_locks(evs).deadlocks
    assert [{evs[a].lane, evs[b].lane} for a, b in deadlocks] == [
        {"inventory/worker-1", "inventory/worker-2"}]


def test_json_lines_and_defaults(tmp_path):
    path = tmp_path / "spans.jsonl"
    path.write_text(json.dumps(_doc([_span("a", "a")], service=None)) + "\n\n"
                    + json.dumps(_doc([_span("b", "b")], service=None)) + "\n")
    evs = load_trace(path)
    assert [(e.name, e.group, e.lane, e.ts, e.dur) for e in evs] == [
        ("a", "unknown_service", "unknown_service", 1.0, 1.0),
        ("b", "unknown_service", "unknown_service", 1.0, 1.0)]


def test_host_name_fallback_and_legacy_scope_key(tmp_path):
    doc = _doc([_span("a")], service=None, scope_key="instrumentationLibrarySpans")
    doc["resourceSpans"][0]["resource"]["attributes"] = [
        {"key": "host.name", "value": {"stringValue": "box-1"}}]
    (ev,) = _load(tmp_path, doc)
    assert ev.group == "box-1"


def test_thread_attributes_split_lanes_and_depth_follows_lane(tmp_path):
    thread = [{"key": "thread.id", "value": {"intValue": "7"}}]
    (root, child, other) = sorted(_load(tmp_path, _doc([
        _span("r", "root", 1, 9),
        _span("c", "child", 2, 3, parentSpanId="r"),
        _span("o", "other-thread", 4, 5, parentSpanId="r", attributes=thread),
    ])), key=lambda e: e.ts)
    assert (root.lane, child.lane, other.lane) == ("svc", "svc", "svc/7")
    assert (child.depth, child.links) == (1, ())
    assert (other.depth, other.links) == (0, ("r",))  # cross-lane parent -> link


def test_span_links_missing_parent_and_missing_end(tmp_path):
    (orphan, linked) = sorted(_load(tmp_path, _doc([
        {"spanId": "x", "name": "no end", "startTimeUnixNano": "1000000000",
         "parentSpanId": "not-in-file"},
        _span("y", "batch", 2, 3, links=[{"traceId": "t", "spanId": "x"}, {"traceId": "t"}]),
    ])), key=lambda e: e.ts)
    assert (orphan.dur, orphan.depth, orphan.links) == (0.0, 0, ())
    assert linked.links == ("x",)


@pytest.mark.parametrize("status, flagged", [
    ({"code": 2}, True), ({"code": "STATUS_CODE_ERROR"}, True),
    ({"code": 1}, False), ({"code": "STATUS_CODE_OK"}, False), ({}, False),
])
def test_status_codes(tmp_path, status, flagged):
    (ev,) = _load(tmp_path, _doc([_span("a", status=status)]))
    assert (ev.vars or {}).get("status") == ("ERROR" if flagged else None)


def test_lock_markers_on_spans_and_events(tmp_path):
    evs = _load(tmp_path, _doc([_span("a", "LOCK db", events=[
        {"timeUnixNano": "1500000000", "name": "RELEASE db"},
        {"timeUnixNano": "1600000000", "name": "retry", "attributes": [
            {"key": "n", "value": {"intValue": "2"}}]},
    ])]))
    assert [(e.kind, e.lock, e.vars) for e in evs] == [
        (ev_model.LOCK_ACQUIRE, "db", None), (ev_model.LOCK_RELEASE, "db", None),
        (ev_model.INSTANT, None, {"n": 2})]


def test_any_value_decoding():
    assert otel.any_value({"stringValue": "s"}) == "s"
    assert otel.any_value({"intValue": "-3"}) == -3
    assert otel.any_value({"intValue": 4}) == 4
    assert otel.any_value({"doubleValue": 1.5}) == 1.5
    assert otel.any_value({"boolValue": False}) is False
    assert otel.any_value({"bytesValue": "AQI="}) == "AQI="
    assert otel.any_value({"arrayValue": {"values": [{"intValue": "3"},
                                                     {"boolValue": True}]}}) == [3, True]
    assert otel.any_value({"kvlistValue": {"values": [
        {"key": "k", "value": {"doubleValue": 1.5}}]}}) == {"k": 1.5}
    assert otel.any_value({}) is None
    assert otel.any_value("raw") == "raw"
    assert otel.attributes(None) == {}


def test_rejects_non_otlp(tmp_path):
    path = tmp_path / "t.json"
    path.write_text('{"traceEvents": []}')
    with pytest.raises(ValueError, match="not OTLP JSON"):
        load_trace(path, format="otel")


@pytest.mark.parametrize("head, expected", [
    (b'{"resourceSpans": [', True),
    (b'\n {"resourceSpans": []}', True),
    (b'{"resourceLogs": []}', False),
])
def test_sniff(head, expected):
    assert otel.sniff(head) is expected
