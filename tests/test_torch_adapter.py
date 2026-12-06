"""Tests for the torch.profiler (Kineto) adapter."""

import json
from pathlib import Path

import pytest

from rvdebugger import adapters, load_trace
from rvdebugger.adapters import torch

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
SAMPLE = EXAMPLES / "demo_torch_trace.json"


def test_sample_puts_cuda_streams_on_a_gpu_plane():
    evs = load_trace(SAMPLE)
    assert adapters.detect(SAMPLE) == "torch"
    lanes = {(e.group, e.lane) for e in evs}
    assert lanes == {("python", "thread 4242 (python)"), ("GPU 0", "cuda:0 stream 7"),
                     ("GPU 0", "cuda:0 stream 13")}
    assert not any(e.name == "Record Window End" for e in evs)
    assert min(e.ts for e in evs) == pytest.approx(1_765_000_000.0)  # baseTimeNanoseconds


def test_sample_links_every_gpu_op_to_its_launch():
    evs = load_trace(SAMPLE)
    by_id = {e.id: e for e in evs if e.id}
    gpu = [e for e in evs if e.lane.startswith("cuda:")]
    assert len(gpu) == 4 and all(len(k.links) == 1 for k in gpu)
    launches = {k.name: by_id[k.links[0]].name for k in gpu}
    assert launches["Memcpy HtoD (Pageable -> Device)"] == "cudaMemcpyAsync"
    assert launches["ampere_sgemm_128x64_tn"] == "cudaLaunchKernel"
    # Each launch's cuda_runtime span nests under the aten op that issued it.
    sgemm = next(k for k in gpu if k.name == "ampere_sgemm_128x64_tn")
    assert by_id[sgemm.links[0]].depth == 3  # ProfilerStep > linear > addmm > launch


def test_stream_names_come_from_args_and_cpu_trace_without_gpu(tmp_path):
    path = tmp_path / "t.json"
    path.write_text(json.dumps({"schemaVersion": 1, "traceEvents": [
        {"ph": "X", "cat": "kernel", "name": "k", "pid": 1, "tid": 99, "ts": 0, "dur": 5,
         "args": {"device": 1, "stream": 3}},
        {"ph": "X", "cat": "cpu_op", "name": "aten::mm", "pid": 77, "tid": 5, "ts": 0,
         "dur": 9},
    ]}))
    by_name = {e.name: e for e in load_trace(path)}
    kernel, mm = by_name["k"], by_name["aten::mm"]
    assert (kernel.lane, kernel.group) == ("cuda:1 stream 3", "GPU 1")
    assert (mm.lane, mm.group) == ("tid-5", "pid-77")
    assert kernel.ts == 0.0  # no baseTimeNanoseconds -> relative times kept


@pytest.mark.parametrize("head, expected", [
    (b'{"schemaVersion": 1, "deviceProperties": [], "traceEvents": [', True),
    (b'{"traceEvents": [], "baseTimeNanoseconds": 1}', True),
    (b'{"traceEvents": []}', False),            # plain Chrome JSON
    (b'{"schemaVersion": 1}', False),           # not a trace
])
def test_sniff(head, expected):
    assert torch.sniff(head) is expected


def test_rejects_non_trace(tmp_path):
    path = tmp_path / "t.json"
    path.write_text("[]")
    with pytest.raises(ValueError, match="not a torch.profiler trace"):
        load_trace(path, format="torch")
