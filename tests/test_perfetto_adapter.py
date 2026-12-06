"""Tests for the Perfetto adapter (parsing helpers + the committed .pftrace)."""

from pathlib import Path

import pytest

from rvdebugger import adapters, analyze_locks, load_trace
from rvdebugger import events as ev_model
from rvdebugger.adapters import perfetto

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
SAMPLE = EXAMPLES / "demo_perfetto_trace.pftrace"
LANES = {101: "ui", 102: "worker"}


@pytest.mark.parametrize("name, expected", [
    ("Lock contention on thread list lock (owner tid: 102)", ("thread list lock", "worker")),
    ("Lock contention on a monitor lock (owner tid: 999)", ("monitor lock", None)),
    ("Lock contention on the heap lock", ("heap lock", None)),
    ("monitor contention with owner worker (102) at void A.b()(A.java:1) waiters=0 "
     "blocking from void C.d()(C.java:2)", ("monitor at void A.b()(A.java:1)", "worker")),
    ("monitor contention with owner Binder:1_2 (55)", ("monitor", "Binder:1_2")),
    ("Choreographer#doFrame", None),
])
def test_contention_lock(name, expected):
    assert perfetto.contention_lock(name, LANES) == expected


@pytest.mark.parametrize("text, value", [("12", 12), ("-3", -3), ("1.5", 1.5),
                                         ("abc", "abc"), (None, None), ("0x10", "0x10")])
def test_number(text, value):
    assert perfetto._number(text) == value


@pytest.mark.parametrize("head, expected", [
    (SAMPLE.read_bytes()[:4096], True),
    (b"\x0a\x8c\x01\x12\x05", True),                # tag + varint length, binary
    (b"\x0a\x05hello", True),
    (b"\n\n{\"resourceSpans\": []}", False),          # text starting with blank lines
    (b"\n[{\"ph\": \"X\"}]", False),
    (b"\n", False),
    (b"{\"traceEvents\": []}", False),
])
def test_sniff(head, expected):
    assert perfetto.sniff(head) is expected


def test_arg_keys_drop_namespaces():
    assert perfetto._arg_key("debug.bytes") == "bytes"
    assert perfetto._arg_key("args.n") == "n"
    assert perfetto._arg_key("legacy_event.passthrough_utid") == "legacy_event.passthrough_utid"


@pytest.fixture(scope="module")
def sample_events():
    pytest.importorskip("perfetto")
    try:
        return load_trace(SAMPLE)
    except Exception as exc:  # trace_processor binary unavailable (offline, ...)
        pytest.skip(f"trace processor unavailable: {exc}")


def test_sample_lanes_groups_and_args(sample_events):
    assert adapters.detect(SAMPLE) == "perfetto"
    evs = sample_events
    assert {(e.group, e.lane) for e in evs} == {("app", "ui"), ("app", "worker"),
                                                 ("server", "handler")}
    frame = next(e for e in evs if e.name == "Choreographer#doFrame")
    assert frame.depth == 0 and frame.vars == {"frame": 1}
    inflate = next(e for e in evs if e.name == "inflate")
    assert inflate.depth == 1 and inflate.dur == pytest.approx(0.003)
    assert [e.ts for e in evs] == sorted(e.ts for e in evs)


def test_sample_flows_locks_and_deadlock(sample_events):
    evs = sample_events
    by_id = {e.id: e for e in evs}
    load_bitmap = next(e for e in evs if e.name == "load bitmap")
    assert [by_id[i].name for i in load_bitmap.links] == ["post work"]
    markers = [(e.kind, e.lock) for e in evs if e.lane == "handler" and e.is_lock]
    assert markers == [(ev_model.LOCK_ACQUIRE, "mutex1"), (ev_model.LOCK_RELEASE, "mutex1")]
    owners = {(e.lane, e.owner) for e in evs if e.kind == ev_model.LOCK_BLOCKED}
    assert owners == {("ui", "worker"), ("worker", "ui")}
    deadlocks = analyze_locks(evs).deadlocks
    assert [{evs[a].lane, evs[b].lane} for a, b in deadlocks] == [{"ui", "worker"}]


def test_missing_package_gives_a_clear_error(monkeypatch, tmp_path):
    import builtins
    real_import = builtins.__import__

    def no_perfetto(name, *args, **kwargs):
        if name.startswith("perfetto"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_perfetto)
    with pytest.raises(ValueError, match="pip install perfetto"):
        perfetto.load(tmp_path / "x.pftrace")
