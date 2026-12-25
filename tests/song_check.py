"""The beat network and the chord networks on a drifting song. Run with the installed studio-2 interpreter.

--seed    also put the song into the cache as abcdefghijk, so it can be prepared without the internet
--stems   also separate it with the real network
--cost    only print what a separation with the real network needs: memory and seconds per part, on the processor
          (--small: as on a PC with little free memory)
"""

import sys
import time
from pathlib import Path

# Embedded Python isolates the import path.
# ruff: noqa: E402
sys.path += [
    str(Path(__file__).resolve().parents[1] / "scripts"),
    str(Path(__file__).resolve().parents[1]),
]
import numpy as np
import studio_audio
from chords import label
from song_audio import RATE, chart_of, decide, hear, measure, render
from song_chords import harmony, listen
from studio_audio import CHORDS, SEPARATOR, STEMS, Mix, Networks, separate

WISH = {"offset": 0.0, "downbeat": None, "bpm": None, "factor": 1.0, "lock": True, "meter": None, "pitch": 0, "mute": []}

progression = [
    [60, 64, 67],
    [60, 64, 67],
    [65, 69, 72, 76],
    [67, 71, 74],
    [69, 72, 76, 79],
    [62, 65, 69, 72],
    [55, 59, 62, 65],
    [60, 64, 67],
]
roots = [36, 40, 41, 35, 33, 38, 43, 36]


def sine(note, t):
    return np.sin(2 * np.pi * 440 * 2 ** ((note - 69) / 12) * t)


def fixture():
    """The song, its chords alone, its bass alone (as int16 stereo) and its bar lines in seconds."""
    bars = [0.417]
    data = np.zeros(round(RATE * 62))
    bass, chords = np.zeros_like(data), np.zeros_like(data)
    rng = np.random.default_rng(3)
    at = bars[0]
    for i, bpm in enumerate(np.linspace(118, 124, 120)):
        if i and i % 4 == 0:
            bars.append(at)
        t = np.arange(round(RATE * 60 / bpm)) / RATE
        a = round(at * RATE)
        part = slice(a, a + len(t))
        n = i // 4 % 8
        bass[part] = 0.16 * sine(roots[n], t)
        chords[part] = 0.07 * sum(sine(k, t) for k in progression[n]) * np.exp(-t * 1.8)
        data[part] = 0.035 * sine(81 + i % 5, t)
        if i % 2 == 0:
            data[part] += (
                (0.6 if i % 4 == 0 else 0.25)
                * np.exp(-t * 23)
                * np.sin(2 * np.pi * t * (55 + 90 * np.exp(-t * 40)))
            )
        else:
            data[part] += 0.16 * rng.normal(size=len(t)) * np.exp(-t * 30)
        data[part] += 0.1 * rng.normal(size=len(t)) * np.exp(-t * 100)
        at += 60 / bpm

    def stereo(x):
        return np.repeat(
            np.clip(x * 30000, -32768, 32767).astype("<i2")[:, None], 2, axis=1
        )

    return stereo(data + chords + bass), stereo(chords), stereo(bass), np.array(bars)


def names(chart):
    """The chord on every quarter note of the first eight bars."""
    rows = [(row, label(row[2], row[3], row[4], chart["tonic"], chart["mode"])) for row in chart["chords"]]
    return [next((name for row, name in rows if row[0] <= beat < row[1]), "-") for beat in range(4, 36)]


def used_memory():
    """(most memory this process ever had, what it has now) in MB."""
    if sys.platform != "win32":
        with open("/proc/self/status", encoding="utf-8") as f:
            rows = dict(line.split(":", 1) for line in f)
        return tuple(int(rows[name].split()[0]) * 1024 // 1_000_000 for name in ("VmHWM", "VmRSS"))
    import ctypes

    class Counters(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("faults", ctypes.c_uint32)] + [
            (name, ctypes.c_size_t) for name in ("peak", "now", "a", "b", "c", "d", "file", "peak_file")]

    value = Counters(size=ctypes.sizeof(Counters))
    kernel = ctypes.windll.kernel32
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    kernel.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
    if not kernel.K32GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(value), value.size):
        raise ctypes.WinError()
    return value.peak // 1_000_000, value.now // 1_000_000


def cost(seconds=30):
    """Run in a process of its own, so that the highest memory is the separation's."""
    import tempfile

    if sys.platform == "linux":
        import ctypes

        # The C library of Linux gives a big block back at once, but raises what counts as big while it works, up to 32 MB. In the
        # end it holds 500 MB that nobody uses. It doesn't do that as soon as this number (M_TRIM_THRESHOLD) is set.
        ctypes.CDLL(None).mallopt(-1, 128 << 10)
    small = "--small" in sys.argv
    studio_audio.free_memory = lambda: 0 if small else studio_audio.FAST
    data = np.tile(fixture()[0], (1 + seconds // 62, 1))[: RATE * seconds]
    before, marks = used_memory()[1], []

    def step(percent):
        marks.append((time.perf_counter(), used_memory()[1]))

    with tempfile.TemporaryDirectory() as folder:
        separate(data, Path(folder) / "stems.npy", Networks("cpu", 2)(SEPARATOR), step)
    step(100)
    took = [b[0] - a[0] for a, b in zip(marks, marks[1:])]
    print("little memory free," if small else "enough memory free,", end=" ")
    print("separation on the processor, 2 threads: before %d MB, highest %d MB, between parts %s MB" % (
        before, used_memory()[0], [m for _, m in marks[1:]]))
    print("seconds per part of 7.8 s (the first one loads the network): %s" % [round(t, 1) for t in took])
    # Python for Windows needs 1250 MB (measured under Wine) and Python for Linux 1010, against 4900 and 4800 the fast way.
    assert not small or used_memory()[0] < 1400, "The separation needs too much for a small PC."


if __name__ == "__main__":
    if "--cost" in sys.argv:
        cost()
        sys.exit()
    data, chords, bass, bars = fixture()
    networks = Networks("cpu", 2)
    if "--seed" in sys.argv:
        import json

        folder = Path(sys.executable).parents[2] / "cache" / "abcdefghijk"
        folder.mkdir(parents=True)
        np.save(folder / "source.npy", data)
        (folder / "source.json").write_text(json.dumps({"title": "Bühne 音楽 Café", "channel": "Band"}), encoding="utf-8")
    song = decide(data, hear(data, networks), WISH)
    lines = song["rows"][:, 1]
    off = max(abs(lines - bar).min() for bar in bars)
    print(song["bpm"], song["meter"], "first bar", round(song["downbeat"], 4), "worst bar", round(off * 1000, 1), "ms")
    assert song["meter"] == [4, 4] and song["lock"] and abs(song["downbeat"] - bars[0]) < 0.01 and off < 0.015

    out = np.concatenate(list(render(data, song)))
    first, worst, count = measure(data, out, song)
    print("finished file: first", first, "worst", worst, "ms in", count, "bars")
    assert first <= 10 and worst <= 15 and count > 20
    assert not out[: round(240 * RATE / song["bpm"]) - round(0.05 * RATE)].any()
    again = decide(out, hear(out, networks), WISH)
    print("found again:", again["bpm"], "drift", round(again["drift"] * 1000, 1), "ms")
    assert abs(again["bpm"] - song["bpm"]) <= 0.1 and again["drift"] <= 0.015

    expected = "C C/E Fmaj7 G/B Am7 Dm7 G7 C".split()
    roots, chart = [0, 0, 5, 7, 9, 2, 7, 0], chart_of(song)
    for title, sound, steps in (("the band", data, []), ("without the bass", data - bass, [])):
        chart.update(harmony(chart, listen(sound, networks(CHORDS), steps.append)))
        got = names(chart)
        root = np.mean([row[2] == roots[k // 4] for k in range(32) for row in chart["chords"] if row[0] <= k + 4 < row[1]])
        exact = np.mean([a == expected[k // 4] for k, a in enumerate(got)])
        print(title, chart["tonic"], chart["mode"], f"roots {root:.0%} names {exact:.0%}", got[::4], len(steps), "steps")
        assert "?" not in got and steps == sorted(steps)
        # Without the bass nobody can hear that a chord stands on another note, and Am7 is C over A.
        assert root >= (0.95 if sound is data else 0.7)
    assert (chart["tonic"], chart["mode"]) == (0, "major")

    if "--stems" in sys.argv:
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "stems.npy"
            separate(data, path, networks(SEPARATOR))
            stems = np.load(path)

        def level(x):
            return 10 * np.log10(np.square(x.astype("f")).mean() + 1)

        less = Mix(stems, [name for name in STEMS if name != "bass"])[:]
        print("the bass alone %.1f dB, what is left of it when it is muted %.1f dB" % (level(bass), level(less - (data - bass))))
        assert level(less - (data - bass)) < level(bass) - 6
