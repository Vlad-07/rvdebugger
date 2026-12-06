"""Native rvdebugger JSON: :class:`TraceEvent` lists serialized as-is.

Any tool can export straight to the event model with this format, without
a dedicated adapter; ``tools/gotrace2rvd`` (Go execution traces) does::

    {"rvdebugger": {"version": 1, "source": "go runtime/trace"},
     "events": [{"lane": "G1 main.main", "name": "main.main",
                 "ts": 0.0012, "dur": 0.5, "group": "go"}, ...]}

Event keys are :class:`TraceEvent` field names; only ``lane``, ``name`` and
``ts`` (seconds) are required. When any event omits ``depth``, depths are
recovered from nesting (:func:`~rvdebugger.events.assign_depths`).
"""

import dataclasses
import json

from ..events import TraceEvent, assign_depths

VERSION = 1
_FIELDS = {f.name for f in dataclasses.fields(TraceEvent)}


def sniff(head):
    """True if ``head`` looks like native rvdebugger JSON."""
    return head.lstrip().startswith(b"{") and b'"rvdebugger"' in head


def load(path):
    """Load native rvdebugger JSON at ``path`` into time-sorted events."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        raise ValueError(f"{path} is not rvdebugger JSON (no events list)")
    version = (data.get("rvdebugger") or {}).get("version", VERSION)
    if version > VERSION:
        raise ValueError(f"{path}: rvdebugger JSON version {version} is newer than "
                         f"supported ({VERSION})")
    events, need_depth = [], False
    for raw in data["events"]:
        need_depth |= "depth" not in raw
        events.append(TraceEvent(**{k: v for k, v in raw.items() if k in _FIELDS}))
    if need_depth:
        assign_depths(events)
    events.sort(key=lambda e: e.ts)
    return events


def dump(events, path, *, source=None):
    """Write ``events`` to ``path`` as native rvdebugger JSON (defaults omitted)."""
    defaults = {f.name: f.default for f in dataclasses.fields(TraceEvent)
                if f.default is not dataclasses.MISSING}
    defaults["links"] = []  # compared after the tuple -> list conversion below
    out = []
    for ev in events:
        row = dataclasses.asdict(ev)
        row["links"] = list(row["links"])
        out.append({k: v for k, v in row.items()
                    if k not in defaults or v != defaults[k] or k == "depth"})
    header = {"version": VERSION, **({"source": source} if source else {})}
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"rvdebugger": header, "events": out}, f, indent=1)
