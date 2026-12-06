"""Format-agnostic analyses over :class:`~rvdebugger.events.TraceEvent` lists.

Analyses only read the common event model, so they work for every trace
adapter. Results refer to events by their index in the analyzed list.
"""

from collections import defaultdict
from dataclasses import dataclass, field

from . import events as ev_model

# A successful acquire that waited at least this long (seconds) counts as a
# contended wait for deadlock detection — the acquire may only have
# succeeded because the other side timed out and backed off.
CONTENDED_WAIT = 0.001


@dataclass
class LockAnalysis:
    """Lock state derived from a trace's ``lock_*`` events.

    * ``holding`` — indices of non-counter events that happen while their
      lane holds at least one lock (acquire and release markers included).
    * ``waits`` — ``lock_blocked`` event index -> seconds spent waiting
      (the event's own ``dur``, or from the start of the enclosing span to
      a zero-duration marker), when positive.
    * ``deadlocks`` — ``(later, earlier)`` index pairs of lock waits on two
      lanes that overlapped while each lane held the lock the other wanted
      (a recorded ``owner`` counts as holding it).
    """

    holding: set = field(default_factory=set)
    waits: dict = field(default_factory=dict)
    deadlocks: list = field(default_factory=list)


def _holder_during(intervals, start, end):
    """Lane holding the lock at some point within [start, end], if any."""
    for lane, h_start, h_end in intervals:
        if h_start <= end and (h_end is None or h_end >= start):
            return lane
    return None


def analyze_locks(events):
    """Compute lock holding, wait times, and deadlocks for time-sorted ``events``.

    A lock event with ``dur > 0`` is its own wait interval. A zero-duration
    marker's wait starts at its enclosing span (the innermost span still
    open on that lane), so the marker should be emitted from inside the
    function that attempts the acquire. Deadlock detection is pairwise:
    a ``lock_blocked`` wait — or a successful acquire that waited at least
    :data:`CONTENDED_WAIT` — overlapping another lane's wait, where during
    the overlap each lane held the lock the other was waiting for. The
    holder is the event's ``owner`` when recorded, else inferred from
    ``lock_acquire`` / ``lock_release`` events.
    """
    result = LockAnalysis()
    held = defaultdict(set)    # lane -> lock names currently held
    spans = defaultdict(list)  # lane -> open (start, end) enclosing spans
    holds = defaultdict(list)  # lock -> [lane, acquired_ts, released_ts|None]
    waits = []                 # (lane, lock, owner, start, end, event index)

    for i, ev in enumerate(events):
        if ev.kind == ev_model.COUNTER:
            continue
        lane = ev.lane
        stack = spans[lane]
        while stack and stack[-1][1] <= ev.ts:
            stack.pop()

        if not ev.is_lock:
            # viztracer's own frames (e.g. log_instant) are profiler
            # plumbing, not user code — they must not count as the
            # enclosing span of a lock marker.
            if ev.dur > 0 and "viztracer" not in ev.name:
                stack.append((ev.ts, ev.end))
            if held[lane]:
                result.holding.add(i)
            continue

        if ev.dur > 0:  # the event covers the wait itself (JFR, Perfetto slices)
            wait_start, wait_end = ev.ts, ev.end
        else:           # a marker at the end of a wait inside its enclosing span
            wait_start, wait_end = (stack[-1][0] if stack else ev.ts), ev.ts
        waited = wait_end - wait_start
        if ev.kind == ev_model.LOCK_ACQUIRE:
            held[lane].add(ev.lock)
            holds[ev.lock].append([lane, wait_end, None])  # held once the wait ends
        if held[lane]:
            result.holding.add(i)
        if ev.kind == ev_model.LOCK_BLOCKED and waited > 0:
            result.waits[i] = waited
        if ev.kind == ev_model.LOCK_RELEASE:
            held[lane].discard(ev.lock)
            for hold in reversed(holds[ev.lock]):
                if hold[0] == lane and hold[2] is None:
                    hold[2] = ev.ts
                    break

        if ev.kind == ev_model.LOCK_BLOCKED or (
                ev.kind == ev_model.LOCK_ACQUIRE and waited >= CONTENDED_WAIT):
            for o_lane, o_lock, o_owner, o_start, o_end, o_idx in waits:
                overlap = (max(wait_start, o_start), min(wait_end, o_end))
                if o_lane == lane or overlap[0] > overlap[1]:
                    continue
                # A recorded owner wins; otherwise infer it from acquires.
                holder = ev.owner or _holder_during(holds[ev.lock], *overlap)
                o_holder = o_owner or _holder_during(holds[o_lock], *overlap)
                if holder == o_lane and o_holder == lane:
                    result.deadlocks.append((i, o_idx))
            waits.append((lane, ev.lock, ev.owner, wait_start, wait_end, i))

    return result
