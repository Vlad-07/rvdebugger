"""Format-agnostic trace event model shared by every trace adapter.

Adapters (``rvdebugger.adapters``) parse a specific trace format into a flat,
time-sorted list of :class:`TraceEvent`; the analyses (``rvdebugger.analysis``)
and the replay (``rvdebugger.trace.replay_trace``) only ever see this model,
so supporting a new format never touches the renderer.

The module also holds small helpers adapters share: the ``LOCK`` /
``RELEASE`` / ``BLOCKED <mutex>`` naming convention (:func:`lock_marker`),
call-depth recovery from nesting (:func:`assign_depths`), and turning
sampled call stacks into spans (:func:`samples_to_spans`).
"""

import re
from collections import defaultdict
from dataclasses import dataclass

# Event kinds.
SPAN = "span"                  # has a duration (function call, OTel span, ...)
INSTANT = "instant"            # zero-duration marker
COUNTER = "counter"            # variable sample; rides along on the next step
LOCK_ACQUIRE = "lock_acquire"  # ``lock`` was acquired
LOCK_RELEASE = "lock_release"  # ``lock`` was released
LOCK_BLOCKED = "lock_blocked"  # waited for ``lock`` (failed, timed out, or contended)

KINDS = frozenset({SPAN, INSTANT, COUNTER, LOCK_ACQUIRE, LOCK_RELEASE, LOCK_BLOCKED})
LOCK_KINDS = frozenset({LOCK_ACQUIRE, LOCK_RELEASE, LOCK_BLOCKED})


@dataclass
class TraceEvent:
    """One event of a recorded trace, independent of its source format.

    ``lane`` identifies the execution context drawn as one lane (a thread,
    goroutine, CUDA stream, ...) and must be unique across the whole trace.
    ``group`` is the coarser context it belongs to (process, service, host);
    each distinct group gets its own plane in the scene. ``ts`` and ``dur``
    are seconds (``ts`` since the epoch, or any common origin). ``depth`` is
    the 0-based call-stack depth. ``vars`` holds variable values: function
    arguments for a span, sampled values for a ``counter``.

    Locks: ``lock`` names the mutex for the ``lock_*`` kinds. A
    ``lock_blocked`` event with ``dur > 0`` covers the wait itself
    (``[ts, ts + dur]``); with ``dur == 0`` it marks the end of a wait that
    started with the enclosing span. ``owner`` is the lane known to hold
    ``lock`` during that wait, when the format records it (JFR, Android).

    Causality: ``id`` is an optional unique event id; ``links`` lists ids of
    earlier events that caused this one (a CUDA launch for its kernel, a
    remote parent span, the goroutine that woke this one). Cross-lane links
    are drawn as arrows.
    """

    lane: str
    name: str
    ts: float
    dur: float = 0.0
    depth: int = 0
    vars: dict | None = None
    kind: str = SPAN
    group: str | None = None
    lock: str | None = None
    owner: str | None = None
    id: str | None = None
    links: tuple = ()

    def __post_init__(self):
        if self.kind not in KINDS:
            raise ValueError(f"unknown event kind {self.kind!r}")
        if self.kind in LOCK_KINDS and not self.lock:
            raise ValueError(f"{self.kind} event needs a lock name")
        self.links = tuple(self.links)

    @property
    def is_lock(self):
        """True for lock acquire / release / blocked events."""
        return self.kind in LOCK_KINDS

    @property
    def end(self):
        """End time in seconds (``ts + dur``)."""
        return self.ts + self.dur


_LOCK_MARKER = re.compile(r"^(LOCK|RELEASE|BLOCKED)\s+(.+)$")
_MARKER_KINDS = {"LOCK": LOCK_ACQUIRE, "RELEASE": LOCK_RELEASE, "BLOCKED": LOCK_BLOCKED}


def lock_marker(name):
    """``(kind, lock)`` if ``name`` follows ``LOCK|RELEASE|BLOCKED <mutex>``, else None.

    Formats without native lock events (Chrome JSON, OTel, Perfetto, Go)
    use this convention: emit an instant/span/log named e.g. ``LOCK mutex1``.
    """
    match = _LOCK_MARKER.match(name)
    if not match:
        return None
    return _MARKER_KINDS[match.group(1)], match.group(2)


def assign_depths(events):
    """Set each event's ``depth`` from how its span nests within its lane.

    Parents sort before their children (by ``(ts, -dur)``); an event's
    depth is the number of enclosing events still open when it starts.
    Counters are ignored. Mutates the events and returns them.
    """
    by_lane = defaultdict(list)
    for ev in events:
        if ev.kind != COUNTER:
            by_lane[ev.lane].append(ev)
    for lane_events in by_lane.values():
        ends = []
        for ev in sorted(lane_events, key=lambda e: (e.ts, -e.dur)):
            while ends and ends[-1] <= ev.ts:
                ends.pop()
            ev.depth = len(ends)
            ends.append(ev.end)
    return events


def samples_to_spans(samples, *, interval, lane, group=None, max_gap=None):
    """Turn periodic stack samples of one lane into nested spans (a flame chart).

    ``samples`` is an iterable of ``(ts, frames)`` with ``frames`` ordered
    root → leaf. A frame stays open while consecutive samples share it at
    the same depth; it closes at the first sample that differs. A sample
    covers ``interval`` seconds; a gap longer than ``max_gap`` (default
    ``2 * interval``) between samples closes every open frame, since the
    lane was not running. Returns :class:`TraceEvent` spans.
    """
    max_gap = 2 * interval if max_gap is None else max_gap
    spans = []
    open_frames = []  # [(name, start)]
    last_ts = None

    def close_from(depth, at):
        while len(open_frames) > depth:
            name, start = open_frames.pop()
            spans.append(TraceEvent(lane=lane, name=name, ts=start, dur=at - start,
                                    depth=len(open_frames), group=group))

    for ts, frames in sorted(samples, key=lambda s: s[0]):
        if last_ts is not None and ts - last_ts > max_gap:
            close_from(0, last_ts + interval)
        common = 0
        while (common < len(open_frames) and common < len(frames)
               and open_frames[common][0] == frames[common]):
            common += 1
        close_from(common, ts)
        for name in frames[common:]:
            open_frames.append((name, ts))
        last_ts = ts
    if last_ts is not None:
        close_from(0, last_ts + interval)
    spans.sort(key=lambda e: (e.ts, e.depth))
    return spans
