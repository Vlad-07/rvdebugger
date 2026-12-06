"""Adapter for Chrome Trace Event Format JSON.

Works with the ``traceEvents`` JSON emitted by viztracer, ``torch.profiler``,
``chrome://tracing``, and other Trace Event Format producers. Parsed events:
complete events (``ph: "X"``), matched begin/end pairs (``ph: "B"``/``"E"``),
instant events (``ph: "i"``), counters (``ph: "C"``), and flow events
(``ph: "s"``/``"t"``/``"f"``, as links). ``thread_name`` / ``process_name``
metadata label the lanes and groups; everything else is skipped.

Lock semantics: the format has no notion of locks, so this adapter uses a
marker convention — events named ``LOCK <mutex>``, ``RELEASE <mutex>``, or
``BLOCKED <mutex>`` (however produced; e.g. viztracer's ``log_instant``)
become ``lock_acquire`` / ``lock_release`` / ``lock_blocked`` events. See
``examples/make_lock_trace.py`` for a workload instrumented this way.
"""

import ast
import json
import re
from collections import defaultdict

from .. import events as ev_model
from ..events import TraceEvent

_DUMMY_NAME = re.compile(r"^Dummy-\d+$")


def sniff(head):
    """True if ``head`` (the file's first bytes) looks like Chrome trace JSON."""
    text = head.lstrip()
    if text.startswith(b"{"):
        return b'"traceEvents"' in text
    return text.startswith(b"[") and b'"ph"' in text


def rename_dummy_threads(raw_events):
    """Rename ``Dummy-N`` thread_name metadata to each thread's entry function.

    viztracer on Python 3.12+ cannot capture ``threading.Thread`` names and
    records helper threads as ``Dummy-N``. Each such thread is renamed to its
    entry point — the longest complete event outside ``threading.py`` — with
    ``-2``/``-3`` suffixes on duplicates, so lanes stay readable in any Trace
    Event viewer. Mutates and returns ``raw_events``.
    """
    entry = {}  # (pid, tid) -> (dur, function short name)
    for ev in raw_events:
        if ev.get("ph") != "X" or "threading.py" in ev.get("name", ""):
            continue
        key = (ev.get("pid"), ev.get("tid"))
        if ev.get("dur", 0) > entry.get(key, (0,))[0]:
            entry[key] = (ev["dur"], short_name(ev.get("name", "?")))

    used = {}
    for ev in raw_events:
        if ev.get("ph") != "M" or ev.get("name") != "thread_name":
            continue
        args = ev.get("args", {})
        key = (ev.get("pid"), ev.get("tid"))
        if _DUMMY_NAME.match(args.get("name", "")) and key in entry:
            base = entry[key][1]
            used[base] = used.get(base, 0) + 1
            args["name"] = base if used[base] == 1 else f"{base}-{used[base]}"
    return raw_events


def load(path):
    """Parse the Chrome trace at ``path`` into :class:`TraceEvent`, sorted by ``ts``.

    See :func:`parse` for how events are mapped.
    """
    return parse(read_raw(path))


def read_raw(path):
    """Return the ``traceEvents`` list (and the top-level dict, if any) at ``path``."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    raw = data.get("traceEvents") if isinstance(data, dict) else data
    if not isinstance(raw, list):
        raise ValueError(f"{path} is not Chrome Trace Event JSON (no traceEvents list)")
    return raw


def parse(raw, *, thread_names=None, process_names=None, ts_offset=0.0):
    """Map raw Trace Event dicts to :class:`TraceEvent`, sorted by ``ts``.

    Lanes are thread names (``tid-N`` when unnamed, ``<name>-<tid>`` on
    duplicates); groups are process names (``pid-N`` when unnamed).
    ``thread_names`` (``{(pid, tid): name}``) and ``process_names``
    (``{pid: name}``) override the trace's own metadata — dialects such as
    :mod:`~rvdebugger.adapters.torch` use them to name GPU lanes.
    ``ts``/``dur`` are converted from the format's microseconds to seconds
    (plus ``ts_offset`` seconds), and ``depth`` is recovered from event
    nesting. ``Dummy-N`` thread names are repaired via
    :func:`rename_dummy_threads`.

    Variables: function arguments recorded in ``args.func_args`` (viztracer's
    ``log_func_args=True``) become the event's ``vars``; variable samples —
    counter events (``ph: "C"``, viztracer ``log_var`` with numbers) and
    ``log_var`` instants carrying ``args.object`` — become ``counter`` events
    whose ``vars`` hold the sampled values.

    Flows: ``ph: "s"``/``"t"``/``"f"`` events with the same ``id`` (and
    ``cat``) are bound to the slice enclosing each point (or, failing that,
    the next slice to start on that thread) and become ``links`` from each
    step of the flow to the next.
    """
    rename_dummy_threads(raw)

    names = {}
    groups = {}
    per_thread = defaultdict(list)   # (pid, tid) -> [(ts_us, dur_us, name, vars, kind)]
    open_stacks = defaultdict(list)  # (pid, tid) -> [(name, ts_us)] for B/E
    flow_points = defaultdict(list)  # (cat, id) -> [(ts_us, order, (pid, tid))]

    for order, ev in enumerate(sorted(raw, key=lambda e: e.get("ts", 0))):
        ph = ev.get("ph")
        key = (ev.get("pid", 0), ev.get("tid", 0))
        args = ev.get("args")
        func_args = args.get("func_args") if isinstance(args, dict) else None
        if func_args:
            func_args = {k: _coerce(v) for k, v in func_args.items()}
        if ph == "X":
            per_thread[key].append((ev["ts"], ev.get("dur", 0),
                                    ev.get("name", "?"), func_args, ev_model.SPAN))
        elif ph in ("i", "I"):
            name = ev.get("name", "?")
            if isinstance(args, dict) and set(args) == {"object"}:
                # viztracer log_var with a non-numeric value
                per_thread[key].append((ev["ts"], 0, name,
                                        {name: _coerce(args["object"])},
                                        ev_model.COUNTER))
            else:
                per_thread[key].append((ev["ts"], 0, name, func_args,
                                        ev_model.INSTANT))
        elif ph == "C" and isinstance(args, dict):
            name = ev.get("name", "?")
            values = args if len(args) > 1 else {name: next(iter(args.values()))}
            per_thread[key].append((ev["ts"], 0, name, values, ev_model.COUNTER))
        elif ph == "B":
            open_stacks[key].append((ev.get("name", "?"), ev["ts"]))
        elif ph == "E" and open_stacks[key]:
            name, start = open_stacks[key].pop()
            per_thread[key].append((start, ev["ts"] - start, name, None, ev_model.SPAN))
        elif ph in ("s", "t", "f") and "id" in ev:
            flow_points[(ev.get("cat"), ev["id"])].append((ev["ts"], order, key))
        elif ph == "M" and ev.get("name") == "thread_name":
            names[key] = (ev.get("args") or {}).get("name", "")
        elif ph == "M" and ev.get("name") == "process_name":
            groups[key[0]] = (ev.get("args") or {}).get("name", "")
    names.update(thread_names or {})
    groups.update(process_names or {})

    events = []
    placed = {}  # (pid, tid) -> [(ts_us, end_us, depth, TraceEvent)] for flow binding
    seen_names = set()
    for key, items in per_thread.items():
        lane = names.get(key) or f"tid-{key[1]}"
        if lane in seen_names:  # disambiguate duplicate thread names
            lane = f"{lane}-{key[1]}"
        seen_names.add(lane)
        group = groups.get(key[0]) or f"pid-{key[0]}"

        # Parents sort before their children ((ts, -dur)); depth = how many
        # enclosing events are still open when this one starts.
        ends = []
        for ts, dur, name, ev_vars, kind in sorted(items, key=lambda e: (e[0], -e[1])):
            while ends and ends[-1] <= ts:
                ends.pop()
            lock = None
            marker = ev_model.lock_marker(name) if kind != ev_model.COUNTER else None
            if marker:
                kind, lock = marker
            event = TraceEvent(
                lane=lane, name=name, ts=ts / 1e6 + ts_offset, dur=dur / 1e6,
                depth=len(ends), vars=ev_vars, kind=kind, group=group, lock=lock,
            )
            events.append(event)
            if kind != ev_model.COUNTER:
                placed.setdefault(key, []).append((ts, ts + dur, len(ends), event))
            ends.append(ts + dur)

    _bind_flows(flow_points, placed)
    events.sort(key=lambda e: e.ts)
    return events


def _bind_flows(flow_points, placed):
    """Turn flow points into ``links`` between the slices they bind to."""
    next_id = 0
    for points in flow_points.values():
        chain = []
        for ts, _, key in sorted(points):
            slices = placed.get(key, ())
            enclosing = [s for s in slices if s[0] <= ts <= s[1]]
            if enclosing:  # innermost enclosing slice
                target = max(enclosing, key=lambda s: (s[2], s[0]))[3]
            else:          # else the next slice to start on that thread
                later = [s for s in slices if s[0] >= ts]
                target = min(later, key=lambda s: (s[0], s[2]))[3] if later else None
            if target is not None and (not chain or chain[-1] is not target):
                chain.append(target)
        for src, dst in zip(chain, chain[1:]):
            if src.id is None:
                src.id = f"chrome:{next_id}"
                next_id += 1
            if src.id not in dst.links:
                dst.links = dst.links + (src.id,)


def _coerce(value):
    """Best-effort recovery of viztracer's repr()-style values via ast.literal_eval."""
    if not isinstance(value, str):
        return value
    try:
        return ast.literal_eval(value)
    except (ValueError, SyntaxError):
        return value


def short_name(name):
    """Strip viztracer-style ``func (/path/file.py:12)`` location suffixes."""
    return name.split(" (")[0]
