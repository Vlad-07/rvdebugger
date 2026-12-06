#!/usr/bin/env python3
"""Replay a recorded trace in the 3D viewer.

The format is detected from the file (or forced with ``--format``): Chrome
Trace JSON (viztracer, chrome://tracing), torch.profiler, Perfetto,
OpenTelemetry OTLP JSON, JFR (``jfr print --json``), and rvdebugger JSON
(e.g. Go traces via ``tools/gotrace2rvd``). Steps are placed per lane
(thread, goroutine, CUDA stream), indented by call depth, one plane per
process / service, with duration bars scaled to the longest event and arrows
for cross-lane causality; the viewer's ``trace_time`` timeline scrubs on the
recorded event times.

Run with: python examples/replay_trace.py [trace] [--format NAME] [--min-duration MS]
Defaults to demo_trace.json (generate it with: python examples/make_trace.py)
"""

import argparse
import os
import sys

# Make the repo-root ``rvdebugger`` package importable when run directly.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rvdebugger import VisualDebugger, adapters, init_viewer, load_trace, replay_trace

# In Python-profiler traces (viztracer's Chrome JSON), events shorter than
# this are profiler noise (queue/lock internals), not workload; dropping them
# keeps the scene readable. Other formats are drawn in full by default (GPU
# kernels and spans are often far shorter than 1 ms but are the point).
MIN_DURATION = 0.001  # seconds
FILTERED_FORMATS = {"chrome"}


def step_color(step):
    """Red for blocked waits (lock markers, Go/JFR blocked spans), else green/orange."""
    if step.function_name.startswith("blocked"):
        return [255, 0, 0]
    return [255, 165, 0] if step.has_lock else [0, 255, 0]


def main():
    default = os.path.join(os.path.dirname(os.path.abspath(__file__)), "demo_trace.json")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("trace", nargs="?", default=default, help="trace file to replay")
    parser.add_argument("--format", choices=adapters.available(),
                        help="trace format (default: detect from the file)")
    parser.add_argument("--min-duration", type=float, metavar="MS",
                        help=f"skip events shorter than MS milliseconds (default: "
                             f"{MIN_DURATION * 1e3:g} for Chrome JSON, else 0)")
    args = parser.parse_args()
    path = args.trace
    if not os.path.exists(path):
        sys.exit(f"{path} not found — generate it with: python examples/make_trace.py")

    try:
        fmt = args.format or adapters.detect(path)
        events = load_trace(path, format=fmt)
    except ValueError as exc:
        sys.exit(str(exc))
    if not events:
        sys.exit(f"no duration events found in {path}")
    longest = max(ev.dur for ev in events) or 1.0
    if args.min_duration is not None:
        min_duration = args.min_duration / 1e3
    else:
        min_duration = MIN_DURATION if fmt in FILTERED_FORMATS else 0.0

    init_viewer("trace_replay")
    debugger = VisualDebugger(
        step_delay=0,                    # instant replay; time lives on the trace_time timeline
        duration_scale=4.0 / longest,    # longest event -> a 4-unit bar
        step_color_fn=step_color,
    )
    drawn = replay_trace(debugger, events, min_duration=min_duration)
    skipped = f" (skipped events shorter than {min_duration * 1e3:g} ms)" if min_duration else ""
    print(f"Replayed {drawn} of {len(events)} events from {path}{skipped}. "
          f"Check the rerun viewer.")


if __name__ == "__main__":
    main()
