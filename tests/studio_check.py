"""The add-on with the separation model: install, download the model, separate a generated track.

Windows x64 only. Downloads about 300 MB into a temporary folder. Nothing is fetched from YouTube.
The quick part, without the model, is tests/portability_check.py.
"""

import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parent.parent
# ruff: noqa: E402
sys.path.insert(0, str(ROOT))
import studio
import studio_device


def main():
    if not studio.STEM:
        print("No separation model is pinned. Nothing to check.")
        return
    os.environ.update(STAGERIG_FORCE_CPU="1", PYTHONUTF8="1")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        root = Path(folder)
        addon = studio.Studio(root, root / "music")
        stop = threading.Event()
        addon.install(stop)
        addon.model(stop)
        assert addon.has_model(), "The separation model did not arrive."
        print("Add-on and separation model installed.", flush=True)
        for mode in (["--cost"], ["--stems"]):
            subprocess.run(
                [addon.tools / "python.exe", "-X", "utf8", ROOT / "tests" / "song_check.py", *mode],
                env=studio_device.child_env(addon.base / "scratch"),
                check=True,
                timeout=1800,
            )
        compare(addon)
    print("Separation check passed.")


# The same network with its attention computed in pieces, and with half the window.
OTHERS = "https://huggingface.co/Andremi/audioweb-models/resolve/main/"


def compare(addon):
    """What other builds of the network need. A failure here says nothing about the app."""
    import urllib.request

    files = []
    for name in ("demucs_htdemucs_6s_s39_fp16w_ca.onnx", "demucs_htdemucs_6s_s78_fp16w_ca.onnx"):
        try:
            with urllib.request.urlopen(urllib.request.Request(OTHERS + name, headers={"User-Agent": "Mozilla/5.0"}), timeout=60) as answer:
                data = answer.read()
        except OSError as error:
            print(name, error)
            continue
        (addon.tools / name).write_bytes(data)
        files.append(str(addon.tools / name))
        print(name, len(data), hashlib.sha256(data).hexdigest(), flush=True)
    settings = "plain", "order", "basic", "extended", "unoptimized", "unpacked", "one-thread"
    for what in ("reference", *files, *settings):
        try:
            subprocess.run([addon.tools / "python.exe", "-X", "utf8", ROOT / "tests" / "model_check.py", what],
                           env=studio_device.child_env(addon.base / "scratch"), timeout=300)
        except subprocess.TimeoutExpired:
            print(what, "took too long")


if __name__ == "__main__":
    main()
