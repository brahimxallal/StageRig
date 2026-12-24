"""Measure separation networks on Windows, to choose one that a PC without a graphics card can run.

Runs in the add-on's own Python, one network or setting per process: model_check.py <setting | file.onnx>
"""

import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from song_check import fixture, used_memory  # noqa: E402  It sets the import path.
import numpy as np  # noqa: E402
import studio_audio  # noqa: E402
from studio_audio import SEPARATOR  # noqa: E402

KEPT = Path(tempfile.gettempdir()) / "stagerig-model-check.npy"


def where(name):
    """One part with other settings, and which steps of the network ran while the memory was highest."""
    import os
    import tempfile
    import threading

    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads, options.inter_op_num_threads = 1 if name == "one-thread" else 2, 1
    options.enable_mem_pattern = options.enable_cpu_mem_arena = False
    if name == "order":
        options.execution_order = ort.ExecutionOrder.MEMORY_EFFICIENT
    elif name == "basic":
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
    elif name == "extended":
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_EXTENDED
    elif name == "unoptimized":
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_DISABLE_ALL
    elif name == "unpacked":
        options.add_session_config_entry("session.disable_prepacking", "1")
    folder = tempfile.mkdtemp()
    options.enable_profiling, options.profile_file_prefix = name == "plain", os.path.join(folder, "run")
    seen, over = [], threading.Event()

    def look():
        while not over.wait(.005):
            seen.append((time.time_ns() // 1000, used_memory()[1]))

    session = ort.InferenceSession(str(studio_audio.TOOLS / SEPARATOR), options, providers=["CPUExecutionProvider"])
    loaded, begun = used_memory(), time.time()
    if name == "plain":
        print("inputs", [(i.name, i.shape, i.type) for i in session.get_inputs()],
              "outputs", [(i.name, i.shape, i.type) for i in session.get_outputs()], "onnxruntime", ort.__version__)
        zero = session.get_profiling_start_time_ns() // 1000
        threading.Thread(target=look, daemon=True).start()
    session.run(["stems"], {"mix": np.zeros((1, 2, studio_audio.SIZE), "f") + .01})
    over.set()
    print("%-12s after loading: highest %d MB, now %d MB. After one part: highest %d MB, now %d MB, %.1f s" % (
        name, *loaded, *used_memory(), time.time() - begun), flush=True)
    if name != "plain":
        return
    with open(session.end_profiling(), encoding="utf-8") as f:
        steps = [e for e in json.load(f) if e.get("cat") == "Node" and e["name"].endswith("_kernel_time")]
    print("clock", zero, steps[0]["ts"], seen[0])

    def size(e, key):
        return int(e["args"].get(key) or 0) // 1_000_000

    print("largest results:")
    for e in sorted(steps, key=lambda e: -size(e, "output_size"))[:30]:
        print("  %5d MB %s %s %s -> %s" % (size(e, "output_size"), e["args"].get("op_name"), e["name"][:90],
              json.dumps(e["args"].get("input_type_shape"))[:160], json.dumps(e["args"].get("output_type_shape"))[:90]))
    first = steps[0]["ts"]
    print("memory over time (ms, MB, step):")
    last = 0
    for at, now in seen:
        if abs(now - last) < 150:
            continue
        last = now
        for start in (zero, 0):
            on = next((e for e in steps if e["ts"] <= at - start < e["ts"] + e["dur"]), None)
            if on:
                break
        print("  %6d %5d %s %s" % ((at - zero - first) // 1000, now, on and on["args"].get("op_name"), on and on["name"][:80]))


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


def candidate(path):
    """Memory and time of another network, and how close its instruments are to those of the one in use."""
    import onnxruntime as ort

    for arena in (False, True):
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.enable_mem_pattern, options.enable_cpu_mem_arena = False, arena
        session = ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
        loaded = used_memory()
        ins, outs = session.get_inputs(), session.get_outputs()
        length = next((n for n in ins[0].shape if isinstance(n, int) and n > 1000), studio_audio.SIZE)
        whole = sound()
        start = (whole.shape[2] - length) // 2
        block = whole[:, :, start : start + length]
        marks = [time.time()]
        for _ in range(3):
            got = session.run(None, {ins[0].name: block})
            marks.append(time.time())
        print("%s, arena %s: %s -> %s" % (path.name, arena, [(i.name, i.shape, i.type) for i in ins], [(o.name, o.shape) for o in outs]))
        print("  after loading: highest %d MB, now %d MB. After 3 parts: highest %d MB, now %d MB, seconds %s" % (
            *loaded, *used_memory(), [round(b - a, 1) for a, b in zip(marks, marks[1:])]), flush=True)
        del session
    was = np.load(KEPT)
    for out, about in zip(got, outs):
        if out.ndim != 4 or out.shape[1] != 6 or out.shape[-1] != length:
            continue
        cut = slice(length // 8, -length // 8)
        a, b = was[:, :, start : start + length][:, :, cut], out[0][:, :, cut]
        for n in range(6):
            fits = [10 * np.log10((a[n] ** 2).sum() / max(((a[n] - b[m]) ** 2).sum(), 1e-12) + 1e-12) for m in range(6)]
            level = 10 * np.log10((a[n] ** 2).mean() + 1e-12)
            print("  %s instrument %d (level %.0f dB): difference %s dB" % (about.name, n, level, [round(float(f), 1) for f in fits]))


if __name__ == "__main__":
    what = sys.argv[-1]
    if what == "reference":
        reference()
    elif what.endswith(".onnx"):
        candidate(Path(what))
    else:
        where(what)
