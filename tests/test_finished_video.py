"""The finished video of a take: where it moves in, whether sound and picture fit, and what happens when things break."""

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import cover

sys.path.append(str(Path(__file__).resolve().parent.parent / "scripts"))
try:
    import numpy as np
    import cover_maker
    import cover_plan
except ImportError:
    np = None
try:
    from imageio_ffmpeg import get_ffmpeg_exe  # The same FFmpeg that Studio brings.
except ImportError:
    get_ffmpeg_exe = None

RATE = 22050
BARS = [2.0 * n for n in range(60)]  # 120 beats a minute in 4/4.


def groove(start, end, step=.25, velocity=80):
    """Steady playing with the small differences that a person makes."""
    return [[start + n * step + [.004, -.006, .002, -.003][n % 4], 60 + [0, 4, 7, 4][n % 4],
             velocity + [2, -3, 1, 0, -2][n % 5], step * .8] for n in range(int((end - start) / step))]


def run(start, count=12, long=1.0, low=64, velocity=95):
    return [[start + n * long / count, low + [0, 2, 4, 5, 7, 9, 11, 12, 14, 16, 17, 19][n % 12], velocity + n,
             long / count * .9] for n in range(count)]


def without(notes, start, end):
    return [n for n in notes if not start - .05 <= n[0] < end - .05]


def play(notes, seconds=None):
    seconds = seconds or max(n[0] + n[3] for n in notes) + 1.5
    out = np.random.default_rng(0).normal(0, 1e-4, int(seconds * RATE))
    for start, pitch, velocity, length in notes:
        t = np.arange(int((length + .15) * RATE)) / RATE
        tone = np.sin(2 * np.pi * 440 * 2 ** ((pitch - 69) / 12) * t) * np.minimum(1, t / .004) * np.exp(-3 * t)
        tone *= np.where(t < length, 1, np.exp(-40 * (t - length))) * (velocity / 127) ** 2 * .3
        at = max(0, int(start * RATE))
        out[at:at + len(tone)] += tone[:len(out) - at]
    return out.astype("f4")


@unittest.skipUnless(np, "Optional Studio dependency")
class PlanTests(unittest.TestCase):
    def moves(self, notes, sound=None, seen=True, **more):
        """[(second of the peak, zoom)] for a performance."""
        sound = play(notes) if sound is None else sound
        plan = cover_plan.plan(sound, RATE, notes if seen else [], BARS, **more)
        self.assertEqual(plan["keyframes"][0], [0.0, 1.0])
        self.assertEqual(plan["keyframes"][-1][1], 1)
        times = [k[0] for k in plan["keyframes"]]
        self.assertEqual(times, sorted(set(times)))
        json.dumps(plan, allow_nan=False)
        return [(round(k[0] + plan["start"], 2), k[1]) for k in plan["keyframes"] if k[1] > 1]

    def test_steady_playing_stays_wide_slow_or_fast(self):
        chords = [[4 * n, p, 70, 3.8] for n in range(10) for p in (48, 55, 60, 64)]
        for notes in (groove(0, 40), groove(0, 40, .125, 95), chords):
            self.assertEqual(self.moves(notes), [])
        self.assertEqual(self.moves(groove(0, 40), seen=False), [])

    def test_a_run_is_one_push_that_goes_back_where_it_lands(self):
        notes = without(groove(0, 40), 15, 16) + run(15)
        plan = cover_plan.plan(play(notes), RATE, notes, BARS)
        (begin, peak, back) = [k for k in plan["keyframes"][1:-1]]
        self.assertAlmostEqual(begin[0] + plan["start"], 15, delta=.3)  # With the last note before the run, or with its first.
        self.assertTrue(15.4 <= peak[0] + plan["start"] <= 16 and 1.1 < peak[1] <= 1.16, peak)
        self.assertTrue(16 <= back[0] + plan["start"] <= 16.8 and back[1] == 1, back)
        # Without the notes it is less sure, so it moves less.
        ((_, zoom),) = self.moves(notes, seen=False)
        self.assertTrue(1.03 < zoom < peak[1])

    def test_the_real_accent_counts_and_not_the_bar(self):
        notes = without(groove(0, 40), 21.25, 21.5) + [[21.25, 79, 125, .3]]
        ((second, _),) = self.moves(notes)
        self.assertAlmostEqual(second, 21.25, delta=.05)

    def test_a_soft_entry_after_silence_beats_the_fast_part(self):
        notes = groove(0, 14, .125, 95) + [[20, 72, 45, 1.5], [21.5, 74, 50, 1.5], [23, 76, 48, 2]] + groove(26, 40)
        moves = self.moves(notes)
        self.assertTrue(moves and all(20 < second < 23.5 for second, _ in moves), moves)

    def test_the_same_run_again_and_again_gets_smaller(self):
        notes = groove(0, 40)
        for start in (7, 15, 23, 31):
            notes = without(notes, start, start + 1) + run(start, 8)
        zooms = [zoom for _, zoom in self.moves(notes)]
        self.assertEqual(zooms, sorted(zooms, reverse=True))
        self.assertGreater(zooms[0] - zooms[-1], .04)

    def test_a_long_build_is_a_slow_push_and_a_jump_in_loudness_is_not(self):
        t = np.arange(30 * RATE) / RATE
        for level, wanted in (([-26, -26, -8, -20, -22], 1), ([-20] * 5, 0)):
            sound = np.sin(2 * np.pi * 220 * t) * 10 ** (np.interp(t, [0, 10, 18, 19, 30], level) / 20)
            moves = self.moves([[0, 57, 80, 29.9]], sound.astype("f4"))
            self.assertEqual(len({z for _, z in moves}), wanted, moves)
        self.assertEqual(self.moves(groove(0, 20, velocity=40) + groove(20, 40, velocity=80), seen=False), [])

    def test_two_takes_of_one_song_get_different_moves(self):
        one = without(groove(0, 40), 15, 16) + run(15)
        two = without(groove(0, 40), 27, 28) + run(27, 10, low=52)
        self.assertNotEqual(self.moves(one), self.moves(two))

    def test_count_in_and_silence_are_cut_and_the_last_sound_is_not(self):
        notes = groove(3, 20)
        plan = cover_plan.plan(play(notes, 30), RATE, notes, BARS)
        self.assertAlmostEqual(plan["start"], 2.6, delta=.06)
        self.assertAlmostEqual(plan["end"], 20.6, delta=.3)
        plan = cover_plan.plan(play(notes, 30), RATE, notes, BARS, range_=(5.0, 9.0))  # Only there is a picture.
        self.assertEqual((plan["start"], plan["end"]), (5, 9))
        for sound, why in ((np.zeros(RATE * 5, "f4"), "silent"), (play([[0, 60, 90, .1]], .5), "short")):
            with self.assertRaisesRegex(ValueError, why):
                cover_plan.plan(sound, RATE)

    def test_no_move_cuts_off_what_happens(self):
        notes = without(groove(0, 40), 15, 16) + run(15)
        seconds = np.arange(42.0)
        still = np.random.default_rng(1).integers(100, 104, (42, 54, 96)).astype("f4")
        for columns, inside in ((slice(40, 60), True), (slice(0, 3), False)):
            pictures = still.copy()
            pictures[::2, 20:40, columns] += 80
            motion = cover_plan.Motion(seconds, pictures)
            plan = cover_plan.plan(play(notes), RATE, notes, BARS, motion)
            self.assertTrue(all(0 <= a <= 1 for a in plan["aim"]))
            deepest = max(k[1] for k in plan["keyframes"])
            for x in np.array([columns.start, columns.stop]) / 96:
                left, _ = cover_plan.edges(deepest, plan["aim"])
                self.assertTrue(left - .001 <= x <= left + 1 / deepest + .001 or not inside)
            self.assertEqual(deepest > 1.1, inside or plan["aim"][0] == 0)

    def test_a_long_take_is_quick_to_plan(self):
        notes = [[n[0] + 40 * part, *n[1:]] for part in range(8) for n in groove(0, 40)]
        begun = time.perf_counter()
        cover_plan.plan(play(notes), RATE, [], BARS)
        self.assertLess(time.perf_counter() - begun, 15)


class PageTests(unittest.TestCase):
    @unittest.skipUnless(np, "Optional Studio dependency")
    def test_the_fixed_example_of_the_design(self):
        keys = [[10.0, 1.0], [11.0, 1.0], [11.5, 1.12], [12.0, 1.0], [14.0, 1.0]]
        for second, zoom in ((10, 1), (11, 1), (11.25, 1.06), (11.5, 1.12), (12, 1), (14, 1), (15, 1)):
            self.assertAlmostEqual(cover_plan.zoom_at(keys, second), zoom)


@unittest.skipUnless(np and get_ffmpeg_exe, "needs numpy and imageio-ffmpeg")
class MakerTests(unittest.TestCase):
    """Flashes and clicks at known times go through the real FFmpeg."""

    VIDEO_RATE, SOUND_RATE = 1.0002, .9998  # Two clocks that run apart much more than real ones.
    BEGAN, SOUND_BEGAN, SECONDS = 100.0, 102.4, 12

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.said = []
        for target in (patch.object(cover_maker, "FFMPEG", Path(get_ffmpeg_exe())),
                       patch.object(cover_maker, "say", lambda **message: self.said.append(message))):
            target.start()
            self.addCleanup(target.stop)
        self.clicks = [1.0 + n for n in range(self.SECONDS - 1)]

    def ffmpeg(self, *args, data=None):
        return subprocess.run([get_ffmpeg_exe(), "-hide_banner", "-y", *map(str, args)], input=data, capture_output=True, check=True)

    def job(self, size=(320, 180), turn=0, loud=.6, **more):
        """A white line that never moves, a square that flashes with every click, and Live's sound of it."""
        wide, high = size
        flashes = [(self.SOUND_BEGAN + self.SOUND_RATE * c - self.BEGAN) / self.VIDEO_RATE for c in self.clicks]
        seconds = self.SECONDS + 4
        frames = np.full((seconds * 30, high, wide), 16, np.uint8)
        frames[:, :, wide // 4:wide // 4 + 4] = 235
        for flash in flashes:
            first = int(np.ceil(flash * 30))
            frames[first:first + 4, high // 2 - 10:high // 2 + 10, wide // 2 - 10:wide // 2 + 10] = 235
        video, sound = self.folder / "take.mp4", self.folder / "take.wav"
        self.ffmpeg("-f", "rawvideo", "-pix_fmt", "gray", "-s", "%dx%d" % size, "-r", 30, "-i", "-", "-c:v", "libx264",
                    "-preset", "ultrafast", "-tune", "zerolatency", "-g", 30, "-pix_fmt", "yuv420p",
                    *(["-metadata:s:v:0", "rotate=0"] if turn else []), video, data=frames.tobytes())
        data = np.random.default_rng(1).normal(0, 2e-4, self.SECONDS * 48000)
        for click in self.clicks:
            at, n = int(click * 48000), np.arange(2400)
            data[at:at + 2400] += np.sin(n * .3) * np.exp(-n / 600) * loud
        with wave.open(str(sound), "wb") as out:
            out.setparams((2, 2, 48000, 0, "NONE", ""))
            out.writeframes((np.repeat(data[:, None], 2, 1) * 32767).astype("<i2").tobytes())
        notes = [[c, 60, 80, .3] for c in self.clicks] + run(7, 8, .8)
        return {"video": str(video), "sound": str(sound), "ahead": self.BEGAN - self.SOUND_BEGAN,
                "video_rate": self.VIDEO_RATE, "sound_rate": self.SOUND_RATE, "video_seconds": seconds,
                "notes": sorted(notes), "bars": BARS, "preview": str(self.folder / "k.preview.mp4"),
                "part": str(self.folder / "k.cover"), "out": str(self.folder / "take cover.mp4"), **more}

    def pictures(self, path):
        words = self.ffmpeg("-i", path, "-vf", "format=gray,showinfo", "-fps_mode", "passthrough", "-f", "rawvideo", "-")
        wide, high = map(int, re.search(rb"Video: .*? (\d{2,5})x(\d{2,5})", words.stderr).groups())
        times = [float(t) for t in re.findall(rb"pts_time:\s*([\d.]+)", words.stderr)]
        return np.array(times), np.frombuffer(words.stdout, np.uint8).reshape(-1, high, wide)

    def heard(self, path):
        data = np.frombuffer(self.ffmpeg("-i", path, "-ac", 1, "-ar", 48000, "-f", "f32le", "-").stdout, "<f4")
        loud = np.flatnonzero(np.abs(data) > .2) / 48000
        return loud[np.r_[True, np.diff(loud) > .3]]

    def test_sound_picture_and_moves_fit(self):
        job = self.job()
        cover_maker.make(job)
        self.assertEqual(self.said[-1], {"done": True})
        shown = self.said[0]["preview"]
        plan = shown["plan"]
        self.assertAlmostEqual(shown["late"], 2.4, delta=.001)
        self.assertFalse(Path(job["part"]).exists() or list(self.folder.glob("*.filter")))
        for path, begin in ((job["preview"], shown["late"]), (job["out"], -plan["start"])):
            times, pictures = self.pictures(path)
            high, wide = pictures.shape[1:]
            middle = pictures[:, high // 2 - 3:high // 2 + 3, wide // 2 - 3:wide // 2 + 3].mean((1, 2)) > 120
            flashes, clicks = times[1:][middle[1:] & ~middle[:-1]], self.heard(path)
            self.assertEqual((len(flashes), len(clicks)), (len(self.clicks), len(self.clicks)))
            np.testing.assert_allclose(clicks, np.array(self.clicks) + begin, atol=.012)
            late = flashes - clicks
            # The flash is in the first picture after its time, and the finished video has pictures of its own.
            self.assertTrue((late > -.02).all() and (late < .052).all(), late)
        self.assertEqual((high, wide), (1920, 1080))
        self.assertTrue((pictures[:, :640] <= 17).all() and (pictures[:, -640:] <= 17).all())
        self.assertAlmostEqual(times[-1] + 1 / 30, plan["end"] - plan["start"], delta=.05)
        # The line that stands still shows how far the picture has really moved in.
        zoomed = [k for k in plan["keyframes"] if k[1] > 1]
        self.assertTrue(zoomed)
        line = 81.875 / 320  # The middle of the line, seen from the left edge.
        row = pictures[:, 700:720].astype(float).mean(1)[:, 120:420]
        found = ((row - 16).clip(20) - 20)
        found = (found * (np.arange(120, 420) + .5)).sum(1) / found.sum(1)
        for time_, x in zip(times, found):
            zoom = cover_plan.zoom_at(plan["keyframes"], time_)
            left, _ = cover_plan.edges(zoom, plan["aim"])
            self.assertAlmostEqual(x, (line - left) * zoom * 1080, delta=1)

    def test_an_upright_picture_fills_the_video_and_loud_sound_is_not_broken(self):
        job = self.job(size=(180, 320), loud=.999, notes=[])
        cover_maker.make(job)
        _, pictures = self.pictures(job["out"])
        self.assertEqual(pictures.shape[1:], (1920, 1080))
        self.assertGreater(pictures[0, 5, 260:300].max(), 200)
        data = np.frombuffer(self.ffmpeg("-i", job["out"], "-f", "f32le", "-").stdout, "<f4")
        self.assertLess(np.abs(data).max(), 1)

    def test_a_move_in_4k_stays_sharp_and_quick(self):
        # Lines that a move blurs if it is made in a picture no bigger than the video.
        job = self.job(notes=[], ahead=0, video_rate=1, sound_rate=1)
        self.ffmpeg("-f", "lavfi", "-i", "color=black:s=3840x2160:r=30,drawgrid=w=8:h=9999:t=4:c=white", "-t", 2,
                    "-c:v", "libx264", "-preset", "ultrafast", "-g", 30, "-pix_fmt", "yuv420p", job["video"])
        plan = {"start": 0, "end": 2, "fade": False, "aim": [.5, .5], "keyframes": [[0, 1.0], [.5, 1.16], [1.5, 1.16], [2, 1.0]]}
        cover_maker.render(job, plan, .5)
        times, pictures = self.pictures(job["out"])
        self.assertEqual((pictures.shape[1:], len(times)), ((1920, 1080), 60))
        self.assertGreater(pictures[30, 900:1000, 100:900].astype(float).std(), 82)  # 59 at the size of the video.
        # In the whole 4K picture it would take three times as long.
        self.assertIn("1620", cover_maker.picture_filter(job, plan).split(",perspective")[0])
        self.assertNotIn("1620", cover_maker.picture_filter(job, dict(plan, keyframes=[[0, 1.0], [2, 1.0]])))

    def test_the_preview_can_play_before_all_of_it_is_loaded(self):
        job = self.job()
        self.ffmpeg("-i", job["video"], "-c", "copy", "-movflags", "+frag_keyframe+empty_moov", self.folder / "phone.mp4")
        job["video"] = str(self.folder / "phone.mp4")  # As the camera page makes it.
        cover_maker.preview(job)
        data = Path(job["preview"]).read_bytes()
        self.assertLess(0, data.find(b"moov"))
        self.assertLess(data.find(b"moov"), data.find(b"mdat"))
        motion = cover_maker.look(job)
        self.assertEqual(len(motion.seconds), job["video_seconds"] - 1)  # One picture a second, and what changed between them.

    def test_a_graphics_card_is_used_only_if_it_is_right(self):
        job = {"video": "v"}
        cover_maker_run = {"card": b"same", "plain": b"same"}

        def run(args, *_):
            answer = cover_maker_run["card" if "-hwaccel" in args else "plain"]
            if answer is None:
                raise cover_maker.Failed
            return answer, b""

        card = ["-hwaccel", "any"]
        with patch.object(cover_maker, "run", run), patch.object(cover_maker, "CARD", card):
            self.assertEqual(cover_maker.decoder(job), card)
            self.assertEqual(cover_maker.decoder(dict(job, careful=True)), [])
            cover_maker_run["card"] = b"wrong colours"
            self.assertEqual(cover_maker.decoder(job), [])
            cover_maker_run["card"] = None
            self.assertEqual(cover_maker.decoder(job), [])
            with patch.object(cover_maker, "CARD", []):
                self.assertEqual(cover_maker.decoder(job), [])

    def test_a_graphics_card_that_gives_up_halfway_costs_only_time(self):
        job, ways = self.job(notes=[]), []
        real = cover_maker.render

        def render(job, plan, peak, way=()):
            ways.append(list(way))
            return real(job, plan, peak, ["-hwaccel", "nonsense"] if way else [])

        with patch.object(cover_maker, "decoder", lambda job: ["-hwaccel", "any"]), patch.object(cover_maker, "render", render):
            cover_maker.make(job)
        self.assertEqual(ways, [["-hwaccel", "any"], []])
        self.assertEqual(self.said[-1], {"done": True})
        self.assertTrue(Path(job["out"]).exists())

    def test_what_went_wrong_has_a_name_and_no_half_video_stays(self):
        job = self.job()
        Path(job["video"]).write_bytes(b"no video")
        with self.assertRaises(cover_maker.Failed) as failed:
            cover_maker.make(job)
        self.assertEqual(cover_maker.reason(failed.exception), "failed")
        self.assertFalse(Path(job["out"]).exists())
        self.assertEqual(cover_maker.reason(cover_maker.problem(b"av_interleaved_write_frame(): No space left on device")), "space")
        self.assertEqual(cover_maker.reason(ValueError("silent")), "silent")
        self.assertEqual(cover_maker.reason(ValueError("secret path")), "failed")

    def test_the_process_ends_with_stagerig(self):
        env = dict(os.environ, PATH=str(Path(get_ffmpeg_exe()).parent) + os.pathsep + os.environ["PATH"])
        script = Path(cover_maker.__file__)
        process = subprocess.Popen([sys.executable, script], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, env=env)
        process.stdin.write(json.dumps(self.job()).encode() + b"\n")
        process.stdin.close()
        self.assertIsNotNone(process.wait(10))


FAKE = '''
import json, os, sys, time
job = json.loads(sys.stdin.readline())
folder = os.path.dirname(job["preview"])
with open(os.path.join(folder, "runs.txt"), "a") as out:
    out.write(json.dumps([os.path.basename(job["video"]), round(job["ahead"], 3)]) + "\\n")
with open(os.path.join(folder, "careful.txt"), "a") as out:
    out.write(str(job["careful"]) + " ")
try:
    todo = open(os.path.join(folder, "todo.txt")).read().split("\\n")
except OSError:
    todo = []
now = todo.pop(0) if todo else ""
open(os.path.join(folder, "todo.txt"), "w").write("\\n".join(todo))
def say(**m): print(json.dumps(m), flush=True)
if now == "crash": sys.exit(3)
if now in ("space", "silent"): say(error=now); sys.exit()
open(job["preview"], "w").write("preview")
say(preview={"plan": {"keyframes": [[0, 1]]}, "late": 2.5})
if now == "slow":
    for n in range(200): say(percent=n // 3); time.sleep(.05)
if now == "hang": time.sleep(60)
open(job["out"], "w").write("video")
say(percent=50)
say(done=True)
'''


class CoversTests(unittest.TestCase):
    """The PC's side with a stand-in for the process that makes the video."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name) / "camera"
        self.videos = Path(folder.name) / "videos"
        scripts = Path(folder.name) / "scripts"
        for path in (self.folder, self.videos, scripts):
            path.mkdir()
        (scripts / "cover_maker.py").write_text(FAKE)
        target = patch.object(cover, "SCRIPTS", scripts)
        target.start()
        self.addCleanup(target.stop)
        self.python, self.recording = [sys.executable], False
        self.covers = self.made()

    def made(self):
        covers = cover.Covers(self.folder, lambda: self.python, lambda: self.recording)
        self.addCleanup(self.stop, covers)
        return covers

    @staticmethod
    def stop(covers):
        covers.close()
        if covers.thread:
            covers.thread.join(10)

    def add(self, key="k1", covers=None, **more):
        video = self.videos / f"{key}.mp4"
        video.write_text("video")
        facts = {"began": 100.0, "rate": 1.0, "unsure": .002, "steady": True, "pause": .04, "seconds": 20.0, **more,
                 "sound": {"file": f"{key}.wav", "began": 102.0, "rate": 1.0, "unsure": .001, **more.get("sound", {})}}
        video.with_suffix(".json").write_text(json.dumps(facts))
        return (covers or self.covers).add(key, video, facts)

    def todo(self, *what):
        (self.folder / "todo.txt").write_text("\n".join(what))

    def runs(self):
        try:
            return [json.loads(line) for line in (self.folder / "runs.txt").read_text().splitlines()]
        except OSError:
            return []

    def until(self, true, seconds=15):
        end = time.monotonic() + seconds
        while not true():
            self.assertLess(time.monotonic(), end, self.covers.view("k1"))
            time.sleep(.01)

    def state(self, state, key="k1"):
        self.until(lambda: (self.covers.view(key) or {}).get("state") == state)
        return self.covers.view(key)

    def test_from_the_take_to_the_video(self):
        self.add()
        view = self.state("ready")
        self.assertEqual((view["text"], view["preview"], view["again"]), ("Video ready", 1, False))
        self.assertFalse(self.covers.busy())
        self.assertEqual(self.covers.file("k1", "video").name, "k1 cover.mp4")
        self.assertEqual(self.covers.file("k1", "preview").read_text(), "preview")
        self.assertIsNone(self.covers.file("k2", "video"))
        facts = json.loads((self.videos / "k1.json").read_text())
        self.assertEqual((facts["cover"]["file"], facts["cover"]["check"]), ("k1 cover.mp4", ""))
        self.add("k2")
        self.state("ready", "k2")
        self.assertIsNone(self.covers.view("k1"))  # Only the last take keeps its big preview.
        self.assertFalse((self.folder / "k1.preview.mp4").exists())
        self.assertTrue((self.videos / "k1 cover.mp4").exists())

    def test_the_same_take_is_not_made_twice(self):
        both = [threading.Thread(target=self.add) for _ in range(2)]
        for one in both:
            one.start()
        for one in both:
            one.join()
        self.state("ready")
        self.assertEqual(len(self.runs()), 1)

    def test_a_crash_is_tried_once_more(self):
        self.todo("crash")
        self.add()
        self.state("ready")
        self.assertEqual(len(self.runs()), 2)
        self.assertEqual((self.folder / "careful.txt").read_text(), "False True ")  # Without the graphics card this time.
        self.todo("crash", "crash")
        self.add("k2")
        view = self.state("failed", "k2")
        self.assertEqual((view["text"], view["again"]), (cover.WHY["failed"], True))
        self.covers.move_sound("k2", 0)  # Try again.
        self.state("ready", "k2")

    def test_reasons_that_no_second_try_changes(self):
        for n, why in enumerate(("space", "silent")):
            with self.subTest(why):
                self.todo(why)
                self.add(f"k{n}")
                view = self.state("failed", f"k{n}")
                self.assertEqual((view["text"], view["again"]), (cover.WHY[why], why == "space"))
        self.assertEqual(len(self.runs()), 2)

    def test_a_process_that_hangs_is_ended(self):
        self.todo("hang", "hang")
        with patch.object(cover, "SILENT", .5):
            self.add()
            self.state("failed")
        self.assertEqual(len(self.runs()), 2)

    def test_live_comes_first(self):
        self.todo("slow", "slow", "slow")
        self.add()
        for _ in range(3):  # However often that happens, it is no failure.
            self.until(lambda: "%" in self.covers.view("k1")["text"])
            self.recording = True
            self.until(lambda: self.covers.now is None)
            self.assertEqual(self.covers.view("k1")["text"], "The video goes on after this take")
            self.recording = False
        self.assertEqual(self.state("ready")["text"], "Video ready")
        self.assertEqual(len(self.runs()), 4)

    def test_without_studio_it_waits_and_says_so(self):
        self.python = None
        self.add()
        self.assertIn("download tools" if os.name == "nt" else "Windows", self.covers.view("k1")["text"])
        self.assertFalse(self.covers.busy())  # Or StageRig would never update itself.
        self.python = [sys.executable]
        self.state("ready")

    def test_the_sound_can_be_moved(self):
        self.todo("", "slow")
        self.add()
        self.assertEqual(self.state("ready")["preview"], 1)
        self.covers.move_sound("k1", 30)
        self.until(lambda: self.covers.view("k1")["preview"] == 2)
        self.covers.move_sound("k1", -10)  # While it still makes the last one.
        self.state("ready")
        self.assertEqual([ahead for _, ahead in self.runs()], [-2, -2.03, -2.02])
        self.assertEqual(self.covers.view("k1")["sound_ms"], 20)
        self.covers.move_sound("k1", 9999)
        self.assertEqual(self.covers.shift, cover.FARTHEST)

    def test_what_the_player_should_look_at(self):
        for n, (more, words) in enumerate((
                ({"unsure": .04}, "Check sync. Sound and picture may be 41 ms apart."),
                ({"steady": False}, "Check sync. The clock of the PC was changed during the take."),
                ({"pause": 2.24}, "Check the picture. It stands still for 2.2 seconds."),
                ({"frames": 540, "missing": 60}, "Check the picture. 10 % of its pictures are missing."),
                ({"frames": 595, "missing": 5, "sharp": .5}, "Video ready"),
                ({"frames": 600, "sharp": .3}, "Check the picture. The Wi-Fi was slow, so it may be less sharp."))):
            self.add(f"k{n}", **more)
            self.assertEqual(self.state("ready", f"k{n}")["text"], words)
        self.add("k9", began=None)
        self.assertEqual(self.covers.view("k9")["text"], cover.WHY["clock"])
        self.assertEqual(len(self.runs()), 6)

    def test_a_restart_goes_on_where_it_stopped(self):
        self.python = None
        self.add()
        self.add("k2")
        self.stop(self.covers)
        self.python = [sys.executable]
        (self.folder / "old.preview.mp4").write_text("old")
        self.covers = again = self.made()
        again.tidy()
        again.catch_up(self.videos)
        self.until(lambda: len(list(self.videos.glob("* cover.mp4"))) == 2 and not again.busy())
        self.assertEqual(list(self.folder.glob("*.preview.mp4")), [])
        again.catch_up(self.videos)
        self.assertEqual(len(self.runs()), 2)


if __name__ == "__main__":
    unittest.main()
