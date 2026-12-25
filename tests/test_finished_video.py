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
from functools import partial
from pathlib import Path
from unittest.mock import patch

import cover
import hardware

sys.path.append(str(Path(__file__).resolve().parent.parent / "scripts"))
try:
    import numpy as np
    import cover_maker
    import cover_plan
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
        return {"video": str(video), "sound": str(sound), "ahead": self.BEGAN - self.SOUND_BEGAN,
                "video_rate": self.VIDEO_RATE, "sound_rate": self.SOUND_RATE, "video_seconds": seconds,
                "width": size[0], "height": size[1], "notes": sorted(notes), "bars": BARS, "preview": str(self.folder / "k.preview.mp4"), "style": "studied", "mix": 0,
                "part": str(self.folder / "k.cover"), "out": str(self.folder / "take cover.mp4"),
                "encoders": hardware.ENCODERS[-1:], "threads": 2, **more}

    def pictures(self, path):
        words = self.ffmpeg("-i", path, "-vf", "format=gray,showinfo", "-fps_mode", "passthrough", "-f", "rawvideo", "-")
        wide, high = map(int, re.search(rb"Video: .*? (\d{2,5})x(\d{2,5})", words.stderr).groups())
        times = [float(t) for t in re.findall(rb"pts_time:\s*([\d.]+)", words.stderr)]
        return np.array(times), np.frombuffer(words.stdout, np.uint8).reshape(-1, high, wide)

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
        self.assertIsNotNone(cover_maker.card({"width": 64, "height": 36}))
        self.assertIsNone(cover_maker.card({"width": 64, "height": 36, "careful": True}))
        self.assertIsNone(cover_maker.card({"width": 0, "height": 0}))
        shades = iter((100, 103))
        with patch.object(cover_card.Card.func, "move", lambda *_: [np.full((1, 1, 2, 2), next(shades), np.uint8)]):
            self.assertIsNone(cover_maker.card({"width": 64, "height": 36}))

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
            cover_maker.make(job)
        self.assertEqual((len(used), self.said[-1]), (51, {"done": True}))
        self.assertGreater(len(self.pictures(job["out"])[0]), 300)

    def fits(self, style, mix):
        job = self.job(style=style, mix=mix)
        cover_maker.make(job)
        self.assertEqual(self.said[-1], {"done": True})
        shown = self.said[0]["preview"]
        plan = shown["plans"][style][mix]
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
        job["taken"] = cover_maker.taken(job)
        cover_maker.preview(job)
        cover_maker.render(job, {"start": .5, "end": 11, "fade_in": .1, "fade_out": .1, "cut": False, "aim": [.5, .5],
                                 "keyframes": [[0, 1.0], [10.5, 1.0]]}, .5, job["encoders"][0])  # A move would move the bar as well.
        for path, scale in ((job["preview"], 1), (job["out"], 3.375)):
            times, pictures = self.pictures(path)
            middle = pictures.shape[1] // 2
            row = pictures[20:300, middle - 4:middle + 4].astype(float).mean(1)
            seen = np.argmax(row, 1) // (10 * scale)
            np.testing.assert_array_equal(np.diff(seen) % 32, 1)
            self.assertLess(np.abs(np.diff(times[20:300]) - 1 / 30).max(), .001)

    def test_an_upright_picture_fills_the_video_and_loud_sound_is_not_broken(self):
        job = self.job(size=(180, 320), loud=.999, notes=[], style="normal")
        cover_maker.make(job)
        _, pictures = self.pictures(job["out"])
        self.assertEqual(pictures.shape[1:], (1920, 1080))
        self.assertGreater(pictures[20, 5, 260:300].max(), 180)  # After the fade, and still wide.
        data = np.frombuffer(self.ffmpeg("-i", job["out"], "-f", "f32le", "-").stdout, "<f4")
        self.assertLess(np.abs(data).max(), 1)

    def test_a_long_take_with_hundreds_of_moves_can_be_made(self):
        job = self.job(notes=[], ahead=0, video_rate=1, sound_rate=1)
        keys = [[0, 1.0]]
        for n in range(300):
            keys += [[n + .3, 1.0], [n + .4, 1.4], [n + .8, 1.4], [n + .9, 1.0]]
        plan = {"start": 0, "end": 3, "fade_in": .1, "fade_out": .1, "cut": False, "aim": [.5, .5], "keyframes": keys + [[300, 1.0]]}
        cover_maker.render(job, plan, .5, job["encoders"][0])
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
        cover_maker.render(job, plan, .5, job["encoders"][0])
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
        cover_maker.preview(job)
        data = Path(job["preview"]).read_bytes()
        self.assertLess(0, data.find(b"moov"))
        self.assertLess(data.find(b"moov"), data.find(b"mdat"))

    def test_another_style_needs_no_new_preview(self):
        job = self.job()
        plan = {"start": 1, "end": 3, "fade_in": .3, "fade_out": .6, "cut": True, "aim": [.5, .5], "keyframes": [[0, 1.0], [2, 1.0]]}
        cover_maker.make(dict(job, plan=plan))
        self.assertEqual((self.said[-1], any("preview" in one for one in self.said)), ({"done": True}, False))
        self.assertFalse(Path(job["preview"]).exists())
        self.assertEqual(len(self.pictures(job["out"])[0]), 60)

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

        def render(job, plan, peak, encoder, way=(), card=None):
            ways.append(list(way))
            return real(job, plan, peak, encoder, ["-hwaccel", "nonsense"] if way else [])

        with patch.object(cover_maker, "decoder", lambda job: ["-hwaccel", "any"]), \
                patch.object(cover_maker, "card", lambda job: None), patch.object(cover_maker, "render", render):
            cover_maker.make(job)
        self.assertEqual(ways, [["-hwaccel", "any"], []])
        self.assertEqual(self.said[-1], {"done": True})
        self.assertTrue(Path(job["out"]).exists())

    def test_an_encoder_that_breaks_halfway_costs_only_time(self):
        """A driver update, a second program at the card or a sleep can end an encoder in the middle of a video."""
        job = self.job(notes=[], encoders=[["mpeg4", ["-q:v", "5"]], *hardware.ENCODERS[-1:]])

        def say(**message):
            self.said.append(message)
            if message.get("percent", 0) >= 30 and len(cover_maker.running) == before[0]:
                cover_maker.running[-1].kill()

        before = []
        real = cover_maker.render

        def render(job, plan, peak, encoder, *rest):
            before[:] = [len(cover_maker.running) + 1] if encoder[0] == "mpeg4" else [0]
            return real(job, plan, peak, encoder, *rest)

        with patch.object(cover_maker, "say", say), patch.object(cover_maker, "render", render):
            cover_maker.make(job)
        self.assertEqual(self.said[-2:], [{"broken": "mpeg4"}, {"done": True}])
        self.assertIn(b"Video: h264 (High)", self.ffmpeg("-i", job["out"], "-f", "null", "-").stderr)
        self.assertGreater(len(self.pictures(job["out"])[0]), 300)
        self.assertFalse(Path(job["part"]).exists())

    def test_an_encoder_is_not_blamed_for_a_broken_film(self):
        job = self.job(notes=[], encoders=[["mpeg4", ["-q:v", "5"]], *hardware.ENCODERS[-1:]])
        with patch.object(cover_maker, "decoder", lambda job: ["-hwaccel", "nonsense"]):
            cover_maker.make(job)  # The way to read the film was wrong, with both encoders.
        self.assertNotIn({"broken": "mpeg4"}, self.said)
        self.assertEqual(self.said[-1], {"done": True})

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
    out.write(json.dumps([os.path.basename(job["video"]), round(job["ahead"], 3), job["style"], job["plan"]]) + "\\n")
with open(os.path.join(folder, "careful.txt"), "a") as out:
    out.write(str(job["careful"]) + " ")
with open(os.path.join(folder, "encoders.txt"), "a") as out:
    out.write(" ".join(name for name, _ in job["encoders"]) + "\\n")
try:
    todo = open(os.path.join(folder, "todo.txt")).read().split("\\n")
except OSError:
    todo = []
now = todo.pop(0) if todo else ""
open(os.path.join(folder, "todo.txt"), "w").write("\\n".join(todo))
def say(**m): print(json.dumps(m), flush=True)
if now == "crash": sys.exit(3)
if now in ("space", "silent"): say(error=now); sys.exit()
if now == "broken": say(broken=job["encoders"][0][0])
if not job["plan"]:
    open(job["preview"], "w").write("preview")
    say(preview={"plans": {"normal": ["n"], "downbeats": ["a", "b", "c"], "studied": ["s"]}, "late": 2.5})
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

    def test_a_finished_video_is_there_until_it_is_made_again(self):
        self.add()
        self.until(lambda: self.covers.done)
        self.assertEqual(self.covers.done["k1"].out, self.videos / "k1 cover.mp4")
        self.add("k2")
        self.until(lambda: len(self.covers.done) == 2)
        self.assertEqual(list(self.covers.done), ["k1", "k2"])  # Also when the player's page has moved on.
        self.todo("slow")
        self.covers.move_sound("k2", 10)
        self.assertEqual(list(self.covers.done), ["k1"])
        self.until(lambda: "k2" in self.covers.done, 40)  # It takes 10 s by itself, and test machines are slow.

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

    def test_a_new_video_waits_while_live_plays_and_one_in_the_making_goes_on(self):
        self.playing = True
        self.add()
        self.until(lambda: self.events)
        time.sleep(.3)
        self.assertEqual((self.covers.view("k1")["text"], self.runs()), ("The video goes on when Live stops", []))
        self.assertEqual(self.events, [("audio-guard-deferred", {"job": "video", "reason": "playing", "waiting": 1})])
        self.todo("slow")
        self.playing = False
        self.until(lambda: "%" in self.covers.view("k1")["text"])
        self.playing = True  # The player goes on. Nothing is thrown away or frozen for that.
        self.state("ready")
        self.assertEqual(len(self.runs()), 1)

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
        self.todo("broken", "")  # In the middle of the video, and x264 took over.
        self.add()
        self.state("ready")
        self.assertEqual(self.hardware.distrusted, ["h264_nvenc"])
        self.add("k2")
        self.state("ready", "k2")
        self.hardware.distrusted.clear()
        self.todo("crash")  # Without a word. The second try takes no risk, and the next video neither.
        self.add("k3")
        self.state("ready", "k3")
        self.assertEqual(self.hardware.distrusted, ["h264_nvenc"])
        self.assertEqual((self.folder / "encoders.txt").read_text().split("\n")[:-1],
                         ["h264_nvenc libx264", "libx264", "h264_nvenc libx264", "libx264"])

    def test_without_studio_it_waits_and_says_so(self):
        self.python = None
        self.add()
        self.assertIn("download tools" if os.name == "nt" else "Windows", self.covers.view("k1")["text"])
        self.assertFalse(self.covers.busy())  # Or Third Hand would never update itself.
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
        self.assertEqual([ahead for _, ahead, *_ in self.runs()], [-2, -2.03, -2.02])
        self.assertEqual([plan for *_, plan in self.runs()], [None] * 3)  # What the phone shows has to be made again.
        self.assertEqual(self.covers.view("k1")["sound_ms"], 20)
        self.covers.move_sound("k1", 9999)
        self.assertEqual(self.covers.shift, cover.FARTHEST)

    def test_another_style_is_shown_at_once_and_made_without_a_new_preview(self):
        self.todo("", "", "", "slow")
        self.add()
        self.assertEqual(self.state("ready")["style"], "studied")
        for style, mix in (("downbeats", 4), ("normal", 0)):
            self.covers.choose("k1", style, mix)
            view = self.covers.view("k1")
            self.assertEqual((view["preview"], view["style"], view["mix"]), (1, style, mix))
            self.assertEqual(self.covers.done, {})  # The phone it is posted from must not get the old one.
            self.state("ready")
            facts = json.loads((self.videos / "k1.json").read_text())
            self.assertEqual(facts["cover"]["plan"], {"downbeats": "b", "normal": "n"}[style])
        self.covers.choose("k1", "normal", 0)  # Nothing new.
        self.assertEqual(self.covers.view("k1")["state"], "ready")
        self.covers.choose("k1", "downbeats", 5)
        self.until(lambda: "%" in self.covers.view("k1")["text"])
        self.covers.choose("k1", "studied", 5)  # While it still makes the last one.
        self.state("ready")
        self.assertEqual([run[2:] for run in self.runs()],
                         [["studied", None], ["downbeats", "b"], ["normal", "n"], ["downbeats", "c"], ["studied", "s"]])
        self.covers.choose("k1", "normal", 0)
        self.covers.move_sound("k1", 10)
        self.state("ready")
        self.assertEqual((self.covers.view("k1")["preview"], self.runs()[-1][2:]), (2, ["normal", None]))
        self.add("k2")
        self.assertEqual(self.state("ready", "k2")["style"], "normal")  # The next takes get the same style.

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
