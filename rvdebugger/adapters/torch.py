"""Adapter for ``torch.profiler`` traces (Kineto's Chrome Trace JSON dialect).

``prof.export_chrome_trace(path)`` / ``tensorboard_trace_handler`` write
Chrome Trace Event JSON with a few extras this adapter uses:

* GPU activity (``cat`` ``kernel``, ``gpu_memcpy``, ``gpu_memset``,
  ``gpu_user_annotation``) is recorded with ``pid`` = device and
  ``tid`` = CUDA stream. Each stream becomes its own lane,
  ``cuda:<device> stream <stream>``, grouped on a ``GPU <device>`` plane, so
  host threads and CUDA streams sit on separate planes.
* ``ac2g`` flow events tie each CUDA runtime launch to the kernel / memcpy
  it enqueued (and ``fwdbwd`` forward ops to their backward ops); they
  become ``links``, drawn as arrows from the launch to the GPU lane.
* ``baseTimeNanoseconds`` re-bases the relative timestamps onto the epoch.

Everything else (CPU ops, Python functions, lock markers, ...) is handled
as plain Chrome JSON by :mod:`~rvdebugger.adapters.chrome`.
"""

import json

from . import chrome

GPU_CATEGORIES = frozenset({"kernel", "gpu_memcpy", "gpu_memset", "gpu_user_annotation"})
_TOP_LEVEL_KEYS = (b'"deviceProperties"', b'"schemaVersion"', b'"baseTimeNanoseconds"')


def sniff(head):
    """True if ``head`` looks like a Kineto / torch.profiler trace."""
    return b'"traceEvents"' in head and any(k in head for k in _TOP_LEVEL_KEYS)


def load(path):
    """Parse a torch.profiler trace at ``path`` into time-sorted events."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get("traceEvents"), list):
        raise ValueError(f"{path} is not a torch.profiler trace (no traceEvents list)")
    raw = [ev for ev in data["traceEvents"]
           # Kineto bookkeeping on pseudo-processes with empty/str ids.
           if ev.get("pid") not in ("", None) or ev.get("ph") == "M"]

    thread_names, process_names = {}, {}
    for ev in raw:
        if ev.get("cat") in GPU_CATEGORIES:
            device, stream = ev.get("pid", 0), ev.get("tid", 0)
            args = ev.get("args") or {}
            device = args.get("device", device)
            stream = args.get("stream", stream)
            # Keep the (pid, tid) key Kineto used; only rename it.
            thread_names[(ev.get("pid", 0), ev.get("tid", 0))] = f"cuda:{device} stream {stream}"
            process_names[ev.get("pid", 0)] = f"GPU {device}"

    base_ns = data.get("baseTimeNanoseconds") or 0
    return chrome.parse(raw, thread_names=thread_names, process_names=process_names,
                        ts_offset=base_ns / 1e9)
