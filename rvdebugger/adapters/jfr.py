"""Adapter for Java Flight Recorder recordings, via ``jfr print --json``.

Convert a recording first (``jfr`` ships with the JDK)::

    jfr print --json --stack-depth 64 recording.jfr > recording.json

Mapping (one plane, group ``jvm``; one lane per Java thread):

* ``jdk.ExecutionSample`` / ``jdk.NativeMethodSample`` stack samples become
  nested spans per thread — a flame chart over time
  (:func:`~rvdebugger.events.samples_to_spans`).
* ``jdk.JavaMonitorEnter`` (a contended ``synchronized`` enter) becomes a
  ``lock_blocked`` wait on ``<Class>@<address>`` whose ``owner`` is the
  recorded ``previousOwner`` thread, so two threads waiting on each other's
  monitors are flagged as a deadlock (as long as both waits ended and were
  recorded; JFR only writes an event once it completes).
* ``jdk.ThreadPark`` on a ``java.util.concurrent`` lock (``parkedClass`` set)
  becomes a ``lock_blocked`` wait without an owner; other parks are spans.
* Any other event with a thread and a duration (``jdk.ThreadSleep``,
  ``jdk.JavaMonitorWait``, ``jdk.SocketRead``, ``jdk.FileWrite``, ...) becomes
  a span named after its type, with its scalar fields as ``vars``.

JFR records no lock acquisitions or releases, only contended waits above a
threshold (20 ms by default; lower it with
``-XX:StartFlightRecording:settings=profile`` or a custom ``.jfc``).
"""

import json
import re
import statistics
from datetime import datetime

from .. import events as ev_model
from ..events import TraceEvent, assign_depths, samples_to_spans

GROUP = "jvm"
_SAMPLE_TYPES = frozenset({"jdk.ExecutionSample", "jdk.NativeMethodSample"})
_SKIP_FIELDS = frozenset({"startTime", "duration", "eventThread", "stackTrace",
                          "sampledThread"})
_TIMESTAMP = re.compile(r"^(.*T\d\d:\d\d(?::\d\d)?)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?$")
_DURATION = re.compile(r"^(-)?P(?:(\d+)D)?(?:T(?:(-?\d+)H)?(?:(-?\d+)M)?(?:(-?[\d.]+)S)?)?$")
_DEFAULT_INTERVAL = 0.020  # JFR's default execution sampling period


def sniff(head):
    """True if ``head`` looks like ``jfr print --json`` output."""
    return head.lstrip().startswith(b"{") and b'"recording"' in head


def parse_timestamp(value):
    """Seconds since the epoch for a JFR timestamp (ISO-8601 string or epoch nanos)."""
    if isinstance(value, (int, float)):
        return value / 1e9
    match = _TIMESTAMP.match(value)
    if not match:
        raise ValueError(f"unrecognized JFR timestamp {value!r}")
    base, frac, zone = match.groups()
    zone = "+00:00" if zone in (None, "Z") else zone
    seconds = datetime.fromisoformat(base + zone).timestamp()
    return seconds + (int(frac) / 10 ** len(frac) if frac else 0.0)


def parse_duration(value):
    """Seconds for a JFR duration (ISO-8601 ``PT…S`` string or nanos)."""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return value / 1e9
    match = _DURATION.match(value)
    if not match:
        raise ValueError(f"unrecognized JFR duration {value!r}")
    neg, days, hours, minutes, secs = match.groups()
    total = (int(days or 0) * 86400 + int(hours or 0) * 3600 + int(minutes or 0) * 60
             + float(secs or 0))
    return -total if neg else total


def _text(value):
    """A JFR symbol/string field: plain string, ``{"string": ...}``, or a named struct."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("string", "name"):
            if key in value:
                return _text(value[key])
        return None  # some other struct (a thread, a stack trace, ...)
    return str(value)


def class_name(cls, *, simple=False):
    """Dotted (or simple) name of a JFR class struct (``java/lang/Object`` form)."""
    name = (_text(cls) or "?").replace("/", ".")
    return name.rsplit(".", 1)[-1] if simple else name


def frame_name(frame):
    """``Class.method`` for one stack frame."""
    method = frame.get("method") or {}
    return f"{class_name(method.get('type'), simple=True)}.{_text(method.get('name')) or '?'}"


def _scalar_vars(values):
    out = {}
    for key, value in values.items():
        if key in _SKIP_FIELDS or value is None:
            continue
        if isinstance(value, (str, int, float, bool)):
            out[key] = value
        elif isinstance(value, dict):  # a class / thread / symbol struct
            text = _text(value) or value.get("javaName") or value.get("osName")
            if text is not None:
                out[key] = text.replace("/", ".") if isinstance(text, str) else text
    return out or None


class _Lanes:
    """Stable, unique lane names for JFR thread structs."""

    def __init__(self):
        self._by_key, self._used = {}, set()

    def __call__(self, thread):
        if not isinstance(thread, dict):
            return None
        key = thread.get("javaThreadId", thread.get("osThreadId"))
        if key in self._by_key:
            return self._by_key[key]
        name = thread.get("javaName") or thread.get("osName") or f"thread-{key}"
        if name in self._used:
            name = f"{name}-{key}"
        self._used.add(name)
        self._by_key[key] = name
        return name


def load(path):
    """Parse ``jfr print --json`` output at ``path`` into time-sorted events."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    try:
        records = data["recording"]["events"]
    except (KeyError, TypeError):
        raise ValueError(f"{path} is not `jfr print --json` output") from None

    lanes = _Lanes()
    samples = {}  # lane -> [(ts, frames root->leaf)]
    events = []
    for record in records:
        etype = record.get("type", "")
        values = record.get("values") or {}
        if etype in _SAMPLE_TYPES:
            lane = lanes(values.get("sampledThread"))
            frames = (values.get("stackTrace") or {}).get("frames") or []
            if lane and frames:
                samples.setdefault(lane, []).append(
                    (parse_timestamp(values["startTime"]),
                     [frame_name(fr) for fr in reversed(frames)]))
            continue

        lane = lanes(values.get("eventThread"))
        dur = parse_duration(values.get("duration"))
        if lane is None or "startTime" not in values or dur <= 0:
            continue
        ts = parse_timestamp(values["startTime"])
        short = etype.rsplit(".", 1)[-1]
        address = values.get("address")
        address = f"{address:#x}" if isinstance(address, int) else address

        if etype == "jdk.JavaMonitorEnter":
            lock = f"{class_name(values.get('monitorClass'), simple=True)}@{address}"
            events.append(TraceEvent(
                lane=lane, name=f"BLOCKED {lock}", ts=ts, dur=dur, group=GROUP,
                kind=ev_model.LOCK_BLOCKED, lock=lock,
                owner=lanes(values.get("previousOwner")),
                vars={"monitorClass": class_name(values.get("monitorClass"))},
            ))
        elif etype == "jdk.ThreadPark" and values.get("parkedClass"):
            lock = f"{class_name(values.get('parkedClass'), simple=True)}@{address}"
            events.append(TraceEvent(
                lane=lane, name=f"BLOCKED {lock}", ts=ts, dur=dur, group=GROUP,
                kind=ev_model.LOCK_BLOCKED, lock=lock,
                vars={"parkedClass": class_name(values.get("parkedClass"))},
            ))
        else:
            events.append(TraceEvent(lane=lane, name=short, ts=ts, dur=dur, group=GROUP,
                                     vars=_scalar_vars(values)))

    gaps = [b[0] - a[0] for lane_samples in samples.values()
            for a, b in zip(sorted(lane_samples), sorted(lane_samples)[1:]) if b[0] > a[0]]
    interval = min(max(statistics.median(gaps), 0.001), 0.1) if gaps else _DEFAULT_INTERVAL
    for lane, lane_samples in samples.items():
        events.extend(samples_to_spans(lane_samples, interval=interval, lane=lane,
                                       group=GROUP))

    assign_depths(events)  # waits/spans nest under the sampled frames they hit
    events.sort(key=lambda e: e.ts)
    return events
