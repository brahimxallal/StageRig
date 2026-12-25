"""Where the time of a new song goes: the worker's own steps on a generated song, then saving it.

    python tests/stage_speed.py [seconds] [folder]

Needs numpy and FFmpeg. With onnxruntime and a folder that holds logmel.onnx, beat_this_small0.onnx and lv_chordia.onnx
the networks are real. Without them only the program around them is timed. Nothing is fetched from the internet, so
searching and downloading are not in it.
"""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT), str(Path(__file__).resolve().parent)]
# ruff: noqa: E402
# As the add-on's process runs: one thread for numpy. More make the chords several times slower.
os.environ.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
import numpy as np

import library as lib
import studio_audio
import studio_daemon
from song_check import WISH, fixture
from studio_audio import RATE


class Answers:
    """Stands in for the networks: a bump on every beat of the generated song, and chords that nobody is sure of."""

    def __init__(self, beats):
        self.beats, self.at = beats, 0

    def run(self, _, feed):
        if "audio" in feed:
            return [np.zeros((1501, 128), "f")]
        if "cqt" in feed:
            return [np.full((len(feed["cqt"]), many), 1 / many, "f") for many in (73, 13, 4, 4, 3, 3)]
        frames = (np.arange(1500) + self.at) / 50
        self.at += 1350
        bump = 11 * np.exp(-0.5 * ((frames[:, None] - self.beats) / 0.016) ** 2).max(1) - 7
        down = 11 * np.exp(-0.5 * ((frames[:, None] - self.beats[::4]) / 0.016) ** 2).max(1) - 7
        return bump[None].astype("f"), down[None].astype("f")


def main():
    seconds = int(sys.argv[1]) if len(sys.argv) > 1 else 90
    models = Path(sys.argv[2]) if len(sys.argv) > 2 else None
    one = fixture()[0]
    data = np.tile(one, (1 + seconds * RATE // len(one), 1))[: seconds * RATE]
    beats = np.cumsum(np.concatenate([[0.417], 60 / np.tile(np.linspace(118, 124, 120), 1 + seconds // 60)]))
    with tempfile.TemporaryDirectory() as temp:
        temp = Path(temp)
        sound = subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "s16le", "-ar", str(RATE), "-ac", "2", "-i", "pipe:0", "-c:a", "aac",
             "-b:a", "128k", "-f", "adts", "pipe:1"], input=data.tobytes(), capture_output=True, check=True).stdout

        marks = [("start", time.perf_counter())]

        class Out(io.StringIO):
            def write(self, text):
                if text.startswith("{") and '"phase"' in text:
                    phase = json.loads(text)["phase"]
                    if phase != marks[-1][0]:
                        marks.append((phase, time.perf_counter()))
                return len(text)

        worker = studio_daemon.Worker(Out())
        worker.find = lambda name: {"title": "Song", "channel": "Band"}
        worker.download = lambda job, info: sound
        if models:
            studio_audio.TOOLS = models
            worker.networks = studio_audio.Networks("cpu", 2)
        else:
            fake = Answers(beats)
            worker.networks = lambda name, wait=None: fake
        out = temp / "song.part"
        message = dict(id=1, op="prepare", source="yt:aaaaaaaaaaa", want=WISH, known=None, folder=str(temp / "cache"),
                       out=str(out))
        job = studio_daemon.Job(worker, message)
        job.run()
        if "ok" not in job.answer:
            raise SystemExit("It failed: %s" % job.answer)
        marks.append(("saving", time.perf_counter()))
        answer = json.loads(json.dumps(job.answer["ok"], allow_nan=False))
        answer["recording"]["source"] = message["source"]
        library = lib.Library(temp / "library", temp / "Music")
        library.open()
        temporary = library.temp()
        out.replace(temporary)
        library.add(answer, temporary, WISH, "")
        library.close()
        marks.append(("end", time.perf_counter()))
    took = {}
    for (phase, a), (_, b) in zip(marks, marks[1:]):
        took[phase] = took.get(phase, 0) + b - a
    took.pop("start", None)
    print("A new song of %d s, %s:" % (seconds, "with the networks" if models else "without the networks"))
    for phase, value in sorted(took.items(), key=lambda row: -row[1]):
        print("  %-12s %6.2f s" % (phase, value))
    print("  %-12s %6.2f s" % ("together", sum(took.values())))


if __name__ == "__main__":
    main()
