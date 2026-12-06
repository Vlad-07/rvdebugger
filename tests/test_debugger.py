"""Tests for VisualDebugger geometry: group planes and causality links."""

import pytest
import rerun as rr

from rvdebugger import VisualDebugger


@pytest.fixture
def strict_rerun():
    """Log into an in-memory recording with strict mode, so bad data raises."""
    rr.init("rvdebugger_tests", spawn=False)
    rr.memory_recording()
    rr.set_strict_mode(True)
    yield
    rr.set_strict_mode(False)


def test_groups_get_planes_in_first_seen_order():
    dbg = VisualDebugger(step_delay=0, timeline=None, group_spacing=3.0)
    a = dbg.add_step("t1", "f")                 # no group -> its own plane, z = 0
    b = dbg.add_step("t2", "g", group="svc")
    c = dbg.add_step("t3", "h", group="other")
    d = dbg.add_step("t4", "i", group="svc")
    assert [s.z for s in (a, b, c, d)] == [0.0, -3.0, -6.0, -3.0]
    assert str(a.z) == "0.0"  # not -0.0


def test_lock_geometry_follows_the_step_plane(strict_rerun):
    dbg = VisualDebugger(step_delay=0, group_spacing=4.0)
    dbg.add_step("first", "warmup", group="p0")
    acquire = dbg.add_step("t", "lock", group="p1", lock_acquired=True, has_lock=True)
    release = dbg.add_step("t", "unlock", group="p1", lock_released=True, has_lock=True)
    assert acquire.z == release.z == -4.0
    assert dbg.pending_locks == {}  # matched and drawn


def test_add_link_logs_an_arrow(strict_rerun):
    dbg = VisualDebugger(step_delay=0)
    src = dbg.add_step("cpu", "launch", timestamp=10.0)
    dst = dbg.add_step("gpu", "kernel", timestamp=10.5, group="GPU 0")
    dbg.add_link(src, dst)
    dbg.add_link(dst, src, color=(1, 2, 3), label="back")


def test_add_link_without_timeline(strict_rerun):
    dbg = VisualDebugger(step_delay=0, timeline=None)
    src = dbg.add_step("a", "x")
    dst = dbg.add_step("b", "y")
    dbg.add_link(src, dst)
