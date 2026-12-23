"""How long a saved song takes on the PC, from the text to the finished chart, with 500 saved songs.

    python tests/song_speed.py

This is the library's part of the way from a tap to the answer. Fails above 300 ms.
"""

import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import library as lib  # noqa: E402
from test_library import chart, made, write_wav  # noqa: E402

SONGS, ROUNDS = 500, 100


def build(home):
    """500 songs written directly: adding them one by one would time the disk, not the lookup."""
    library = lib.Library(home / "library", home / "Music")
    library.open()
    seed = home / "Music" / "seed.wav"
    write_wav(seed, lib.RATE * 240)
    info = os.stat(seed)
    sha = lib.file_hash(seed)
    beats = 960.0
    rows = [[4.0 + i * 4, 8.0 + i * 4, i % 12, i % 12, "maj", 0.9] for i in range(150)]
    rows[-1][1] = beats
    long_chart = lib.check_chart(
        chart(beats=beats, chords=rows, sections=[[4.0, beats, "A"]],
              map=[[4.0 * (i + 1), 0.417 + i] for i in range(239)])
    )
    for n in range(SONGS):
        record = lib.check_recording({"source": "file:%012x" % n, "title": "Song number %d" % n, "artist": "Band"})
        rid = lib.recording_id(record["source"], n, [])
        plan = lib.clean_made(made())
        vid = lib.version_id(rid, plan)
        name = "StageRig-" + vid[2:] + ".wav"
        os.link(str(seed), str(home / "Music" / name))
        charts = {"fast": library._write_chart(long_chart, vid, rid, plan, record, name), "pro": ""}
        library.data["recordings"][rid] = record
        library.data["versions"][vid] = {
            "recording": rid, "made": plan, "wants": [], "charts": charts, "key": "Bb", "used": n, "damaged": False,
            "review": 0, "wav": {"name": name, "size": info.st_size, "frames": lib.RATE * 240, "sha256": sha,
                                 "mtime_ns": info.st_mtime_ns, "checked": 0},
        }
    library.save()
    library.close()


def main():
    with tempfile.TemporaryDirectory() as temp:
        home = Path(temp)
        build(home)
        start = time.perf_counter()
        library = lib.Library(home / "library", home / "Music")
        library.open()
        print("open %d songs: %.0f ms" % (SONGS, (time.perf_counter() - start) * 1000))
        times = []
        for n in range(ROUNDS):
            text = "Song number %d" % (n * 5 % SONGS)
            start = time.perf_counter()
            vid = library.match(text)["version"]
            assert library.fresh(vid) == "offline"
            assert library.version(vid)
            json.dumps(library.chart(vid))
            library.used(vid)
            times.append((time.perf_counter() - start) * 1000)
        library.close()
    times.sort()
    p95 = times[int(ROUNDS * 0.95) - 1]
    print("a saved song: p50 %.1f ms, p95 %.1f ms, worst %.1f ms" % (times[ROUNDS // 2], p95, times[-1]))
    return 1 if p95 > 300 else 0


if __name__ == "__main__":
    sys.exit(main())
