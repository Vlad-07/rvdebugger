"""Format-agnostic trace event model shared by every trace adapter.

Adapters (``rvdebugger.adapters``) parse a specific trace format into a flat,
time-sorted list of :class:`TraceEvent`; the analyses (``rvdebugger.analysis``)
and the replay (``rvdebugger.trace.replay_trace``) only ever see this model,
so supporting a new format never touches the renderer.
"""

from dataclasses import dataclass

# Event kinds.
SPAN = "span"                  # has a duration (function call, OTel span, ...)
INSTANT = "instant"            # zero-duration marker
COUNTER = "counter"            # variable sample; rides along on the next step
LOCK_ACQUIRE = "lock_acquire"  # ``lock`` was acquired
LOCK_RELEASE = "lock_release"  # ``lock`` was released
LOCK_BLOCKED = "lock_blocked"  # an attempt to acquire ``lock`` failed / timed out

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
    arguments for a span, sampled values for a ``counter``. ``lock`` names
    the mutex for the ``lock_*`` kinds.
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

    def __post_init__(self):
        if self.kind not in KINDS:
            raise ValueError(f"unknown event kind {self.kind!r}")
        if self.kind in LOCK_KINDS and not self.lock:
            raise ValueError(f"{self.kind} event needs a lock name")

    @property
    def is_lock(self):
        """True for lock acquire / release / blocked events."""
        return self.kind in LOCK_KINDS

    @property
    def end(self):
        """End time in seconds (``ts + dur``)."""
        return self.ts + self.dur
