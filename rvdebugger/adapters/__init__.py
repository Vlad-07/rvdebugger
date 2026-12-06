"""Trace-format adapters: each parses one format into :class:`TraceEvent` lists.

An adapter is a ``load(path) -> list[TraceEvent]`` function plus an optional
``sniff(head) -> bool`` that recognizes the format from the file's first
bytes. Register new formats with :func:`register`; :func:`load_trace` picks
the adapter by name or by sniffing.
"""

from dataclasses import dataclass
from typing import Callable

from . import chrome, jfr, native, otel, perfetto, torch

_SNIFF_BYTES = 4096


@dataclass(frozen=True)
class Adapter:
    """A registered trace format."""

    name: str
    load: Callable
    sniff: Callable | None = None
    description: str = ""


_ADAPTERS = {}


def register(name, load, *, sniff=None, description=""):
    """Register (or replace) the adapter for format ``name``."""
    _ADAPTERS[name] = Adapter(name, load, sniff, description)


def available():
    """Names of the registered formats, in registration order."""
    return list(_ADAPTERS)


def detect(path):
    """Return the name of the first adapter whose ``sniff`` accepts ``path``."""
    with open(path, "rb") as f:
        head = f.read(_SNIFF_BYTES)
    for adapter in _ADAPTERS.values():
        if adapter.sniff is not None and adapter.sniff(head):
            return adapter.name
    raise ValueError(
        f"could not detect the trace format of {path}; pass format= "
        f"(one of: {', '.join(available())})"
    )


def load_trace(path, format=None):
    """Load ``path`` into a time-sorted list of :class:`TraceEvent`.

    ``format`` names a registered adapter (see :func:`available`); when
    omitted, the format is detected from the file's contents.
    """
    name = format or detect(path)
    try:
        adapter = _ADAPTERS[name]
    except KeyError:
        raise ValueError(
            f"unknown trace format {name!r} (one of: {', '.join(available())})"
        ) from None
    return adapter.load(path)


# Sniffing tries adapters in this order: the more specific Chrome dialect
# (torch) before plain Chrome JSON, and Perfetto's binary check last.
register("rvdebugger", native.load, sniff=native.sniff,
         description="native rvdebugger JSON (TraceEvent lists; tools/gotrace2rvd output)")
register("torch", torch.load, sniff=torch.sniff,
         description="torch.profiler / Kineto Chrome JSON, CUDA streams as lanes")
register("chrome", chrome.load, sniff=chrome.sniff,
         description="Chrome Trace Event Format JSON (viztracer, chrome://tracing, ...)")
register("otel", otel.load, sniff=otel.sniff,
         description="OpenTelemetry OTLP JSON / JSON Lines, one plane per service")
register("jfr", jfr.load, sniff=jfr.sniff,
         description="Java Flight Recorder, as printed by `jfr print --json`")
register("perfetto", perfetto.load, sniff=perfetto.sniff,
         description="Perfetto protobuf (and anything trace_processor reads); "
                     "needs `pip install perfetto`")
