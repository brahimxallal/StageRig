"""Exercise the actual embedded Windows runtime without a real song or GPU."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
# ruff: noqa: E402
sys.path.insert(0, str(ROOT))
from studio import CoverStudio
from studio_device import child_env, probe_device


def main():
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "Bühne 音楽 Café"
        os.environ.update(
            USERPROFILE=str(home),
            LOCALAPPDATA=str(home / "AppData" / "Local"),
            STAGERIG_FORCE_CPU="1",
            PYTHONUTF8="1",
        )
        studio = CoverStudio(Path(os.environ["LOCALAPPDATA"]) / "StageRig")
        studio.base.mkdir(parents=True)
        assert studio.output.is_relative_to(home)
        if "--existing" in sys.argv:
            shutil.copytree(ROOT / "tools/runtime/studio-2", studio.tools)
        else:
            with tempfile.TemporaryDirectory(dir=studio.base) as work:
                studio._install(Path(work))
        studio.state["enabled"] = True
        studio.songs.call(op="ping")
        # No driver required. A hard exit bypasses Python exception handling.
        broken = home / "broken probe.py"
        broken.write_text("import os; os._exit(71)", encoding="utf8")
        with (
            patch.dict(os.environ, STAGERIG_FORCE_CPU="0"),
            patch("studio_device.AUDIO", broken),
        ):
            assert probe_device(studio.tools, True)["provider"] == "cpu"
            with patch("studio_device.subprocess.run") as run:
                assert probe_device(studio.tools)["provider"] == "cpu"
                run.assert_not_called()
        old = studio.songs.proc
        old.kill()
        old.wait()
        assert studio.songs.call(op="ping") and studio.songs.proc is not old
        os.environ["PATH"] = str(Path(os.environ["SystemRoot"]) / "System32")
        try:
            subprocess.run(
                [
                    studio.tools / "python.exe",
                    "-X",
                    "utf8",
                    ROOT / "tests/song_check.py",
                    "--seed",
                ],
                env=child_env(studio.base / "scratch"),
                check=True,
                timeout=120,
            )
            subprocess.run(
                [studio.tools / "ffmpeg.exe", "-version"],
                stdout=subprocess.DEVNULL,
                check=True,
            )
            for repeat in (False, True):
                start = time.perf_counter()
                studio.perform(
                    dict(action="studio_instant", query="https://youtu.be/abcdefghijk")
                )
                while studio.status()["busy"] and time.perf_counter() - start < 90:
                    time.sleep(0.005)
                elapsed = time.perf_counter() - start
                status = studio.status()
                assert not status["busy"] and status["ready"], status["message"]
                assert status["provider"] == "cpu" and status["chart"]["tier"] == "fast"
                assert status["chart"]["title"] == "Bühne 音楽 Café"
                assert Path(studio.result_path()).is_file()
                assert len(list(studio.output.iterdir())) == 1
                if repeat:
                    assert elapsed < 0.3
                    print("Offline replay ms", round(elapsed * 1000, 2))
                else:
                    studio.songs.stop()

                    def offline(**request):
                        raise AssertionError("Offline hit attempted to use the daemon")

                    studio.songs.call = offline
        finally:
            studio.songs.stop()


if __name__ == "__main__":
    main()
