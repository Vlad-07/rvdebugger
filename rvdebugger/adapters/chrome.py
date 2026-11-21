"""Adapter for Chrome Trace Event Format JSON.

Works with the ``traceEvents`` JSON emitted by viztracer, ``torch.profiler``,
``chrome://tracing``, and other Trace Event Format producers. Parsed events:
complete events (``ph: "X"``), matched begin/end pairs (``ph: "B"``/``"E"``),
instant events (``ph: "i"``), and counters (``ph: "C"``). ``thread_name`` /
``process_name`` metadata label the lanes and groups; everything else is
skipped.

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
_LOCK_MARKER = re.compile(r"^(LOCK|RELEASE|BLOCKED)\s+(.+)$")
_MARKER_KINDS = {
    "LOCK": ev_model.LOCK_ACQUIRE,
    "RELEASE": ev_model.LOCK_RELEASE,
    "BLOCKED": ev_model.LOCK_BLOCKED,
}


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

    Lanes are thread names (``tid-N`` when unnamed, ``<name>-<tid>`` on
    duplicates); groups are process names (``pid-N`` when unnamed).
    ``ts``/``dur`` are converted from the format's microseconds to seconds,
    and ``depth`` is recovered from event nesting. ``Dummy-N`` thread names
    are repaired via :func:`rename_dummy_threads`.

    Variables: function arguments recorded in ``args.func_args`` (viztracer's
    ``log_func_args=True``) become the event's ``vars``; variable samples —
    counter events (``ph: "C"``, viztracer ``log_var`` with numbers) and
    ``log_var`` instants carrying ``args.object`` — become ``counter`` events
    whose ``vars`` hold the sampled values.
    """
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    raw = data.get("traceEvents") if isinstance(data, dict) else data
    if not isinstance(raw, list):
        raise ValueError(f"{path} is not Chrome Trace Event JSON (no traceEvents list)")
    rename_dummy_threads(raw)

    thread_names = {}
    process_names = {}
    per_thread = defaultdict(list)   # (pid, tid) -> [(ts_us, dur_us, name, vars, kind)]
    open_stacks = defaultdict(list)  # (pid, tid) -> [(name, ts_us)] for B/E

    for ev in sorted(raw, key=lambda e: e.get("ts", 0)):
        ph = ev.get("ph")
        key = (ev.get("pid", 0), ev.get("tid", 0))
        args = ev.get("args")
        func_args = args.get("func_args") if isinstance(args, dict) else None
        if func_args:
            func_args = {k: _coerce(v) for k, v in func_args.items()}
        if ph == "X":
            per_thread[key].append((ev["ts"], ev.get("dur", 0),
                                    ev.get("name", "?"), func_args, ev_model.SPAN))
        elif ph == "i":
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
        elif ph == "M" and ev.get("name") == "thread_name":
            thread_names[key] = ev.get("args", {}).get("name", "")
        elif ph == "M" and ev.get("name") == "process_name":
            process_names[key[0]] = ev.get("args", {}).get("name", "")

    events = []
    seen_names = set()
    for key, items in per_thread.items():
        lane = thread_names.get(key) or f"tid-{key[1]}"
        if lane in seen_names:  # disambiguate duplicate thread names
            lane = f"{lane}-{key[1]}"
        seen_names.add(lane)
        group = process_names.get(key[0]) or f"pid-{key[0]}"

        # Parents sort before their children ((ts, -dur)); depth = how many
        # enclosing events are still open when this one starts.
        ends = []
        for ts, dur, name, ev_vars, kind in sorted(items, key=lambda e: (e[0], -e[1])):
            while ends and ends[-1] <= ts:
                ends.pop()
            lock = None
            marker = _LOCK_MARKER.match(name) if kind != ev_model.COUNTER else None
            if marker:
                kind, lock = _MARKER_KINDS[marker.group(1)], marker.group(2)
            events.append(TraceEvent(
                lane=lane, name=name, ts=ts / 1e6, dur=dur / 1e6,
                depth=len(ends), vars=ev_vars, kind=kind, group=group, lock=lock,
            ))
            ends.append(ts + dur)

    events.sort(key=lambda e: e.ts)
    return events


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
