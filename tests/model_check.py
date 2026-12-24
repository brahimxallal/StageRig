"""Measure what the separation network needs with other settings of ONNX Runtime.

Runs in the add-on's own Python, one setting per process: model_check.py reference, then <setting>
"""

import json
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from song_check import fixture, used_memory  # noqa: E402  It sets the import path.
import numpy as np  # noqa: E402
import studio_audio  # noqa: E402
from studio_audio import SEPARATOR  # noqa: E402

KEPT = Path(tempfile.gettempdir()) / "stagerig-model-check.npy"


# The optimizations of ONNX Runtime that are left out, by name.
WITHOUT = {
    "nothing": "",
    "folding": "ConstantFolding",
    "folding, basic": "ConstantFolding",
    "folding+nchwc": "ConstantFolding;NchwcTransformer",
    "folding+transpose": "ConstantFolding;TransposeOptimizer",
    "transpose": "TransposeOptimizer",
    "everything": None,
}


def where(name):
    """Three parts with some optimizations left out, and which steps ran while the memory was highest."""
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads, options.inter_op_num_threads = 2, 1
    options.enable_mem_pattern = options.enable_cpu_mem_arena = False
    if WITHOUT[name] is None:
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_DISABLE_ALL
    elif WITHOUT[name]:
        options.add_session_config_entry("optimization.disable_specified_optimizers", WITHOUT[name])
    if name.endswith("basic"):
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
    options.enable_profiling = True
    options.profile_file_prefix = str(Path(tempfile.mkdtemp()) / "run")
    seen, over, block = [], threading.Event(), sound()

    def look():
        while not over.wait(.005):
            seen.append((time.perf_counter(), used_memory()[1]))

    threading.Thread(target=look, daemon=True).start()
    marks = [time.perf_counter()]
    session = ort.InferenceSession(str(studio_audio.TOOLS / SEPARATOR), options, providers=["CPUExecutionProvider"])
    top = used_memory()[0]
    marks.append(time.perf_counter())
    for _ in range(3):
        got = session.run(["stems"], {"mix": block})[0][0]
        marks.append(time.perf_counter())
    over.set()
    tops = [max([m for t, m in seen if a <= t < b] or [0]) for a, b in zip(marks, marks[1:])]
    print("without %-15s highest while loading %d MB, in each part %s MB, now %d MB. Seconds: loading %.1f, parts %s. Difference %.1e" % (
        name, top, tops[1:], used_memory()[1], marks[1] - marks[0], [round(b - a, 1) for a, b in zip(marks[1:], marks[2:])],
        np.abs(got - np.load(KEPT)).max()), flush=True)
    with open(session.end_profiling(), encoding="utf-8") as f:
        events = json.load(f)
    begun = [e["ts"] for e in events if e["name"] == "model_run"][-1]
    steps = [e for e in events if e.get("cat") == "Node" and e["name"].endswith("_kernel_time") and e["ts"] >= begun]
    kinds = {}
    for e in steps:
        kinds[e["args"].get("op_name")] = kinds.get(e["args"].get("op_name"), 0) + e["dur"]
    print("  ms:", ", ".join("%s %d" % (k, v // 1000) for k, v in sorted(kinds.items(), key=lambda kv: -kv[1])[:12]))
    if name not in ("folding",):
        return
    last = 0
    for at, now in seen:
        if at < marks[-2] or abs(now - last) < 250:
            continue
        last, clock = now, begun + (at - marks[-2]) * 1e6
        on = next((e for e in steps if e["ts"] <= clock < e["ts"] + e["dur"]), None)
        print("  %6.2f s %5d MB %s" % (at - marks[-2], now, on and [on["args"].get("op_name"), on["name"][:90], json.dumps(
            on["args"].get("input_type_shape"))[:150], json.dumps(on["args"].get("output_type_shape"))[:90]]))


def sound():
    """One window of the synthetic song, as the networks want it."""
    data = fixture()[0][44100 * 10 :][: studio_audio.SIZE]
    return (data.T / 32768).astype("f")[None]


def reference():
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.enable_mem_pattern = options.enable_cpu_mem_arena = False
    session = ort.InferenceSession(str(studio_audio.TOOLS / SEPARATOR), options, providers=["CPUExecutionProvider"])
    np.save(KEPT, session.run(["stems"], {"mix": sound()})[0][0])


if __name__ == "__main__":
    what = sys.argv[-1]
    if what == "reference":
        reference()
    else:
        where(what)
