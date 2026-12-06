# rvdebugger
A small experimental toolkit for visualizing concurrent program execution in 3D using Rerun (https://rerun.io/) (rerun-sdk). Instead of reading thread logs or stack traces, you watch threads run as nodes, lines, and lock-pins laid out in space and time.

## Sample videos and specs

Sample videos and specs are available [here](https://drive.google.com/drive/folders/16biiLop1_xw1l9iQu_55u6xRU_f18CNv?usp=sharing).  

## Example of a deadlock

<img width="2552" height="1536" alt="Screenshot From 2026-06-16 12-11-30" src="https://github.com/user-attachments/assets/1dc6170e-6baf-43bc-bd7a-28f4db775dc2" />

## Examples of performance profiles files

https://github.com/jlfwong/speedscope/tree/main/sample

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# scripted live demos (each spawns the Rerun viewer)
python examples/lock.py       # clean lock acquire/use/release across two threads
python examples/deadlock.py   # deadlock: locks acquired in opposite orders
```

## Replaying profiler traces

`rvdebugger` replays recorded traces as a 3D scene: one lane per thread
(goroutine, CUDA stream, ...), steps indented by call depth, duration bars,
one plane per process / service, arrows for cross-lane causality, lock pins
and deadlock markers, and a `trace_time` timeline that scrubs on the recorded
event times.

```bash
python examples/replay_trace.py                                # committed sample: producer + 3 workers
python examples/replay_trace.py examples/demo_lock_trace.json  # committed sample: locks + detected deadlock
python examples/replay_trace.py path/to/your_trace.json        # format detected from the file
python examples/replay_trace.py trace.json --format chrome     # force the format
python examples/replay_trace.py trace.json --min-duration 0.5  # hide events shorter than 0.5 ms
```

### Supported formats

| Format (`--format`) | Produce it with | What you get |
|---|---|---|
| `chrome` — Chrome Trace Event JSON | viztracer, `chrome://tracing`, most profilers | threads, call depth, args/vars, flows as arrows, [lock markers](#lock-markers) |
| `torch` — torch.profiler (Kineto) | `prof.export_chrome_trace("t.json")` | host threads plus **one lane per CUDA stream** on a `GPU <n>` plane, launch → kernel arrows |
| `perfetto` — Perfetto protobuf (`.pftrace`) and anything trace_processor reads | Perfetto / Android system tracing, `perfetto` SDK | threads, processes, slice args, flows; Android ART lock-contention slices become lock waits with their owner |
| `otel` — OpenTelemetry OTLP JSON / JSON Lines | Collector `file` exporter, OTLP/HTTP JSON | **one plane per service**, arrows for remote parents and span links, span events, error status |
| `jfr` — Java Flight Recorder | `jfr print --json rec.jfr > rec.json` | sampled stacks as a per-thread flame chart, contended `synchronized` waits with the owning thread, parks, sleeps, I/O |
| `rvdebugger` — native JSON | `rvdebugger.adapters.native.dump`, `tools/gotrace2rvd` | the event model as-is; Go execution traces via the converter below |

`perfetto` needs `pip install perfetto` (on first use it downloads the
trace_processor binary pinned to that package; point
`RVDEBUGGER_TRACE_PROCESSOR` at a local `trace_processor_shell` to avoid that).

**Go execution traces** (`runtime/trace`, `go test -trace`) are binary, so a
small Go program converts them using the official `golang.org/x/exp/trace`
reader (traces from Go 1.22+; `go mod tidy` pulls the current
`golang.org/x/exp`, and Go's automatic toolchain switching fetches whatever Go
version it requires):

```bash
cd tools/gotrace2rvd && go mod tidy
go run . -o trace.rvd.json /path/to/trace.out
python ../../examples/replay_trace.py trace.rvd.json
```

Each goroutine is a lane; running / blocked intervals become steps, the
goroutine that woke (or created) another is an arrow, user regions nest, and
`trace.Log(ctx, "LOCK", "accounts")` / `"RELEASE"` / `"BLOCKED"` logs drive lock
pins and deadlock detection (Go traces don't record which mutex a goroutine
waits on).

Every format is loaded by an adapter (`rvdebugger/adapters/`) into a common
`TraceEvent` model, so the analyses (lock holding, waits, deadlocks) and the
3D renderer don't depend on the format; adding a format means writing one
`load(path) -> list[TraceEvent]` function and registering it.

### Getting sample data

Two recorded samples are committed (`examples/demo_trace.json`,
`examples/demo_lock_trace.json`), plus small synthetic ones for the other
formats, built in each tool's output shape (`demo_torch_trace.json`,
`demo_otel_trace.json`, `demo_jfr.json`, `demo_go_trace.rvd.json`,
`demo_perfetto_trace.pftrace`; regenerate with
`python examples/make_format_samples.py` and
`python examples/make_perfetto_trace.py`). To regenerate the recorded ones,
or to record your own program:

```bash
pip install viztracer

python examples/make_trace.py        # re-record the producer/consumer workload
python examples/make_lock_trace.py   # re-record the lock lifecycle + deadlock

# record any script of yours (CLI):
viztracer --log_func_args -o my_trace.json my_script.py
python examples/replay_trace.py my_trace.json
```

The same files also load in [speedscope](https://www.speedscope.app) and
[Perfetto](https://ui.perfetto.dev) for a 2D flamegraph view of identical data.

### Recording variables

Two channels feed the step labels and the per-thread `<thread>/vars` watch
panel in the viewer:

1. **Function arguments, on every call** — enable `log_func_args`:

   ```bash
   viztracer --log_func_args -o my_trace.json my_script.py
   ```

   or programmatically:

   ```python
   from viztracer import VizTracer

   tracer = VizTracer(output_file="my_trace.json", log_func_args=True)
   tracer.start()
   run_workload()
   tracer.stop()
   tracer.save()
   ```

   Every call event then carries its arguments (`args.func_args` in the
   JSON), and each replayed step shows them as `key=value` state.
   Arguments are captured at call entry and stringified by viztracer.

2. **Explicit variable samples** — call `log_var` at the points you care
   about (locals, computed values, anything not visible as an argument):

   ```python
   tracer.log_var("mutex1.owner", threading.current_thread().name)
   tracer.log_var("queue_size", work_queue.qsize())
   ```

   Samples ride along on the thread's next replayed step and update the
   watch panel, like a debugger watch expression sampled over time.
   `examples/make_lock_trace.py` uses this to track mutex ownership.

### Lock markers

Most trace formats have no lock semantics, so the replayer recognizes a
marker convention — events named `LOCK <mutex>`, `RELEASE <mutex>`,
`BLOCKED <mutex>` (Chrome / Perfetto instants or slices, OTel span events, Go
`trace.Log` categories). With viztracer:

```python
ok = lock.acquire(timeout=0.03)
tracer.log_instant("LOCK mutex1" if ok else "BLOCKED mutex1")
...
lock.release()
tracer.log_instant("RELEASE mutex1")
```

Replay then draws the full lock story: elevated acquire/release pins,
colored hold spans, mutex boxes, orange steps while a lock is held, red
wait-duration bars on blocked attempts — and when two threads' lock waits
overlap while each held the lock the other wanted, a red **DEADLOCK
DETECTED** node linking the two blocked steps. `examples/make_lock_trace.py`
is a complete instrumented workload producing all of the above.
