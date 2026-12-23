"""Makes the finished video of one take. Runs once per video, in the Python of the add-on.

A job comes as one line of JSON on stdin, and answers go as lines of JSON to stdout: first what the phone needs to show
the take at once, then the progress, then the finished video. It ends as soon as stdin closes, so nothing goes on
without StageRig. Paths and the words of errors never leave this process.
"""

import errno
import itertools
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time

# The embedded Python doesn't know this folder. It comes last, so nothing in it can hide a real package.
sys.path.append(str(Path(__file__).resolve().parent))
# ruff: noqa: E402
import numpy as np

import cover_plan

RATE = 22050       # For listening only. The video gets the sound as Live recorded it.
FPS = 30
WIDE, HIGH = 1080, 1920
SMALL = 96, 54
ROUGH = 2          # The moves are made in a picture this much bigger than the video. The deepest needs all of it.
CARD = ["-hwaccel", "d3d11va"] if os.name == "nt" else []  # Every graphics card that Windows knows.
FFMPEG = Path(sys.executable).parent / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
CALM = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)  # Live keeps the processor whenever it needs it.
running = []


class Failed(Exception):
    pass


def say(**message):
    print(json.dumps(message, allow_nan=False), flush=True)


def start(args, stdin=subprocess.DEVNULL, **more):
    program = str(FFMPEG) if FFMPEG.exists() else "ffmpeg"
    process = subprocess.Popen(
        [program, "-hide_banner", "-nostdin", "-y", *map(str, args)], stdin=stdin,
        creationflags=CALM | getattr(subprocess, "CREATE_NO_WINDOW", 0), **more)
    running.append(process)
    return process


def run(args):
    """Returns what FFmpeg wrote to stdout and to stderr."""
    process = start(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, words = process.communicate()
    if process.returncode:
        raise problem(words)
    return out, words


def problem(words):
    full = b"No space left on device" in words or b"error code: -28" in words
    return OSError(errno.ENOSPC, "full") if full else Failed()


def seconds_of(job, at):
    """Which second of Live's sound belongs to a second of the camera's video."""
    return (at * job["video_rate"] + job["ahead"]) / job["sound_rate"]


def listen(job):
    out, _ = run(["-v", "error", "-i", job["sound"], "-f", "f32le", "-ac", "2", "-ar", RATE, "pipe:1"])
    sound = np.frombuffer(out[:len(out) // 8 * 8], "<f4").reshape(-1, 2)
    if not len(sound):
        raise Failed
    return sound.mean(1), float(np.abs(sound).max())


def look(job):
    """One small grey picture a second. The camera makes a picture that stands alone that often, so this is quick."""
    try:  # The other pictures aren't even read, so several of these can be decoded at once.
        out, words = run(["-v", "info", "-discard", "nokey", "-skip_frame", "nokey", "-i", job["video"], "-an", "-fps_mode", "passthrough",
                          "-vf", "scale=%d:%d,format=gray,showinfo" % SMALL, "-f", "rawvideo", "pipe:1"])
    except Failed:
        return cover_plan.Motion()  # Then nobody knows what moves, and the moves go to the middle.
    size = SMALL[0] * SMALL[1]
    pictures = np.frombuffer(out[:len(out) // size * size], np.uint8).reshape(-1, SMALL[1], SMALL[0])
    times = [float(t) for t in re.findall(rb"pts_time:\s*([\d.]+)", words)][:len(pictures)]
    return cover_plan.Motion([seconds_of(job, t) for t in times], pictures[:len(times)])


def taken(job):
    """When the pictures were taken, see cover_plan.even(). This only reads the list of them."""
    out, _ = run(["-v", "error", "-i", job["video"], "-map", "0:v:0", "-c", "copy", "-f", "framecrc", "-"])
    unit = re.search(rb"#tb 0: (\d+)/(\d+)", out)
    return cover_plan.even([int(t) * int(unit[1]) / int(unit[2]) for t in re.findall(rb"^0,[^,]*,\s*(-?\d+)", out, re.M)])


def placed(rows, rate, shift, now):
    """An FFmpeg expression for the second where a picture belongs, if second t of the film becomes t * rate + shift."""
    now = "(%s*%.9f%+.6f)" % (now, rate, shift)
    return pick([(until * rate + shift, "(%.6f+%.9f*round((%s-%.6f)/%.9f))" % (first, step, now, first, step) if step else now)
                 for until, first, step in ((u, f * rate + shift, s * rate) for u, f, s in rows)], now)


def centred(rows, long):
    """How many seconds to move the pictures, so that each falls on one of the video and never between two of them."""
    _, first, step = next(row for row in rows if row[0] > long / 2)
    if not step or abs(step * FPS - 1) > .005:  # Another pace than that of the video.
        return 0
    at = (first + step * round((long / 2 - first) / step)) * FPS
    return (round(at) - at) / FPS


def preview(job):
    """The camera's own pictures with Live's sound. Nothing is encoded but the sound, so it is there at once."""
    later = -job["ahead"] / job["sound_rate"]
    place = ["adelay=%d:all=1" % round(later * 1000)] if later > 0 else []
    # The film's own pace is in these times already, and so is what was cut off.
    pace = job["video_rate"] / job["sound_rate"]
    when = "setts=ts='%s/TB'" % placed([(u * pace, f * pace, s * pace) for u, f, s in job.get("taken") or cover_plan.even(())], 1, min(0, later), "TS*TB")
    # A player wants to read the table of all pictures first. With room for it in front, the video is written only once.
    table = 1_000_000 + 4000 * int(job["video_seconds"])
    run(["-v", "error", "-itsscale", "%.9f" % pace, "-i", job["video"],
         *(["-ss", "%.4f" % -later] if later < 0 else []), "-i", job["sound"], "-map", "0:v:0", "-map", "1:a:0",
         "-c:v", "copy", "-bsf:v", when, "-af", ",".join(["aresample=48000", *place]), "-c:a", "aac", "-aac_coder", "fast",
         "-b:a", "192k", "-ac", "2", "-moov_size", table, "-f", "mp4", job["preview"]])
    return later


def pick(parts, now):
    """An FFmpeg expression for the part that now falls into. Each one is (its end, its value).

    It halves them again and again, because FFmpeg refuses one long row of the moves of a whole song.
    """
    if len(parts) == 1:
        return parts[0][1]
    half = len(parts) // 2
    return "if(lt(%s,%.3f),%s,%s)" % (now, parts[half - 1][0], pick(parts[:half], now), pick(parts[half:], now))


def curve(keyframes):
    """The zoom as an FFmpeg expression of the picture's number, which counts from 1. The same soft ramps as cover_plan.zoom_at()."""
    now, parts = "(on-1)/%d" % FPS, []
    for (a, low), (b, high) in zip(keyframes, keyframes[1:]):
        parts.append((b, "%.4f" % low if low == high else
                      "(%.4f%+.4f*(0*st(1,clip((%s-%.3f)/%.3f,0,1))+ld(1)^3*(ld(1)*(ld(1)*6-15)+10)))" % (low, high - low, now, a, b - a)))
    return pick([*parts, (0, "%.4f" % keyframes[-1][1])], now)


def fitted(times=1.0):
    """Scaled to fit into the video, or into that many times its size. Nothing gets bigger before the last step."""
    size = (WIDE, HIGH) if times == 1 else ("'min(iw,%d)'" % (WIDE * times), "'min(ih,%d)'" % (HIGH * times))
    return "scale=%s:%s:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos" % size


def kept(job, plan, after=0.0):
    """The part of the film that is kept, as evenly as the camera took it. after: how many seconds of it nobody read."""
    long = plan["end"] - plan["start"]
    rows, rate = job.get("taken") or cover_plan.even(()), job["video_rate"] / job["sound_rate"]
    shift = job["ahead"] / job["sound_rate"] - plan["start"]
    shift += centred([(until * rate + shift, first * rate + shift, step * rate) for until, first, step in rows], long)
    return ["setpts='(%s)/TB'" % placed(rows, rate, shift, "(T+%.6f)" % after if after else "T"),
            "fps=%d:start_time=0" % FPS, "trim=end=%.4f" % long]


def framed(plan):
    """The black around the picture, and the fades."""
    return ["pad=%d:%d:-1:-1" % (WIDE, HIGH), "setsar=1", "format=yuv420p", "fade=t=in:d=%.2f" % plan["fade_in"],
            "fade=t=out:st=%.3f:d=%.2f" % (plan["end"] - plan["start"] - plan["fade_out"], plan["fade_out"])]


def picture_filter(job, plan):
    """The part that is kept, then the moves inside the camera's picture, and only then the black around it."""
    steps, frames = kept(job, plan), plan["keyframes"]
    zoomed = [(b[0], str(int(max(a[1], b[1]) > 1))) for a, b in zip(frames, frames[1:])]
    if any(on == "1" for _, on in zoomed):
        zoom, (x, y) = "(%s)" % curve(frames), plan["aim"]
        left, top = "W*%.3f*(1-1/%s)" % (x, zoom), "H*%.3f*(1-1/%s)" % (y, zoom)
        right, low = "%s+W/%s" % (left, zoom), "%s+H/%s" % (top, zoom)
        corners = (left, top), (right, top), (left, low), (right, low)
        # From 4K, the deepest move still shows only real pixels, and it takes less time than in the whole picture.
        steps.append(fitted(ROUGH))
        steps.append("perspective=%s:interpolation=cubic:eval=frame:enable='%s'" % (
            ":".join("x%d='%s':y%d='%s'" % (i, a, i, b) for i, (a, b) in enumerate(corners)),
            pick(zoomed, "t")))  # Elsewhere the picture passes untouched.
    return ",".join([*steps, fitted(), *framed(plan)])


def card(job):
    """What moves the pictures on the graphics card, many times as fast. Nothing if this PC has no card that does it right."""
    size = job.get("width", 0), job.get("height", 0)
    if job.get("careful") or not all(size):
        return None
    scale = min(WIDE / size[0], HIGH / size[1])
    try:
        import cover_card
        return cover_card.Card(size, [int(n * scale + .5) // 2 * 2 for n in size])
    except Exception:  # No ONNX Runtime, no card, or one that can't be trusted.
        return None


def through(card, plan, source, sink):
    """Takes every picture from the film to the card, and from there to the finished video, all three at the same time."""
    big, small = queue.Queue(3), queue.Queue(3)

    def read():
        name, *facts = source.stdout.readline().split()
        if [b"W%d" % card.size[0], b"H%d" % card.size[1]] != facts[:2]:
            raise Failed
        small.put([b" ".join([name, b"W%d" % card.fit[0], b"H%d" % card.fit[1], *facts[2:]]) + b"\n"])
        room = itertools.cycle([np.empty(card.size[0] * card.size[1] * 3 // 2, np.uint8) for _ in range(5)])
        while source.stdout.readline():  # The word FRAME, and then its bytes.
            data = next(room)  # Three wait, the card has one and one gets filled.
            if source.stdout.readinto(data) < data.size:
                raise Failed
            big.put(data)
        if source.wait():  # It broke off between two pictures.
            raise Failed
        big.put(None)

    def move():
        n = 0
        while (data := big.get()) is not None:
            small.put([b"FRAME\n", *card.move(data, cover_plan.zoom_at(plan["keyframes"], n / FPS), plan["aim"])])
            n += 1
        small.put(None)

    def write():
        while (parts := small.get()) is not None:
            for part in parts:
                sink.stdin.write(part)
        sink.stdin.close()

    def work(one):
        try:
            one()
        except Exception:  # Then the video ends too early, and render() says so.
            for process in (source, sink):
                process.kill()

    for one in (read, move, write):
        threading.Thread(target=work, args=(one,), daemon=True).start()


def decoder(job):
    """How FFmpeg should read the video: with the graphics card, if that is right and quick here.

    Both ways have to give the same pictures to the last bit, so the first pictures of this very video show whether the
    card can be trusted. Nobody has to know which cards and drivers are good.
    """
    if not CARD or job.get("careful"):
        return []
    seen = []
    for way in (CARD, []):
        begun = time.monotonic()
        try:
            out, _ = run(["-v", "error", *way, "-i", job["video"], "-map", "0:v:0", "-frames:v", 10,
                          "-pix_fmt", "yuv420p", "-f", "framecrc", "-"])
        except Failed:
            return []
        seen.append((out, time.monotonic() - begun))
    (card, took), (right, other) = seen
    return CARD if card == right and took < other + 1 else []  # Both are measured in the same rush.


def render(job, plan, peak, way=(), card=None):
    long, quiet = plan["end"] - plan["start"], plan["fade_out"] if plan["cut"] else .03
    sound = ["atrim=%.6f:%.6f" % (plan["start"], plan["end"]), "asetpts=PTS-STARTPTS", "aresample=48000",
             "afade=d=0.01", "afade=t=out:st=%.3f:d=%.2f" % (long - quiet, quiet)]
    if peak > .89:  # Live can record louder than a video can hold. The rest of the sound stays as it was.
        sound.insert(2, "volume=%.4f" % (.89 / peak))
    script, part = Path(job["preview"]).with_suffix(".filter"), Path(job["part"])
    picture = ",".join(framed(plan)) if card else picture_filter(job, plan)
    script.write_text("[0:v:0]%s[v];[1:a:0]%s[a]" % (picture, ",".join(sound)), "utf-8")
    threads = max(2, (os.cpu_count() or 2) // 2)
    film = ["-f", "yuv4mpegpipe", "-i", "pipe:0"] if card else [*way, "-i", job["video"]]
    process = start([
        "-v", "error", "-progress", "pipe:1", *film, "-i", job["sound"], "-/filter_complex", script,
        "-map", "[v]", "-map", "[a]", "-filter_threads", threads, "-threads", threads, "-c:v", "libx264",
        "-preset", "veryfast", "-crf", 19, "-maxrate", "20M", "-bufsize", "40M", "-profile:v", "high", "-g", 2 * FPS,
        "-c:a", "aac", "-b:a", "256k", "-ac", 2, "-movflags", "+faststart", "-f", "mp4", part],
        stdin=subprocess.PIPE if card else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if card:
        after = max(0.0, (plan["start"] * job["sound_rate"] - job["ahead"]) / job["video_rate"] - 1)  # Nothing before is needed.
        through(card, plan, start([
            "-v", "error", *way, "-ss", "%.6f" % after, "-i", job["video"], "-map", "0:v:0", "-vf", ",".join(kept(job, plan, after)),
            "-pix_fmt", "yuv420p", "-f", "yuv4mpegpipe", "pipe:1"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL), process)
    words, told = [], -1
    reader = threading.Thread(target=lambda: words.append(process.stderr.read()), daemon=True)
    reader.start()
    for line in process.stdout:
        done = re.match(rb"out_time_us=(\d+)", line)
        percent = min(99, int(int(done[1]) / 1e4 / long)) if done else told
        if percent > told:
            told = percent
            say(percent=percent)
    process.wait()
    reader.join()
    script.unlink(missing_ok=True)
    if process.returncode:
        raise problem(words[0])
    check(part, long)
    for wait in [.2] * 150 + [0]:  # Windows waits for a phone that still loads the last one.
        try:
            os.replace(part, job["out"])
            break
        except PermissionError:
            if not wait:
                raise
            time.sleep(wait)


def check(path, long):
    """Read the whole file once more before anybody is told that it is ready."""
    _, words = run(["-v", "error", "-progress", "pipe:2", "-i", path, "-map", "0:v", "-map", "0:a", "-c", "copy",
                    "-f", "null", "-"])
    ends = re.findall(rb"out_time_us=(\d+)", words)
    if not ends or abs(int(ends[-1]) / 1e6 - long) > .25:
        raise Failed


def make(job):
    results, errors = {}, []

    def task(name, work):
        try:
            results[name] = work(job)
        except Exception as error:
            errors.append(error)

    job["taken"] = taken(job)
    cards = [threading.Thread(target=task, args=pair) for pair in (("card", card), ("way", decoder))]
    for one in cards:
        one.start()
    tasks = [threading.Thread(target=task, args=pair) for pair in (("sound", listen), ("motion", look), ("late", preview))]
    for one in tasks:
        one.start()
    for one in tasks:
        one.join()
    if errors:
        raise errors[0]
    sound, peak = results["sound"]
    covered = seconds_of(job, 0), seconds_of(job, job["video_seconds"])
    plan = cover_plan.plan(sound, RATE, job.get("notes") or (), job.get("bars") or (), results["motion"],
                           min(cover_plan.DEEPEST, max(.4, job["width"] / WIDE - 1)), covered)
    say(preview={"plan": plan, "late": round(results["late"], 4)})
    for one in cards:
        one.join()
    way = tuple(results["way"])
    tries = list(dict.fromkeys([(way, results["card"]), (way, None), ((), None)]))
    for one in tries:
        try:
            render(job, plan, peak, *one)
            break
        except Failed:  # The same again, but with less trust in the card.
            if one is tries[-1]:
                raise
    say(done=True)


def reason(error):
    if isinstance(error, OSError) and error.errno == errno.ENOSPC:
        return "space"
    return str(error) if isinstance(error, ValueError) and str(error) in ("silent", "short") else "failed"


def main():
    job = json.loads(sys.stdin.readline())

    def leave():
        sys.stdin.read()
        for process in running:
            if process.poll() is None:
                process.kill()
        os._exit(1)

    threading.Thread(target=leave, daemon=True).start()
    try:
        make(job)
    except Exception as error:
        for process in running:
            if process.poll() is None:
                process.kill()
        say(error=reason(error))


if __name__ == "__main__":
    main()
