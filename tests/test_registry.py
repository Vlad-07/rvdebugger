"""Tests for the adapter registry: format detection order and errors."""

import json
from pathlib import Path

import pytest

from rvdebugger import TraceEvent, adapters, load_trace

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


@pytest.mark.parametrize("name, fmt", [
    ("demo_trace.json", "chrome"),
    ("demo_lock_trace.json", "chrome"),
    ("demo_torch_trace.json", "torch"),
    ("demo_otel_trace.json", "otel"),
    ("demo_jfr.json", "jfr"),
    ("demo_go_trace.rvd.json", "rvdebugger"),
    ("demo_perfetto_trace.pftrace", "perfetto"),
])
def test_every_sample_is_detected(name, fmt):
    assert adapters.detect(EXAMPLES / name) == fmt


def test_available_lists_formats_in_sniff_order():
    assert adapters.available() == ["rvdebugger", "torch", "chrome", "otel", "jfr",
                                    "perfetto"]


def test_unknown_and_undetectable_formats(tmp_path):
    path = tmp_path / "x.txt"
    path.write_text("hello")
    with pytest.raises(ValueError, match="could not detect.*chrome"):
        load_trace(path)
    with pytest.raises(ValueError, match="unknown trace format 'nope'"):
        load_trace(path, format="nope")


def test_register_custom_format(tmp_path, monkeypatch):
    monkeypatch.setattr(adapters, "_ADAPTERS", dict(adapters._ADAPTERS))
    adapters.register("csv", lambda p: [TraceEvent(lane="a", name="x", ts=0.0)],
                      sniff=lambda head: head.startswith(b"lane,"))
    path = tmp_path / "t.csv"
    path.write_text("lane,name,ts\n")
    assert adapters.detect(path) == "csv"
    assert load_trace(path)[0].name == "x"
    assert "csv" in adapters.available()


def test_sniff_reads_only_the_head(tmp_path):
    path = tmp_path / "big.json"
    # traceEvents key pushed past the sniff window -> not detected as Chrome.
    path.write_text(json.dumps({"padding": "x" * 5000, "traceEvents": []}))
    with pytest.raises(ValueError, match="could not detect"):
        adapters.detect(path)
    assert load_trace(path, format="chrome") == []
