"""The finished video of a take: where it moves in, whether sound and picture fit, and what happens when things break."""

import contextlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from functools import partial
from pathlib import Path
from unittest.mock import Mock, patch

import camera
import cover
import hardware
import jobs
import studio
import studio_device
from test_studio import Net, item, packed
from tests.test_pages import PageCase

sys.path.append(str(Path(__file__).resolve().parent.parent / "scripts"))
try:
    import numpy as np
    import cover_maker
    import cover_plan
    import mastering
    from test_mastering import band, pyloudnorm
except ImportError:
    np = None
try:
    import cover_card
except ImportError:
    cover_card = None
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
    SONGS = {  # Where the bars are, and what is played: steady, sparse, a waltz, slow, very fast, without a metronome.
        "steady": (BARS, groove(3, 40)),
        "chords": (BARS, [[4 * n, p, 70, 3.8] for n in range(10) for p in (48, 55, 60, 64)]),
        "waltz": ([1.06 * n for n in range(80)], groove(0, 60, .353)),
        "slow": ([4.8 * n for n in range(20)], groove(0, 50, 1.2)),
        "short": (BARS, groove(0, 7)),
        "long": (BARS, groove(0, 110)),
        "free": ([], [[n * 1.37 + .3 * (n % 3), 60 + n % 7, 60 + 9 * (n % 5), 1] for n in range(24)]),
        "one note": (BARS, [[1, 60, 90, 6]]),
    }

    def made(self, notes, sound=None, seen=True, bars=BARS, **more):
        sound = play(notes) if sound is None else sound
        plans = cover_plan.plans(sound, RATE, notes if seen else [], bars, **more)
        json.dumps(plans, allow_nan=False)
        self.assertEqual((list(plans), len(plans["normal"]), len(plans["studied"])), (list(cover.STYLES), 1, 1))
        self.assertTrue(1 <= len(plans["downbeats"]) <= cover_plan.MIXES)  # A short take has fewer places to move.
        return plans

    def arrivals(self, plan):
        """[(second of the sound, zoom)] for every place where the picture stops coming closer."""
        keys = plan["keyframes"]
        return [(round(b[0] + plan["start"], 3), b[1]) for a, b, c in zip(keys, keys[1:], [*keys[2:], keys[-1]])
                if b[1] > a[1] and c[1] <= b[1]]

    def test_every_style_is_gentle_and_goes_to_the_middle_in_any_song(self):
        for name, (bars, notes) in self.SONGS.items():
            for style, some in self.made(notes, bars=bars).items():
                for plan in some:
                    keys, about = plan["keyframes"], (name, style, plan)
                    times = [k[0] for k in keys]
                    self.assertEqual(times, sorted(set(times)), about)
                    self.assertEqual((keys[0], keys[-1][1], plan["aim"]), ([0.0, 1.0], 1, [.5, .5]), about)
                    self.assertAlmostEqual(times[-1], plan["end"] - plan["start"], delta=.01)
                    self.assertLessEqual(max(k[1] for k in keys), 1.2, about)
                    for (a, low), (b, high) in zip(keys, keys[1:]):
                        self.assertLess(abs(high - low) / (b - a), .34, about)
                    ins = [second for second, _ in self.arrivals(plan)]
                    self.assertGreaterEqual(min(np.diff(ins), default=9), 5, about)

    def test_phrase_uses_a_change_in_playing_and_ignores_pitch_register(self):
        events = [[i * .4, 50, 90, .2] for i in range(20)]
        self.assertIsNone(cover_plan.phrase_landing(events, 0, 20))
        events += [[8 + i * .12, 48 + i, 40, .1] for i in range(6)]
        self.assertAlmostEqual(cover_plan.phrase_landing(events, 0, 20), 8.6)
        self.assertAlmostEqual(cover_plan.phrase_landing(
            [[t, p + 30, v, d] for t, p, v, d in events], 0, 20), 8.6)

    def test_normal_has_only_two_small_fades(self):
        for bars, notes in self.SONGS.values():
            (plan,) = self.made(notes, bars=bars)["normal"]
            self.assertEqual({zoom for _, zoom in plan["keyframes"]}, {1})
            self.assertTrue(0 < plan["fade_in"] <= .5 and .5 <= plan["fade_out"] <= 1, plan)

    def test_chance_picks_downbeats_and_every_mix_is_another_one(self):
        notes = groove(3, 40)
        mixes = self.made(notes)["downbeats"]
        self.assertEqual(len(mixes), cover_plan.MIXES)
        for plan in mixes:
            some = self.arrivals(plan)
            self.assertGreaterEqual(len(some), 2, plan)
            wide = [k[0] + plan["start"] for a, k in zip(plan["keyframes"], plan["keyframes"][1:]) if k[1] == 1 < a[1]]
            for second in [s for s, _ in some] + wide:
                self.assertAlmostEqual(second % 2, 0, delta=.002)
            self.assertTrue(all(1.08 <= zoom <= 1.16 for _, zoom in some), some)
        self.assertEqual(len({str([s for s, _ in self.arrivals(plan)]) for plan in mixes}), len(mixes))
        self.assertEqual(mixes, self.made(notes)["downbeats"])  # What the phone shows is what the video gets.

    def test_studied_moves_from_the_first_picture_and_arrives_on_a_downbeat(self):
        (plan,) = self.made(groove(3, 40))["studied"]
        self.assertEqual(plan["fade_in"], 0)
        self.assertAlmostEqual(plan["start"], 2.85, delta=.06)
        self.assertGreater(cover_plan.zoom_at(plan["keyframes"], .8), 1.005)
        first, zoom = self.arrivals(plan)[0]
        self.assertAlmostEqual(first % 2, 0, delta=.002)
        self.assertTrue(first - plan["start"] <= 3 and zoom == 1.12, plan)
        (slow,) = self.made(self.SONGS["slow"][1], bars=self.SONGS["slow"][0])["studied"]
        self.assertLessEqual(self.arrivals(slow)[0][0] - slow["start"], 3)  # Its second bar comes too late, a note doesn't.

    def test_studied_is_closest_on_the_strongest_downbeat(self):
        for seen in (True, False):
            notes = groove(0, 24, velocity=55) + groove(24, 40, velocity=105)
            (plan,) = self.made(notes, seen=seen)["studied"]
            some = self.arrivals(plan)
            self.assertIn((24, 1.2), some)
            self.assertTrue(all(zoom < 1.2 for second, zoom in some if second != 24), some)

    def test_without_a_metronome_the_moves_follow_the_strongest_notes(self):
        rng = np.random.default_rng(5)
        seconds = np.cumsum(rng.uniform(.5, 1.1, 40)) + 1
        notes = [[float(s), 60, int(rng.integers(50, 120)), .4] for s in seconds]
        plans = self.made(notes)
        for plan in [*plans["downbeats"], *plans["studied"]]:
            some = self.arrivals(plan)
            on = sum(np.abs(seconds - second).min() < .04 for second, _ in some)
            self.assertGreaterEqual(on, len(some) - 1, (some, seconds))  # A phrase may end with the video.
        # A sound without clear notes can't say that the bars are wrong.
        t = np.arange(30 * RATE) / RATE
        (plan,) = self.made([], (.2 * np.sin(2 * np.pi * 220 * t) * np.minimum(1, t)).astype("f4"))["studied"]
        self.assertAlmostEqual(self.arrivals(plan)[0][0] % 2, 0, delta=.002)

    def test_count_in_and_silence_are_cut_and_the_last_sound_is_not(self):
        notes = groove(3, 20)
        for (plan, *_), start in zip(self.made(notes, play(notes, 30)).values(), (2.6, 2.6, 2.85)):
            self.assertAlmostEqual(plan["start"], start, delta=.06)
            self.assertAlmostEqual(plan["end"], 20.6, delta=.3)
        (plan,) = self.made(notes, play(notes, 30), range_=(5.0, 9.0))["normal"]  # Only there is a picture.
        self.assertEqual((plan["start"], plan["end"]), (5, 9))
        for sound, why in ((np.zeros(RATE * 5, "f4"), "silent"), (play([[0, 60, 90, .1]], .5), "short")):
            with self.assertRaisesRegex(ValueError, why):
                cover_plan.plans(sound, RATE)

    def test_a_song_that_goes_on_fades_out_within_a_second(self):
        for some in self.made(groove(0, 30), range_=(0, 25.0)).values():
            self.assertTrue(some[0]["cut"] and some[0]["fade_out"] == 1, some[0])
        for some in self.made(groove(0, 30)).values():
            self.assertTrue(not some[0]["cut"] and some[0]["fade_out"] == .6, some[0])

    def test_the_camera_is_even_and_only_the_notes_of_its_times_are_not(self):
        rng = np.random.default_rng(4)
        true = 5 + np.arange(3000) / 29.997
        noted = true + rng.uniform(-.011, .011, 3000)
        (until, first, step), = cover_plan.even(noted)
        self.assertEqual(until, np.inf)
        self.assertLess(np.abs(first + step * np.round((noted - first) / step) - true).max(), .002)
        # Lost pictures leave their gap, and the others stay where they were.
        kept = np.sort(rng.choice(3000, 2800, replace=False))
        (_, first, step), = cover_plan.even(noted[kept])
        self.assertLess(np.abs(first + step * np.round((noted[kept] - first) / step) - true[kept]).max(), .002)
        # In the dark a phone takes fewer pictures, and where nothing is even the notes stay as they are.
        rows = cover_plan.even(np.r_[true[:900], true[900] + np.arange(900) / 24])
        self.assertAlmostEqual(rows[0][2], 1 / 29.997, delta=1e-5)
        self.assertAlmostEqual(rows[-1][2], 1 / 24, delta=1e-5)
        self.assertEqual([r[2] for r in cover_plan.even(np.cumsum(rng.uniform(.01, .2, 100)))], [0, 0])
        self.assertEqual(cover_plan.even([0, .1]), [(np.inf, 0, 0)])

    def test_a_long_take_is_quick_to_plan(self):
        notes = groove(0, 320)
        begun = time.perf_counter()
        cover_plan.plans(play(notes), RATE, [], [2.0 * n for n in range(170)])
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
        return {"do": "look", "video": str(video), "raw": str(sound), "master": str(self.folder / "take master.wav"), "stems": [],
                "ahead": self.BEGAN - self.SOUND_BEGAN, "video_rate": self.VIDEO_RATE, "sound_rate": self.SOUND_RATE, "video_seconds": seconds,
                "notes": sorted(notes), "bars": BARS, "style": "studied", "mix": 0, "plan": None, "plans": True, "taken": None, "peak": None,
                "voice": "raw", "loud": None, "previews": {"raw": str(self.folder / "k.preview.mp4")},
                "own": str(self.folder / "k"), "part": str(self.folder / "k.cover"), "out": str(self.folder / "take cover.mp4"),
                "encoders": hardware.ENCODERS[-1:], "threads": 2, "careful": False, "pedals": "", **more}

    def do(self, job, *what):
        """The pieces of work one after the other, with what the last ones found out, as cover.py asks for them."""
        for one in what:
            begun = len(self.said)
            cover_maker.make(dict(job, do=one))
            self.assertEqual(self.said[-1], {"done": True})
            found = {key: value for message in self.said[begun:] for key, value in message.items()}
            if "plans" in found:
                some = found["plans"][job["style"]]
                job.update(plans=False, plan=some[job["mix"] % len(some)], taken=found["taken"], peak=found["peak"])
            if "levels" in found:
                job["loud"] = found["levels"]["lufs"]
        return job

    def pictures(self, path):
        words = self.ffmpeg("-i", path, "-vf", "format=gray,showinfo", "-fps_mode", "passthrough", "-f", "rawvideo", "-")
        wide, high = map(int, re.search(rb"Video: .*? (\d{2,5})x(\d{2,5})", words.stderr).groups())
        times = [float(t) for t in re.findall(rb"pts_time:\s*([\d.]+)", words.stderr)]
        return np.array(times), np.frombuffer(words.stdout, np.uint8).reshape(-1, high, wide)

    def packets(self, path, kind):
        """A mark for every picture (v) or piece of sound (a) as it lies in the file."""
        return re.findall(rb"^0,.*", self.ffmpeg("-i", path, "-map", "0:" + kind, "-c", "copy", "-f", "framecrc", "-").stdout, re.M)

    def wave(self, path):
        data = self.ffmpeg("-i", path, "-map", "0:a", "-ac", 2, "-ar", 48000, "-f", "f32le", "-").stdout
        return np.frombuffer(data, "<f4").reshape(-1, 2).astype(float)

    def song(self, job, **more):
        """Live's sound of the take is a song with somebody who plays, and its parts lie next to it."""
        parts = dict(zip(("backing", "played"), band(16)))
        for name, sound in (("take", sum(parts.values())), *parts.items()):
            self.ffmpeg("-f", "f32le", "-ar", 48000, "-ac", 2, "-i", "-", "-c:a", "pcm_s24le", self.folder / f"{name}.wav",
                        data=sound.astype("<f4").tobytes())
        job.update(stems=[{"kind": kind, "file": str(self.folder / f"{kind}.wav"), "at": 0, "gain": 1} for kind in parts], notes=[], bars=[], **more)
        return job

    def place(self, sound, other):
        """How many samples a sound lies later than another one."""
        size = 2 ** (len(sound) + len(other)).bit_length()
        fits = np.fft.irfft(np.fft.rfft(sound[:, 0], size) * np.fft.rfft(other[:, 0], size).conj())
        at = int(np.argmax(fits))
        return at if at < size // 2 else at - size

    def heard(self, path):
        data = np.frombuffer(self.ffmpeg("-i", path, "-ac", 1, "-ar", 48000, "-f", "f32le", "-").stdout, "<f4")
        loud = np.flatnonzero(np.abs(data) > .2) / 48000
        return loud[np.r_[True, np.diff(loud) > .3]]

    def stand_in(self):
        """Instead of a graphics card: the same steps on the processor."""
        target = patch.object(cover_card, "Card", partial(cover_card.Card, providers=["CPUExecutionProvider"]))
        target.start()
        self.addCleanup(target.stop)

    def test_sound_picture_and_moves_fit(self):
        self.fits("downbeats", 1)

    @unittest.skipIf(cover_card is None, "needs onnxruntime")
    def test_sound_picture_and_moves_fit_on_a_graphics_card(self):
        self.stand_in()
        real, used = cover_card.Card.func.move, []
        with patch.object(cover_card.Card.func, "move", lambda card, *a: used.append(1) or real(card, *a)):
            self.fits("studied", 0)
        self.assertGreater(len(used), 300)

    @unittest.skipIf(cover_card is None, "needs onnxruntime")
    def test_a_card_with_other_pictures_is_not_used(self):
        self.stand_in()
        self.assertIsNotNone(cover_maker.card({"size": (64, 36)}))
        self.assertIsNone(cover_maker.card({"size": (64, 36), "careful": True}))
        self.assertIsNone(cover_maker.card({"size": (0, 0)}))
        shades = iter((100, 103))
        with patch.object(cover_card.Card.func, "move", lambda *_: [np.full((1, 1, 2, 2), next(shades), np.uint8)]):
            self.assertIsNone(cover_maker.card({"size": (64, 36)}))

    @unittest.skipIf(cover_card is None, "needs onnxruntime")
    def test_a_card_that_gives_up_halfway_costs_only_time(self):
        self.stand_in()
        job, real, used = self.job(notes=[]), cover_card.Card.func.move, []

        def move(card, *picture):
            used.append(1)
            if len(used) > 50:
                raise RuntimeError("The card is gone")
            return real(card, *picture)

        with patch.object(cover_card.Card.func, "move", move):
            self.do(job, "look", "film")
        self.assertEqual(len(used), 51)
        self.assertGreater(len(self.pictures(job["out"])[0]), 300)

    @unittest.skipIf(cover_card is None, "needs onnxruntime")
    def test_a_card_that_stops_without_a_word_costs_only_time(self):
        self.stand_in()
        job, start, stopped = self.job(notes=[]), cover_maker.start, []

        def stop(args, *rest, **more):
            if "yuv4mpegpipe" in args and args[-1] == "pipe:1":  # The film on its way to the card.
                stopped.append(1)
                args = [*args[:-1], "-t", 4, args[-1]]
            return start(args, *rest, **more)

        with patch.object(cover_maker, "start", stop):
            self.do(job, "look", "film")
        self.assertEqual(len(stopped), 1)
        self.assertAlmostEqual(self.pictures(job["out"])[0][-1], job["plan"]["end"] - job["plan"]["start"], delta=.1)

    def fits(self, style, mix):
        job = self.do(self.job(style=style, mix=mix), "look", "film")
        plan, late = job["plan"], next(one["late"] for one in self.said if "late" in one)
        self.assertAlmostEqual(late, 2.4, delta=.001)
        self.assertEqual({file.name for file in self.folder.iterdir()}, {"take.mp4", "take.wav", "k.preview.mp4", "take cover.mp4"})
        for path, begin in ((job["previews"]["raw"], late), (job["out"], -plan["start"])):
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
        found = (found * (np.arange(120, 420) + .5)).sum(1) / np.maximum(found.sum(1), 1)
        self.assertEqual(pictures[0].max() < 40, style != "studied")  # Out of the dark, or there at once.
        self.assertLess(pictures[-1].max(), 40)
        for time_, x in zip(times, found):
            if not plan["fade_in"] <= time_ <= times[-1] - plan["fade_out"]:
                continue  # Too dark to measure.
            zoom = cover_plan.zoom_at(plan["keyframes"], time_)
            self.assertAlmostEqual(x, (.5 + (line - .5) * zoom) * 1080, delta=1)

    def test_every_picture_is_shown_once_and_for_the_same_time(self):
        # An iPhone notes the time of a picture up to 11 ms early or late. By those notes a third of them went missing.
        job = self.job(notes=[], ahead=.0165, video_rate=1, sound_rate=1)
        frames = np.full((360, 180, 320), 16, np.uint8)
        for n in range(360):
            frames[n, :, n % 32 * 10:n % 32 * 10 + 10] = 235
        self.ffmpeg("-f", "rawvideo", "-pix_fmt", "gray", "-s", "320x180", "-r", 30, "-i", "-",
                    "-vf", "settb=1/57600,setpts=(N/30+.011*(2*random(0)-1)*gt(N\\,0))/TB", "-fps_mode", "passthrough", "-enc_time_base", "1/57600",
                    "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-g", 30, "-pix_fmt", "yuv420p", job["video"],
                    data=frames.tobytes())
        self.do(job, "look")
        job["plan"] = {"start": .5, "end": 11, "fade_in": .1, "fade_out": .1, "cut": False, "aim": [.5, .5],
                       "keyframes": [[0, 1.0], [10.5, 1.0]]}  # A move would move the bar as well.
        self.do(job, "film")
        for path, scale in ((job["previews"]["raw"], 1), (job["out"], 3.375)):
            times, pictures = self.pictures(path)
            middle = pictures.shape[1] // 2
            row = pictures[20:300, middle - 4:middle + 4].astype(float).mean(1)
            seen = np.argmax(row, 1) // (10 * scale)
            np.testing.assert_array_equal(np.diff(seen) % 32, 1)
            self.assertLess(np.abs(np.diff(times[20:300]) - 1 / 30).max(), .001)

    def test_an_upright_picture_fills_the_video_and_loud_sound_is_not_broken(self):
        job = self.do(self.job(size=(180, 320), loud=.999, notes=[], style="normal"), "look", "film")
        _, pictures = self.pictures(job["out"])
        self.assertEqual(pictures.shape[1:], (1920, 1080))
        self.assertGreater(pictures[20, 5, 260:300].max(), 180)  # After the fade, and still wide.
        self.assertAlmostEqual(np.abs(self.wave(job["out"])).max(), cover_maker.TOP, delta=.05)

    def test_a_long_take_with_hundreds_of_moves_can_be_made(self):
        job = self.job(notes=[], ahead=0, video_rate=1, sound_rate=1)
        keys = [[0, 1.0]]
        for n in range(300):
            keys += [[n + .3, 1.0], [n + .4, 1.4], [n + .8, 1.4], [n + .9, 1.0]]
        job.update(peak=.5, plan={"start": 0, "end": 3, "fade_in": .1, "fade_out": .1, "cut": False, "aim": [.5, .5], "keyframes": keys + [[300, 1.0]]})
        self.do(job, "film")
        _, pictures = self.pictures(job["out"])
        lines = [int(np.argmax(pictures[int(s * 30), 710])) for s in (1.1, 1.6, 2.1, 2.6)]
        self.assertTrue(lines[0] == lines[2] and lines[1] == lines[3] and lines[0] - lines[1] > 60, lines)

    def test_a_move_in_4k_stays_sharp_and_quick(self):
        # Lines that a move blurs if it is made in a picture no bigger than the video.
        job = self.job(notes=[], ahead=0, video_rate=1, sound_rate=1)
        self.ffmpeg("-f", "lavfi", "-i", "color=black:s=3840x2160:r=30,drawgrid=w=8:h=9999:t=4:c=white", "-t", 2,
                    "-c:v", "libx264", "-preset", "ultrafast", "-g", 30, "-pix_fmt", "yuv420p", job["video"])
        plan = {"start": 0, "end": 2, "fade_in": .1, "fade_out": .1, "cut": False, "aim": [.5, .5],
                "keyframes": [[0, 1.0], [.5, 1.16], [1.5, 1.16], [2, 1.0]]}
        self.do(dict(job, plan=plan, peak=.5, video_seconds=2), "film")
        times, pictures = self.pictures(job["out"])
        self.assertEqual((pictures.shape[1:], len(times)), ((1920, 1080), 60))
        self.assertGreater(pictures[30, 900:1000, 100:900].astype(float).std(), 82)  # 59 at the size of the video.
        # In the whole 4K picture it would take much longer.
        self.assertIn("2160", cover_maker.picture_filter(job, plan).split(",perspective")[0])
        self.assertNotIn("2160", cover_maker.picture_filter(job, dict(plan, keyframes=[[0, 1.0], [2, 1.0]])))

    def test_the_preview_can_play_before_all_of_it_is_loaded(self):
        job = self.job()
        self.ffmpeg("-i", job["video"], "-c", "copy", "-movflags", "+frag_keyframe+empty_moov", self.folder / "phone.mp4")
        job["video"] = str(self.folder / "phone.mp4")  # As the camera page makes it.
        self.do(job, "look")
        data = Path(job["previews"]["raw"]).read_bytes()
        self.assertLess(0, data.find(b"moov"))
        self.assertLess(data.find(b"moov"), data.find(b"mdat"))

    def test_another_style_needs_no_new_preview(self):
        plan = {"start": 1, "end": 3, "fade_in": .3, "fade_out": .6, "cut": True, "aim": [.5, .5], "keyframes": [[0, 1.0], [2, 1.0]]}
        job = self.do(self.job(plan=plan, peak=.5), "film")
        self.assertFalse(any("preview" in one for one in self.said) or Path(job["previews"]["raw"]).exists())
        self.assertEqual(len(self.pictures(job["out"])[0]), 60)

    def test_both_sounds_can_be_watched_at_the_same_place(self):
        job = self.song(self.job(style="normal"))
        self.do(job, "look", "levels")
        first = Path(job["previews"]["raw"]).read_bytes()
        both = {"raw": job["previews"]["raw"], "master": str(self.folder / "k.master.preview.mp4")}
        begun = len(self.said)
        self.do(dict(job, previews={"master": both["master"]}), "look")  # The film isn't read again for the second one.
        self.assertEqual([one for one in self.said[begun:] if "step" not in one], [{"preview": "master"}, {"done": True}])
        self.assertEqual(Path(both["raw"]).read_bytes(), first)
        self.assertEqual(self.packets(both["raw"], "v"), self.packets(both["master"], "v"))
        raw, master = (self.wave(path) for path in both.values())
        self.assertEqual((raw.shape, self.place(master, raw)), (master.shape, 0))

    def test_a_film_is_read_calmly_while_live_needs_the_disk(self):
        job = self.job()
        self.do(job, "look")
        packets = [self.packets(job["previews"]["raw"], kind) for kind in "va"]
        reads, threads, real = [], [], cover_maker.start

        def start(args, *rest, **more):
            begun = time.monotonic()
            process = real(args, *rest, **more)
            if job["video"] in args:
                threads.append(threading.Thread(target=lambda: reads.append(process.wait() or time.monotonic() - begun), daemon=True))
                threads[-1].start()
            return process

        with patch.object(cover_maker, "start", start):
            self.do(dict(job, gentle=True, plans=True, taken=None), "look")
        for thread in threads:
            thread.join(30)
        self.assertEqual(len(reads), 2)  # The list of its pictures, and the preview.
        self.assertGreater(min(reads), 1)  # 16 seconds, 12 of them in each second.
        self.assertTrue([one for one in self.said if one.get("step") and 0 < one["percent"] < 30], self.said)  # Both say how far they are.
        self.assertFalse(list(self.folder.glob("k.t*")))
        self.assertEqual([self.packets(job["previews"]["raw"], kind) for kind in "va"], packets)

    def test_the_finished_video_is_as_loud_as_others_and_the_capture_stays_as_it_was(self):
        job = self.song(self.job(style="normal", voice="master"))
        before = Path(job["raw"]).read_bytes()
        self.do(job, "look", "levels", "film")
        self.assertEqual(Path(job["raw"]).read_bytes(), before)
        lufs, peak = mastering.judge(cover_maker.run, ["-i", job["out"]])  # After AAC, in the file that gets posted.
        self.assertAlmostEqual(lufs, -14, delta=.5)
        self.assertLessEqual(peak, -1)
        self.assertEqual([one["heard"] for one in self.said if "heard" in one], [[lufs, peak]])
        sound, plan = self.wave(job["out"]), job["plan"]
        if pyloudnorm:
            self.assertAlmostEqual(pyloudnorm.Meter(48000).integrated_loudness(sound), -14, delta=.5)
        first, last = (round(plan[end] * 48000) for end in ("start", "end"))
        self.assertAlmostEqual(len(sound), last - first, delta=1)
        raw = self.wave(job["raw"])
        self.assertEqual(self.wave(job["master"]).shape, raw.shape)
        self.assertLessEqual(abs(self.place(sound, raw[first:last])), 1)
        quiet = mastering.judge(cover_maker.run, ["-i", job["raw"]])[0]
        self.assertLess(quiet, -18)
        self.do(dict(job, voice="raw"), "sound")  # Live's own sound is not made louder.
        self.assertAlmostEqual(mastering.judge(cover_maker.run, ["-i", job["out"]])[0], quiet, delta=.3)

    def test_only_what_is_in_the_video_counts_for_its_loudness(self):
        job = self.song(self.job(plan={"start": 8, "end": 16}, pedals=str(self.folder)), raw=str(self.folder / "louder.wav"))
        self.ffmpeg("-i", self.folder / "take.wav", "-af", "volume=4:enable='lt(t,8)'", "-c:a", "pcm_f32le", job["raw"])
        with patch.object(sys, "path", list(sys.path)):
            cover_maker.levels(dict(job, stems=[]))
            self.assertEqual(sys.path[-1], job["pedals"])  # The package for the sound, and what hides nothing else.
        self.assertAlmostEqual(mastering.judge(cover_maker.run, ["-i", job["master"]], covered=(8, 16))[0], -14, delta=.5)

    def test_the_sound_begins_and_ends_softly_and_goes_on_as_long_as_the_pictures(self):
        hum = ".5*cos(2*PI*100*t)"  # It is at its highest at both ends of the cut, so that would click.
        self.ffmpeg("-f", "lavfi", "-i", f"aevalsrc={hum}|{hum}:s=48000:d=9", self.folder / "take.wav")

        def loudest(length, spots, **plan):
            job = {"own": str(self.folder / "k"), "raw": str(self.folder / "take.wav"), "voice": "raw", "loud": None, "peak": .5}
            sound = self.wave(cover_maker.voice(dict(job, plan={"start": 1, "cut": False, "fade_out": .5, **plan}), lambda percent: None))
            self.assertAlmostEqual(len(sound) / 48000, length, delta=.03)
            return [np.abs(sound[round(a * 48000):round(b * 48000)]).max() for a, b in spots]

        ends = loudest(7, ((0, .001), (.02, .03), (6.94, 6.96), (6.999, 7)), end=8)
        np.testing.assert_allclose(ends, [0, .5, .5, 0], atol=.07)
        fading = loudest(7, ((4.9, 4.95), (5.99, 6.01), (6.99, 7)), end=8, cut=True, fade_out=2)
        np.testing.assert_allclose(fading, [.5, .25, 0], atol=.02)
        loudest(8.5, (), end=9.5)  # Live's file is over at 9.

    def test_another_sound_leaves_the_pictures_as_they_are(self):
        job = self.do(self.song(self.job(style="studied")), "look", "levels", "film")
        pictures, before = self.packets(job["out"], "v"), self.wave(job["out"])
        begun = len(self.said)
        with patch.object(cover_maker, "render", side_effect=AssertionError):
            self.do(dict(job, voice="master"), "sound")
        self.assertEqual(self.packets(job["out"], "v"), pictures)
        after = self.wave(job["out"])
        self.assertEqual((after.shape, self.place(after, before)), (before.shape, 0))
        self.assertGreater(np.sqrt((after ** 2).mean() / (before ** 2).mean()), 1.5)
        self.assertEqual({one["step"] for one in self.said[begun:] if "step" in one}, {"export"})
        self.assertFalse(Path(job["part"]).exists() or Path(job["own"] + ".voice").exists())

    def test_each_step_says_how_far_it_is(self):
        self.do(self.song(self.job(voice="master")), "look", "levels", "film")
        steps = [one for one in self.said if "step" in one]
        self.assertEqual(list(dict.fromkeys(one["step"] for one in steps)), ["audio", "levels", "frame", "export"])
        for step, few in (("audio", 3), ("levels", 10), ("frame", 3), ("export", 3)):  # FFmpeg tells it twice a second.
            percent = [one["percent"] for one in steps if one["step"] == step]
            self.assertEqual((percent[0], percent), (0, sorted(set(percent))), step)
            self.assertTrue(len(percent) >= few and percent[-1] <= 100, (step, percent))

    def test_a_sound_that_live_played_once_more_fits_without_new_pictures(self):
        job = self.do(self.song(self.job(style="downbeats", mix=1)), "look", "film")
        pictures, before, plan = self.packets(job["out"], "v"), self.wave(job["out"]), job["plan"]
        for more in (-3.5, 2.25):  # Live began to record earlier or later this time, even after the first picture of the video.
            with self.subTest(more):
                sound = self.wave(job["raw"])
                sound = sound[round(-more * 48000):] if more < 0 else np.concatenate([np.zeros((round(more * 48000), 2)), sound])
                self.ffmpeg("-f", "f32le", "-ar", 48000, "-ac", 2, "-i", "-", self.folder / "again.wav", data=sound.astype("<f4").tobytes())
                again = dict(job, raw=str(self.folder / "again.wav"), ahead=job["ahead"] + more * self.SOUND_RATE, plans=True,
                             plan=dict(plan, start=plan["start"] + more, end=plan["end"] + more))
                self.do(again, "look", "sound")
                self.assertEqual((again["plan"]["start"], again["plan"]["keyframes"]), (plan["start"] + more, plan["keyframes"]))
                self.assertEqual(self.packets(job["out"], "v"), pictures)
                after = self.wave(job["out"])
                self.assertEqual(after.shape, before.shape)
                self.assertLessEqual(abs(self.place(after, before)), 48)  # A thousandth of a second.

    def test_the_colours_are_those_of_a_video(self):
        """A film can use all 256 steps from black to white. Half of the players take them for the 220 of a video."""
        job = self.job(notes=[], bars=[], plan={"start": 0, "end": 2, "fade_in": 0, "fade_out": .1, "cut": False, "aim": [.5, .5],
                                                "keyframes": [[0, 1.0], [2, 1.0]]}, peak=.5, ahead=0, video_seconds=3)
        row = np.repeat(np.uint8([0, 255]), 160)
        frame = np.tile(row, (180, 1)).tobytes() + np.full(2 * 160 * 90, 128, np.uint8).tobytes()
        self.ffmpeg("-f", "rawvideo", "-pix_fmt", "yuvj420p", "-s", "320x180", "-r", 30, "-i", "-", "-c:v", "libx264", "-pix_fmt", "yuvj420p",
                    job["video"], data=frame * 90)
        for card in (False, True):
            with self.subTest(card=card):
                if card and not cover_card:
                    self.skipTest("needs onnxruntime")
                if card:
                    self.stand_in()
                with patch.object(cover_maker, "card", cover_maker.card if card else lambda job: None):
                    self.do(job, "film")
                words = self.ffmpeg("-i", job["out"], "-f", "null", "-").stderr
                self.assertRegex(words, rb"yuv420p\((tv, )?progressive\)")
                bright = np.frombuffer(self.ffmpeg("-i", job["out"], "-frames:v", 1, "-f", "rawvideo", "-").stdout, np.uint8)[:1080 * 1920].reshape(1920, 1080)
                self.assertEqual([int(bright[960, x]) for x in (200, 900)], [16, 235])

    def test_a_film_whose_size_changes_keeps_its_moves(self):
        """The Wi-Fi of a phone gets better after a second, and then somebody turns it."""
        job = self.job(notes=[], bars=[], ahead=0, video_rate=1, sound_rate=1, video_seconds=6, peak=.5, plan={
            "start": 0, "end": 6, "fade_in": 0, "fade_out": .1, "cut": False, "aim": [.5, .5],
            "keyframes": [[0, 1.0], [1, 1.0], [3, 1.3], [4, 1.3], [5, 1.0], [6, 1.0]]})
        film = b""
        for size, seconds in (("160x90", 1), ("320x180", 4), ("180x320", 1)):
            wide, high = size.split("x")
            film += self.ffmpeg("-f", "lavfi", "-i", f"color=black:s={size}:r=30:d={seconds},drawbox=x=iw/4:y=0:w=iw/80:h=ih:t=fill:c=white",
                                "-c:v", "libx264", "-g", 30, "-bf", 0, "-pix_fmt", "yuv420p", "-x264-params", "repeat-headers=1", "-f", "h264", "-").stdout
        (self.folder / "film.h264").write_bytes(film)
        self.ffmpeg("-r", 30, "-i", self.folder / "film.h264", "-c", "copy", "-tag:v", "avc3", job["video"])
        self.assertEqual(cover_maker.size_of(job), (320, 180))
        for card in (False, True)[:1 + bool(cover_card)]:
            with self.subTest(card=card):
                if card:
                    self.stand_in()
                with patch.object(cover_maker, "card", cover_maker.card if card else lambda job: None):
                    self.do(job, "film")
                self.assertFalse(any("broken" in one for one in self.said))
                times, pictures = self.pictures(job["out"])
                self.assertEqual(len(times), 180)
                for second in (.5, 1.5, 2.5, 3.5, 4.4):
                    row = pictures[round(second * 30), 958:962].astype(float).mean(0)
                    line = float((row * np.arange(1080)).sum() / row.sum()) if row.max() > 60 else None
                    left = (.5 + (.25 + 1 / 160 - .5) * cover_plan.zoom_at(job["plan"]["keyframes"], second)) * 1080
                    self.assertAlmostEqual(line, left, delta=3, msg=(card, second))
                self.assertTrue((pictures[160, 700:1200, :300] < 20).all())  # Upright now, in the middle of the same place.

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

        def render(job, encoder, way, card, sound):
            ways.append(list(way))
            return real(job, encoder, ["-hwaccel", "nonsense"] if way else [], card, sound)

        with patch.object(cover_maker, "decoder", lambda job: ["-hwaccel", "any"]), \
                patch.object(cover_maker, "card", lambda job: None), patch.object(cover_maker, "render", render):
            self.do(job, "look", "film")
        self.assertEqual(ways, [["-hwaccel", "any"], []])
        self.assertTrue(Path(job["out"]).exists())

    def test_an_encoder_that_breaks_halfway_costs_only_time(self):
        """A driver update, a second program at the card or a sleep can end an encoder in the middle of a video."""
        job = self.job(notes=[], encoders=[["mpeg4", ["-q:v", "5"]], *hardware.ENCODERS[-1:]])

        def say(**message):
            self.said.append(message)
            if message.get("step") == "export" and message["percent"] >= 30 and len(cover_maker.running) == before[0]:
                cover_maker.running[-1].kill()

        before = [0]
        real = cover_maker.render

        def render(job, encoder, *rest):
            before[:] = [len(cover_maker.running) + 1] if encoder[0] == "mpeg4" else [0]
            return real(job, encoder, *rest)

        with patch.object(cover_maker, "say", say), patch.object(cover_maker, "render", render):
            self.do(job, "look", "film")
        self.assertEqual(self.said[-2:], [{"broken": "mpeg4"}, {"done": True}])
        percent = [one["percent"] for one in self.said if one.get("step") == "export"]
        self.assertEqual(percent.count(0), 2)  # The second try says that it begins anew.
        self.assertIn(b"Video: h264 (High)", self.ffmpeg("-i", job["out"], "-f", "null", "-").stderr)
        self.assertGreater(len(self.pictures(job["out"])[0]), 300)
        self.assertFalse(Path(job["part"]).exists())

    def test_an_encoder_is_not_blamed_for_a_broken_film(self):
        job = self.job(notes=[], encoders=[["mpeg4", ["-q:v", "5"]], *hardware.ENCODERS[-1:]])
        with patch.object(cover_maker, "decoder", lambda job: ["-hwaccel", "nonsense"]):
            self.do(job, "look", "film")  # The way to read the film was wrong, with both encoders.
        self.assertNotIn({"broken": "mpeg4"}, self.said)

    def test_half_a_video_never_gets_the_name_of_a_finished_one(self):
        job = {"part": str(self.folder / "k.cover"), "out": str(self.folder / "take cover.mp4"), "plan": {"start": 1, "end": 5}}
        for seconds, whole in ((2, False), (4, True)):
            self.ffmpeg("-f", "lavfi", "-i", f"color=black:s=64x64:r=30:d={seconds}", "-f", "lavfi", "-i", f"sine=d={seconds}",
                        "-c:v", "libx264", "-f", "mp4", job["part"])
            with contextlib.nullcontext() if whole else self.assertRaises(cover_maker.Failed):
                cover_maker.deliver(job)
            self.assertEqual(Path(job["out"]).exists(), whole)

    def test_a_file_that_a_phone_still_loads_is_waited_for(self):
        new, old, real, held = self.folder / "new", self.folder / "old", os.replace, [1, 1]

        def replace(*names):  # Windows says no as long as somebody reads it.
            if held:
                raise PermissionError(held.pop())
            real(*names)

        new.write_text("new")
        with patch.object(os, "replace", replace):
            cover_maker.replace(new, old)
            self.assertEqual((old.read_text(), new.exists()), ("new", False))
            held[:] = [1] * 9
            with patch.object(cover_maker, "PATIENT", 0), self.assertRaises(PermissionError):
                cover_maker.replace(old, new)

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

    def test_a_sound_for_which_the_disk_has_no_room_never_gets_its_name(self):
        job, start = dict(self.song(self.job(plan={"start": 0, "end": 16})), stems=[]), cover_maker.start
        half = "import sys; open(sys.argv[1], 'w').write('half'); sys.exit('Error writing trailer: No space left on device')"

        def full(args, **more):
            if job["part"] in args:
                return subprocess.Popen([sys.executable, "-c", half, job["part"]], stdin=subprocess.DEVNULL, **more)
            return start(args, **more)

        Path(job["master"]).write_text("the last one")
        with patch.object(cover_maker, "start", full), self.assertRaises(OSError) as failed:
            cover_maker.levels(job)
        self.assertEqual((cover_maker.reason(failed.exception), Path(job["master"]).read_text()), ("space", "the last one"))

    def test_the_pc_and_the_maker_understand_each_other(self):
        """The whole way of a take, and nothing stands in for anything."""
        job, key, runtime, tools = self.song(self.job()), "0123456789abcdef", self.folder / "camera", self.folder / "tools"
        runtime.mkdir()
        tools.mkdir()
        shutil.copy(get_ffmpeg_exe(), tools / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg"))
        stems = [dict(part, file=Path(shutil.move(part["file"], runtime / f"{key}.00ff00.stem{n}.wav")).name) for n, part in enumerate(job["stems"])]
        facts = {"began": self.BEGAN, "rate": self.VIDEO_RATE, "unsure": .002, "seconds": 16.0, "sound": {
            "file": "take.wav", "began": self.SOUND_BEGAN, "rate": self.SOUND_RATE, "unsure": .001, "seconds": 16.0, "stems": stems}}
        note, steps = self.folder / "take.json", []
        note.write_text(json.dumps(facts))
        covers = cover.Covers(runtime, lambda: [sys.executable], lambda: False,
                              lambda: steps.append(covers.known[key].step if key in covers.known else ""))

        def ready():
            until = time.monotonic() + 90
            while covers.busy():
                self.assertLess(time.monotonic(), until, covers.view(key))
                time.sleep(.05)
            view = covers.view(key)
            self.assertEqual((view["state"], view["text"], view["sounds"]), ("ready", "Video ready", ["master", "raw"]))
            return mastering.judge(cover_maker.run, ["-i", covers.file(key, "video")])

        with patch.dict(os.environ, PATH=str(tools) + os.pathsep + os.environ["PATH"]):
            covers.add(key, Path(job["video"]), facts)
            try:
                lufs, peak = ready()
                self.assertAlmostEqual(lufs, -14, delta=.5)
                self.assertLessEqual(peak, -1)
                self.assertEqual([step for step in dict.fromkeys(steps) if step], ["audio", "levels", "frame", "export"])
                self.assertEqual([json.loads(note.read_text())[name] for name in ("wanted", "key")], [covers.known[key].wish(), key])
                self.assertEqual((covers.known[key].master["parts"], list(runtime.glob("*.stem*"))), (2, []))
                pictures = self.packets(covers.file(key, "video"), "v")
                covers.choose_sound(key, "raw")
                self.assertLess(ready()[0], -18)
                self.assertEqual(self.packets(covers.file(key, "video"), "v"), pictures)
            finally:
                covers.close()
                covers.thread.join(10)
                covers.looks.join(10)

    def test_the_process_ends_with_stagerig_and_so_does_its_ffmpeg(self):
        code = ("import sys, cover_maker as maker\n"
                "def make(job):\n"
                "    long = maker.start(['-re', '-f', 'lavfi', '-i', 'anullsrc', '-t', 8, '-f', 'null', '-'])\n"
                "    print('begun', flush=True)\n"
                "    long.wait()\n"
                "maker.FFMPEG, maker.make = maker.Path(sys.argv[1]), make\n"
                "maker.main()\n")
        process = subprocess.Popen([sys.executable, "-c", code, get_ffmpeg_exe()], cwd=Path(cover_maker.__file__).parent,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        with process:
            process.stdin.write(b"{}\n")
            process.stdin.flush()
            self.assertEqual(process.stdout.readline().strip(), b"begun")
            begun = time.monotonic()
            process.stdin.close()
            process.stdout.read()  # It goes on until nobody can write there any more, and FFmpeg could.
            self.assertEqual((process.wait(10), time.monotonic() - begun < 5), (1, True))


FAKE = '''
import json, os, sys, time
job = json.loads(sys.stdin.readline())
folder, what = os.path.dirname(job["own"]), job["do"]
def span(text):
    with open(os.path.join(folder, "spans.txt"), "a") as out: out.write(text)
def write(path, text):  # Whole or not at all, like the real one.
    open(path + ".new", "w").write(text)
    os.replace(path + ".new", path)
try:
    todo = open(os.path.join(folder, "todo.txt")).read().split("\\n")
except OSError:
    todo = []
now = next((line for line in todo if line.startswith(what)), "")
if now:  # Two of us can run at once, so nobody may read half a list.
    todo.remove(now)
    open(os.path.join(folder, "todo.new"), "w").write("\\n".join(todo))
    os.replace(os.path.join(folder, "todo.new"), os.path.join(folder, "todo.txt"))
now = now.partition(" ")[2]
# A file for each run. On Windows two that add to the same file at the same moment write over each other.
write(os.path.join(folder, f"run {time.time_ns()} {os.getpid()}"),
      json.dumps({**job, "video": os.path.basename(job["video"]), "raw": open(job["raw"]).read()}))
def say(**m): print(json.dumps(m), flush=True)
def plan(name): return {"name": name, "start": 3.0, "end": 18.0}
step = {"look": "audio", "levels": "levels", "film": "export", "sound": "export"}[what]
if now == "crash": sys.exit(3)
if now in ("space", "silent", "short"): say(error=now); sys.exit()
if now == "broken": say(broken=job["encoders"][0][0])
say(step=step, percent=0)
if what != "look": span("(")
if now == "slow":
    for n in range(200): say(step=step, percent=n // 3); time.sleep(.05)
if now == "hang": time.sleep(60)
if now == "wait": time.sleep(1)
if what == "look":
    if job["plans"]:
        plans = {"normal": [plan("n")], "downbeats": [plan("a"), plan("b"), plan("c")], "studied": [plan("s")]}
        if job["plan"]: plans[job["style"]][job["mix"] % len(plans[job["style"]])] = job["plan"]
        say(plans=plans, late=2.5, taken=[[1e9, 0, 0]], peak=.5)
    for kind, path in job["previews"].items():
        write(path, kind + " of " + open(job[kind]).read())
        say(preview=kind)
elif what == "levels":
    write(job["master"], "master of " + open(job["raw"]).read())
    say(levels={"lufs": -14.0, "dbtp": -1.2, "parts": len(job["stems"])})
elif what == "film":
    write(job["out"], json.dumps([job["plan"]["name"], open(job[job["voice"]]).read()]))
else:
    pictures = json.loads(open(job["out"]).read())[0]
    write(job["out"], json.dumps([pictures, open(job[job["voice"]]).read()]))
say(step=step, percent=50)
if now == "quiet": sys.exit(3)  # It wrote its file, but that was its last word.
if what != "look": span(")")
say(done=True)
'''


class Desk(unittest.TestCase):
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
        for target in (patch.object(cover, "SCRIPTS", scripts), patch.object(tempfile, "tempdir", str(self.folder))):
            target.start()
            self.addCleanup(target.stop)
        self.python, self.recording, self.playing, self.events, self.hardware = [sys.executable], False, False, [], None
        self.covers = self.made()

    def made(self):
        covers = cover.Covers(self.folder, lambda: self.python, lambda: self.recording, playing=lambda: self.playing,
                              log=lambda event, **more: self.events.append((event, more)), hardware=self.hardware)
        self.addCleanup(self.stop, covers)
        return covers

    @staticmethod
    def stop(covers):
        covers.close()
        for thread in (covers.thread, covers.looks):
            if thread:
                thread.join(10)

    def film(self, key="k1", **more):
        """A video with its note and Live's sound next to it, as camera.py leaves them."""
        video = self.videos / f"{key}.mp4"
        video.write_text("video")
        sound = {"file": f"{key}.wav", "began": 102.0, "rate": 1.0, "unsure": .001, "seconds": 30.0, **more.pop("sound", {})}
        (self.videos / sound["file"]).write_text("sound of " + key)
        facts = {"began": 100.0, "rate": 1.0, "unsure": .002, "steady": True, "pause": .04, "seconds": 20.0, **more, "sound": sound}
        video.with_suffix(".json").write_text(json.dumps(facts))
        return video, facts

    def add(self, key="k1", covers=None, first=True, **more):
        return (covers or self.covers).add(key, *self.film(key, **more), first)

    def about(self, key="k1"):
        return json.loads((self.videos / f"{key}.json").read_text())

    def result(self, key="k1"):
        """The plan and the sound in the finished file."""
        return json.loads((self.videos / f"{key} cover.mp4").read_text())

    def todo(self, *what):
        (self.folder / "todo.txt").write_text("\n".join(what))

    def runs(self, *names):
        """What the maker was asked for, in this order. With names only that of each piece of work."""
        rows = [json.loads(run.read_text()) for run in sorted(self.folder.glob("run *[0-9]"))]
        return [tuple(row[name] for name in names) if len(names) > 1 else row[names[0]] for row in rows] if names else rows

    def until(self, true, seconds=60):
        end = time.monotonic() + seconds
        while not true():
            self.assertLess(time.monotonic(), end, (self.covers.view("k1"), self.runs("do"), self.events))
            time.sleep(.01)

    def state(self, state, key="k1", covers=None):
        covers = covers or self.covers
        self.until(lambda: (covers.view(key) or {}).get("state") == state)
        return covers.view(key)

    def quiet(self, covers=None):
        """Until nothing is left to do, also for the previews."""
        self.until(lambda: not (covers or self.covers).busy())


class CoversTests(Desk):
    def test_a_finished_video_is_there_until_it_is_made_again(self):
        self.add()
        self.until(lambda: self.covers.done)
        self.assertEqual(self.covers.done["k1"].out, self.videos / "k1 cover.mp4")
        self.add("k2")
        self.until(lambda: len(self.covers.done) == 2)
        self.assertEqual(list(self.covers.done), ["k1", "k2"])  # Also when the player's page has moved on.
        self.todo("film slow")
        self.covers.move_sound("k2", 10)
        self.assertEqual(list(self.covers.done), ["k1"])
        self.until(lambda: "k2" in self.covers.done, 40)  # It takes 10 s by itself, and test machines are slow.

    def test_from_the_take_to_the_video(self):
        self.add()
        view = self.state("ready")
        self.assertEqual((view["text"], view["preview"], view["again"], view["step"]), ("Video ready", 1, False, ""))
        self.quiet()
        self.assertEqual(self.covers.file("k1", "video").name, "k1 cover.mp4")
        self.assertIsNone(self.covers.file("k2", "video"))
        about = self.about()
        self.assertEqual((about["cover"]["file"], about["cover"]["check"]), ("k1 cover.mp4", ""))
        self.assertEqual(sorted(self.runs("do")), ["film", "levels", "look", "look"])
        self.add("k2")
        self.state("ready", "k2")
        self.assertIsNone(self.covers.view("k1"))  # Only the last take keeps its big previews.
        self.assertFalse(list(self.folder.glob("k1*.mp4")))
        self.assertTrue((self.videos / "k1 cover.mp4").exists())

    def test_the_same_take_is_not_made_twice(self):
        both = [threading.Thread(target=self.add) for _ in range(2)]
        for one in both:
            one.start()
        for one in both:
            one.join()
        self.state("ready")
        self.quiet()
        self.assertEqual(sorted(self.runs("do")), ["film", "levels", "look", "look"])

    def test_a_crash_is_tried_once_more(self):
        self.todo("look crash", "film crash")
        self.add()
        self.state("ready")
        self.assertEqual([careful for do, careful in self.runs("do", "careful") if do == "film"], [False, True])  # Without the graphics card.
        self.todo("film crash", "film crash")
        self.add("k2")
        view = self.state("failed", "k2")
        self.assertEqual((view["text"], view["again"]), (cover.WHY["failed"], True))
        self.covers.move_sound("k2", 0)  # Try again.
        self.state("ready", "k2")

    def test_reasons_that_no_second_try_changes(self):
        for n, (piece, why) in enumerate((("look", "silent"), ("look", "space"), ("levels", "space"), ("film", "space"))):
            with self.subTest(piece=piece, why=why):
                self.todo(f"{piece} {why}")
                self.add(f"k{n}")
                view = self.state("failed", f"k{n}")
                self.assertEqual((view["text"], view["again"]), (cover.WHY[why], why == "space"))
                self.assertEqual([do for own, do in self.runs("own", "do") if Path(own).name == f"k{n}"].count(piece), 1)

    def test_a_process_that_hangs_is_ended(self):
        self.todo("film hang", "film hang")
        with patch.object(cover, "SILENT", .5):
            self.add()
            self.state("failed")
        self.assertEqual(self.runs("do").count("film"), 2)

    def test_live_comes_first(self):
        self.todo("film slow", "film slow", "film slow")
        self.add()
        for _ in range(3):  # However often that happens, it is no failure.
            self.until(lambda: "Writing the video, " in self.covers.view("k1")["text"])
            self.recording = True
            self.until(lambda: self.covers.now is None)
            view = self.covers.view("k1")
            self.assertEqual((view["state"], view["text"], view["step"]), ("wait", "The video goes on after this take", "frame"))
            self.recording = False
        self.assertEqual(self.state("ready")["text"], "Video ready")
        self.assertEqual(self.runs("do").count("film"), 4)

    def test_a_new_video_waits_while_live_plays_and_one_in_the_making_goes_on(self):
        self.playing = True
        self.add()
        self.until(lambda: self.events)
        time.sleep(.3)
        view = self.covers.view("k1")
        self.assertEqual((view["state"], view["text"], view["step"], self.runs("do")), ("wait", "The video goes on when Live stops", "levels", ["look"]))
        self.assertEqual(self.events, [("audio-guard-deferred", {"job": "video", "reason": "playing", "waiting": 1, "flowId": ""})])
        self.todo("levels slow")
        self.playing = False
        self.until(lambda: "%" in self.covers.view("k1")["text"])
        self.playing = True  # The player goes on. Nothing is thrown away or frozen for that.
        self.until(lambda: self.covers.now is None)
        self.assertEqual(self.runs("do")[:2], ["look", "levels"])
        self.playing = False
        self.state("ready")
        self.assertEqual(self.runs("do").count("levels"), 1)

    def test_a_card_that_broke_is_not_asked_again(self):
        class Hardware:
            asked, distrusted = [], []

            def encoders(self, ffmpeg):
                self.asked.append(ffmpeg)
                return [["h264_nvenc", ["-cq", "21"]], ["libx264", []]][len(self.distrusted):]

            def distrust(self, name):
                self.distrusted.append(name)

        self.stop(self.covers)
        self.hardware = Hardware()
        self.covers = self.made()
        self.todo("film broken")  # In the middle of the video, and x264 took over.
        self.add()
        self.state("ready")
        self.assertEqual(self.hardware.distrusted, ["h264_nvenc"])
        self.add("k2")
        self.state("ready", "k2")
        self.hardware.distrusted.clear()
        self.todo("film crash")  # Without a word. The second try takes no risk, and the next video neither.
        self.add("k3")
        self.state("ready", "k3")
        self.assertEqual(self.hardware.distrusted, ["h264_nvenc"])
        self.assertEqual([[name for name, _ in encoders] for do, encoders in self.runs("do", "encoders") if do == "film"],
                         [["h264_nvenc", "libx264"], ["libx264"], ["h264_nvenc", "libx264"], ["libx264"]])

    def test_without_studio_it_waits_and_says_so(self):
        self.python = None
        self.add()
        self.assertIn("download tools" if os.name == "nt" else "Windows", self.covers.view("k1")["text"])
        self.assertFalse(self.covers.busy())  # Or Third Hand would never update itself.
        self.python = [sys.executable]
        self.state("ready")

    def test_the_sound_can_be_moved(self):
        self.add()
        self.assertEqual(self.state("ready")["preview"], 1)
        self.quiet()
        self.todo("film slow")
        self.covers.move_sound("k1", 30)
        self.assertEqual(self.covers.view("k1")["state"], "making")
        self.until(lambda: self.covers.view("k1")["preview"] == 2 and self.covers.view("k1")["percent"] > 1)
        self.covers.move_sound("k1", -10)  # While it still makes the last one.
        self.state("ready")
        self.quiet()
        looks = [(ahead, plan) for do, ahead, plan, plans in self.runs("do", "ahead", "plan", "plans") if do == "look" and plans]
        self.assertEqual([round(ahead, 3) for ahead, _ in looks], [-2, -2.03, -2.02])
        self.assertEqual([plan for _, plan in looks], [None] * 3)  # What the phone shows has to be made again.
        self.assertEqual(self.runs("do").count("levels"), 1)  # The sound itself stays the same.
        self.assertEqual((self.covers.view("k1")["sound_ms"], self.about()["cover"]["sound_ms"]), (20, 20))
        self.covers.move_sound("k1", 9999)
        self.assertEqual(self.covers.shift, cover.FARTHEST)

    def test_another_style_is_shown_at_once_and_made_without_a_new_preview(self):
        self.add()
        self.assertEqual(self.state("ready")["style"], "studied")
        self.quiet()
        for style, mix, plan in (("downbeats", 4, "b"), ("normal", 0, "n")):
            self.todo("film wait")
            self.covers.choose("k1", style, mix)
            view = self.covers.view("k1")
            self.assertEqual((view["preview"], view["style"], view["mix"]), (1, style, mix))
            self.assertEqual(self.covers.done, {})  # The phone it is posted from must not get the old one.
            self.state("ready")
            self.assertEqual((self.about()["cover"]["plan"]["name"], self.result()[0]), (plan, plan))
        self.covers.choose("k1", "normal", 0)  # Nothing new.
        self.assertEqual(self.covers.view("k1")["state"], "ready")
        self.todo("film slow")
        self.covers.choose("k1", "downbeats", 5)
        self.until(lambda: "%" in self.covers.view("k1")["text"])
        self.covers.choose("k1", "studied", 5)  # While it still makes the last one.
        self.state("ready")
        self.assertEqual([plan["name"] for do, plan in self.runs("do", "plan") if do == "film"], ["s", "b", "n", "c", "s"])
        self.assertEqual([do for do, plans in self.runs("do", "plans") if plans and do == "look"], ["look"])
        self.add("k2")
        self.assertEqual(self.state("ready", "k2")["style"], "studied")  # The next takes get the same style.

    def test_what_the_file_already_is_needs_no_work(self):
        self.add()
        self.state("ready")
        self.quiet()
        self.todo("film slow")
        self.covers.choose("k1", "normal", 0)
        self.until(lambda: self.covers.view("k1")["percent"] > 1)
        self.covers.choose("k1", "studied", 7)  # Back to the edit that is there already.
        self.assertEqual((self.covers.view("k1")["state"], list(self.covers.done)), ("ready", ["k1"]))
        self.quiet()
        self.assertEqual((self.runs("do").count("film"), self.result()[0]), (2, "s"))

    def test_what_the_player_should_look_at(self):
        for n, (more, words) in enumerate((
                ({"unsure": .04}, "Check sync. Sound and picture may be 41 ms apart."),
                ({"steady": False}, "Check sync. The clock of the PC was changed during the take."),
                ({"pause": 2.24}, "Check the picture. It stands still for 2.2 seconds."),
                ({"frames": 540, "missing": 60}, "Check the picture. 10 % of its pictures are missing."),
                ({"frames": 595, "missing": 5, "sharp": .5}, "Video ready"),
                ({"frames": 600, "sharp": .3}, "Check the picture. The connection was slow, so it may be less sharp."))):
            self.add(f"k{n}", **more)
            self.assertEqual(self.state("ready", f"k{n}")["text"], words)
        self.add("k9", began=None)
        self.assertEqual(self.covers.view("k9")["text"], cover.WHY["clock"])
        self.quiet()
        self.assertNotIn("k9.mp4", self.runs("video"))

    def test_both_sounds_of_a_take_can_be_watched(self):
        self.add()
        self.state("ready")
        self.quiet()
        view = self.covers.view("k1")
        self.assertEqual((view["sound"], view["sounds"], view["preview"]), ("master", ["master", "raw"], 1))
        files = [self.covers.file("k1", "preview", sound).read_text() for sound in ("master", "raw", "")]
        self.assertEqual(files, ["master of master of sound of k1", "raw of sound of k1", "raw of sound of k1"])
        self.assertIsNone(self.covers.file("k1", "preview", "other"))
        self.assertEqual(self.result(), ["s", "master of sound of k1"])
        self.assertEqual((self.videos / "k1.wav").read_text(), "sound of k1")

    def test_another_sound_is_only_written_anew_and_the_next_videos_get_it_too(self):
        self.add()
        self.state("ready")
        self.quiet()
        before = len(self.runs())
        self.todo("sound wait")
        self.covers.choose_sound("k1", "raw")
        view = self.covers.view("k1")
        self.assertEqual((view["state"], view["step"], view["sound"], view["preview"], self.covers.done), ("making", "export", "raw", 1, {}))
        self.state("ready")
        self.assertEqual((self.runs("do")[before:], self.result()), (["sound"], ["s", "sound of k1"]))
        self.covers.choose_sound("k1", "raw")
        self.assertEqual(self.covers.view("k1")["state"], "ready")  # It has that already.
        self.stop(self.covers)
        self.covers = self.made()  # After a restart.
        self.add("k2")
        self.state("ready", "k2")
        self.quiet()
        self.assertEqual((self.result("k2"), self.covers.view("k2")["sounds"]), (["s", "sound of k2"], ["master", "raw"]))

    def test_a_sound_that_is_chosen_while_the_pictures_are_made_costs_none_of_them(self):
        offered = []
        self.covers.changed = lambda: offered.extend(one.made["sound"] for one in list(self.covers.done.values()))
        self.todo("film wait")
        self.add()
        self.until(lambda: "film" in self.runs("do"))
        self.covers.choose_sound("k1", "raw")
        self.state("ready")
        self.assertEqual([do for do in self.runs("do") if do in ("film", "sound")], ["film", "sound"])
        self.assertEqual((self.result(), set(offered)), (["s", "sound of k1"], {"raw"}))

    def test_a_video_gets_lives_own_sound_if_the_better_one_does_not_work(self):
        self.todo("levels crash", "levels crash")
        self.add()
        view = self.state("ready")
        self.assertEqual((view["sound"], view["sounds"], self.result()), ("raw", ["raw"], ["s", "sound of k1"]))
        self.assertIn(("levels", "failed"), [(more.get("piece"), more.get("why")) for _, more in self.events])

    def test_every_film_has_one_job_that_tells_how_far_it_is(self):
        store, seen = jobs.JobStore(), []
        self.covers.jobs = store
        self.covers.changed = lambda: seen.append(store.last("render", "k1"))
        self.todo("levels wait")
        self.add(title="Blue Moon")
        view = self.state("ready")
        self.quiet()
        job = store.last("render", "k1")
        self.assertEqual([job[name] for name in ("id", "state", "percent", "title")], [view["job"], "done", 100, "Blue Moon"])
        self.assertEqual(list(dict.fromkeys(one["stage"] for one in seen)), ["audio", "levels", "frame", "export"])
        self.assertEqual({one["percent"] for one in seen if one["stage"] == "levels"}, {0, 50})
        self.assertEqual(len(store.jobs), 1)
        self.playing = True
        self.covers.choose("k1", "normal", 0)  # Another video is another job.
        self.until(lambda: store.last("render", "k1")["state"] == "waiting")
        self.assertNotEqual(store.last("render", "k1")["id"], job["id"])
        self.assertTrue(self.covers.forget("k1"))
        self.assertEqual(store.last("render", "k1")["state"], "cancelled")
        self.playing = False
        self.todo("look silent")
        self.add("k2")
        self.state("failed", "k2")
        self.assertEqual([store.last("render", "k2")[name] for name in ("state", "code", "text")], ["failed", "silent", cover.WHY["silent"]])

    def test_the_percent_alone_never_goes_to_the_disk(self):
        store = self.covers.jobs = jobs.JobStore()
        self.todo("film slow")
        with patch.object(store, "_changed", wraps=store._changed) as saved:
            self.add()
            self.until(lambda: "film" in self.runs("do") and store.last("render", "k1")["percent"] > 19)
        self.assertLess(saved.call_count, 9)

    def test_a_wish_tells_how_far_the_sound_is_that_was_begun_for_a_preview(self):
        video, facts = self.film(take=3, cover={"file": "k1 cover.mp4", "sound_ms": 0, "check": "", "plan": None})
        (self.videos / "k1 cover.mp4").write_text(json.dumps(["x", "sound of k1"]))
        self.todo("levels slow")
        self.covers.add("k1", video, facts)
        self.until(lambda: "levels" in self.runs("do"))
        self.assertEqual([self.covers.view("k1")[name] for name in ("state", "step", "percent")], ["ready", "", 0])
        self.covers.choose("k1", "normal", 0)
        self.assertEqual([self.covers.view("k1")[name] for name in ("state", "step")], ["making", "levels"])
        self.until(lambda: self.covers.view("k1")["percent"] > 1)

    def test_a_take_can_be_watched_at_once_while_live_records(self):
        self.recording = True
        self.todo("look wait")
        self.add()
        self.until(lambda: self.covers.view("k1")["preview"])
        self.until(lambda: self.events)
        time.sleep(.3)
        self.assertEqual(self.runs("do", "gentle"), [("look", True)])
        view = self.covers.view("k1")
        self.assertEqual((view["state"], view["text"], view["sounds"]), ("wait", "The video goes on after this take", ["raw"]))
        self.recording = False
        self.state("ready")

    def test_the_first_look_is_left_to_the_thread_that_live_never_stops(self):
        with patch.object(self.covers, "_look"):  # It is late.
            self.add()
            time.sleep(.3)
            self.assertEqual((self.runs(), self.covers.view("k1")["step"]), ([], "audio"))

    def test_long_work_is_done_one_after_the_other(self):
        self.todo("levels wait")
        for key in ("k1", "k2", "k3"):
            self.add(key)
        self.until(lambda: len(self.covers.done) == 3, 30)
        self.assertEqual((self.folder / "spans.txt").read_text(), "()" * 6)
        self.assertEqual([video for do, video in self.runs("do", "video") if do == "film"][-1], "k1.mp4")  # The newest take comes first.

    def test_a_take_that_is_opened_while_it_is_looked_at_is_not_looked_at_twice(self):
        self.todo("look wait")
        self.add(first=False)
        self.until(self.runs)
        self.add()
        time.sleep(.3)
        self.assertEqual(self.runs("do"), ["look"])
        self.state("ready")
        self.until(lambda: self.covers.view("k1")["sounds"] == ["master", "raw"])

    def test_only_the_take_that_the_player_waits_for_gets_previews(self):
        self.playing = True
        self.add("k1")
        self.until(lambda: self.covers.view("k1")["preview"])
        self.add("k2")
        self.until(lambda: self.covers.view("k2")["preview"])
        self.assertEqual((self.covers.view("k1")["preview"], [file.name for file in self.folder.glob("*.mp4")]), (0, ["k2.preview.mp4"]))
        self.playing = False
        self.until(lambda: len(self.covers.done) == 2)
        self.quiet()
        self.assertEqual(sorted(file.name for file in self.folder.glob("*.mp4")), ["k2.master.preview.mp4", "k2.preview.mp4"])
        self.add("k1")  # Opened again. The finished video is there meanwhile.
        self.assertEqual(self.covers.view("k1")["state"], "ready")
        self.assertIsNotNone(self.covers.file("k1", "video"))
        self.until(lambda: self.covers.view("k1")["sounds"] == ["master", "raw"])
        self.assertEqual(self.runs("do").count("film"), 2)

    def test_a_preview_that_does_not_work_does_not_harm_the_video(self):
        self.add()
        self.state("ready")
        self.quiet()
        self.stop(self.covers)
        self.covers = self.made()
        self.todo("look crash", "look crash")
        self.covers.add("k1", self.videos / "k1.mp4", self.about())
        self.quiet()
        view = self.covers.view("k1")
        self.assertEqual((view["state"], view["text"], view["preview"]), ("ready", "Video ready", 0))
        self.assertEqual(self.result(), ["s", "master of sound of k1"])

    def test_files_that_somebody_deleted_are_made_again_when_they_are_needed(self):
        self.add()
        self.state("ready")
        self.quiet()
        (self.videos / "k1 master.wav").unlink()
        self.covers.choose("k1", "normal", 0)
        self.state("ready")
        self.assertEqual(self.result(), ["n", "master of sound of k1"])
        self.quiet()
        (self.videos / "k1 cover.mp4").unlink()
        self.covers.choose_sound("k1", "raw")
        self.state("ready")
        self.assertEqual(self.result(), ["n", "sound of k1"])

    def test_a_sound_that_somebody_deleted_costs_no_pictures(self):
        self.add()
        self.state("ready")
        self.quiet()
        (self.videos / "k1 master.wav").unlink()
        self.covers.choose_sound("k1", "raw")
        self.state("ready")
        self.covers.choose_sound("k1", "master")
        self.state("ready")
        self.assertEqual((self.result(), self.runs("do").count("film"), self.runs("do").count("levels")), (["s", "master of sound of k1"], 1, 2))

    def test_a_video_that_somebody_deletes_during_a_look_is_made_again(self):
        self.add()
        self.state("ready")
        self.quiet()
        self.stop(self.covers)
        self.covers = self.made()
        self.todo("look crash", "look hang")
        with patch.object(cover, "SILENT", .5):
            self.covers.add("k1", self.videos / "k1.mp4", self.about())
            self.until(lambda: self.runs("do").count("look") == 4)
            (self.videos / "k1 cover.mp4").unlink()
            self.until(lambda: self.runs("do").count("film") == 2)
        self.state("ready")
        self.assertEqual(self.result(), ["s", "master of sound of k1"])

    def test_what_is_in_the_file_counts_and_not_what_was_said_about_it(self):
        self.add()
        self.state("ready")
        self.quiet()
        self.todo("film quiet")  # The new file is there, but the process died before it could say so.
        self.covers.choose("k1", "normal", 0)
        self.until(lambda: self.result()[0] == "n")
        self.covers.choose("k1", "studied", 0)
        self.state("ready")
        self.quiet()
        self.assertEqual((self.result()[0], self.about()["cover"]["plan"]["name"]), ("s", "s"))

    def parts(self, key="k1", *lost):
        """The single sounds of a take, as cover.copy_parts() leaves them."""
        rows = [{"kind": "played", "file": f"{key}.00ff0{n}.stem{n}.wav", "at": 0, "gain": 1.0} for n in range(3)]
        for n, row in enumerate(rows):
            if n not in lost:
                (self.folder / row["file"]).write_text("part")
        return {"stems": rows}

    def test_single_sounds_are_used_once_and_only_all_of_them(self):
        for key, lost, used in (("k1", (), 3), ("k2", (1,), 0)):
            self.add(key, sound=self.parts(key, *lost))
            self.state("ready", key)
            self.quiet()
            self.assertEqual([len(stems) for do, stems in self.runs("do", "stems") if do == "levels"][-1], used)
            self.assertEqual((list(self.folder.glob("*.stem*")), self.about(key)["sound"]["stems"]), ([], []))

    # --- Live plays the take once more ---

    def again(self, key="k1", **more):
        file = self.videos / f"{key}.again-{secrets.token_hex(3)}.wav"  # The last one may still be on its way out.
        file.write_text("new sound")
        self.covers.hear_again(key, file, {"began": 101.5, "rate": 1.0, "unsure": .001, "seconds": 30.0, **more})

    def again_and(self, then):
        """Live has played the take once more, and in the very moment in which that sound takes its place the player does something."""
        self.add()
        self.state("ready")
        self.quiet()
        swap = self.covers._swap
        with patch.object(self.covers, "_swap", lambda work: (swap(work), then())):
            self.again()
            self.quiet()

    def test_a_sound_that_is_moved_while_a_new_one_takes_its_place_is_looked_at_once_more(self):
        self.again_and(lambda: self.covers.move_sound("k1", 30))
        ahead = [ahead for do, ahead, plans in self.runs("do", "ahead", "plans") if do == "look" and plans]
        self.assertEqual(len(ahead), 3)
        self.assertAlmostEqual(ahead[2], ahead[1] - .03)

    def test_a_take_that_is_left_while_a_new_sound_takes_its_place_keeps_its_pictures(self):
        self.again_and(lambda: self.add("k2"))
        self.assertEqual([video for do, video in self.runs("do", "video") if do == "film"], ["k1.mp4", "k2.mp4"])
        self.assertEqual(self.result(), ["s", "master of new sound"])

    def test_a_new_sound_that_comes_when_a_look_has_just_ended_is_looked_at_before_it_counts(self):
        have, came = self.covers._have, []

        def late(work):
            if not came:
                came.append(work.do)
                self.again()
            have(work)

        self.todo("look well", "look silent")
        with patch.object(self.covers, "_have", late):
            self.add()
            self.quiet()
        self.assertIn("The video keeps the sound it had.", self.covers.view("k1")["text"])
        self.assertEqual((came, self.result()), (["look"], ["s", "master of sound of k1"]))

    def test_a_new_sound_of_a_take_leaves_the_pictures_as_they_are(self):
        self.add()
        self.state("ready")
        self.quiet()
        before = len(self.runs())
        self.todo("look wait")
        self.again()
        self.assertEqual(self.covers.view("k1")["text"], "Capturing the sound")
        self.state("ready")
        self.quiet()
        self.assertEqual(sorted(self.runs("do")[before:]), ["levels", "look", "look", "sound"])
        self.assertEqual(self.result(), ["s", "master of new sound"])
        self.assertEqual({(plan["start"], plan["end"]) for do, plan in self.runs("do", "plan")[before:] if plan}, {(3.5, 18.5)})
        self.assertEqual(self.covers.known["k1"].plan()["start"], 3.5)  # The phone shows the same moves, too.
        self.assertEqual([(self.videos / name).read_text() for name in ("k1.wav", "k1 master.wav", "Deleted takes/k1 before.wav")],
                         ["new sound", "master of new sound", "sound of k1"])
        about = self.about()
        self.assertEqual((about["sound"]["file"], about["sound"]["capture"], about["cover"]["capture"]), ("k1.wav", 2, 2))
        self.covers.choose_sound("k1", "raw")
        self.state("ready")
        self.assertEqual(self.result(), ["s", "new sound"])
        self.again()
        self.state("ready")
        self.assertEqual(len(list((self.videos / "Deleted takes").iterdir())), 2)  # Each of the old ones.

    def test_nobody_hears_the_better_sound_of_the_old_capture_with_the_new_one(self):
        self.add()
        self.state("ready")
        self.quiet()
        self.todo("levels hang")
        self.again()
        self.until(lambda: self.covers.view("k1")["sounds"] == ["raw"])
        self.assertEqual((self.folder / "k1.master.preview.mp4").read_text(), "master of master of sound of k1")
        self.assertIsNone(self.covers.file("k1", "preview", "master"))
        self.assertEqual(self.covers.file("k1", "preview", "raw").read_text(), "raw of new sound")

    def test_a_new_sound_that_is_no_good_changes_nothing(self):
        self.add()
        self.state("ready")
        self.quiet()
        for why, words in (("silent", "Live recorded only silence."), ("space", "The disk of the PC is full.")):
            self.todo("look " + why)
            self.again()
            view = self.state("ready")
            self.assertEqual((view["text"], view["preview"]), ("The video keeps the sound it had. " + words, 1))
        self.quiet()
        self.assertEqual((self.result(), (self.videos / "k1.wav").read_text()), (["s", "master of sound of k1"], "sound of k1"))
        self.until(lambda: not list(self.videos.glob("*again*")))
        self.assertFalse((self.videos / "Deleted takes").exists())

    def test_a_new_sound_that_cannot_take_its_place_leaves_the_old_one_there(self):
        self.add()
        self.state("ready")
        self.quiet()

        def busy(source, target, move=cover.move):
            if ".again-" in source.name:
                raise PermissionError
            return move(source, target)

        with patch.object(cover, "move", busy):
            self.again()
            self.assertIn("The video keeps the sound it had.", self.state("ready")["text"])
            self.quiet()
        self.assertEqual((self.result(), (self.videos / "k1.wav").read_text()), (["s", "master of sound of k1"], "sound of k1"))
        self.assertEqual(list((self.videos / "Deleted takes").iterdir()), [])

    def test_a_new_sound_that_breaks_after_its_preview_leaves_nothing_of_itself(self):
        self.add()
        self.state("ready")
        self.quiet()
        before, plan = len(self.runs()), self.covers.known["k1"].plan()
        self.todo("look quiet", "look quiet")
        self.again()
        self.until(lambda: "keeps the sound it had" in self.covers.view("k1")["text"])
        self.quiet()
        self.assertEqual((self.runs("do")[before:], self.covers.known["k1"].plan()), (["look"] * 3, plan))  # The last one is for the preview.
        self.assertEqual(self.covers.file("k1", "preview", "raw").read_text(), "raw of sound of k1")

    def test_a_new_sound_needs_no_part_of_the_old_one(self):
        self.todo("levels hang")
        self.add(sound=self.parts())
        self.until(lambda: "levels" in self.runs("do"))
        self.again()
        self.state("ready")
        self.quiet()
        self.assertEqual((list(self.folder.glob("*.stem*")), self.result()), ([], ["s", "master of new sound"]))

    def test_a_sound_that_is_not_wanted_any_more_goes_away_while_it_is_looked_at(self):
        self.add()
        self.state("ready")
        self.quiet()
        for last in (False, True):
            self.todo("look hang")
            before = len(self.runs())
            self.again()
            self.until(lambda: len(self.runs()) > before)
            if last:  # The take is deleted.
                self.assertFalse(self.covers.forget("k1"))
                self.until(lambda: self.covers.forget("k1"))
            else:  # Live has played it once more.
                self.again()
                self.state("ready")
                self.quiet()
                self.assertEqual((self.about()["sound"]["capture"], self.result()), (2, ["s", "master of new sound"]))
            self.until(lambda: not list(self.videos.glob("*again*")))
        self.assertEqual([file.read_text() for file in (self.videos / "Deleted takes").iterdir()], ["sound of k1"])

    def test_only_a_new_sound_helps_a_video_whose_times_are_unknown(self):
        self.add(sound={"began": None})
        self.covers.choose("k1", "normal", 0)
        self.covers.choose_sound("k1", "raw")
        self.covers.move_sound("k1", 5)
        for no_good in (False, True):
            if no_good:
                self.todo("look silent")
                self.again()
                self.until(self.runs)
                self.quiet()
            view = self.covers.view("k1")
            self.assertEqual((view["state"], view["text"], len(self.runs()), self.covers.busy()), ("failed", cover.WHY["clock"], no_good, False))
        self.again()
        self.state("ready")
        self.assertEqual(self.result(), ["n", "new sound"])

    def test_a_new_sound_without_the_end_of_the_take_gets_other_pictures(self):
        self.add()
        self.state("ready")
        self.quiet()
        before = len(self.runs())
        self.again(seconds=17.0)
        self.state("ready")
        self.assertIn("film", self.runs("do")[before:])
        self.assertEqual(self.runs()[before]["plan"], None)
        self.assertEqual(self.result(), ["s", "master of new sound"])

    def test_what_was_made_for_the_first_sound_does_not_count_for_the_second(self):
        self.todo("levels wait")
        self.add()
        self.until(lambda: "levels" in self.runs("do"))
        with patch.object(self.covers, "_kill"):  # It is done just before anybody can stop it.
            self.again()
            self.until(lambda: self.runs("do").count("levels") == 2)
        self.state("ready")
        self.assertEqual(self.result(), ["s", "master of new sound"])

    def test_a_restart_does_not_put_a_new_sound_to_pictures_that_do_not_fit(self):
        self.add()
        self.state("ready")
        self.quiet()
        self.todo("levels hang")
        self.again(seconds=17.0)
        self.until(lambda: self.runs("do", "raw")[-1] == ("levels", "new sound"))
        before = len(self.runs())
        self.restart()
        self.until(lambda: self.covers.done)
        self.assertIn("film", self.runs("do")[before:])

    def test_a_new_sound_comes_while_the_first_video_is_made(self):
        self.todo("levels slow")
        self.add()
        self.until(lambda: self.covers.view("k1")["percent"] > 1)
        self.again()
        self.state("ready")
        self.assertEqual((self.result(), self.runs("do").count("film")), (["s", "master of new sound"], 1))

    # --- After a restart ---

    def restart(self, **more):
        self.stop(self.covers)
        self.covers = self.made()
        for name, value in more.items():
            setattr(self.covers, name, value)
        self.covers.keep_tidy(self.videos, list)
        return self.covers.catch_up(self.videos)

    def test_a_restart_goes_on_where_it_stopped(self):
        self.python = None
        self.add()
        self.add("k2")
        (self.folder / "0123456789abcdef.preview.mp4").write_text("old")
        self.stop(self.covers)
        self.python = [sys.executable]
        self.restart()
        self.until(lambda: len(list(self.videos.glob("* cover.mp4"))) == 2 and not self.covers.busy())
        self.assertEqual(list(self.folder.glob("*.preview.mp4")), [])
        self.assertEqual(self.runs("do").count("film"), 2)
        self.covers.catch_up(self.videos)
        self.restart()
        self.quiet()
        self.assertEqual(self.runs("do").count("film"), 2)

    def test_a_video_from_long_ago_is_not_begun_by_itself(self):
        for key, days in (("k1", 8), ("k2", 6)):
            video, _ = self.film(key)
            os.utime(video, (time.time() - days * 86400,) * 2)
        self.restart()
        self.quiet()
        self.assertEqual([file.name for file in self.videos.glob("* cover.mp4")], ["k2 cover.mp4"])

    def test_a_job_goes_on_after_a_restart_as_a_new_one(self):
        first = jobs.JobStore(self.folder / "jobs.db")
        first.open()
        self.covers.jobs = first
        self.todo("film hang")
        self.add("0123456789abcdef")
        self.until(lambda: "film" in self.runs("do"))
        old = first.last("render", "0123456789abcdef")
        self.stop(self.covers)
        first.close()
        second = jobs.JobStore(self.folder / "jobs.db")
        second.open()
        self.addCleanup(second.close)
        self.assertEqual(second.get(old["id"])["state"], "expired")
        self.restart(jobs=second)
        self.until(lambda: self.covers.done)
        self.assertEqual(list(self.covers.done), ["0123456789abcdef"])  # The page of the player knows it by this key.
        new = second.last("render", "0123456789abcdef")
        self.assertEqual((new["state"], new["id"] != old["id"]), ("done", True))
        self.assertEqual(self.runs("do").count("levels"), 1)  # What was finished stays.

    def test_a_wish_outlives_a_restart(self):
        self.add()
        self.state("ready")
        self.quiet()
        self.playing = True
        self.covers.choose("k1", "normal", 3)
        self.covers.choose_sound("k1", "raw")
        self.stop(self.covers)
        self.playing = False
        self.restart()
        self.until(lambda: self.result() == ["n", "sound of k1"])
        self.assertEqual(self.covers.style, "studied")  # That one is kept by camera.py.

    def test_a_deleted_video_does_not_come_back(self):
        self.add()
        self.state("ready")
        self.quiet()
        (self.videos / "k1 cover.mp4").unlink()
        self.restart()
        self.assertEqual((self.covers.known, self.covers.busy()), ({}, False))

    def test_a_video_from_an_older_version_is_ready_and_has_lives_own_sound(self):
        video, facts = self.film(take=3, cover={"file": "k1 cover.mp4", "sound_ms": 40, "check": "", "plan": None})
        (self.videos / "k1 cover.mp4").write_text(json.dumps(["x", "sound of k1"]))
        self.assertEqual(self.restart()[1], 0)  # Nobody waits for it any more.
        self.covers.add("k1", video, facts)
        view = self.covers.view("k1")
        self.assertEqual((view["state"], view["sound"], view["sound_ms"], view["seen"]), ("ready", "raw", 40, True))
        self.until(lambda: self.covers.view("k1")["sounds"] == ["master", "raw"])
        self.assertEqual((self.result(), self.runs("do").count("film")), (["x", "sound of k1"], 0))
        self.covers.choose_sound("k1", "master")
        self.state("ready")
        self.assertEqual(self.result(), ["x", "master of sound of k1"])

    def test_the_newest_take_is_named_until_its_video_was_seen(self):
        self.add("k1", take=7, rolled=time.time() - 60)
        self.add("k2", take=8, rolled=time.time())
        self.until(lambda: len(self.covers.done) == 2)
        self.assertEqual(self.restart()[1], 8)
        self.covers.add("k2", self.videos / "k2.mp4", self.about("k2"))
        self.covers.was_seen("k2")
        self.assertTrue(self.covers.view("k2")["seen"])
        self.assertEqual(self.restart()[1], 0)
        self.covers.add("k2", self.videos / "k2.mp4", self.about("k2"))
        self.todo("film wait")
        self.covers.choose("k2", "normal", 0)  # A new video wants to be seen again.
        self.assertFalse(self.covers.view("k2")["seen"])
        self.covers.was_seen("k2")
        self.assertFalse(self.covers.view("k2")["seen"])  # Not before it is finished.

    # --- Cleaning up ---

    def test_only_what_is_left_of_our_own_work_is_deleted(self):
        gone, alive, now = "0123456789abcdef", "fedcba9876543210", time.time()
        scratch, day = self.folder / "scratch", 86400
        scratch.mkdir()
        ours = [
            (self.folder, gone + ".preview.mp4", 0), (self.folder, gone + ".master.preview.mp4", 0), (self.folder, gone + ".filter", 0),
            (self.folder, gone + ".mix", 0), (self.folder, gone + ".voice", 0), (self.folder, gone + ".00ff00.stem3.wav", 8),
            (self.folder, "test.mp4", 0), (self.folder, "test.part", 0), (self.folder, "stagerig-notes-x1.json", 2), (scratch, "tmp1", 2),
            (self.videos, gone + ".cover", 0), (self.videos, gone + ".levels", 0), (self.videos, gone + ".again-00ff00.wav", 0),
            (self.videos, gone + ".wav", 2), (self.videos, ".0123456789ab.part", 2), (self.folder, ".0123456789ab.part", 2)]
        players = [
            (self.folder, "camera.json", 90), (self.folder, "cover.json", 90), (self.folder, "certificate.pem", 90), (self.folder, "jobs.db", 90),
            (self.folder, gone + ".00ff00.stem4.wav", 2), (self.folder, alive + ".preview.mp4", 0), (self.folder, "stagerig-notes-x2.json", 0),
            (scratch, "tmp2", 0),
            *((self.videos, "2026-12-24 20-15 Song" + end, 90) for end in (".mp4", ".wav", ".json", " cover.mp4", " master.wav")),
            (self.videos, "My song.cover", 90), (self.videos, "deadbeef.wav", 90), (self.videos, gone + " mix.wav", 90), (self.videos, gone + ".mp4", 90),
            (self.videos, gone + ".part", 90), (self.videos, gone + ".part.json", 90),  # Its phone may still have the rest.
            (self.videos, ".fedcba987654.part", 0),  # Somebody may be writing it at this moment.
            (self.videos, gone[::-1] + ".wav", 0), (self.videos, alive + ".wav", 5), (self.videos, alive + ".cover", 0)]
        for folder, name, days in ours + players:
            (folder / name).write_bytes(b"x" * 100_000)
            os.utime(folder / name, (now - days * day - 60,) * 2)
        away = self.videos / "Deleted takes"
        away.mkdir()
        (away / (gone + ".cover")).write_text("x")
        self.assertEqual(self.covers.tidy(self.videos, [alive], start=True), len(ours))
        left = {folder / name for folder, name, _ in ours + players if (folder / name).exists()}
        self.assertEqual({file.name for file in left}, {name for _, name, _ in players})
        self.assertTrue((away / (gone + ".cover")).exists())
        self.assertEqual(self.events, [("cover-tidy", {"files": 16, "mb": 1.6})])
        (self.folder / "test.mp4").write_text("x")  # By now somebody can look at it in the window.
        self.assertEqual((self.covers.tidy(self.videos, [alive]), len(self.events)), (0, 1))

    def test_it_is_cleaned_up_once_a_day_even_if_that_did_not_work_once(self):
        times, real = [], self.covers.tidy

        def tidy(*args, **more):
            times.append(1)
            if len(times) == 2:
                raise RuntimeError
            return real(*args, **more)

        with patch.object(cover, "DAY", .05), patch.object(self.covers, "tidy", tidy):
            self.covers.keep_tidy(self.videos, list)
            (self.videos / "0123456789abcdef.cover").write_text("x")
            self.until(lambda: len(self.events) > 1)
        self.assertEqual([more.get("error") or more["files"] for _, more in self.events], ["RuntimeError", 1])
        self.assertEqual(list(self.videos.iterdir()), [])

    def test_the_package_for_the_sound_comes_by_itself_and_nobody_waits_for_it(self):
        wheel, online = packed(pedalboard__code="x = 1"), threading.Event()
        package = item("https://a.test/pedalboard-0.9-cp314.whl", wheel)
        net, self.covers.tools = Net({package[0]: wheel}), studio.Studio(self.folder / "app", self.folder / "Music")
        self.addCleanup(self.covers.tools.close)
        self.addCleanup(online.set)
        self.covers.tools.tools.mkdir(parents=True)
        with patch.object(studio, "PEDALS", package), patch.object(studio_device, "free", return_value=10 ** 12), \
                patch.object(studio.urllib.request, "urlopen", lambda *args, **more: online.wait(10) and net(*args, **more)):
            with patch.object(self.covers.tools, "get", side_effect=studio_device.Trouble("offline")):
                self.add()
                self.state("ready")
                self.until(lambda: ("cover-pedals", {"level": "warn", "error": "Trouble", "reason": "offline"}) in self.events)
            for key in ("k2", "k3"):
                self.add(key)
                self.state("ready", key)
            online.set()
            self.until(lambda: self.covers.tools.has("pedalboard"))
            self.add("k4")
            self.state("ready", "k4")
            place = self.covers.tools.place("pedalboard")
        self.assertEqual(len(net.asked), 1)
        self.assertEqual([pedals for do, pedals in self.runs("do", "pedals") if do == "levels"], ["", "", "", str(place)])

    def test_a_package_that_breaks_the_first_try_has_no_part_in_the_second(self):
        self.covers.tools = studio.Studio(self.folder / "app", self.folder / "Music")
        self.addCleanup(self.covers.tools.close)
        place = self.covers.tools.place("pedalboard")
        place.mkdir(parents=True)
        self.todo("levels crash")
        self.add()
        self.assertEqual(self.state("ready")["sound"], "master")
        self.assertEqual([pedals for do, pedals in self.runs("do", "pedals") if do == "levels"], [str(place), ""])


class TakeTests(Desk):
    """The road of a take through camera.py. The phone and the report of Live are played by the test."""

    def made(self):
        self.camera = camera.Camera(self.folder, [self.videos], studio=lambda: self.python, recording=lambda: self.recording,
                                    playing=lambda: self.playing, log=lambda event, **more: self.events.append((event, more)))
        self.camera.open()
        self.had = threading.Event()  # Live was told that it can take its tracks away.
        self.addCleanup(self.stop, self.camera.covers)
        return self.camera.covers

    def restart(self):
        self.stop(self.covers)
        self.covers = self.made()

    def roll(self, number=1):
        """A film whose first picture is there, and whose take is over."""
        key = self.camera.roll("Blue Moon")
        self.camera.belongs(key, number)
        self.camera.talk({"page": "a", "phone": "b", "state": "ready", "rolling": key})
        self.camera.cut(key)
        self.camera.wants_sound(key)
        self.rolled = time.perf_counter()
        return key

    def send(self, key):
        self.camera.piece(key, 0, b"video", 20)
        self.camera.done({"key": key, "size": 5, "seconds": 20, "frames": 600, "began": 5000, "clock": [[5000, self.rolled, 2]]})

    def hear(self, key, words="the sound", stems=(), **more):
        """Live says where the sound of a take is. It began with the first picture."""
        def recorded(name, words):
            file = self.folder.parent / f"{name}.wav"
            file.write_text(words)
            return {"file": str(file), "rate": 48000.0, "length": 48000 * 30, "start": 0.0, "end": 60.0, "marker": 0.0, "warped": True,
                    "warps": [[0, 0], [2, 1]], "cut": False}
        report = {**recorded("Take", words), "tempo": 120, "times": [[2.0 * n, self.rolled + n] for n in range(10)], **more}
        if stems:
            report["stems"] = [{**recorded(name, name), "kind": kind, "name": name, "gain": gain} for kind, name, gain in stems]
        self.had.clear()
        self.camera.take_sound(key, report, 0, self.had.set)

    def take(self, number=1, **more):
        key = self.roll(number)
        self.send(key)
        self.hear(key, **more)
        self.state("ready", key)
        self.quiet()
        return key

    def names(self, folder=None):
        return sorted(file.name.split(" ", 2)[-1] for file in (folder or self.videos).glob("*.*"))

    def text(self, key, end):
        return self.covers.known[key].video.with_suffix("").with_name(self.covers.known[key].video.stem + end).read_text()

    PARTS = ("backing", "Song", 1.0), ("played", "Keys", .8), ("return", "Reverb", 1.0)

    def test_the_single_sounds_are_copied_when_live_stands_still(self):
        self.playing = True
        key = self.roll()
        self.send(key)
        self.hear(key, stems=self.PARTS)
        self.until(lambda: (self.covers.view(key) or {}).get("preview"))  # That doesn't wait for them.
        time.sleep(.2)
        self.assertEqual((self.runs("do", "gentle"), self.had.is_set(), list(self.folder.glob("*.stem*"))), ([("look", True)], False, []))
        self.playing = False
        self.state("ready", key)
        self.assertTrue(self.had.is_set())
        (stems,) = [stems for do, stems in self.runs("do", "stems") if do == "levels"]
        self.assertEqual([(part["kind"], part["gain"], part["at"]) for part in stems], [("backing", 1.0, 0), ("played", .8, 0), ("return", 1.0, 0)])
        self.until(lambda: not list(self.folder.glob("*.stem*")))  # Nobody needs them after that.

    def test_the_levels_wait_until_the_single_sounds_are_copied(self):
        copied, copy = threading.Event(), cover.copy_parts
        self.addCleanup(copied.set)
        with patch.object(cover, "copy_parts", lambda *args: copied.wait(20) and copy(*args)):
            key = self.roll()
            self.send(key)
            self.hear(key, stems=self.PARTS)
            self.until(lambda: (self.covers.view(key) or {}).get("preview"))
            time.sleep(.3)
            self.assertEqual(self.runs("do"), ["look"])
            copied.set()
            self.state("ready", key)
        self.assertEqual([len(stems) for do, stems in self.runs("do", "stems") if do == "levels"], [3])

    def test_no_single_sound_is_copied_any_more_when_the_program_ends(self):
        self.playing = True
        key = self.roll()
        self.send(key)
        with patch.object(cover, "copy_parts", return_value=[]) as copy:
            self.hear(key, stems=self.PARTS)
            self.until(lambda: (self.covers.view(key) or {}).get("preview"))
            self.covers.close()
            self.assertTrue(self.had.wait(5))  # Live needs no track any more for them.
        copy.assert_not_called()

    def test_the_mix_as_it_is_has_to_do_if_one_of_its_parts_is_missing(self):
        odd = self.PARTS[0], ("played", "Keys", 1000)  # By then the first one is copied.
        for number, (spare, stems) in enumerate(((1 << 60, self.PARTS), (cover.SPARE, odd)), 1):
            key = self.roll(number)
            self.send(key)
            with patch.object(cover, "SPARE", spare):
                self.hear(key, stems=stems)
                self.state("ready", key)
            self.assertTrue(self.had.wait(5))
            self.assertEqual([stems for do, stems in self.runs("do", "stems") if do == "levels"], [[]] * number)
            self.assertEqual([event for event, _ in self.events].count("take-sound-parts"), number)
            self.assertEqual(list(self.folder.glob("*.stem*")), [])

    def test_a_track_whose_fader_is_down_costs_the_others_nothing(self):
        self.take(stems=(*self.PARTS, ("backing", "Guitar", 0)))
        self.assertEqual([[part["gain"] for part in stems] for do, stems in self.runs("do", "stems") if do == "levels"], [[1, .8, 1, 0]])

    def test_the_single_sounds_of_a_film_on_its_way_outlive_a_restart(self):
        key = self.roll()
        self.hear(key, stems=self.PARTS)
        self.assertTrue(self.had.wait(5))
        self.restart()
        self.camera.talk({"page": "a", "phone": "b", "state": "ready", "films": [key]})
        self.send(key)
        self.state("ready", key)
        self.assertEqual([[part["kind"] for part in stems] for do, stems in self.runs("do", "stems") if do == "levels"],
                         [["backing", "played", "return"]])

    def test_a_take_that_live_plays_once_more_gets_that_sound(self):
        key = self.take()
        self.hear(key, "a better one", stems=self.PARTS)
        self.assertTrue(self.had.wait(5))
        self.until(lambda: self.covers.known[key].capture == 2 and self.covers.done)
        self.assertEqual((self.text(key, ".wav"), json.loads(self.text(key, " cover.mp4"))), ("a better one", ["s", "master of a better one"]))
        self.assertEqual([file.read_text() for file in (self.videos / "Deleted takes").iterdir()], ["the sound"])
        self.assertEqual(self.runs("do").count("film"), 1)
        self.assertEqual([len(stems) for do, stems in self.runs("do", "stems") if do == "levels"], [0, 3])

    def test_a_second_sound_waits_for_a_film_that_is_still_on_its_way(self):
        key = self.roll()
        self.hear(key)
        self.assertTrue(self.had.wait(5))
        self.hear(key, "a better one")
        self.assertTrue(self.had.wait(5))
        self.send(key)
        self.until(lambda: self.covers.known[key].capture == 2 and self.covers.done)
        self.assertEqual(json.loads(self.text(key, " cover.mp4")), ["s", "master of a better one"])
        self.assertEqual([file.read_text() for file in (self.videos / "Deleted takes").iterdir()], ["the sound"])

    def test_a_second_sound_whose_place_is_unknown_is_not_used(self):
        key = self.take()
        self.hear(key, "a better one", times=[])
        self.assertTrue(self.had.wait(5))
        self.assertIn("The video keeps the sound it had.", self.camera.view()["cover"]["text"])
        self.assertEqual((self.names(), self.text(key, ".wav")), (
            ["Blue Moon cover.mp4", "Blue Moon master.wav", "Blue Moon.json", "Blue Moon.mp4", "Blue Moon.wav"], "the sound"))

    def test_a_second_sound_that_cannot_be_copied_changes_nothing(self):
        key = self.take()
        before = self.names(), self.text(key, ".json"), self.text(key, ".wav")
        with patch.object(cover, "copy_sound", side_effect=PermissionError), \
                patch.object(camera, "time", Mock(wraps=time, sleep=lambda seconds: None)):  # It tries for 7 seconds.
            self.hear(key, "a better one")
            self.until(lambda: "The new one is still in Live" in self.camera.view()["cover"]["text"])
        self.assertEqual((self.names(), self.text(key, ".json"), self.text(key, ".wav")), before)
        self.assertEqual((self.camera.view()["cover"]["state"], self.had.is_set()), ("ready", False))  # Live keeps its tracks.

    def test_a_take_that_the_player_has_left_also_gets_its_second_sound(self):
        key = self.take()
        self.take(2)
        self.assertNotIn(key, self.covers.known)
        self.hear(key, "a better one")
        self.until(lambda: [file for file in self.videos.glob("* cover.mp4") if "a better one" in file.read_text()])
        self.assertNotEqual(self.camera.last.key, key)

    def test_all_files_of_a_take_go_away_and_come_back_together(self):
        key = self.take()
        files = self.names()
        self.assertEqual(files, ["Blue Moon cover.mp4", "Blue Moon master.wav", "Blue Moon.json", "Blue Moon.mp4", "Blue Moon.wav"])
        self.todo("film hang")
        self.camera.choose_edit("normal", 0)
        self.until(lambda: self.runs("do").count("film") == 2)
        self.assertFalse(self.camera.put_away(1, True))  # The program that makes its video holds them.
        self.until(lambda: self.camera.put_away(1, True), 5)
        self.assertEqual((self.names(), self.names(self.videos / "Deleted takes")), ([], files))
        self.assertIsNone(self.camera.view()["cover"])
        self.assertTrue(self.camera.put_away(1, False))
        self.assertEqual((self.names(), self.names(self.videos / "Deleted takes")), (files, []))
        self.assertEqual(self.camera.show_take(1), key)
        self.state("ready", key)
        self.assertEqual(json.loads(self.text(key, " cover.mp4"))[0], "n")  # What was wanted before it went away.
        self.assertEqual(self.runs("do").count("levels"), 1)

    def test_the_last_video_is_there_after_a_restart_until_the_player_has_seen_it(self):
        key = self.take()
        self.restart()
        cover_ = self.camera.view()["cover"]
        self.assertEqual([cover_[name] for name in ("key", "state", "text", "seen")], [key, "ready", "Video ready", False])
        self.assertEqual(self.covers.file(key, "video").name[-19:], "Blue Moon cover.mp4")
        self.until(lambda: self.camera.view()["cover"]["sounds"] == ["master", "raw"])  # It can be watched again, too.
        self.covers.was_seen(key)
        self.restart()
        self.assertIsNone(self.camera.last)

    def test_a_video_that_was_being_made_goes_on_after_a_restart(self):
        self.todo("film hang")
        key = self.roll()
        self.send(key)
        self.hear(key)
        self.until(lambda: "film" in self.runs("do"))
        self.todo("film wait")
        self.restart()
        self.assertIn(self.camera.view()["cover"]["state"], ("wait", "making"))
        self.state("ready", key)
        self.until(lambda: self.names()[0] == "Blue Moon cover.mp4")  # Its note is written just now.
        self.assertEqual(self.runs("do").count("levels"), 1)

    def test_a_take_that_is_open_opens_again_without_the_disk(self):
        key = self.take()
        with patch.object(Path, "read_text", side_effect=AssertionError("The lock of the rig is held here.")):
            self.assertEqual(self.camera.show_take(1), key)

    def test_a_film_on_its_way_is_the_last_one_after_a_restart(self):
        self.take()
        key = self.roll(2)
        self.camera.piece(key, 0, b"vid", 12)
        self.restart()
        self.assertEqual((self.camera.last.key, self.camera.view()["take"]), (key, 2))

    def test_a_film_that_never_came_is_forgotten_after_a_day(self):
        with patch.object(camera.Film, "write"):
            old, young = self.roll(1), self.roll(2)
        for key in (old, young):
            self.hear(key)
            self.assertTrue(self.had.wait(5))
        self.stop(self.covers)
        note = self.videos / f"{old}.part.json"
        note.write_text(json.dumps({**json.loads(note.read_text()), "rolled": time.time() - 90000}))
        self.covers = self.made()
        self.assertEqual(list(self.camera.films), [young])
        self.assertEqual(sorted(file.name for file in self.videos.iterdir()), [f"{young}.part.json", f"{young}.wav"])

    def test_the_camera_phone_hears_which_step_is_on(self):
        self.todo("levels wait")
        key = self.roll()
        self.send(key)
        self.hear(key)
        seen = []
        self.until(lambda: seen.append(self.camera.finished()["making"]) or seen[-1] and seen[-1]["step"] == "levels")
        number = self.camera.number
        self.until(lambda: self.camera.finished()["making"]["step"] == "frame" or self.covers.done)
        self.assertGreater(self.camera.number, number)
        self.state("ready", key)
        self.assertEqual(set(seen[-1]), {"step", "percent"})
        self.assertIsNone(self.camera.finished()["making"])


class AskedTests(PageCase):
    """What the page of the player asks for and sends."""

    def setUp(self):
        super().setUp()
        folder = Path(self.folder)
        self.rig.camera = camera.Camera(folder / "camera", [folder / "videos"])
        self.rig.camera.open()
        self.covers = self.rig.camera.covers
        self.addCleanup(self.covers.close)
        self.made = cover.Cover("k1", folder / "videos" / "Song.mp4", {"unsure": 0, "sound": {"file": "Song.wav", "unsure": 0}})
        self.made.state, self.made.shown, self.made.sounds = "ready", {"plans": {"studied": [{}]}, "late": 0}, {"master", "raw"}
        self.covers.known["k1"], self.rig.camera.last = self.made, camera.Film("k1", folder / "videos" / "Song.mp4")
        for sound, end in cover.PREVIEWS.items():
            (folder / "camera" / ("k1" + end)).write_text(sound)

    def test_each_sound_has_its_own_preview(self):
        for asked, heard in (("?sound=master&n=2", b"master"), ("?sound=raw&n=2", b"raw"), ("?n=2", b"raw"), ("", b"raw")):
            response = self.request("GET", "/api/cover/k1/preview" + asked)
            self.assertEqual((response.status, response.read()), (200, heard), asked)
        for asked in ("?sound=loud", "?sound=../camera.json", "?sound=.."):
            self.assertEqual(self.request("GET", "/api/cover/k1/preview" + asked).status, 404, asked)

    def test_the_player_chooses_the_sound(self):
        with patch.object(self.covers, "_start"):
            for sound, now in (("raw", "raw"), ("loud", "raw"), (None, "raw"), (["master"], "raw"), ("master", "master")):
                status, _ = self.answer("POST", "/api/perform", {"type": "coverAudio", "sound": sound})
                self.assertEqual((status, self.covers.sound, self.made.sound), (200, now, now), sound)
        self.assertEqual(self.request("POST", "/api/perform", {"type": "coverAudio", "sound": "raw"}, who="band").status, 403)

    def test_the_player_has_seen_the_video(self):
        view = self.rig.get_snapshot()["camera"]["cover"]
        self.assertEqual((view["seen"], view["sound"], view["sounds"]), (False, "master", ["master", "raw"]))
        for key, seen in (("k2", False), (None, False), ("k1", True)):
            self.assertEqual(self.answer("POST", "/api/perform", {"type": "coverSeen", "key": key})[0], 200)
            self.assertEqual(self.rig.get_snapshot()["camera"]["cover"]["seen"], seen, key)
        self.assertEqual(self.request("POST", "/api/perform", {"type": "coverSeen", "key": "k1"}, who="band").status, 403)


if __name__ == "__main__":
    unittest.main()
