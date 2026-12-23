"""The real Studio add-on on Windows, run with the scripts from the folder the packaged app unpacks.

Downloads about 150 MB. STAGERIG_ADDON_CACHE keeps the downloads between runs.
No song is fetched from the internet and no graphics card is needed.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch
import wave

ROOT = Path(__file__).resolve().parents[1]
# ruff: noqa: E402
sys.path.insert(0, str(ROOT))
import studio
import studio_device


def write_setlist(folder):
    """A one-song setlist folder, as another PC would have written it. Returns the version and its WAV."""
    import library
    import setlist_folder

    folder = Path(folder)
    (folder / "audio").mkdir(parents=True)
    (folder / "charts").mkdir()
    rate, frames = 44100, 44100 * 8
    heard = dict(source="yt:aaaaaaaaaaa", frames=frames - 2 * rate, print=[50] * 64)
    recording = library.recording_id(heard["source"], heard["frames"], heard["print"])
    made = dict(offset=0.0, downbeat=0.0, meter=[4, 4], factor=1.0, bpm=120.0, lock=True, pitch=0, mute=["bass"], renderer=2)
    version = library.version_id(recording, made)
    wav = folder / "audio" / f"StageRig-{version[2:]}.wav"
    with wave.open(str(wav), "wb") as out:
        out.setparams((2, 2, rate, 0, "NONE", ""))
        out.writeframes(bytes(frames * 4))  # silence: only the bytes have to arrive
    chart = dict(
        stagerig_chart=1, recording=recording, version=version, made=made, audio=wav.name, title="Northbound",
        artist="Test", tier="fast", analysis=3, bpm=120.0, meter=[4, 4], beats=16.0, start=4.0, lock=True,
        drift_ms=0.0, tonic=0, mode="major", map=[[4.0, 0.0], [16.0, 6.0]], sections=[[4.0, 16.0, "A"]],
        chords=[[4.0, 16.0, 0, 0, "maj", 0.9]], source=heard["source"], frames=heard["frames"], print=heard["print"])
    data = library.canonical(chart)
    name = hashlib.sha256(data).hexdigest()[:12] + ".json"
    (folder / "charts" / name).write_bytes(data)

    def entry(path, **more):
        content = path.read_bytes()
        return dict(file=path.name, size=len(content), sha256=hashlib.sha256(content).hexdigest(), **more)

    song = dict(title="Northbound", artist="Test", recording=dict(heard, id=recording, title="Northbound",
                artist="Test", upload="", seconds=6.0), version=dict(id=version, made=made, key="C"),
                audio=entry(wav, frames=frames), charts=[entry(folder / "charts" / name, tier="fast")], edits=[])
    (folder / "setlist.json").write_bytes(setlist_folder.sealed(dict(
        stagerig_setlist=1, id="l_0badcafe", name="Stick", app="test", made=1, audio=True, songs=[song],
        order=[{"song": 0}])))
    return version, wav


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--packaged", help="the _MEI folder of a running StageRig.exe")
    args.add_argument("--setlist", help="only write a small setlist folder here, for scripts/test-portable.ps1")
    options = args.parse_args()
    if options.setlist:
        version, wav = write_setlist(options.setlist)
        print(json.dumps(dict(version=version, sha256=hashlib.sha256(wav.read_bytes()).hexdigest())))
        return
    packaged = options.packaged
    assert hasattr(studio, "SCRIPTS") and hasattr(studio_device, "AUDIO"), "The worker's scripts moved. Update this check."
    cache = os.environ.get("STAGERIG_ADDON_CACHE")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        home = Path(tmp) / "Bühne 音楽 Café"
        os.environ.update(
            USERPROFILE=str(home),
            LOCALAPPDATA=str(home / "AppData" / "Local"),
            STAGERIG_FORCE_CPU="1",
            PYTHONUTF8="1",
        )
        # A copy of the unpacked app (or of the checkout), so that a file can be planted beside the scripts.
        app = Path(tmp) / "app"
        if packaged:
            shutil.copytree(packaged, app)
        else:
            shutil.copytree(ROOT / "scripts", app / "scripts")
            for source in ROOT.glob("*.py"):
                shutil.copy2(source, app)
        # The add-on's own packages must win over anything in the app folder.
        (app / "numpy.py").write_text('raise SystemExit("A file in the app folder won over the add-on.")\n')
        studio.SCRIPTS = app / "scripts"
        studio_device.AUDIO = app / "scripts" / "studio_audio.py"

        addon = studio.Studio(studio_device.studio_root(), home / "Music" / "StageRig")
        addon.downloads.mkdir(parents=True)
        if cache and Path(cache).is_dir():
            for file in Path(cache).iterdir():
                shutil.copyfile(file, addon.downloads / file.name)  # The install checks every hash.
        addon.install(threading.Event())
        if cache:
            shutil.copytree(addon.downloads, cache, dirs_exist_ok=True)
        print("Add-on installed with the scripts from", packaged or "the checkout")
        try:
            assert addon.worker.ask("ping")
            old = addon.worker.proc
            old.kill()
            old.wait()
            assert addon.worker.ask("ping") and addon.worker.proc is not old
            subprocess.run([addon.tools / "ffmpeg.exe", "-version"], stdout=subprocess.DEVNULL, check=True)

            # A driver that ends the process must leave the processor in charge. No driver is needed for this.
            broken = home / "broken probe.py"
            broken.write_text("import os; os._exit(71)", encoding="utf-8")
            with patch.dict(os.environ, STAGERIG_FORCE_CPU="0"), patch.object(studio_device, "AUDIO", broken):
                assert studio_device.probe(addon.tools, True)["provider"] == "cpu"
                with patch.object(studio_device.subprocess, "run") as run:
                    assert studio_device.probe(addon.tools)["provider"] == "cpu"
                    run.assert_not_called()

            # The analysis itself, on a generated progression, with the add-on's Python.
            subprocess.run(
                [addon.tools / "python.exe", "-X", "utf8", ROOT / "tests" / "song_check.py"],
                env=studio_device.child_env(addon.base / "scratch"),
                check=True,
                timeout=600,
            )
        finally:
            addon.worker.close()
    print("Add-on check passed.")


if __name__ == "__main__":
    main()
