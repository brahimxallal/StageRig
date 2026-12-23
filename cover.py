"""The finished video of a take: Live's own sound, and which place in it belongs to which picture.

Live, this server and the camera phone each have a clock. The server's clock joins them. camera.py knows when each
picture was taken, and here we work out when each place in Live's sound file was played.
"""

import math
import os
import shutil
from pathlib import Path

SOUNDS = (".wav", ".aif", ".aiff")  # What Live records to, by its settings.
SPAN = 5.0                          # Seconds of a take from which one reading counts.
JITTER = .004                       # Seconds that a good reading may be late.


def places(report):
    """A function that turns a beat of the song into seconds in the sound file.

    Live lays markers over what it records: this beat of the clip is that second of the file.
    """
    start, marker = float(report["start"]), float(report["marker"])
    if not report["warped"]:
        tempo = float(report["tempo"])
        if not tempo > 0:
            raise ValueError("The tempo changed, and Live did not note where.")
        return lambda beat: marker + (beat - start) * 60 / tempo
    points = [(float(beat), float(second)) for beat, second in report["warps"]]
    if len(points) < 2 or report.get("cut") or not all(map(math.isfinite, sum(points, ()))) or any(
            b[0] <= a[0] or b[1] <= a[1] for a, b in zip(points, points[1:])):
        raise ValueError("Live did not say where the song is in its sound.")

    def second(beat):
        beat += marker - start
        a, b = next((pair for pair in zip(points, points[1:]) if beat <= pair[1][0]), points[-2:])
        return a[1] + (beat - a[0]) * (b[1] - a[1]) / (b[0] - a[0])
    return second


def fit_line(points):
    """The clock at second 0 of the file, clock seconds per second of sound, and how unsure that is.

    Each point is (second in the file, clock). Live tells a script its place late, never early. So the least late
    point of every few seconds counts, and a line through them takes out that a sound card has a clock of its own.
    """
    best = {}
    for second, clock in points:
        slot = int(second // SPAN)
        if slot not in best or clock - second < best[slot][1] - best[slot][0]:
            best[slot] = (second, clock)
    good = [(s, c - s) for s, c in best.values()]
    if not good:
        raise ValueError("Live did not say when it played.")
    offset, slope = min(a for _, a in good), 0.0
    for _ in range(3):  # Points that turn out to be late are left out, and the rest is looked at again.
        if len(good) < 4 or max(good)[0] - min(good)[0] < 20:
            break
        middle, mean = sum(s for s, _ in good) / len(good), sum(a for _, a in good) / len(good)
        slope = sum((s - middle) * (a - mean) for s, a in good) / sum((s - middle) ** 2 for s, _ in good)
        offset = mean - slope * middle
        left = [(s, a) for s, a in good if a - offset - slope * s <= JITTER]
        if len(left) == len(good):
            break
        good = left
    if abs(slope) > .0005:
        raise ValueError("The clocks of Live and the PC do not fit together.")
    return offset, 1 + slope, max(abs(a - offset - slope * s) for s, a in good)


def line_up(report, ahead=0.0):
    """What the video has to know about its sound. ahead is how far this server's clock is before that of Live."""
    second = places(report)
    offset, rate, unsure = fit_line([(second(float(beat)), float(clock)) for beat, clock in report["times"]])
    return {"began": offset + ahead, "rate": rate, "unsure": round(unsure, 4),
            "seconds": round(int(report["length"]) / float(report["rate"]), 3), "sample_rate": int(report["rate"])}


def copy_sound(report, target):
    """Copy Live's file. An unsaved set keeps its recordings in a temporary folder, so ours must not depend on it."""
    source = Path(str(report["file"]))
    if source.suffix.lower() not in SOUNDS or not source.is_file():
        raise FileNotFoundError(source.name)
    target = Path(target).with_suffix(source.suffix.lower())
    before = source.stat()
    try:
        shutil.copyfile(source, target)
        after = source.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) \
                or os.path.getsize(target) != after.st_size:
            raise OSError("Live is still writing.")
    except OSError:
        target.unlink(missing_ok=True)
        raise
    return target
