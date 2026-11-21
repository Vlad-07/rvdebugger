"""rvdebugger: 3D visualization of concurrent execution flow with Rerun.

Reusable building blocks shared by the scripts in ``examples/``:

* :class:`StepNode` -- a single logged execution step.
* :class:`VisualDebugger` -- logs steps and lock operations as 3D geometry.
* :func:`init_viewer` / :func:`run_simulation` -- viewer and thread helpers.
* :class:`TraceEvent` -- the format-agnostic trace event model.
* :func:`load_trace` -- load a trace in any supported format (see
  :mod:`rvdebugger.adapters`); :func:`load_chrome_trace` for Chrome JSON.
* :func:`analyze_locks` -- lock holding, waits, and deadlocks of a trace.
* :func:`replay_trace` -- draw loaded trace events in the viewer.
"""

from .adapters import load_trace
from .analysis import analyze_locks
from .debugger import VisualDebugger
from .events import TraceEvent
from .model import StepNode
from .runtime import init_viewer, run_simulation
from .trace import load_chrome_trace, replay_trace

__all__ = ["StepNode", "TraceEvent", "VisualDebugger", "analyze_locks",
           "init_viewer", "load_chrome_trace", "load_trace", "replay_trace",
           "run_simulation"]
