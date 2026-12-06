"""Adapter for OpenTelemetry traces in OTLP JSON.

Reads ``ExportTraceServiceRequest`` JSON — a single document, or one per
line as the Collector's ``file`` exporter writes them (JSON Lines). Mapping:

* **group** (plane): the resource's ``service.name`` (falling back to
  ``host.name``), so each service gets its own plane — a distributed trace
  reads as one plane per service with arrows between them.
* **lane**: the service, refined by the ``thread.name`` / ``thread.id``
  span attributes when present (``<service>/<thread>``).
* **span** → ``span`` event; ``depth`` follows the parent chain within the
  lane. Span attributes become ``vars`` (plus ``status`` for errors).
* **span events** (logs, exceptions) → ``instant`` events on the span's lane.
* **causality**: a parent span on another lane (a remote call) and the
  span's ``links`` become ``links``, drawn as arrows between services.
* **locks**: span / event names following ``LOCK|RELEASE|BLOCKED <mutex>``
  (see :func:`~rvdebugger.events.lock_marker`) replay as lock operations.

IDs are taken verbatim (hex in OTLP JSON); times are ``*UnixNano``.
"""

import json

from .. import events as ev_model
from ..events import TraceEvent

_STATUS_CODES = {0: "UNSET", 1: "OK", 2: "ERROR", "STATUS_CODE_UNSET": "UNSET",
                 "STATUS_CODE_OK": "OK", "STATUS_CODE_ERROR": "ERROR"}


def sniff(head):
    """True if ``head`` looks like OTLP JSON traces."""
    return head.lstrip().startswith(b"{") and b'"resourceSpans"' in head


def _documents(path):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    try:
        yield json.loads(text)
    except json.JSONDecodeError:
        for line in text.splitlines():  # JSON Lines (collector file exporter)
            if line.strip():
                yield json.loads(line)


def any_value(value):
    """Decode an OTLP ``AnyValue`` object into a plain Python value."""
    if not isinstance(value, dict):
        return value
    if "stringValue" in value:
        return value["stringValue"]
    if "intValue" in value:
        return int(value["intValue"])  # int64 is a JSON string in OTLP
    if "doubleValue" in value:
        return float(value["doubleValue"])
    if "boolValue" in value:
        return bool(value["boolValue"])
    if "arrayValue" in value:
        return [any_value(v) for v in value["arrayValue"].get("values", [])]
    if "kvlistValue" in value:
        return attributes(value["kvlistValue"].get("values", []))
    if "bytesValue" in value:
        return value["bytesValue"]
    return None


def attributes(items):
    """Decode an OTLP ``KeyValue`` list into a dict."""
    return {kv["key"]: any_value(kv.get("value")) for kv in items or [] if "key" in kv}


def _seconds(nanos):
    return int(nanos or 0) / 1e9


def load(path):
    """Parse OTLP JSON at ``path`` into time-sorted events."""
    spans = []  # (span dict, service, resource attrs)
    for doc in _documents(path):
        if not isinstance(doc, dict) or "resourceSpans" not in doc:
            raise ValueError(f"{path} is not OTLP JSON (no resourceSpans)")
        for rs in doc["resourceSpans"]:
            res = attributes((rs.get("resource") or {}).get("attributes"))
            service = res.get("service.name") or res.get("host.name") or "unknown_service"
            # "instrumentationLibrarySpans" is the pre-1.0 name of scopeSpans.
            for ss in rs.get("scopeSpans") or rs.get("instrumentationLibrarySpans") or []:
                spans.extend((span, service) for span in ss.get("spans", []))

    lane_of, parent_of = {}, {}
    for span, service in spans:
        attrs = attributes(span.get("attributes"))
        thread = attrs.get("thread.name") or attrs.get("thread.id")
        lane_of[span.get("spanId")] = f"{service}/{thread}" if thread is not None else service
        parent_of[span.get("spanId")] = span.get("parentSpanId") or None

    depth_cache = {}

    def depth(span_id):
        if span_id not in depth_cache:
            parent = parent_of.get(span_id)
            same_lane = parent in lane_of and lane_of[parent] == lane_of[span_id]
            depth_cache[span_id] = depth(parent) + 1 if same_lane else 0
        return depth_cache[span_id]

    events = []
    for span, service in spans:
        span_id = span.get("spanId")
        lane = lane_of[span_id]
        attrs = attributes(span.get("attributes"))
        status = (span.get("status") or {}).get("code", 0)
        if _STATUS_CODES.get(status, status) == "ERROR":
            attrs["status"] = "ERROR"
            if (span.get("status") or {}).get("message"):
                attrs["status.message"] = span["status"]["message"]

        links = []
        parent = parent_of.get(span_id)
        if parent and lane_of.get(parent, lane) != lane:  # remote / cross-lane parent
            links.append(parent)
        links.extend(link["spanId"] for link in span.get("links") or [] if link.get("spanId"))

        name = span.get("name", "?")
        start = _seconds(span.get("startTimeUnixNano"))
        end = _seconds(span.get("endTimeUnixNano")) or start
        kind, lock = ev_model.lock_marker(name) or (ev_model.SPAN, None)
        span_depth = depth(span_id)
        events.append(TraceEvent(
            lane=lane, name=name, ts=start, dur=max(end - start, 0.0), depth=span_depth,
            vars=attrs or None, kind=kind, group=service, lock=lock, id=span_id,
            links=links,
        ))
        for sev in span.get("events") or []:
            ev_name = sev.get("name", "event")
            ev_kind, ev_lock = ev_model.lock_marker(ev_name) or (ev_model.INSTANT, None)
            events.append(TraceEvent(
                lane=lane, name=ev_name, ts=_seconds(sev.get("timeUnixNano")),
                depth=span_depth + 1, vars=attributes(sev.get("attributes")) or None,
                kind=ev_kind, group=service, lock=ev_lock,
            ))

    events.sort(key=lambda e: e.ts)
    return events
