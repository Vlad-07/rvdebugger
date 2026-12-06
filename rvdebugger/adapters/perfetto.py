"""Adapter for Perfetto traces, via Perfetto's trace processor (SQL).

Needs the optional ``perfetto`` package (``pip install perfetto``). On first
use it fetches the ``trace_processor`` binary pinned to that package from
Perfetto's servers; set ``RVDEBUGGER_TRACE_PROCESSOR`` to the path of a
local ``trace_processor_shell`` to use that instead.

The trace processor reads every format Perfetto supports (``.pftrace``
protobuf, Android systrace, Chrome JSON, ...); this adapter maps its
``slice`` table:

* **lane**: the slice's thread (name, or ``tid-N``), or the track name for
  process-scoped async slices; **group**: the process (name, or ``pid-N``).
* **depth** / **dur** come straight from Perfetto; unfinished slices
  (``dur = -1``) get ``dur = 0``. Slice args become ``vars``.
* **flows** (``flow`` table) become ``links``.
* **locks**: ``LOCK|RELEASE|BLOCKED <mutex>`` slice names (see
  :func:`~rvdebugger.events.lock_marker`), plus Android ART's own
  contention slices — ``Lock contention on <lock> (owner tid: N)`` and
  ``monitor contention with owner <thread> (N) ...`` — which become
  ``lock_blocked`` waits with their ``owner`` lane, enough to spot two
  threads waiting on each other.
"""

import os
import re

from .. import events as ev_model
from ..events import TraceEvent

_SLICES = """
SELECT s.id, s.ts, s.dur, s.name, s.depth, s.arg_set_id, s.track_id,
       tr.name AS track_name, t.utid, t.tid, t.name AS thread_name,
       COALESCE(p1.pid, p2.pid) AS pid, COALESCE(p1.name, p2.name) AS process_name,
       COALESCE(p1.upid, p2.upid) AS upid
FROM slice s
JOIN track tr ON tr.id = s.track_id
LEFT JOIN thread_track tt ON tt.id = s.track_id
LEFT JOIN thread t ON t.utid = tt.utid
LEFT JOIN process p1 ON p1.upid = t.upid
LEFT JOIN process_track pt ON pt.id = s.track_id
LEFT JOIN process p2 ON p2.upid = pt.upid
ORDER BY s.ts
"""
_ARGS = "SELECT arg_set_id, key, display_value FROM args WHERE arg_set_id IN ({})"
_FLOWS = "SELECT slice_out, slice_in FROM flow"
_THREADS = "SELECT tid, name FROM thread WHERE tid IS NOT NULL"

_ART_LOCK = re.compile(r"^Lock contention on (?:an? |the )?(.+?)(?: \(owner tid: (\d+)\))?$")
_ART_MONITOR = re.compile(r"^monitor contention with owner (.+?) \((\d+)\)(?: at (.+?))?"
                          r"(?: waiters=\d+)?(?: blocking from .*)?$")
_ARG_PREFIXES = ("args.", "debug.")


def sniff(head):
    """True if ``head`` looks like a Perfetto protobuf trace.

    A trace starts with field 1 (``packet``, length-delimited: tag ``0x0a``)
    followed by a varint length. Text that merely begins with a newline is
    rejected: a trace's first bytes are not valid UTF-8 text, or at least the
    byte after the tag is not more whitespace / the start of JSON.
    """
    if head[:1] != b"\x0a" or len(head) < 2:
        return False
    try:
        head.decode("utf-8")
    except UnicodeDecodeError:
        return True
    rest = head[1:].lstrip()
    return not head[1:2].isspace() and rest[:1] not in (b"{", b"[")


def _trace_processor(path):
    try:
        from perfetto.trace_processor import TraceProcessor, TraceProcessorConfig
    except ImportError:
        raise ValueError("Perfetto traces need the perfetto package: "
                         "pip install perfetto") from None
    bin_path = os.environ.get("RVDEBUGGER_TRACE_PROCESSOR")
    return TraceProcessor(trace=str(path), config=TraceProcessorConfig(bin_path=bin_path))


def _arg_key(key):
    for prefix in _ARG_PREFIXES:
        if key.startswith(prefix):
            return key[len(prefix):]
    return key


def _number(text):
    """Numeric arg values come back as display strings; restore int/float."""
    for cast in (int, float):
        try:
            return cast(text)
        except (TypeError, ValueError):
            pass
    return text


def contention_lock(name, lane_of_tid):
    """``(lock, owner lane)`` for an Android ART contention slice name, else None."""
    match = _ART_LOCK.match(name)
    if match:
        lock, tid = match.groups()
        return lock, lane_of_tid.get(int(tid)) if tid else None
    match = _ART_MONITOR.match(name)
    if match:
        owner_name, tid, site = match.groups()
        return (f"monitor at {site}" if site else "monitor",
                lane_of_tid.get(int(tid), owner_name))
    return None


def load(path):
    """Load the Perfetto-readable trace at ``path`` into time-sorted events."""
    tp = _trace_processor(path)
    try:
        rows = list(tp.query(_SLICES))
        arg_sets = sorted({r.arg_set_id for r in rows if r.arg_set_id is not None})
        args = {}
        for start in range(0, len(arg_sets), 500):  # keep IN (...) lists bounded
            chunk = ",".join(str(a) for a in arg_sets[start:start + 500])
            for a in tp.query(_ARGS.format(chunk)):
                args.setdefault(a.arg_set_id, {})[_arg_key(a.key)] = _number(a.display_value)
        flows = [(f.slice_out, f.slice_in) for f in tp.query(_FLOWS)]
        thread_rows = list(tp.query(_THREADS))
    finally:
        tp.close()

    # Lane names: unique per thread (utid) / async track.
    lane_of_key, used = {}, set()
    for r in rows:
        key = ("thread", r.utid) if r.utid is not None else ("track", r.track_id)
        if key in lane_of_key:
            continue
        if r.utid is not None:
            lane = r.thread_name or f"tid-{r.tid}"
            if lane in used:
                lane = f"{lane}-{r.tid}"
        else:
            lane = r.track_name or f"track-{r.track_id}"
            if lane in used:
                lane = f"{lane}-{r.track_id}"
        used.add(lane)
        lane_of_key[key] = lane
    lane_of_tid = {r.tid: lane_of_key[("thread", r.utid)]
                   for r in rows if r.utid is not None and r.tid is not None}
    for t in thread_rows:  # owners may be threads with no slices of their own
        lane_of_tid.setdefault(t.tid, t.name or f"tid-{t.tid}")

    links = {}
    for out_id, in_id in flows:
        links.setdefault(in_id, []).append(f"pf:{out_id}")

    events = []
    for r in rows:
        key = ("thread", r.utid) if r.utid is not None else ("track", r.track_id)
        name = r.name or "?"
        kind, lock, owner = ev_model.SPAN, None, None
        marker = ev_model.lock_marker(name)
        if marker:
            kind, lock = marker
        else:
            contention = contention_lock(name, lane_of_tid)
            if contention:
                kind, (lock, owner) = ev_model.LOCK_BLOCKED, contention
        if r.process_name:
            group = r.process_name
        else:
            group = f"pid-{r.pid}" if r.pid is not None else "system"
        events.append(TraceEvent(
            lane=lane_of_key[key], name=name, ts=r.ts / 1e9,
            dur=max(r.dur, 0) / 1e9, depth=r.depth or 0,
            vars=args.get(r.arg_set_id), kind=kind, group=group, lock=lock,
            owner=owner, id=f"pf:{r.id}", links=links.get(r.id, ()),
        ))
    return events
