"""The add-on with the separation model: install, download the model, separate a generated track.

Windows x64 only. Downloads about 300 MB into a temporary folder. Nothing is fetched from YouTube.
The quick part, without the model, is tests/portability_check.py.
"""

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
        addon.get("stems", stop)
        assert addon.has("stems"), "The separation model did not arrive."
        print("Add-on and separation model installed.", flush=True)
        for mode in (["--cost"], ["--cost", "--small"], ["--stems"]):
            subprocess.run(
                [addon.tools / "python.exe", "-X", "utf8", ROOT / "tests" / "song_check.py", *mode],
                env=studio_device.child_env(addon.base / "scratch"),
                check=True,
                timeout=1800,
            )
    print("Separation check passed.")


if __name__ == "__main__":
    main()
