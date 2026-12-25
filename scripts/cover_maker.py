"""Makes the finished video of a take, one piece of work in each run, in the Python of the add-on.

look     the take as a phone can show it at once: the camera's own pictures with Live's sound, and where each style moves
levels   the sound with the player in front and as loud as other videos, see mastering.py
film     the finished video
sound    another sound for the finished video, whose pictures stay as they are

A job comes as one line of JSON on stdin, and answers go as lines of JSON to stdout: how far it is, what it found out,
and at the end that it is done. It ends as soon as stdin closes, so nothing goes on without Third Hand. Paths and the
words of errors never leave this process.
"""

import contextlib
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
import mastering

RATE = 22050       # For listening only. The video gets the sound as Live recorded it.
FPS = 30
WIDE, HIGH = 1080, 1920
ROUGH = 2          # The moves are made in a picture this much bigger than the video, or fine lines would get soft.
HERTZ = 48000      # The sound of a video.
# Two tools of the encoder put noise where sound was, and its slow way of searching bends the peaks. So this is the quick
# way without them. In nine masters it came out at most .2 dB higher than it went in, the slow way with 256k 1.7 dB.
AAC = ["-c:a", "aac", "-b:a", "320k", "-aac_coder", "fast", "-aac_pns", 0, "-aac_is", 0, "-ac", 2]
TOP = .89          # As high as Live's own sound goes in a video. Live can record louder than a video can hold.
SOFT, OUT = .01, .03  # Seconds in which the sound of a video begins and ends, so that a cut doesn't click.
SHORT = .25        # Seconds that a finished video may differ from its plan.
CALMLY = 12        # So many seconds of a film are read in a second while Live needs the same disk. In 4K that is 40 MB.
PATIENT = 30       # Seconds to wait until Windows lets go of a file that a phone still loads.
ALWAYS = 1e9       # A second that no film has.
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


def follow(process, long, tell):
    """Wait for an FFmpeg that got -progress pipe:1, and tell the percent. long: how many seconds it writes."""
    words = []
    reader = threading.Thread(target=lambda: words.append(process.stderr.read()), daemon=True)
    reader.start()
    for line in process.stdout:
        done = re.match(rb"out_time_us=(\d+)", line)
        if done:
            tell(min(99, int(done[1]) / 1e4 / long))
    process.wait()
    reader.join()
    if process.returncode:
        raise problem(words[0])


def teller(step):
    """A function for the percent of a step. It says only what is new, and it never goes back."""
    told = [-1]

    def tell(percent):
        if int(percent) > told[0]:
            told[0] = int(percent)
            say(step=step, percent=told[0])
    return tell


def part(tell, begin, end):
    """The same for a part of that step."""
    return lambda percent: tell(begin + (end - begin) * percent / 100)


def together(*works):
    """What each of them returns, all done at the same time."""
    results, errors = [None] * len(works), []

    def do(n):
        try:
            results[n] = works[n]()
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=do, args=(n,)) for n in range(len(works))]
    for one in threads:
        one.start()
    for one in threads:
        one.join()
    if errors:
        raise errors[0]
    return results


def problem(words):
    full = b"No space left on device" in words or b"error code: -28" in words
    return OSError(errno.ENOSPC, "full") if full else Failed()


def seconds_of(job, at):
    """Which second of Live's sound belongs to a second of the camera's video."""
    return (at * job["video_rate"] + job["ahead"]) / job["sound_rate"]


# --- The take as a phone can show it at once ---

def listen(job):
    out, _ = run(["-v", "error", "-i", job["raw"], "-f", "f32le", "-ac", "2", "-ar", RATE, "pipe:1"])
    sound = np.frombuffer(out[:len(out) // 8 * 8], "<f4").reshape(-1, 2)
    if not len(sound):
        raise Failed
    return sound.mean(1), float(np.abs(sound).max())


def calmly(job):
    """How fast a film is read. Nobody hears that a preview comes a little later, but everybody hears a gap in Live's sound."""
    return ["-readrate", CALMLY] if job.get("gentle") else []


def packets(out, stream=0):
    """When each piece of a stream begins and ends, in seconds, from the list that FFmpeg's framecrc wrote."""
    unit = re.search(rb"#tb %d: (\d+)/(\d+)" % stream, out)
    rows = re.findall(rb"^%d,[^,]*,\s*(-?\d+),\s*(\d+)" % stream, out, re.M)
    return [[int(t) * int(unit[1]) / int(unit[2]) for t in (at, int(at) + int(long))] for at, long in rows]


def taken(job, tell):
    """When the pictures were taken, see cover_plan.even(). This only reads the list of them."""
    file = Path(job["own"] + ".times")
    try:
        follow(start(["-v", "error", "-progress", "pipe:1", *calmly(job), "-i", job["video"], "-map", "0:v:0", "-c", "copy", "-f", "framecrc", file],
                     stdout=subprocess.PIPE, stderr=subprocess.PIPE), job["video_seconds"], tell)
        out = file.read_bytes()
    finally:
        file.unlink(missing_ok=True)
    return [[min(until, ALWAYS), first, step] for until, first, step in cover_plan.even([begin for begin, _ in packets(out)])]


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


def late(job):
    """At which second of the camera's video Live's sound begins."""
    return -job["ahead"] / job["sound_rate"]


def tamed(job):
    """Live's own sound stays as it is, unless it is louder than a video can hold."""
    return ["volume=%.4f" % (TOP / job["peak"])] if job["peak"] > TOP else []


def preview(job, kind, path, tell):
    """The camera's own pictures with one of the sounds. Nothing is encoded but the sound."""
    later = late(job)
    place = ["adelay=%d:all=1" % round(later * 1000)] if later > 0 else []
    # The film's own pace is in these times already, and so is what was cut off.
    pace = job["video_rate"] / job["sound_rate"]
    when = "setts=ts='%s/TB'" % placed([(u * pace, f * pace, s * pace) for u, f, s in job["taken"]], 1, min(0, later), "TS*TB")
    # A player wants to read the table of all pictures first. With room for it in front, the video is written only once.
    table = 1_000_000 + 4000 * int(job["video_seconds"])
    follow(start([
        "-v", "error", "-progress", "pipe:1", *calmly(job), "-itsscale", "%.9f" % pace, "-i", job["video"],
        *(["-ss", "%.4f" % -later] if later < 0 else []), "-i", job[kind], "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-bsf:v", when,
        "-af", ",".join([mastering.BOTH, *(tamed(job) if kind == "raw" else []), "aresample=%d" % HERTZ, *place]), *AAC,
        "-moov_size", table, "-f", "mp4", path],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE), job["video_seconds"], tell)


def look(job):
    """What a phone needs to show the take before its video is made: where each style moves, and a preview for each sound."""
    tell, done = teller("audio"), 30 if job["plans"] else 0
    tell(0)
    if job["plans"]:
        def heard():
            sound, peak = listen(job)
            covered = seconds_of(job, 0), seconds_of(job, job["video_seconds"])
            plans = cover_plan.plans(sound, RATE, job.get("notes") or (), job.get("bars") or (), covered)
            if job.get("plan"):  # The finished video has these moves, whatever a new look at the take would say.
                some = plans[job["style"]]
                some[job["mix"] % len(some)] = job["plan"]
            return plans, peak

        job["taken"], (plans, job["peak"]) = together(lambda: job.get("taken") or taken(job, part(tell, 0, done)), heard)
        say(plans=plans, late=round(late(job), 4), taken=job["taken"], peak=job["peak"])
        tell(done)
    each = (100 - done) / max(1, len(job["previews"]))
    for n, (kind, path) in enumerate(job["previews"].items()):
        preview(job, kind, path, part(tell, done + n * each, done + (n + 1) * each))
        say(preview=kind)


# --- The sound of the finished video ---

def levels(job):
    """Write the sound that goes into the finished video, next to it."""
    if job.get("pedals"):
        sys.path.append(job["pedals"])  # The package that mastering.py uses if it is there.
    plan, tell = job["plan"], teller("levels")
    tell(0)
    made = mastering.master(job["stems"], job["raw"], job["part"], job["own"] + ".mix", run, start,
                            (max(0, plan["start"]), plan["end"]), tell)
    replace(job["part"], job["master"])
    say(levels=made)


def voice(job, tell):
    """The sound of the finished video in a file of its own, so that a video can get another one while its pictures stay."""
    plan, out = job["plan"], job["own"] + ".voice"
    long, quiet = plan["end"] - plan["start"], plan["fade_out"] if plan["cut"] else OUT
    begin = [mastering.BOTH, "atrim=%.6f:%.6f" % (max(0, plan["start"]), plan["end"]), "asetpts=PTS-STARTPTS"]
    # A sound that Live played once more can begin a little later than the first one.
    begin += ["adelay=%d:all=1" % round(-1000 * plan["start"])] if plan["start"] < 0 else []
    end = ["aresample=%d" % HERTZ, "afade=d=%.2f" % SOFT, "afade=t=out:st=%.3f:d=%.2f" % (long - quiet, quiet), "apad=whole_dur=%.6f" % long]

    def write(filters):
        follow(start(["-v", "error", "-progress", "pipe:1", "-i", job[job["voice"]], "-af", ",".join([*begin, *filters, *end]), *AAC, "-f", "mp4", out],
                     stdout=subprocess.PIPE, stderr=subprocess.PIPE), long, part(tell, 0, 70))

    if job["voice"] == "raw" or job["loud"] is None:
        write(tamed(job) if job["voice"] == "raw" else [])
    else:
        lufs, peak = mastering.fitting(run, write, out, job["loud"])
        if lufs > mastering.SILENT:
            say(heard=[lufs, peak])
    tell(100)
    return out


# --- The picture ---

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


def size_of(job):
    """How big the pictures of the film are when they are shown. A phone that is turned goes on with another size, and one
    with little Wi-Fi may begin with a small one. So this looks at three places, and the biggest counts."""
    found = []
    for share in (0, .5, .9):
        with contextlib.suppress(Failed):
            out, _ = run(["-v", "error", "-ss", "%.3f" % (share * job["video_seconds"]), "-i", job["video"], "-map", "0:v:0",
                          "-frames:v", 1, "-f", "framecrc", "-"])
            found += [(int(wide), int(high)) for wide, high in re.findall(rb"#dimensions 0: (\d+)x(\d+)", out)]
    return max(found, key=lambda size: size[0] * size[1], default=(0, 0))


def steady(job):
    """Every picture in one size and with the colours of a video. Without it the moves would begin again where the size changes."""
    size = job.get("size") or (0, 0)
    return ["scale=%d:%d:force_original_aspect_ratio=decrease:eval=frame:out_range=tv" % tuple(size),
            "pad=%d:%d:-1:-1:eval=frame" % tuple(size), "setsar=1"] if all(size) else ["scale=out_range=tv"]


def kept(job, plan, after=0.0):
    """The part of the film that is kept, as evenly as the camera took it. after: how many seconds of it nobody read."""
    long = plan["end"] - plan["start"]
    rows, rate = job.get("taken") or cover_plan.even(()), job["video_rate"] / job["sound_rate"]
    shift = job["ahead"] / job["sound_rate"] - plan["start"]
    shift += centred([(until * rate + shift, first * rate + shift, step * rate) for until, first, step in rows], long)
    return [*steady(job), "setpts='(%s)/TB'" % placed(rows, rate, shift, "(T+%.6f)" % after if after else "T"),
            "fps=%d:start_time=0" % FPS, "trim=end=%.4f" % long]


def framed(plan):
    """The black around the picture, and the fades."""
    return ["pad=%d:%d:-1:-1" % (WIDE, HIGH), "setsar=1", "format=yuv420p",
            *(["fade=t=in:d=%.2f" % plan["fade_in"]] if plan["fade_in"] else []),  # FFmpeg makes one of its own from a 0.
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
    size = job["size"]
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


def render(job, encoder, way, card, sound):
    """Make the pictures and put the sound to them."""
    tell = teller("export")
    tell(0)
    plan, script = job["plan"], Path(job["own"] + ".filter")
    script.write_text("[0:v:0]%s[v]" % (",".join(framed(plan)) if card else picture_filter(job, plan)), "utf-8")
    name, settings = encoder
    threads, long = job["threads"], plan["end"] - plan["start"]
    # One chain for all pictures, or the zoom would begin again where the size of the film changes.
    source = ["-threads", threads, *way, "-reinit_filter", 0]
    film = ["-f", "yuv4mpegpipe", "-i", "pipe:0"] if card else [*source, "-i", job["video"]]
    process = start([
        "-v", "error", "-progress", "pipe:1", *film, "-i", sound, "-/filter_complex", script,
        "-map", "[v]", "-map", "1:a:0", "-filter_threads", threads, "-threads", threads, "-c:v", name, *settings, "-g", 2 * FPS,
        "-c:a", "copy", "-movflags", "+faststart", "-f", "mp4", job["part"]],
        stdin=subprocess.PIPE if card else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if card:
        after = max(0.0, (plan["start"] * job["sound_rate"] - job["ahead"]) / job["video_rate"] - 1)  # Nothing before is needed.
        through(card, plan, start([
            "-v", "error", *source, "-ss", "%.6f" % after, "-i", job["video"], "-map", "0:v:0",
            "-filter_threads", threads, "-vf", ",".join(kept(job, plan, after)),
            "-pix_fmt", "yuv420p", "-f", "yuv4mpegpipe", "pipe:1"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL), process)
    try:
        follow(process, long, tell)
    finally:
        script.unlink(missing_ok=True)


def deliver(job, sure=True):
    """Read the whole video once more before anybody is told that it is ready, and give it its name.

    sure: there is no other way to make its pictures. Before that they have to go on until the end as well as the sound,
    because a graphics card can stop without a word.
    """
    long = job["plan"]["end"] - job["plan"]["start"]
    out, _ = run(["-v", "error", "-i", job["part"], "-map", "0:v:0", "-map", "0:a:0", "-c", "copy", "-f", "framecrc", "-"])
    picture, sound = (max((end for _, end in packets(out, stream)), default=0) for stream in (0, 1))
    if abs(max(picture, sound) - long) > SHORT or not sure and picture < long - SHORT:
        raise Failed
    replace(job["part"], job["out"])


def replace(new, old):
    """Windows waits for a phone that still loads the last one."""
    until = time.monotonic() + PATIENT
    while True:
        try:
            return os.replace(new, old)
        except PermissionError:
            if time.monotonic() > until:
                raise
            time.sleep(.2)


def film(job):
    tell = teller("frame")
    tell(0)

    def ways():
        job["size"] = size_of(job)
        return together(lambda: card(job), lambda: decoder(job))

    (mover, way), sound = together(ways, lambda: voice(job, tell))
    way, best, sure = tuple(way), 0, len(job["encoders"]) - 1
    tries = list(dict.fromkeys([(best, way, mover), (sure, way, mover), (sure, way, None), (sure, (), None)]))
    try:
        for one in tries:
            encoder, *rest = one
            try:
                render(job, job["encoders"][encoder], *rest, sound)
                deliver(job, sure=one is tries[-1])
                break
            except Failed:  # The same again, but with less trust in the card.
                if one is tries[-1]:
                    raise
    finally:
        Path(sound).unlink(missing_ok=True)
    if best != sure and one is tries[1]:  # Only the encoder was another one, so it is the one to blame.
        say(broken=job["encoders"][best][0])


def sound(job):
    tell = teller("export")
    tell(0)
    new = voice(job, part(tell, 0, 80))
    try:
        run(["-v", "error", "-i", job["out"], "-i", new, "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-movflags", "+faststart",
             "-f", "mp4", job["part"]])
        deliver(job)
    finally:
        Path(new).unlink(missing_ok=True)


def make(job):
    {"look": look, "levels": levels, "film": film, "sound": sound}[job["do"]](job)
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
