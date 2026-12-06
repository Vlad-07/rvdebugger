#!/usr/bin/env python3
"""Generate small synthetic sample traces for the non-Chrome adapters.

The real producers (a CUDA GPU for torch.profiler, a JDK for JFR, a Go
toolchain, an OpenTelemetry deployment) are not needed: these files are
hand-built in each tool's output shape so the adapters can be tried and
tested anywhere. Written next to this script:

* ``demo_torch_trace.json`` — torch.profiler / Kineto: a training step on
  one host thread launching kernels on two CUDA streams (``ac2g`` flows).
* ``demo_otel_trace.json`` — OTLP JSON: frontend → checkout → inventory
  services (remote parents, an error span, span events), ending in a
  ``BLOCKED`` lock deadlock between two inventory worker threads.
* ``demo_jfr.json`` — ``jfr print --json``: execution samples for two
  threads that end up blocked on each other's monitors (JavaMonitorEnter
  with ``previousOwner``), plus a sleep and a ReentrantLock park.
* ``demo_go_trace.rvd.json`` — what ``tools/gotrace2rvd`` writes for a
  bank-transfer program: goroutines, wake-up links, LOCK/BLOCKED logs.

Replay any of them with: python examples/replay_trace.py examples/<file>
Run with: python examples/make_format_samples.py
"""

import json
import os
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))


def _save(name, data):
    path = os.path.join(HERE, name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    print(f"wrote {path}")


# -- torch.profiler -----------------------------------------------------------

def torch_trace():
    pid, tid = 4242, 4242
    ev = [
        {"ph": "M", "name": "process_name", "pid": pid, "tid": 0, "args": {"name": "python"}},
        {"ph": "M", "name": "thread_name", "pid": pid, "tid": tid,
         "args": {"name": "thread 4242 (python)"}},
        {"ph": "M", "name": "process_name", "pid": 0, "tid": 0, "args": {"name": "GPU 0"}},
        {"ph": "M", "name": "thread_name", "pid": 0, "tid": 7, "args": {"name": "stream 7"}},
        {"ph": "M", "name": "thread_name", "pid": 0, "tid": 13, "args": {"name": "stream 13"}},
    ]
    flow = [0]

    def cpu(name, ts, dur, cat="cpu_op", **args):
        ev.append({"ph": "X", "cat": cat, "name": name, "pid": pid, "tid": tid,
                   "ts": ts, "dur": dur, "args": args})

    def launch(kernel, ts, gpu_ts, gpu_dur, stream, cat="kernel"):
        flow[0] += 1
        cpu("cudaLaunchKernel" if cat == "kernel" else "cudaMemcpyAsync", ts, 8.0,
            cat="cuda_runtime", correlation=flow[0])
        ev.append({"ph": "X", "cat": cat, "name": kernel, "pid": 0, "tid": stream,
                   "ts": gpu_ts, "dur": gpu_dur,
                   "args": {"device": 0, "stream": stream, "correlation": flow[0]}})
        ev.append({"ph": "s", "id": flow[0], "pid": pid, "tid": tid, "ts": ts + 1,
                   "cat": "ac2g", "name": "ac2g"})
        ev.append({"ph": "f", "id": flow[0], "pid": 0, "tid": stream, "ts": gpu_ts,
                   "cat": "ac2g", "name": "ac2g", "bp": "e"})

    cpu("ProfilerStep#1", 0.0, 4000.0, cat="user_annotation")
    cpu("aten::copy_", 100.0, 300.0)
    launch("Memcpy HtoD (Pageable -> Device)", 120.0, 180.0, 900.0, 13, cat="gpu_memcpy")
    cpu("aten::linear", 500.0, 900.0, **{"Input Dims": [[64, 512], [1024, 512]]})
    cpu("aten::addmm", 550.0, 800.0)
    launch("ampere_sgemm_128x64_tn", 600.0, 1100.0, 1400.0, 7)
    cpu("aten::relu", 1500.0, 200.0)
    launch("vectorized_elementwise_kernel<relu>", 1550.0, 2510.0, 300.0, 7)
    cpu("aten::sum", 1800.0, 250.0)
    launch("reduce_kernel<sum>", 1850.0, 2820.0, 500.0, 7)
    cpu("cudaStreamSynchronize", 2100.0, 1300.0, cat="cuda_runtime")
    ev.append({"ph": "i", "s": "g", "name": "Record Window End", "pid": "", "tid": "",
               "ts": 4100.0})
    return {
        "schemaVersion": 1,
        "deviceProperties": [{"id": 0, "name": "NVIDIA A100-SXM4-40GB",
                              "totalGlobalMem": 42505273344}],
        "displayTimeUnit": "ms",
        "baseTimeNanoseconds": 1_765_000_000_000_000_000,
        "traceEvents": ev,
        "traceName": "demo_torch_trace.json",
    }


# -- OpenTelemetry ------------------------------------------------------------

def otel_trace():
    t0 = 1_765_000_000_000_000_000
    trace_id = "5b8efff798038103d269b633813fc60c"

    def ms(x):
        return str(t0 + int(x * 1_000_000))

    def attr(key, value):
        if isinstance(value, bool):
            return {"key": key, "value": {"boolValue": value}}
        if isinstance(value, int):
            return {"key": key, "value": {"intValue": str(value)}}
        return {"key": key, "value": {"stringValue": str(value)}}

    def span(sid, name, start, end, parent=None, attrs=(), events=(), error=False):
        s = {"traceId": trace_id, "spanId": sid, "name": name, "kind": 2,
             "startTimeUnixNano": ms(start), "endTimeUnixNano": ms(end),
             "attributes": [attr(k, v) for k, v in attrs],
             "events": [{"timeUnixNano": ms(t), "name": n,
                         "attributes": [attr(k, v) for k, v in a]} for t, n, a in events]}
        if parent:
            s["parentSpanId"] = parent
        if error:
            s["status"] = {"code": 2, "message": "stock reservation timed out"}
        return s

    def service(name, spans):
        return {"resource": {"attributes": [attr("service.name", name),
                                            attr("host.name", f"{name}-0")]},
                "scopeSpans": [{"scope": {"name": "demo"}, "spans": spans}]}

    frontend = service("frontend", [
        span("a000000000000001", "GET /checkout", 0, 120,
             attrs=[("http.method", "GET"), ("http.status_code", 500)]),
        span("a000000000000002", "render cart", 2, 10, parent="a000000000000001"),
    ])
    checkout = service("checkout", [
        span("b000000000000001", "PlaceOrder", 12, 115, parent="a000000000000001",
             attrs=[("order.items", 2)], error=True,
             events=[(114, "exception", [("exception.type", "TimeoutError")])]),
        span("b000000000000002", "charge card", 14, 30, parent="b000000000000001"),
    ])
    inventory = service("inventory", [
        span("c000000000000001", "ReserveStock sku-1", 32, 112, parent="b000000000000001",
             attrs=[("thread.name", "worker-1"), ("sku", "sku-1")],
             events=[(34, "LOCK sku-1", []), (60, "BLOCKED sku-2", [])]),
        span("c000000000000002", "ReserveStock sku-2", 33, 112, parent="b000000000000001",
             attrs=[("thread.name", "worker-2"), ("sku", "sku-2")],
             events=[(35, "LOCK sku-2", []), (62, "BLOCKED sku-1", [])]),
    ])
    return {"resourceSpans": [frontend, checkout, inventory]}


# -- JFR ----------------------------------------------------------------------

def jfr_trace():
    t0 = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone(timedelta(hours=1)))
    threads = {
        "main": {"osName": "main", "osThreadId": 101, "javaName": "main", "javaThreadId": 1},
        "pool-1": {"osName": "pool-1-thread-1", "osThreadId": 102,
                   "javaName": "pool-1-thread-1", "javaThreadId": 21},
        "pool-2": {"osName": "pool-1-thread-2", "osThreadId": 103,
                   "javaName": "pool-1-thread-2", "javaThreadId": 22},
    }

    def at(ms):
        return (t0 + timedelta(milliseconds=ms)).isoformat(timespec="microseconds")

    def cls(name):
        return {"classLoader": None, "name": name, "package": None, "modifiers": 1,
                "hidden": False}

    def frames(*methods):  # innermost first, like JFR
        return {"truncated": False, "frames": [
            {"method": {"type": cls(c), "name": m, "descriptor": "()V", "modifiers": 1,
                        "hidden": False}, "lineNumber": 10, "bytecodeIndex": 0,
             "type": "JIT compiled"} for c, m in methods]}

    events = []
    run = [("java/lang/Thread", "run"),
           ("java/util/concurrent/ThreadPoolExecutor$Worker", "run")]
    for ms in range(0, 200, 20):  # both workers busy, then each takes "its" account
        events.append({"type": "jdk.ExecutionSample", "values": {
            "startTime": at(ms), "sampledThread": threads["pool-1"], "state": "STATE_RUNNABLE",
            "stackTrace": frames(("com/bank/Ledger", "post"), ("com/bank/Transfer", "run"),
                                 *run)}})
        events.append({"type": "jdk.ExecutionSample", "values": {
            "startTime": at(ms + 10), "sampledThread": threads["pool-2"],
            "state": "STATE_RUNNABLE",
            "stackTrace": frames(("com/bank/Audit", "check"), ("com/bank/Transfer", "run"),
                                 *run)}})
    for ms in range(0, 400, 20):
        events.append({"type": "jdk.ExecutionSample", "values": {
            "startTime": at(ms + 5), "sampledThread": threads["main"], "state": "STATE_RUNNABLE",
            "stackTrace": frames(("com/bank/Server", "poll"), ("com/bank/Main", "main"))}})
    events.append({"type": "jdk.ThreadSleep", "values": {
        "startTime": at(410), "duration": "PT0.05S", "eventThread": threads["main"],
        "time": "PT0.05S", "stackTrace": None}})
    events.append({"type": "jdk.ThreadPark", "values": {
        "startTime": at(470), "duration": "PT0.031S", "eventThread": threads["main"],
        "parkedClass": cls("java/util/concurrent/locks/ReentrantLock$NonfairSync"),
        "timeout": "PT-0.000000001S", "until": None, "address": 0x7f00a0b0,
        "stackTrace": None}})
    # The deadlock: each waits on the monitor the other one holds.
    events.append({"type": "jdk.JavaMonitorEnter", "values": {
        "startTime": at(205), "duration": "PT0.18S", "eventThread": threads["pool-1"],
        "monitorClass": cls("com/bank/Account"), "previousOwner": threads["pool-2"],
        "address": 0x7f001000, "stackTrace": frames(("com/bank/Transfer", "run"))}})
    events.append({"type": "jdk.JavaMonitorEnter", "values": {
        "startTime": at(215), "duration": "PT0.175S", "eventThread": threads["pool-2"],
        "monitorClass": cls("com/bank/Account"), "previousOwner": threads["pool-1"],
        "address": 0x7f002000, "stackTrace": frames(("com/bank/Transfer", "run"))}})
    events.sort(key=lambda e: e["values"]["startTime"])
    return {"recording": {"events": events}}


# -- Go (tools/gotrace2rvd output) ----------------------------------------------

def go_trace():
    lanes = {1: "G1 main.main", 7: "G7 main.transfer", 8: "G8 main.transfer"}
    ev = []

    def e(g, name, ts, dur=0.0, **kw):
        ev.append({"lane": lanes[g], "name": name, "ts": ts, "dur": dur, "group": "go", **kw})

    e(1, "main.main", 0.000, 0.002, id="g1.r1")
    e(7, "main.transfer", 0.002, 0.004, id="g7.r1", links=["g1.r1"])
    e(7, "LOCK alice", 0.003, kind="lock_acquire", lock="alice")
    e(8, "main.transfer", 0.0025, 0.004, id="g8.r1", links=["g1.r1"])
    e(8, "LOCK bob", 0.0035, kind="lock_acquire", lock="bob")
    e(1, "blocked: sync.WaitGroup", 0.002, 0.020, vars={"reason": "sync", "at": "main.main"})
    e(7, "BLOCKED bob", 0.0058, kind="lock_blocked", lock="bob")
    e(7, "blocked: sync", 0.006, 0.014,
      vars={"reason": "sync", "at": "main.transfer", "unfinished": True})
    e(8, "BLOCKED alice", 0.0062, kind="lock_blocked", lock="alice")
    e(8, "blocked: sync", 0.0065, 0.0135,
      vars={"reason": "sync", "at": "main.transfer", "unfinished": True})
    return {"rvdebugger": {"version": 1, "source": "go runtime/trace (synthetic)"},
            "events": ev}


def main():
    _save("demo_torch_trace.json", torch_trace())
    _save("demo_otel_trace.json", otel_trace())
    _save("demo_jfr.json", jfr_trace())
    _save("demo_go_trace.rvd.json", go_trace())


if __name__ == "__main__":
    main()
