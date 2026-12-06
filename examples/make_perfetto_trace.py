#!/usr/bin/env python3
"""Generate demo_perfetto_trace.pftrace: a synthetic Perfetto protobuf trace.

Two processes on two planes:

* ``app`` (Android-style): ``ui`` and ``worker`` threads with nested slices,
  debug annotations (→ step vars), and a flow from ``ui`` to ``worker``
  (→ link arrow). They end in an ART monitor-contention deadlock: each
  thread's ``monitor contention with owner <other> ...`` slice overlaps the
  other's, so the replay draws a ``DEADLOCK DETECTED`` node.
* ``server``: a ``handler`` thread using the ``LOCK``/``RELEASE <mutex>``
  slice-name convention.

Replay with: python examples/replay_trace.py examples/demo_perfetto_trace.pftrace
Run with: python examples/make_perfetto_trace.py   (needs: pip install perfetto)
"""

import os
import sys

OUTPUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "demo_perfetto_trace.pftrace")
SEQ = 1
MS = 1_000_000  # ns
BEGIN, END, INSTANT = 1, 2, 3  # TrackEvent.Type


def main():
    try:
        from perfetto.trace_builder.proto_builder import TraceProtoBuilder
    except ImportError:
        sys.exit("perfetto is required to generate the trace: pip install perfetto")

    builder = TraceProtoBuilder()
    first = [True]

    def packet(ts=None):
        p = builder.add_packet()
        p.trusted_packet_sequence_id = SEQ
        if first[0]:
            p.sequence_flags = 1  # SEQ_INCREMENTAL_STATE_CLEARED
            first[0] = False
        if ts is not None:
            p.timestamp = ts
        return p

    def process(uuid, pid, name):
        desc = packet().track_descriptor
        desc.uuid = uuid
        desc.process.pid = pid
        desc.process.process_name = name

    def thread(uuid, pid, tid, name):
        desc = packet().track_descriptor
        desc.uuid = uuid
        desc.thread.pid = pid
        desc.thread.tid = tid
        desc.thread.thread_name = name

    def event(track, kind, ts, name=None, *, flow_out=(), flow_in=(), **annotations):
        te = packet(ts).track_event
        te.type = kind
        te.track_uuid = track
        if name is not None:
            te.name = name
        te.flow_ids.extend(flow_out)
        te.terminating_flow_ids.extend(flow_in)
        for key, value in annotations.items():
            ann = te.debug_annotations.add()
            ann.name = key
            if isinstance(value, int):
                ann.int_value = value
            else:
                ann.string_value = str(value)

    def slice_(track, start_ms, end_ms, name, **kw):
        flow_in = kw.pop("flow_in", ())
        event(track, BEGIN, start_ms * MS, name, flow_in=flow_in, **kw)
        event(track, END, end_ms * MS)

    t0 = 1_000  # ms
    process(1, 100, "app")
    thread(11, 100, 101, "ui")
    thread(12, 100, 102, "worker")
    process(2, 200, "server")
    thread(21, 200, 201, "handler")

    # app/ui: a frame that posts work to the worker (flow 7), then draws.
    event(11, BEGIN, (t0 + 0) * MS, "Choreographer#doFrame", frame=1)
    slice_(11, t0 + 1, t0 + 4, "inflate", views=12)
    slice_(11, t0 + 5, t0 + 6, "post work", flow_out=(7,))
    event(11, BEGIN, (t0 + 8) * MS, "Ui.draw")
    slice_(11, t0 + 10, t0 + 40,
           "monitor contention with owner worker (102) at void Cache.put()(Cache.java:10) "
           "waiters=0 blocking from void Ui.draw()(Ui.java:5)")
    event(11, END, (t0 + 41) * MS)
    event(11, END, (t0 + 42) * MS)

    # app/worker: picks up the posted work, then waits on the ui's monitor.
    slice_(12, t0 + 6, t0 + 9, "load bitmap", flow_in=(7,), bytes=4096)
    event(12, BEGIN, (t0 + 9) * MS, "Cache.put")
    slice_(12, t0 + 12, t0 + 38,
           "monitor contention with owner ui (101) at void Ui.draw()(Ui.java:5) "
           "waiters=0 blocking from void Cache.put()(Cache.java:10)")
    event(12, END, (t0 + 39) * MS)

    # server/handler: lock markers around a critical section.
    event(21, BEGIN, (t0 + 2) * MS, "handle_request", path="/items")
    event(21, INSTANT, (t0 + 3) * MS, "LOCK mutex1")
    slice_(21, t0 + 4, t0 + 20, "update_db", rows=3)
    event(21, INSTANT, (t0 + 21) * MS, "RELEASE mutex1")
    event(21, END, (t0 + 24) * MS)

    with open(OUTPUT, "wb") as f:
        f.write(builder.serialize())
    print(f"trace saved to {OUTPUT}")


if __name__ == "__main__":
    main()
