# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

`rvdebugger` is an experimental toolkit for **visualizing concurrent program
execution in 3D** using [Rerun](https://rerun.io/) (`rerun-sdk`). Instead of
reading interleaved thread logs, you watch threads run as spatial nodes, flow
lines, and lock pins laid out across space and time in the Rerun viewer.

The code is currently a set of **scripted demos** (not a general-purpose
debugger that attaches to arbitrary programs). Each demo manually drives a
`VisualDebugger` with a fixed sequence of steps for two threads.

The repo also contains one unrelated geometry script (`ortho_to_3d.py`).

Sample videos and specs live in a Google Drive folder linked from `README.md`.

## Development Commands

**Setup virtual environment** (`.venv/`, not committed; Python 3.13 locally):
```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\Activate.ps1
```
The Rerun viewer executable lives in the venv's `Scripts/` (`bin/`), so the
venv must be activated (or that dir on PATH) for demos to spawn the viewer.

**Install dependencies**:
```bash
pip install -r requirements.txt
pip install pytest perfetto   # optional: tests, Perfetto adapter
```

**Run tests**: `pytest -q`

**Run the demos** (each spawns the Rerun viewer automatically):
```bash
python examples/lock.py       # clean lock acquire/use/release across two threads
python examples/deadlock.py   # deadlock: locks acquired in opposite orders
```

**Trace replay** (Chrome JSON, torch.profiler, Perfetto, OTel, JFR, native
JSON; format sniffed from the file):
```bash
python examples/replay_trace.py [trace]  # defaults to examples/demo_trace.json
python examples/replay_trace.py examples/demo_lock_trace.json  # locks + deadlock
python examples/replay_trace.py examples/demo_otel_trace.json  # 3 services + deadlock
python examples/replay_trace.py trace.json --format chrome --min-duration 0.5
# regenerate the recorded samples (needs: pip install viztracer):
python examples/make_trace.py       # producer/consumer workload
python examples/make_lock_trace.py  # lock lifecycle + detected deadlock
# regenerate the synthetic samples for the other formats:
python examples/make_format_samples.py   # torch, otel, jfr, go (.rvd.json)
python examples/make_perfetto_trace.py   # .pftrace (needs: pip install perfetto)
# Go execution traces -> native JSON (Go toolchain; see tools/gotrace2rvd):
cd tools/gotrace2rvd && go mod tidy && go run . -o out.rvd.json trace.out
```

**Run the orthographic-to-3D script** (expects a Rerun gRPC server on
`127.0.0.1:9876`; it connects rather than spawning):
```bash
python ortho_to_3d.py
```

## Conventions (see AGENTS.md for the full guidelines)

- PEP 8, 4-space indent, ≤88–100 char lines; imports ordered standard →
  third-party → local; concise docstrings on public functions/classes.
- Tests: pytest, in `tests/`, one file per module (`test_events.py`,
  `test_analysis.py`, `test_trace.py`, `test_debugger.py`, `test_registry.py`,
  `test_<format>_adapter.py`) plus `test_examples.py`, which runs the example
  scripts headless (no viewer spawn, Rerun strict mode). Run with `pytest -q`
  (`tests/conftest.py` puts the repo root on `sys.path`). Perfetto tests skip
  without the `perfetto` package.
- Commits: imperative mood, scoped and atomic, e.g.
  `fix(lock): prevent double acquire deadlock`; body explains why over what.
- New example scripts stay thin (scenario only, shared logic goes in
  `rvdebugger/`) and are guarded with `if __name__ == "__main__":`.

## Project Structure

```
rvdebugger/
├── rvdebugger/         # Reusable package (shared by the examples)
│   ├── __init__.py     # Public exports
│   ├── model.py        # StepNode dataclass
│   ├── style.py        # Mutex colors/heights + default step color
│   ├── debugger.py     # VisualDebugger class
│   ├── runtime.py      # init_viewer() and run_simulation() helpers
│   ├── events.py       # TraceEvent model + shared adapter helpers
│   ├── adapters/       # Trace-format adapters -> TraceEvent (registry + load_trace)
│   │   ├── chrome.py   # Chrome Trace Event JSON (parse() reused by torch)
│   │   ├── torch.py    # torch.profiler / Kineto dialect: CUDA stream lanes
│   │   ├── perfetto.py # Perfetto via trace_processor SQL (optional dep)
│   │   ├── otel.py     # OpenTelemetry OTLP JSON / JSON Lines
│   │   ├── jfr.py      # Java Flight Recorder (`jfr print --json`)
│   │   └── native.py   # rvdebugger JSON (TraceEvent lists), load + dump
│   ├── analysis.py     # analyze_locks(): lock holding, waits, deadlocks
│   └── trace.py        # replay_trace() + load_chrome_trace() compat wrapper
├── tools/gotrace2rvd/  # Go program: Go execution trace -> rvdebugger JSON
├── tests/              # pytest suite
├── examples/
│   ├── lock.py         # Two threads with a clean lock lifecycle (good case)
│   ├── deadlock.py     # Deadlock scenario with opposite lock ordering
│   ├── make_trace.py   # Generate demo_trace.json via viztracer (optional dep)
│   ├── make_lock_trace.py   # Generate demo_lock_trace.json (locks + deadlock)
│   ├── make_format_samples.py  # Synthetic torch/otel/jfr/go samples
│   ├── make_perfetto_trace.py  # Synthetic .pftrace sample (needs perfetto)
│   ├── replay_trace.py # Replay any supported trace in the 3D viewer
│   ├── demo_trace.json # Committed sample trace (producer + 3 workers)
│   ├── demo_lock_trace.json # Committed sample with lock markers + deadlock
│   └── demo_{torch_trace,otel_trace,go_trace.rvd}.json, demo_jfr.json,
│       demo_perfetto_trace.pftrace  # synthetic per-format samples
├── ortho_to_3d.py      # Reconstruct a 3D mesh from orthographic drawing dimensions
├── requirements.txt    # Single dependency: rerun-sdk>=0.24.0
├── AGENTS.md           # Repository contribution guidelines
├── CLAUDE.md           # This file
└── .venv/              # Local virtual environment (not committed)
```

## Architecture Notes

### `rvdebugger/` package (shared library)

The reusable logic lives here; `examples/` only holds scenario scripts.

- **`model.StepNode`**: one execution step — `thread_id` (any hashable),
  `step_id`, `function_name`, position (`x`, `y`), `timestamp`, lock flags
  (`has_lock`, `lock_acquired`, `lock_released`, `lock_name`), plus `depth`
  (call-stack depth), `duration` (seconds, optional), and `state` (dict of
  variable values, optional).
- **`debugger.VisualDebugger`**: coordinator. `add_step(...)` records a step,
  logs its geometry to Rerun, draws the flow link from the previous step, and
  handles lock pins / mutex nodes. Thread ids may be any hashable value (real
  OS TIDs, names); each id is assigned a lane in first-seen order. Every step
  stamps the `trace_time` Rerun timeline with its timestamp — pass
  `timestamp=` (seconds since epoch) to replay recorded traces (with
  `step_delay=0`), or omit it for wall-clock live runs. `group=` puts the
  step on that group's plane (Z offset `-index * group_spacing`, first-seen
  order; one group = `z = 0`). `depth=` indents the
  step within its lane, `duration=` draws a cost bar along the timeline axis,
  `state=` appends `key=value` pairs to the step label. Threads call
  `add_step` directly (no automatic instrumentation); the call is
  mutex-guarded so it is safe to call concurrently. Customize without editing
  the class:
  - constructor args `entity_prefix` (per-thread entity tree name),
    `step_color_fn` (recolor step nodes), `depth_indent`, `duration_scale`,
    and `timeline` (Rerun timeline name, `None` to disable);
  - override `on_lock_acquired` / `on_lock_released` to draw extra geometry.
- **`style`**: per-mutex color/height tables (`mutex1`..`mutex4`) and the
  default green/orange step color.
- **`runtime`**: `init_viewer(...)` (Rerun init + clean Y-up scene) and
  `run_simulation(debugger, *tasks)` (one thread per task function).
- **Trace pipeline**: adapter → `TraceEvent` list → analyses → scene.
  - **`events.TraceEvent`**: `lane` (thread/goroutine/stream, unique),
    `name`, `ts`/`dur` (seconds), `depth`, `vars`, `kind` (`span`,
    `instant`, `counter`, `lock_acquire`/`lock_release`/`lock_blocked`),
    `group` (process/service/host → its own plane), `lock` (mutex name),
    `owner` (lane known to hold `lock` during a wait — JFR, Android ART),
    `id` + `links` (ids of earlier events that caused this one: CUDA
    launch → kernel, remote parent span, goroutine wake-up). A
    `lock_blocked` with `dur > 0` is its own wait interval; with `dur == 0`
    the wait started at the enclosing span. Helpers shared by adapters:
    `lock_marker(name)`, `assign_depths(events)`, `samples_to_spans(...)`
    (stack samples → nested spans).
  - **`adapters`**: registry of formats; `load_trace(path, format=None)`
    picks by name or sniffs the file's first 4 KB, trying `rvdebugger`,
    `torch`, `chrome`, `otel`, `jfr`, `perfetto` in that order (torch's
    Kineto keys before plain Chrome; Perfetto's binary check last). New
    formats: `register(name, load, sniff=...)` in `adapters/__init__.py`.
  - **`analysis.analyze_locks(events)`**: returns `holding` (event indices
    drawn as holding a lock), `waits` (blocked wait seconds), and
    `deadlocks` (index pairs; the holder is the recorded `owner`, else
    inferred from acquire/release). Format-agnostic.
  - **`trace.replay_trace(debugger, events, min_duration=, max_depth=)`**:
    draws events via `add_step` and cross-lane `links` via
    `VisualDebugger.add_link` (yellow `Arrows3D` under `links/`; forward
    references resolve when the source is drawn). Also accepts the old dict
    events. Build the debugger with `step_delay=0` for replays.
- **Adapters beyond Chrome** (see each module docstring for the mapping):
  `torch` renames GPU-category events to `cuda:<dev> stream <s>` lanes on a
  `GPU <dev>` group and rebases on `baseTimeNanoseconds`; `perfetto` queries
  `slice`/`args`/`flow` via `perfetto.trace_processor` (env
  `RVDEBUGGER_TRACE_PROCESSOR` = local binary) and maps ART contention
  slices to owned lock waits; `otel` groups by `service.name`, lanes by
  service (+`thread.name`), links remote parents; `jfr` turns execution
  samples into flame-chart spans and `JavaMonitorEnter` into owned waits;
  `native` is the JSON the Go converter (`tools/gotrace2rvd`, built on
  `golang.org/x/exp/trace`) writes.
- **`adapters.chrome`** (`load_chrome_trace` is a wrapper): parses Chrome
  Trace Event Format JSON (`ph: "X"` complete events, `"B"`/`"E"` pairs,
  `"i"` instants, `"C"` counters, `"s"`/`"t"`/`"f"` flows → links;
  `thread_name`/`process_name` metadata; µs → seconds) with call depth
  recovered from nesting. Two conventions bridge what the format lacks:
  - **Lock markers**: events named `LOCK <mutex>` / `RELEASE <mutex>` /
    `BLOCKED <mutex>` (e.g. viztracer `log_instant`) replay as lock
    operations — pins, spans, mutex boxes — and steps between acquire and
    release are drawn as holding the lock. `BLOCKED` steps get a red
    duration bar for the time spent waiting, and when two threads' lock
    waits overlap while each held the lock the other wanted (pairwise
    check; successful-but-contended acquires count too), a red `DEADLOCK
    DETECTED` node links the two steps. See `examples/make_lock_trace.py`.
  - **Variables**: `args.func_args` (viztracer `log_func_args=True`) becomes
    each step's `state`; `log_var` samples (counters or `args.object`
    instants) ride along on the thread's next drawn step.

### Examples

- **`lock.py`**: uses `VisualDebugger` directly; defines `simulate_task_1` /
  `simulate_task_2` and runs them via `run_simulation`.
- **`deadlock.py`**: subclasses `VisualDebugger` as `DeadlockDebugger`
  (`entity_prefix="task"`, a custom step color, and `on_lock_acquired` drawing
  the shared mutex nodes + deadlock-detection marker). The deadlock-specific
  drawing stays in the example, not the package.

Each example prepends the repo root to `sys.path` so `import rvdebugger` works
when run directly as `python examples/<name>.py` without installing anything.

### Orthographic reconstruction (`ortho_to_3d.py`)

Standalone and unrelated to the debugger. `build_shape()` defines a solid
(rectangular base + trapezoidal upper prism) from engineering-drawing
dimensions and emits a triangle mesh plus feature-edge wireframe;
`main()` logs them as `rr.Mesh3D` and `rr.LineStrips3D`.

## Visualization Layout (the concurrency demos)

- **X-axis**: thread separation — `x = lane * 4.0` (lanes assigned to thread
  ids in first-seen order), plus `depth * 0.6` indentation for call depth.
- **Y-axis**: timeline / step progression — `y = step_id * 2.0`; steps with a
  `duration` also get a cost bar (`Boxes3D`) extending along Y.
- **Z-axis**: lock operations, elevated above the execution plane (lock pins,
  with per-mutex heights ~2.0–2.6).
- **Steps**: spheres (`Points3D`), green for normal work, orange while holding
  a lock, labeled with the function name (plus `key=value` state, if given).
- **Watch panel**: steps with `state=` also update a per-thread
  `TextDocument` at `<thread>/vars` — a debugger-style watch window whose
  values merge across steps and follow the time scrubber.
- **Time scrubber**: each step stamps the `trace_time` timeline with its
  timestamp, so the viewer scrubs on event time (recorded or wall clock).
- **Flow links**: thin blue (`LineStrips3D`) between consecutive steps.
- **Locks**: an elevated pin per acquire/release, a gray Z-line tying the pin
  to its step, a colored acquire→release span, and a mutex box node
  (`Boxes3D`) placed between the two threads. Distinct mutexes use distinct
  colors/heights (e.g. magenta `mutex1`, cyan `mutex2`).

## Key Features Demonstrated

- **Proper synchronization** (`lock.py`): a clean acquire → hold → release
  lifecycle visualized per thread.
- **Deadlock** (`deadlock.py`): two threads acquiring `mutex1`/`mutex2` in
  opposite orders, with deadlock-attempt tracking.
- **3D execution view**: threads, flow, and lock lifecycles as inspectable
  geometry in the Rerun viewer.

## Notes for Future Work

- `VisualDebugger` supports **any number of threads with arbitrary hashable
  ids** (mapped to lanes in first-seen order); the examples happen to use two
  with ids 0/1.
- Variable state is **display-only**: `state=` dicts land in step labels;
  there is no state history panel or time-series plotting.
- Trace adapters (issue #10): Chrome, torch.profiler, Perfetto, OTel, JFR,
  native JSON (+ Go via `tools/gotrace2rvd`). The torch/OTel/JFR/Go/Perfetto
  samples are synthetic, built in each tool's output shape by
  `make_format_samples.py` / `make_perfetto_trace.py`. Not yet supported: speedscope, collapsed stacks, pprof,
  OTLP protobuf, Perfetto counters. Most formats have no native lock
  semantics — lock pins only appear for traces instrumented with the
  `LOCK`/`RELEASE`/`BLOCKED <mutex>` marker convention (see
  `examples/make_lock_trace.py`); JFR and Android ART contention give owned
  waits but no acquire/release.
- viztracer (used only by `examples/make_trace.py`) and perfetto (Perfetto
  adapter + `make_perfetto_trace.py`) are **not** in `requirements.txt`;
  they are optional dependencies. On Python 3.12+ it
  records helper threads as `Dummy-N`; `trace.rename_dummy_threads` repairs
  this (renaming each thread to its entry function) — applied automatically
  by `load_chrome_trace` and by `make_trace.py` when saving the sample file.
- The package is not pip-installable (no `pyproject.toml`); examples reach it
  via a `sys.path` shim. Add packaging if it needs to be imported elsewhere.
