"""Replay recorded traces onto a VisualDebugger.

Traces in any supported format are first loaded into the common
:class:`~rvdebugger.events.TraceEvent` model by an adapter
(:func:`rvdebugger.adapters.load_trace`); :func:`replay_trace` then draws
them, using :func:`rvdebugger.analysis.analyze_locks` for lock holding,
wait times, and deadlocks. Nothing here depends on the source format.

:func:`load_chrome_trace` and :func:`rename_dummy_threads` are kept for
backward compatibility; they live in :mod:`rvdebugger.adapters.chrome`.
"""

import re
from collections import defaultdict

import rerun as rr

from . import events as ev_model
from .adapters import chrome
from .adapters.chrome import rename_dummy_threads, short_name as _short_name
from .analysis import analyze_locks
from .events import TraceEvent

__all__ = ["load_chrome_trace", "rename_dummy_threads", "replay_trace"]


def load_chrome_trace(path):
    """Parse a Chrome Trace Event JSON file into :class:`TraceEvent`, sorted by ``ts``.

    Equivalent to ``load_trace(path, format="chrome")``; see
    :func:`rvdebugger.adapters.chrome.load`.
    """
    return chrome.load(path)


def _as_event(ev):
    """Accept the pre-``TraceEvent`` dict shape (``thread``/``counter`` keys)."""
    if isinstance(ev, TraceEvent):
        return ev
    kind, lock = (ev_model.COUNTER if ev.get("counter") else ev_model.SPAN), None
    marker = ev_model.lock_marker(ev["name"]) if kind != ev_model.COUNTER else None
    if marker:
        kind, lock = marker
    return TraceEvent(lane=ev["thread"], name=ev["name"], ts=ev["ts"],
                      dur=ev.get("dur", 0.0), depth=ev.get("depth", 0),
                      vars=ev.get("vars"), kind=kind, group=ev.get("group"),
                      lock=lock)


def _draw_deadlock(step_a, step_b):
    """Mark two mutually-blocked steps with a red deadlock node and links."""
    x = (step_a.x + step_b.x) / 2
    y = (step_a.y + step_b.y) / 2
    z = (step_a.z + step_b.z) / 2 + 1.2
    tag = re.sub(r"[^\w-]", "_", f"{step_a.thread_id}_{step_b.thread_id}")
    rr.log(
        f"deadlock_{tag}",
        rr.Points3D(positions=[[x, y, z]], radii=[0.35],
                    colors=[[255, 0, 0]], labels=["DEADLOCK DETECTED"]),
    )
    rr.log(
        f"deadlock_{tag}/links",
        rr.LineStrips3D(
            strips=[[[step_a.x, step_a.y, step_a.z], [x, y, z]],
                    [[step_b.x, step_b.y, step_b.z], [x, y, z]]],
            colors=[[255, 0, 0]], radii=[0.05],
        ),
    )


def replay_trace(debugger, events, *, min_duration=0.0, max_depth=None,
                 label_fn=_short_name):
    """Feed time-sorted ``events`` (:class:`TraceEvent`) to ``debugger``.

    Construct the debugger with ``step_delay=0`` so the replay is instant.
    Events shorter than ``min_duration`` seconds or deeper than ``max_depth``
    are skipped. Lock events always replay, as lock operations; steps between
    an acquire and its release are drawn as holding the lock. A
    ``lock_blocked`` step gets a duration bar for the time spent waiting,
    and each deadlock found by :func:`~rvdebugger.analysis.analyze_locks` is
    drawn as a red ``DEADLOCK DETECTED`` node linking the two waiting steps.
    Each event's ``group`` is passed through, so groups land on separate
    planes, and each cross-lane ``links`` entry whose source was drawn
    becomes an arrow (:meth:`VisualDebugger.add_link`).

    Variables: an event's ``vars`` become the step's ``state``, feeding the
    labels and the per-thread watch panel. ``counter`` events draw no step;
    their values ride along on the lane's next drawn step. Returns the
    number of steps drawn.
    """
    events = [_as_event(ev) for ev in events]
    locks = analyze_locks(events)
    deadlocks_at = defaultdict(list)  # later event index -> [earlier index]
    for later, earlier in locks.deadlocks:
        deadlocks_at[later].append(earlier)

    pending = defaultdict(dict)  # lane -> counter vars awaiting a step
    steps = {}                   # event index -> drawn StepNode
    by_id = {}                   # event id -> drawn StepNode
    waiting = defaultdict(list)  # event id not drawn yet -> [linked StepNode]

    def link(src, dst):
        if src.thread_id != dst.thread_id:  # same-lane order is the flow line
            debugger.add_link(src, dst)

    for i, ev in enumerate(events):
        if ev.kind == ev_model.COUNTER:
            pending[ev.lane].update(ev.vars or {})
            continue
        if not ev.is_lock:
            if ev.dur < min_duration:
                continue
            if max_depth is not None and ev.depth > max_depth:
                continue

        state = {**pending.pop(ev.lane, {}), **(ev.vars or {})} or None
        if ev.is_lock:
            step = debugger.add_step(
                ev.lane, ev.name.lower(), timestamp=ev.ts, depth=ev.depth,
                duration=locks.waits.get(i), has_lock=i in locks.holding,
                lock_acquired=ev.kind == ev_model.LOCK_ACQUIRE,
                lock_released=ev.kind == ev_model.LOCK_RELEASE,
                lock_name=ev.lock, state=state, group=ev.group,
            )
        else:
            step = debugger.add_step(
                ev.lane, label_fn(ev.name), timestamp=ev.ts, depth=ev.depth,
                duration=ev.dur, has_lock=i in locks.holding, state=state,
                group=ev.group,
            )
        steps[i] = step
        for earlier in deadlocks_at.get(i, ()):
            _draw_deadlock(step, steps[earlier])
        for src_id in ev.links:
            if src_id in by_id:
                link(by_id[src_id], step)
            else:  # the cause is drawn later (or filtered out)
                waiting[src_id].append(step)
        if ev.id is not None:
            by_id[ev.id] = step
            for dst in waiting.pop(ev.id, ()):
                link(step, dst)
    return len(steps)
