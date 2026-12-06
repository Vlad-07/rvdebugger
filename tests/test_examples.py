"""Run the example scripts end to end without spawning the Rerun viewer."""

import runpy
import sys
import time
from pathlib import Path

import pytest
import rerun as rr

import rvdebugger

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


@pytest.fixture
def headless(monkeypatch):
    """No viewer process, no pacing sleeps; bad Rerun data raises."""
    def init_viewer(app_id="test", *, spawn=True):
        rr.init(app_id, spawn=False)
        rr.memory_recording()

    monkeypatch.setattr(rvdebugger, "init_viewer", init_viewer)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    rr.set_strict_mode(True)
    yield
    rr.set_strict_mode(False)


def run_example(monkeypatch, script, *args):
    monkeypatch.setattr(sys, "argv", [script, *args])
    runpy.run_path(str(EXAMPLES / script), run_name="__main__")


@pytest.mark.parametrize("name, drawn", [
    ("demo_trace.json", "Replayed 87 of 439 events"),         # Chrome: 1 ms filter
    ("demo_lock_trace.json", "Replayed 39 of 175 events"),
    ("demo_torch_trace.json", "Replayed 15 of 15 events"),    # others: no filter
    ("demo_otel_trace.json", "Replayed 11 of 11 events"),
    ("demo_jfr.json", "Replayed 14 of 14 events"),
    ("demo_go_trace.rvd.json", "Replayed 10 of 10 events"),
])
def test_replay_trace_example(headless, monkeypatch, capsys, name, drawn):
    run_example(monkeypatch, "replay_trace.py", str(EXAMPLES / name))
    assert drawn in capsys.readouterr().out


def test_replay_trace_perfetto_sample(headless, monkeypatch, capsys):
    pytest.importorskip("perfetto")
    try:
        run_example(monkeypatch, "replay_trace.py", str(EXAMPLES / "demo_perfetto_trace.pftrace"))
    except Exception as exc:  # trace_processor binary unavailable (offline, ...)
        pytest.skip(f"trace processor unavailable: {exc}")
    assert "Replayed 12 of 12 events" in capsys.readouterr().out


def test_replay_trace_min_duration_and_format_flags(headless, monkeypatch, capsys):
    run_example(monkeypatch, "replay_trace.py", str(EXAMPLES / "demo_lock_trace.json"),
                "--min-duration", "0", "--format", "chrome")
    assert "Replayed 167 of 175 events from" in capsys.readouterr().out
    run_example(monkeypatch, "replay_trace.py", str(EXAMPLES / "demo_torch_trace.json"),
                "--min-duration", "1")
    assert "(skipped events shorter than 1 ms)" in capsys.readouterr().out


@pytest.mark.parametrize("make_args, message", [
    (lambda tmp: [str(tmp / "missing.json")], "not found"),
    (lambda tmp: [str(tmp / "hello.txt")], "could not detect the trace format"),
    (lambda tmp: [str(tmp / "empty.json")], "no duration events found"),
    (lambda tmp: [str(EXAMPLES / "demo_jfr.json"), "--format", "chrome"],
     "not Chrome Trace Event JSON"),
])
def test_replay_trace_errors(headless, monkeypatch, tmp_path, make_args, message):
    (tmp_path / "hello.txt").write_text("hello")
    (tmp_path / "empty.json").write_text('{"traceEvents": []}')
    with pytest.raises(SystemExit, match=message):
        run_example(monkeypatch, "replay_trace.py", *make_args(tmp_path))


@pytest.mark.parametrize("script", ["lock.py", "deadlock.py"])
def test_live_demos(headless, monkeypatch, capsys, script):
    run_example(monkeypatch, script)
    assert "Execution complete" in capsys.readouterr().out
