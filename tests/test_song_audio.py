"""Bars and music of the song worker, and how it answers, on generated songs whose answers are known.

The beat network is replaced by what it would say: a bump on every beat, about 10 ms late and never exact. The chords have
tests of their own in test_song_chords.py.
"""

import errno
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
import wave

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT)]
NUMPY = importlib.util.find_spec("numpy")
if NUMPY:
    import numpy as np
    import studio_audio
    import studio_daemon
    import song_audio
    from song_audio import FPS, RATE, decide, frames_of, hear, measure, render
    from studio_audio import CHORDS, SEPARATOR, Mix, Networks, Trouble, separate

try:
    from imageio_ffmpeg import get_ffmpeg_exe  # The same FFmpeg that Studio brings.
except ImportError:
    get_ffmpeg_exe = None

WISH = {"offset": 0.0, "downbeat": None, "bpm": None, "factor": 1.0, "lock": True, "meter": None, "pitch": 0, "mute": []}


def beat_times(count, bpm, first=0.8):
    """Seconds of every beat. `bpm` is a number or a function of the beat."""
    lengths = [60 / (bpm(k) if callable(bpm) else bpm) for k in range(count)]
    return first + np.concatenate([[0], np.cumsum(lengths)])


def stereo(x):
    return np.repeat(np.clip(np.rint(x * 32767), -32768, 32767).astype("<i2")[:, None], 2, axis=1)


def drums(times, bar, tail=1.0):
    """A kick on the first beat of a bar, a click on the others and a held note below."""
    x = np.zeros(round((times[-1] + tail) * RATE))
    t = np.arange(RATE // 8) / RATE
    kick = 0.6 * np.exp(-t * 25) * np.sin(2 * np.pi * 70 * t)
    click = 0.2 * np.exp(-t * 60) * np.sin(2 * np.pi * 900 * t)
    for k, at in enumerate(times[:-1]):
        a = round(at * RATE)
        x[a : a + len(t)] += kick if k % bar == 0 else click
    a, b = round(times[0] * RATE), round(times[-1] * RATE)
    x[a:b] += 0.05 * np.sin(2 * np.pi * 110 * np.arange(b - a) / RATE)
    return stereo(x)


def strokes(times, places, bass=0.0, tail=1.0):
    """Strokes at these places in every beat, [(part of the beat, strength)], and the lowest string of a bass below."""
    x = np.zeros(round((times[-1] + tail) * RATE))
    t = np.arange(RATE // 12) / RATE
    for a, b in zip(times, times[1:]):
        for place, strength in places:
            at = round((a + place * (b - a)) * RATE)
            x[at : at + len(t)] += strength * np.exp(-t * 60) * np.sin(2 * np.pi * 1800 * t)
    a, b = round(times[0] * RATE), round(times[-1] * RATE)
    x[a:b] += bass * np.sin(2 * np.pi * 41.2 * np.arange(b - a) / RATE)
    return stereo(x)


def network(data, times, bar, seed=1, late=0.010):
    """(beat, down) as the network answers, for beats at `times` in bars of `bar` beats."""
    rng = np.random.default_rng(seed)
    frames = np.arange(len(data) // (RATE // FPS) + 1) / FPS
    answer = np.full((2, len(frames)), -7.0) + rng.normal(0, 0.3, (2, len(frames)))
    for k, at in enumerate(times[:-1]):
        bump = 11 * np.exp(-0.5 * ((frames - at - late - rng.normal(0, 0.003)) / 0.016) ** 2)
        answer[0] += bump
        if k % bar == 0:
            answer[1] += bump
    return answer


def prepared(times, bar, **wish):
    data = drums(times, bar)
    return data, decide(data, network(data, times, bar), dict(WISH, **wish))


def line_error(song, times, bar):
    """The largest distance in ms between the bars of the song and the true ones."""
    lines = song["rows"][:, 1]
    return max(abs(lines - t).min() for t in times[:-1:bar]) * 1000


@unittest.skipUnless(NUMPY, "Optional Studio analysis dependency")
class Timing(unittest.TestCase):
    def test_a_steady_song_is_only_cut(self):
        times = beat_times(96, 117.3)
        data, song = prepared(times, 4)
        self.assertEqual((song["bpm"], song["meter"], song["lock"], song["even"]), (117.3, [4, 4], True, True))
        self.assertLess(line_error(song, times, 4), 3)
        self.assertLess(song["drift"], 0.003)
        self.assertEqual(song["unsure"], [])
        out = np.concatenate(list(render(data, song)))
        self.assertEqual(len(out), frames_of(song))
        bar = round(4 * 60 * RATE / 117.3)
        start = round(song["downbeat"] * RATE)
        # Not one sample is changed, and the first bar begins exactly after the count-in.
        self.assertTrue(np.array_equal(out[bar : bar + 200000], data[start : start + 200000]))

    def test_bars_of_a_drifting_song_land_on_the_grid(self):
        times = beat_times(120, lambda k: 118 + 6 * k / 120)
        data, song = prepared(times, 4)
        self.assertTrue(song["lock"] and not song["even"])
        self.assertLess(line_error(song, times, 4), 4)
        out = np.concatenate(list(render(data, song)))
        first, worst, count = measure(data, out, song)
        self.assertLessEqual(first, 10)
        self.assertLessEqual(worst, 15)
        self.assertGreater(count, 25)
        again = decide(out, network(out, np.arange(1, 31) * 240 / song["bpm"], 1), dict(WISH, meter=[4, 4], bpm=song["bpm"]))
        self.assertLess(abs(again["bpm"] - song["bpm"]), 0.1)

    def test_the_attacks_of_the_song_say_how_late_the_network_is(self):
        """And only those on the beat: here every second hand clap comes 30 ms after it."""
        times = beat_times(96, 117.3)
        late = np.where(np.arange(97) % 2, times + 0.030, times)
        for name, data, delay in (
                ("early", drums(times, 4), 0), ("late", drums(times, 4), 0.025), ("claps", strokes(late, [(0, 0.4)]), 0.010)):
            with self.subTest(name):
                song = decide(data, network(data, times, 4, late=delay), WISH)
                self.assertLess(line_error(song, times, 4), 3)

    def test_the_check_sees_a_shifted_file(self):
        data, song = prepared(beat_times(64, 120), 4)
        out = np.concatenate([np.zeros((882, 2), "<i2"), *render(data, song)])
        self.assertAlmostEqual(measure(data, out, song)[1], 20, delta=1)

    def test_held_notes_have_no_holes(self):
        data, song = prepared(beat_times(120, lambda k: 100 + 4 * np.sin(k / 9)), 4)
        out = np.concatenate(list(render(data, song)))[:, 0].astype(float)
        begin = round(4 * 60 * RATE / song["bpm"])
        level = np.sqrt((out[begin : begin + RATE * 60].reshape(-1, RATE // 20) ** 2).mean(1))
        self.assertGreater(level.min(), 0.8 * 0.05 * 32767 / np.sqrt(2))

    def test_meters(self):
        for bpm, bar, meter in ((100, 3, [3, 4]), (110, 4, [4, 4]), (120, 5, [5, 4]), (200, 7, [7, 8])):
            with self.subTest(meter=meter):
                times = beat_times(bar * 24, bpm)
                _, song = prepared(times, bar)
                self.assertEqual(song["meter"], meter)
                self.assertLess(line_error(song, times, bar), 3)

    def test_six_fast_beats_are_eighths(self):
        """That is only sure if the fourth one has the lighter accent. Else they could be two bars of three."""
        times = beat_times(144, 180)
        data = drums(times, 6)
        beat, down = network(data, times, 6)
        accent = network(data, times[3:], 6, 2)[1] * 0.6 + 4.2
        for name, down, unsure in (("with an accent", down + accent, []), ("without", down, ["meter"])):
            with self.subTest(name):
                song = decide(data, np.stack([beat, down]), WISH)
                self.assertEqual((song["meter"], song["bpm"], song["unsure"]), ([6, 8], 90, unsure))
                self.assertLess(line_error(song, times, 6), 3)

    def test_short_bars_are_not_sure(self):
        """Two beats are mostly half a bar, and three fast ones a single beat of a slower song."""
        for bpm, bar, meter in ((120, 2, [4, 4]), (200, 3, [3, 4])):
            with self.subTest(bar=bar):
                song = prepared(beat_times(96, bpm), bar)[1]
                self.assertEqual((song["bpm"], song["meter"]), (bpm, meter))
                self.assertIn("meter", song["unsure"])

    def test_three_even_parts_in_every_beat_are_eighths(self):
        """Also below a loud bass, whose own waves rise and fall all the time. A shuffle leaves the second part out."""
        times = beat_times(64, 60)
        for name, places, bar, meter, bpm in (
                ("6/8", (0, 1 / 3, 2 / 3), 2, [6, 8], 90), ("12/8", (0, 1 / 3, 2 / 3), 4, [12, 8], 90),
                ("shuffle", (0, 2 / 3), 4, [4, 4], 60), ("eighths", (0, 1 / 2), 4, [4, 4], 60)):
            for bass in (0, 0.3):
                with self.subTest(name, bass=bass):
                    data = strokes(times, [(place, 0.08 if place else 0.3) for place in places], bass)
                    song = decide(data, network(data, times, bar), WISH)
                    self.assertEqual((song["meter"], song["bpm"]), (meter, bpm))

    def test_fast_beats_in_three_parts_stay_beats(self):
        """As eighths of 12/8 they would be 315 quarter notes a minute, and a chart ends at 300."""
        times = beat_times(96, 210)
        data = strokes(times, [(0, 0.3), (1 / 3, 0.08), (2 / 3, 0.08)])
        song = decide(data, network(data, times, 4), WISH)
        self.assertEqual((song["meter"], song["bpm"]), ([4, 4], 210))

    def test_a_bar_of_two_and_a_half_beats(self):
        """The network knows no such bars, but the rhythm repeats. Where it hears clear bars, a riff doesn't count."""
        for bar, hits, meter in ((2.5, (0, 1.5), [5, 8]), (3.5, (0, 1, 2, 3), [7, 8])):
            times = beat_times(105, 130)
            begins = np.arange(0, 104 - bar, bar)
            data = strokes(0.8 + np.append(begins, 104) * 60 / 130, [(hit / bar, 0.2 if hit else 0.5) for hit in hits])
            for down, expected in ((None, meter), (4, [4, 4])):
                with self.subTest(meter=meter, down=down):
                    heard = network(data, times, down or 1)
                    if not down:
                        heard[1] = np.random.default_rng(3).normal(-1, 1.5, len(heard[1]))
                    self.assertEqual(decide(data, heard, WISH)["meter"], expected)

    def test_what_is_not_sure_is_said(self):
        times = beat_times(98, 140)
        data = drums(times, 99)
        plain = network(data, times, 4)
        # Every second beat is hardly one, so the song could also go at half the speed.
        half = np.stack([network(data, times[::2], 1)[0] + 8 / 11 * (network(data, times[1::2], 1, 2)[0] + 7), plain[1]])
        # One bar of two beats, and the bars after it lie elsewhere.
        moved = np.stack([plain[0], network(data, np.concatenate([times[:20:4], times[22::4]]), 1)[1]])
        # Every second first beat is a weak one: bars of three or of six beats.
        three = np.stack([plain[0], np.maximum(network(data, times, 6)[1], 7.2 / 11 * (network(data, times[3:], 6, 2)[1] + 7) - 7)])
        for name, heard, wish, meter, unsure in (
                ("nothing", plain, {}, [4, 4], []),
                ("half", half, {}, [4, 4], ["tempo"]), ("half, but chosen", half, {"bpm": 140}, [4, 4], []),
                ("a short bar", moved, {}, [4, 4], ["downbeat"]),
                ("a short bar, but chosen", moved, {"downbeat": 0.8}, [4, 4], []),
                ("three or six", three, {}, [3, 4], ["meter"]), ("three, chosen", three, {"meter": [3, 4]}, [3, 4], [])):
            with self.subTest(name):
                song = decide(data, heard, dict(WISH, **wish))
                self.assertEqual((song["bpm"], song["meter"], song["unsure"]), (140, meter, unsure))

    def test_music_before_the_first_bar_is_kept(self):
        for pickup, front in ((1, 0), (3, 1)):
            with self.subTest(pickup=pickup):
                times = beat_times(64 + pickup, 120, 0.5)
                data = drums(times, 99)
                data[: round(0.5 * RATE)] = 0
                heard = network(data, times, 99)
                heard[1] = network(data, times[pickup:], 4)[1]
                song = decide(data, heard, WISH)
                self.assertEqual(song["front"], front)
                self.assertAlmostEqual(song["downbeat"], times[pickup], delta=0.003)
                out = np.concatenate(list(render(data, song)))
                begins = np.flatnonzero(abs(out[:, 0]) > 500)[0] * 120 / 60 / RATE
                self.assertAlmostEqual(begins, 4 + 4 * front - pickup, delta=0.05)

    def test_a_first_beat_that_the_network_missed(self):
        """The recording begins with its first full bar. That is no pickup."""
        times = beat_times(96, 120, 0.0)
        data = drums(times, 4)
        heard = network(data, times, 4)
        heard[:, :10] = -7
        song = decide(data, heard, WISH)
        self.assertEqual((song["front"], round(song["downbeat"], 2)), (0, 0.0))

    def test_noise_and_silence_around_the_music_have_no_bars(self):
        """The network goes on counting there, at its own speed."""
        for name, first, tail in (("before", 8.8, 1), ("after", 0.8, 12)):
            with self.subTest(name):
                times = beat_times(64, 117.3, first)
                data = drums(times, 4, tail)
                quiet = np.random.default_rng(1).integers(-30, 31, data.shape)
                a, b = round(times[0] * RATE), round(times[-1] * RATE)
                data[:a], data[b:] = quiet[:a], quiet[b:]
                counted = np.cumsum(np.random.default_rng(4).uniform(0.4, 0.7, 24))
                counted = counted[counted < 8] if first > 8 else counted[counted < 11] + times[-1]
                heard = np.maximum(network(data, times, 4), network(data, counted, 99))
                song = decide(data, heard, WISH)
                self.assertEqual((song["bpm"], song["even"], song["front"]), (117.3, True, 0))
                self.assertAlmostEqual(song["downbeat"], first, delta=0.003)

    def test_a_long_talk_before_the_song_and_applause_after_it(self):
        """The network hears no beat there, but names one now and then. That says nothing about the song."""
        for name, bpm, even in (("click", 117.3, True), ("live", lambda k: 116 + 6 * k / 200, False)):
            with self.subTest(name):
                times = beat_times(200, bpm, 45.0)
                data = drums(times, 4, 45.0)
                rng = np.random.default_rng(2)
                noise = rng.integers(-3000, 3001, data.shape)
                a, b = round((times[0] - 0.5) * RATE), round((times[-1] + 0.5) * RATE)
                data[:a], data[b:] = noise[:a], noise[b:]
                doubts = rng.normal(-5, 1.5, (2, len(data) // (RATE // FPS) + 1))
                heard = np.maximum(network(data, times, 4), doubts)
                song = decide(data, heard, WISH)
                self.assertEqual((song["lock"], song["even"], song["unsure"]), (True, even, []))
                self.assertAlmostEqual(song["bpm"], 60 * 200 / (times[-1] - times[0]), delta=0.05 if even else 1.5)
                self.assertLess(line_error(song, times, 4), 5)
                self.assertLess(song["downbeat"], 3)  # The talk has bars of its own, so bar 1 is where the recording begins.
                later = float(song_audio.beat_to_second(song["rows"], song["rows"][song["front"], 0] + 1))
                self.assertLess(line_error(decide(data, heard, dict(WISH, downbeat=later)), times[1:], 4), 5)

    def test_the_tempo_of_the_player_counts_after_a_talk_too(self):
        """The network doubts every second beat of this song. Alone it says 100 BPM."""
        times = beat_times(100, 100, 30.0)
        data = drums(times, 4)
        data[: 29 * RATE] = np.random.default_rng(2).integers(-3000, 3001, (29 * RATE, 2))
        heard = network(data, times, 4)
        heard[0] = np.maximum(heard[0], network(data, times + 0.3, 4)[0] - 6)
        for bpm in (100, 200):
            with self.subTest(bpm=bpm):
                song = decide(data, heard, dict(WISH, bpm=float(bpm)))
                self.assertEqual((song["bpm"], song["even"]), (bpm, True))
                self.assertLess(line_error(song, times, 400 // bpm), 5)

    def test_every_sound_has_a_bar(self):
        """Also in a bar that the song ends in the middle of."""
        data, song = prepared(beat_times(62, 120), 4)
        self.assertGreaterEqual(song["lines"][-1], song["end"])

    def test_a_slow_ending_keeps_its_own_speed(self):
        """A song that was played to a click has its tempo, whatever happens in the last bars, and not one sample is changed.
        In another song the bars that become much longer are not squeezed into the grid."""
        steady, song = prepared(beat_times(100, lambda k: 120 if k < 88 else 120 / 1.07 ** (k - 87)), 4)
        self.assertEqual((song["bpm"], song["lock"], song["even"], song["unsure"]), (120, True, True, []))
        self.assertTrue(np.allclose(np.diff(song["lines"])[-5:-1], [2.0, 2.4, 3.1, 4.1], atol=0.1))
        out = np.concatenate(list(render(steady, song)))
        self.assertTrue(np.array_equal(out[3 * RATE : 53 * RATE], steady[round((song["downbeat"] + 1) * RATE) :][: 50 * RATE]))

        _, song = prepared(beat_times(100, lambda k: 118 + k / 14 if k < 88 else 124 / 1.07 ** (k - 87)), 4)
        self.assertEqual((song["lock"], song["even"]), (True, False))
        self.assertAlmostEqual(song["bpm"], 121, delta=1)
        self.assertTrue(np.allclose(np.diff(song["lines"])[-5:-1], [1.9, 2.3, 3.0, 3.9], atol=0.1))
        self.assertTrue(np.allclose(np.diff(song["rows"][:, 1])[-5:-1], [1.9, 2.3, 2.0, 2.0], atol=0.1))

    def test_a_slower_second_half_is_no_ending(self):
        """Without it the song would be a steady one at 120, and nobody would hear that half of it is off the grid."""
        _, song = prepared(beat_times(96, lambda k: 120 if k < 56 else 105), 4)
        self.assertEqual((song["lock"], song["even"]), (True, False))
        self.assertAlmostEqual(song["bpm"], 115, delta=3)

    def test_a_song_without_a_tempo_is_not_forced(self):
        rng = np.random.default_rng(4)
        times = np.cumsum(rng.uniform(0.35, 0.95, 90)) + 0.5
        data, song = prepared(times, 4)
        self.assertFalse(song["lock"])
        self.assertIn("alignment", song["unsure"])
        out = np.concatenate(list(render(data, song)))
        bar, start = round(song["bar"] * 60 * RATE / song["bpm"]), round(song["rows"][0, 1] * RATE)
        self.assertTrue(np.array_equal(out[bar + 999 : bar + 99999], data[start + 999 : start + 99999]))

    def test_a_tempo_that_comes_and_goes_is_not_forced(self):
        """The beats are clear, but the bars differ too much to share one tempo."""
        _, song = prepared(beat_times(160, lambda k: 107.5 + 22.5 * np.sin(2 * np.pi * k / 80)), 4)
        self.assertFalse(song["lock"])
        self.assertIn("alignment", song["unsure"])

    def test_no_beat_and_no_sound(self):
        noise = stereo(np.random.default_rng(1).normal(0, 0.1, RATE * 30))
        few = drums(beat_times(6, 120), 4, 9)
        for name, data, heard, code in (
                ("noise", noise, np.full((2, 1501), -6.0), "beat"),
                ("silence", np.zeros_like(noise), np.full((2, 1501), -6.0), "audio"),
                ("six beats", few, network(few, beat_times(6, 120), 4), "beat")):
            with self.subTest(name), self.assertRaises(Trouble) as caught:
                decide(data, heard, WISH)
            self.assertEqual(str(caught.exception), code)

    def test_corrections_by_the_player(self):
        times = beat_times(96, 120)
        for asked, downbeat in ((1.33, 1.3), (1.57, 1.55), (0.32, 0.3)):  # On an eighth, also before the first beat.
            self.assertAlmostEqual(prepared(times, 4, downbeat=asked)[1]["downbeat"], downbeat, delta=0.003)
        self.assertEqual(prepared(times, 4, factor=0.5)[1]["bpm"], 60)
        self.assertEqual(prepared(times, 4, factor=2.0)[1]["bpm"], 240)
        self.assertEqual(prepared(times, 4, bpm=60.0)[1]["bpm"], 60)
        self.assertFalse(prepared(times, 4, lock=False)[1]["lock"])
        for heard, wish in ((160, {}), (120, {"bpm": 160.0})):
            song = prepared(beat_times(96, heard), 4, factor=2.0, **wish)[1]
            self.assertEqual((song["bpm"], song["factor"]), (160, 1.0))  # A chart ends at 300.

    def test_the_meter_that_the_player_chose_says_what_a_beat_is(self):
        """Beats a minute that the network hears, how many are in its bar, the chosen meter, quarter notes a minute."""
        for heard, bar, meter, bpm in (
                (120, 4, [3, 4], 120), (200, 4, [4, 4], 200), (60, 2, [2, 2], 60), (60, 2, [6, 8], 90), (180, 6, [6, 8], 90),
                (60, 4, [12, 8], 90), (90, 3, [9, 8], 135), (200, 7, [7, 8], 100), (100, 7, [7, 8], 100), (120, 5, [5, 8], 120),
                (205, 2, [6, 8], 102.5), (30, 4, [6, 8], 45)):  # A chart can't have 307 or 15 BPM.
            with self.subTest(heard=heard, meter=meter):
                song = prepared(beat_times(96, heard), bar, meter=meter)[1]
                self.assertEqual((song["meter"], song["bpm"]), (meter, bpm))

    def test_music_on_one_side_only(self):
        times = beat_times(64, 120)
        data = drums(times, 4)
        data[:, 0] = 0
        song = decide(data, network(data, times, 4), WISH)
        self.assertLess(line_error(song, times, 4), 3)

    def test_the_network_reads_overlapping_windows(self):
        """It learned from pieces of thirty seconds at most, in mono, and knows least at the ends of a piece."""
        asked = []

        class Fake:
            def run(self, _, feed):
                if "audio" in feed:  # The picture of the sound: here only how loud it is, fifty times a second.
                    level = feed["audio"][0, :: RATE // 2 // FPS]
                    return [np.append(level, 0)[: len(feed["audio"][0]) * 2 * FPS // RATE + 1, None]]
                level = feed["mel"][0, :, 0]
                asked.append(len(level))
                wrong = np.zeros(len(level))
                wrong[:20] = wrong[-20:] = 8
                return level[None] + wrong, -level[None]

        data = np.zeros((RATE * 65, 2), "<i2")
        data[:, 0] = 16384  # Half as loud as possible, on the left side only.
        steps = []
        beat, down = hear(data, lambda name: Fake(), steps.append)
        self.assertEqual((beat.shape, asked), ((65 * FPS + 1,), [1500, 1500, 551]))
        self.assertTrue(np.allclose(beat[30:1340], 0.25) and np.allclose(down[30:3240], -0.25))
        self.assertLess(abs(beat[1340:3220] - 0.25).max(), 1.1)  # Of the 8 that one of two windows is wrong by.
        self.assertEqual([round(percent) for percent in steps], [0, 42, 83])

        asked.clear()
        hear(data[: round(27.5 * RATE)], lambda name: Fake())
        self.assertEqual(asked, [1376])  # The last half second is in the first piece, and alone it says nothing.


def answer(count, *bumps):
    """What the network says at `count` moments, 50 a second: no, and yes at these beats. `bumps` are (moments, height)."""
    at = np.arange(count)
    return -7 + sum(height * np.exp(-0.5 * ((at - beat) / 0.8) ** 2) for beats, height in bumps for beat in beats)


@unittest.skipUnless(NUMPY, "Optional Studio analysis dependency")
class Pulses(unittest.TestCase):
    def test_the_beat_is_a_candidate_where_whole_bars_repeat_best(self):
        beat = answer(3000, (range(10, 3000, 25), 8), (range(10, 3000, 100), 5))
        self.assertLess(min(abs(length - 25) for length in song_audio.pulse_lengths(beat)), 1.5)

    def test_pulses_go_on_evenly_through_a_gap_and_past_false_beats(self):
        row = np.arange(20, 1520, 25)
        beat = answer(1500, (np.delete(row, range(20, 26)), 11), (row[[30, 34, 38]] + 9, 12))
        self.assertEqual(list(song_audio.chain(beat, np.full(1500, 25.0))), list(row))

    def test_even_pulses_fit_to_the_last_one(self):
        """A song that was played to a click. The pulses that were found drift by eight moments until its end."""
        true = 5 + 24.7 * np.arange(400)
        found = song_audio.even_row(answer(9890, (true, 11)), np.round(true * 1.0008).astype(int))
        self.assertLess(abs(found - true).max(), 2)

    def test_a_slowing_end_is_followed(self):
        """Ten beats, each a little longer than the one before. The last one is twice as long as the first."""
        for bpm in (90, 120, 150):
            with self.subTest(bpm=bpm):
                beats = 50 * beat_times(100, lambda k: bpm if k < 90 else bpm / 1.07 ** (k - 89))[:-1]
                noise = np.random.default_rng(1).normal(0, 0.3, round(beats[-1]) + 40)
                pulses, _, _ = song_audio.find_pulses(answer(len(noise), (beats, 11)) + noise)
                self.assertLess(max(abs(pulses - beat).min() for beat in beats), 1.5)

    def test_an_end_that_the_network_does_not_hear_goes_on_evenly(self):
        """Where it names nothing, a row that follows its smallest doubts is worth no more than an even one."""
        row = np.arange(20, 2700, 25)
        doubts = np.random.default_rng(1).normal(2, 0.1, 2700)
        self.assertEqual(list(song_audio.follow_end(answer(2700, (row[:-24], 9)) + doubts, row)), list(row))

    def test_the_part_in_which_the_network_hears_a_beat(self):
        """Pulses at 20, 45, 70 and so on until 2995. The part begins and ends 10 moments beside its first and last one."""
        row = np.arange(20, 3020, 25)
        for name, bumps, part in (
                ("everywhere", [(row, 11)], (0, 3020)), ("after a talk", [(row[40:], 11)], (1010, 3020)),
                ("before applause", [(row[:80], 11)], (0, 2005)), ("between both", [(row[25:95], 11)], (635, 2380)),
                ("on both sides of a break", [(np.delete(row, range(40, 60)), 11)], (0, 3020)),
                ("sure only later", [(row[30:36], 8), (row[36:], 11)], (910, 3020)),
                ("not in a few pulses at the ends", [(row[7:-7], 11)], (0, 3020)),
                ("in less than half of it", [(row[62:], 11)], (0, 3020))):
            with self.subTest(name):
                self.assertEqual(song_audio.with_a_beat(answer(3020, *bumps), row), part)
        with self.subTest("a few bars only"):
            self.assertEqual(song_audio.with_a_beat(answer(1270, (row[20:50], 11)), row[:50]), (0, 1270))

    def test_a_steady_song_has_steady_pulses(self):
        """The network names a beat up to 20 ms too early or too late. Whoever played to a click didn't waver like that."""
        beats = 20 + 25 * np.arange(110)
        found, _, _ = song_audio.find_pulses(answer(2800, (beats + np.random.default_rng(1).integers(-1, 2, 110), 11)))
        self.assertEqual(set(np.diff(found)), {25})

    def test_the_tempo_of_the_player_says_which_pulse_is_the_beat(self):
        """The network doubts every second one, so it could go at 100 or at 200."""
        beat = answer(3000, (range(10, 3000, 30), 11), (range(25, 3000, 30), 5))
        for bpm, distance in ((None, 30), (100, 30), (200, 15)):
            with self.subTest(bpm=bpm):
                self.assertEqual(np.median(np.diff(song_audio.find_pulses(beat, bpm)[0])), distance)

    def test_a_pulse_between_two_answers_of_the_network(self):
        """Fifty answers a second are 20 ms apart. In music without attacks nothing else tells the time."""
        true = 0.808 + 0.5 * np.arange(80)
        silence = np.zeros((41 * RATE, 2), "<i2")
        found = song_audio.exact_times(silence, answer(2050, (true * FPS, 11)), np.round(true * FPS).astype(int))
        self.assertLess(abs(found - true).max(), 0.002)

    def test_one_wrong_pulse_moves_no_other_and_a_new_tempo_stays(self):
        steady = 1 + 0.5 * np.arange(40)
        wrong = steady + 0.1 * (np.arange(40) == 20)
        faster = np.cumsum([1.0] + [0.6] * 20 + [0.46] * 20)
        for name, times, true in (("wrong", wrong, steady), ("faster", faster, faster)):
            with self.subTest(name):
                self.assertLess(abs(song_audio.smooth(times, np.ones(len(times)), 3.0) - true).max(), 0.002)

    def test_a_long_recording_is_read_in_pieces(self):
        """And where a piece begins, no attack begins: this note is held."""
        held = np.full((5 * 200, 2), 9000, "<i2")
        self.assertEqual(list(song_audio.loudness_blocks(held, 200, steps=True, chunk=2)), [0] * 5)
        self.assertEqual(list(song_audio.loudness_blocks(held, 200, chunk=2)), [9000] * 5)

    def test_a_rhythm_of_seven_beats_is_not_one_of_three_and_a_half(self):
        """Six strokes and a rest, and four strokes in seven eighths. `riff` says how strong the attacks are, twelve times a beat."""
        for beats, strokes_, bar in ((7, 6, None), (3.5, 4, 3.5)):
            riff = np.zeros(int(12 * beats))
            riff[: 12 * strokes_ : 12] = 1
            with self.subTest(beats=beats):
                self.assertEqual(song_audio.odd_bar(np.tile(riff, 28).reshape(-1, 12)), bar)

    def test_every_tempo_is_one_that_a_chart_may_have(self):
        for played, found in ((19, 20), (310, 300)):
            self.assertEqual(song_audio.best_tempo(np.arange(40) * 240 / played, 4)[0], found)

    def test_a_round_tempo_is_taken_where_it_fits(self):
        """The player reads it, and other tools are set to it."""
        bars = np.arange(24)
        for played, bpm in ((119.97, 120), (92.52, 92.5), (117.3, 117.3), (119.9, 119.9)):
            self.assertEqual(song_audio.best_tempo(0.5 + bars * 240 / played, 4)[0], bpm)
        lines = 1 + 2.0 * bars
        lines[0] -= 0.02  # The bar after the count-in is the one that the player hears best.
        self.assertLessEqual(abs(song_audio.best_tempo(lines, 4)[1] - lines[0]), 0.0081)


@unittest.skipUnless(NUMPY, "Optional Studio analysis dependency")
class Music(unittest.TestCase):
    """The WAV for Live, from songs whose bars are given: (beat in the WAV, second in the recording)."""

    def song(self, *rows, bpm=120, **more):
        rows = np.array(rows, float)
        return dict(dict(rows=rows, bpm=bpm, end=rows[-1, 1], front=0, lock=True, even=False), **more)

    def tone(self, pitch, level, seconds=8):
        return stereo(level * np.cos(2 * np.pi * pitch * np.arange(seconds * RATE) / RATE))

    def test_time_goes_on_before_the_first_and_after_the_last_bar(self):
        rows = np.array([[4, 1], [8, 3], [12, 6]])
        self.assertEqual(list(song_audio.beat_to_second(rows, [2, 6, 10, 14])), [0, 2, 4.5, 7.5])
        self.assertEqual(list(song_audio.second_to_beat(rows, [0, 2, 4.5, 7.5])), [2, 6, 10, 14])

    def test_the_last_note_may_ring(self):
        """A silent bar of two seconds, two seconds of music, 0.3 seconds."""
        self.assertEqual(frames_of(self.song((4, 1), (8, 3))), round(4.3 * RATE))

    def test_where_the_music_is_cut(self):
        """A bar of four seconds is too long. How much: [how many samples are left out where]."""
        for name, extra, count in (("2 ms", 0.002, 0), ("10 ms", 0.010, 1), ("100 ms", 0.100, 5)):
            with self.subTest(name):
                cuts = song_audio.plan_cuts(self.tone(440, 0.1), np.array([0, 4 * RATE]), np.array([0, round((4 + extra) * RATE)]))
                self.assertEqual(len(cuts), count)
                for k, (_, old, new, alike) in enumerate(cuts):
                    self.assertGreater(alike, 0.99)  # Two places at which the waves line up,
                    self.assertLess(abs(new - extra * RATE * (k + 1) / count), 51)  # half a wave from the right one at most.

    def test_an_attack_is_not_cut(self):
        """A cut can take five places. Four have a little noise, and only where the note gets louder the waves line up better."""
        tone = self.tone(440, 0.05).astype(int)
        for second in (0.8, 1.4, 2.6, 3.2):
            tone[round((second - 0.1) * RATE) :][: RATE // 5] += np.random.default_rng(1).integers(-600, 601, (RATE // 5, 1))
        tone[2 * RATE :][: RATE // 5] *= 2
        (at, *_), = song_audio.plan_cuts(tone.astype("<i2"), np.array([0, 4 * RATE]), np.array([0, round(4.01 * RATE)]))
        self.assertGreater(abs(at / RATE - 2), 0.5)

    def test_a_loud_note_goes_through_a_cut_without_a_crack(self):
        out = np.concatenate(list(render(self.tone(50, 1.0), self.song((4, 0.5), (8, 2.517), (12, 4.532)))))[:, 0].astype(int)
        self.assertLess(abs(np.diff(out[round(2.1 * RATE) : round(6 * RATE)])).max(), 300)  # A wave of 50 Hz moves by 233.

    def test_two_different_sounds_keep_their_loudness_in_a_cut(self):
        noise = stereo(np.random.default_rng(1).normal(0, 0.1, 8 * RATE))
        song = self.song((4, 0.5), (8, 2.515))
        (at, *_), = song_audio.plan_cuts(noise, np.array([2 * RATE, 4 * RATE]), np.array([round(0.5 * RATE), round(2.515 * RATE)]))
        out = np.concatenate(list(render(noise, song))).astype(float)
        self.assertAlmostEqual(out[at + 256 : at + 768].std() / 3277, 1, delta=0.12)

    def test_two_loud_sounds_are_no_crack_in_a_cut(self):
        """Together they are louder than a WAV can be. Too large a number would turn round and become a low one."""
        noise = np.repeat(np.random.default_rng(1).choice(np.array([-32767, 32767], "<i2"), (8 * RATE, 1)), 2, 1)
        out = np.concatenate(list(render(noise, self.song((4, 0.5), (8, 2.515)))))
        (at, old, new, _), = song_audio.plan_cuts(
            noise, np.array([2 * RATE, 4 * RATE]), np.array([round(0.5 * RATE), round(2.515 * RATE)]))
        before, after = noise[at + old :][: song_audio.FADE], noise[at + new :][: song_audio.FADE]
        self.assertTrue((out[at :][: song_audio.FADE][before == after] * before[before == after].astype(int) > 0).all())

    def test_a_recording_that_begins_in_the_middle_of_a_sound(self):
        out = np.concatenate(list(render(self.tone(50, 0.5), self.song((4, 0), (8, 2)))))[:, 0].astype(int)
        self.assertEqual(abs(out[: 2 * RATE]).max(), 0)
        self.assertLess(abs(np.diff(out[2 * RATE - 1 :][: RATE // 100])).max(), 400)  # Not from nothing to 16384 at once.
        self.assertGreater(out[2 * RATE :][: RATE // 50].max(), 16000)

    def test_what_is_compared_between_the_file_and_the_recording(self):
        """Only bars that something begins with, and a sound that would fit anywhere is where it belongs."""
        times = beat_times(64, 120)
        half = drums(times, 8)
        for k in range(4, 64, 8):  # Nothing begins with every second bar.
            half[round((times[k] - 0.1) * RATE) : round((times[k] + 0.2) * RATE)] = 0
        song = self.song(*((4 + 4 * k, times[4 * k]) for k in range(16)), even=True)
        self.assertEqual(measure(half, np.concatenate(list(render(half, song))), song), (0, 0, 8))

        t = np.arange(35 * RATE) / RATE
        fast = stereo(0.2 * np.sin(2 * np.pi * 900 * t) * (0.55 + 0.45 * np.sin(2 * np.pi * 50 * t)) * (t > 0.79))
        rough = np.random.default_rng(2).integers(-600, 601, fast.shape)
        self.assertEqual(measure(fast, np.concatenate(list(render(fast, song))) + rough[: frames_of(song)], song)[:2], (0, 0))

        whole = drums(times, 4)
        out = np.concatenate(list(render(whole, song)))
        first = slice(round(1.9 * RATE), round(2.3 * RATE))
        out[first] = np.roll(out[first], round(0.012 * RATE), 0)
        self.assertEqual([round(value) for value in measure(whole, out, song)], [12, 12, 15])

    def test_the_chart_begins_with_the_recording_and_ends_with_its_music(self):
        """Three beats of music before the first full bar, and two in the last one. The first bar line lies 0.4 s before the
        recording, and the last one behind the music."""
        times = beat_times(69, 120, 0.1)
        data = drums(times, 99, 1.3)
        heard = np.stack([network(data, times, 99)[0], network(data, times[3:], 4)[1]])
        chart = song_audio.chart_of(decide(data, heard, WISH))
        self.assertEqual((chart["bpm"], chart["meter"], chart["start"], chart["lock"]), (120, [4, 4], 8.0, True))
        self.assertTrue(np.allclose(chart["map"][:3], [[4.8, 0.0], [8.0, 1.6], [12.0, 3.6]], atol=0.006))
        self.assertAlmostEqual(chart["beats"], 74, delta=0.3)
        self.assertLess(chart["drift_ms"], 3)
        _, drifting = prepared(beat_times(120, lambda k: 118 + 6 * k / 120), 4)
        self.assertGreater(song_audio.chart_of(drifting)["drift_ms"], 100)


class Lines(io.StringIO):
    """What the worker writes, as messages."""

    def messages(self):
        return [json.loads(line) for line in self.getvalue().splitlines()]

    def last(self, number, limit=20):
        """The answer to a question. Waits for the thread that works on it."""
        end = time.monotonic() + limit
        while time.monotonic() < end:
            for message in self.messages():
                if message.get("id") == number and ("ok" in message or "error" in message):
                    return message
            time.sleep(0.005)
        raise AssertionError("no answer")


class Clock:
    """Stands in for the time module of the worker."""

    now, looks = 1000.0, 0
    sleep = staticmethod(time.sleep)

    def monotonic(self):
        self.looks += 1
        return self.now


@unittest.skipUnless(NUMPY, "Optional Studio analysis dependency")
class Protocol(unittest.TestCase):
    def setUp(self):
        self.out = Lines()
        self.worker = studio_daemon.Worker(self.out)
        with patch.object(studio_daemon.Worker, "warm"):
            self.worker.hear({"id": 1, "op": "hello", "provider": "cpu", "threads": 3})
        self.thread = threading.Thread(target=self.worker.work, daemon=True)
        self.thread.start()
        self.addCleanup(self.finish)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.listened = []
        patcher = patch("song_chords.listen", self.listen)
        patcher.start()
        self.addCleanup(patcher.stop)

    def listen(self, data, network, step):
        """What the chord networks would say: C major from the beginning to the end."""
        self.listened.append(len(data))
        step(50)
        answer = np.full((1 + len(data) // 1024, 101), 0.01, "f")
        answer[:, [1, 74, 86, 90, 94, 97]] = 0.8
        return answer

    def finish(self):
        self.worker.pace = "full"
        self.worker.cancelled.update(range(100))
        self.worker.jobs.put(None)
        self.thread.join(5)

    def ask(self, number, op="search", **fields):
        self.worker.hear(dict(fields, id=number, op=op))

    def test_hello_and_ping_and_rubbish(self):
        self.assertEqual(self.out.last(1)["ok"], {"protocol": 3, "analysis": 4, "renderer": 2})
        self.assertEqual(self.worker.networks.threads, 3)
        self.worker.read(['nonsense\n', '{"op": "ping"}\n', '[]\n', '{"id": 2, "op": "ping"}\n', '{"id": 3, "op": "x"}\n'])
        self.assertIs(self.out.last(2)["ok"], True)
        self.assertEqual(self.out.last(3)["error"], "failed")

    def test_cancel_ping_and_pace_during_a_job(self):
        begun = threading.Event()

        def endless(job, message):
            while True:
                job.step("separating", 7)
                begun.set()
                time.sleep(0.005)

        self.worker.do_refine = endless
        self.ask(5, "refine")
        self.assertTrue(begun.wait(5))
        self.ask(6, "ping")
        self.assertTrue(self.out.last(6)["ok"])
        self.worker.hear({"op": "pace", "pace": "gentle"})
        self.until(lambda: {"id": 5, "held": True} in self.out.messages())
        self.assertEqual(self.out.messages().count({"id": 5, "held": True}), 1)
        begin = time.monotonic()
        self.worker.hear({"op": "cancel", "job": 5})
        self.assertEqual(self.out.last(5)["error"], "cancelled")
        self.assertLess(time.monotonic() - begin, 1)
        self.assertIn({"id": 5, "phase": "separating", "percent": 7}, self.out.messages())

    def test_a_separation_that_has_to_wait_for_live_first_says_what_waits(self):
        self.worker.hear({"op": "pace", "pace": "gentle"})
        self.worker.do_refine = lambda job, message: job.step("separating", 0)
        self.ask(5, "refine")
        self.until(lambda: {"id": 5, "held": True} in self.out.messages())
        said = [m for m in self.out.messages() if m["id"] == 5]
        self.assertEqual(said, [{"id": 5, "phase": "separating", "percent": 0}, {"id": 5, "held": True}])

    def test_cancel_does_not_wait_for_a_deaf_job(self):
        free = threading.Event()
        self.addCleanup(free.set)
        self.worker.do_search = lambda job, message: free.wait(20) and job.say(late=True)
        self.ask(7, text="x")
        self.worker.hear({"op": "cancel", "job": 7})
        begin = time.monotonic()
        self.assertEqual(self.out.last(7)["error"], "cancelled")
        self.assertLess(time.monotonic() - begin, 2)
        free.set()
        self.worker.do_search = lambda job, message: []
        self.ask(8, text="y")
        self.assertEqual(self.out.last(8)["ok"], [])
        self.assertNotIn({"id": 7, "late": True}, self.out.messages())

    def test_a_long_step_still_shows_life_but_not_for_ever(self):
        free = threading.Event()
        self.addCleanup(free.set)

        def slow(job, message):
            job.step("beat", 40)
            free.wait(20)

        self.worker.do_search = slow
        clock = Clock()
        with patch.object(studio_daemon, "time", clock):
            self.ask(9, text="x")
            said = {"id": 9, "phase": "beat", "percent": 40}
            self.until(lambda: self.out.messages().count(said) == 1)
            clock.now += studio_daemon.SILENT + 1
            self.until(lambda: self.out.messages().count(said) == 2)
            clock.now += studio_daemon.STUCK
            looked = clock.looks
            self.until(lambda: clock.looks > looked + 3)
            self.assertEqual(self.out.messages().count(said), 2)
            free.set()
            self.out.last(9)

    def until(self, true):
        end = time.monotonic() + 10
        while not true():
            self.assertLess(time.monotonic(), end, "nothing happened")
            time.sleep(0.005)

    def test_reasons(self):
        def wrapped(inner):
            """As yt-dlp hands errors on."""
            error = type("DownloadError", (type("YoutubeDLError", (Exception,), {}),), {})("https://secret.example/path")
            error.exc_info = (type(inner), inner, None)
            return error

        offline = URLError(socket.gaierror(-2, "unknown name"))
        for error, code in (
            (Trouble("too_long"), "too_long"),
            (offline, "offline"),
            (wrapped(offline), "offline"),
            (URLError(socket.timeout()), "slow"),
            (HTTPError("https://secret.example", 403, "no", {}, io.BytesIO()), "refused"),
            (wrapped(ValueError("private")), "refused"),
            (wrapped(ValueError("Sign in to confirm you\u2019re not a bot.")), "blocked"),
            (OSError(errno.ENOSPC, "full"), "space"),
            (KeyError("C:/Users/name"), "failed"),
        ):
            with self.subTest(code=code):
                self.assertEqual(studio_daemon.reason(error), code)

    def test_search_can_return_before_optional_metadata(self):
        release = threading.Event()
        finished = threading.Event()

        def delayed(text, songs):
            release.wait(7)
            finished.set()

        with patch.object(studio_daemon, "youtube") as client:
            client.return_value.__enter__.return_value.extract_info.return_value = {
                "entries": [{"id": "test", "duration": 180}]}
            self.worker.search_music = delayed
            try:
                started = time.monotonic()
                result = self.worker.do_search(None, {"text": "test"})
                self.assertLess(time.monotonic() - started, 2)
                self.assertEqual(result[0]["id"], "test")
                self.assertFalse(finished.is_set())
            finally:
                release.set()
                self.assertTrue(finished.wait(2))

    def test_search_answers_what_the_site_said(self):
        entries = [None] + [{"id": str(k), "title": "T", "duration": 200, "url": "https://secret.example"} for k in range(9)]

        song = {"id": "5", "title": "Open Water (Album)", "track": "Open Water", "artists": ["Ida", "Holm"], "channel": "Label",
                "duration": 201, "url": "https://secret.example"}
        asked = []

        class Client:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def extract_info(self, text, download):
                assert not download
                asked.append(text)
                if text.startswith("ytsearch8:"):
                    return {"entries": entries}
                if "/search?" in text:
                    return {"entries": iter([{"id": "5"}] if "water" in text else [])}
                return song

        with patch.object(studio_daemon, "youtube", lambda **options: Client()):
            self.ask(4, text="open wäter & co")
            self.assertEqual(len(self.out.last(4)["ok"]), 9)  # The music search has nothing. That doesn't matter.
            asked.clear()
            self.ask(5, text="open water")
            found = self.out.last(5)["ok"]
            self.assertEqual(sorted(asked), ["https://music.youtube.com/search?q=open+water#songs",
                                             "https://www.youtube.com/watch?v=5", "ytsearch8:open water"])
            self.assertIs(self.worker.find("5"), song)  # The download goes on with the same answer.
            self.assertEqual(len(asked), 3)
            asked.clear()
            self.ask(6, text="open water", quick=True)
            self.assertEqual((asked, len(self.out.last(6)["ok"])), (["ytsearch8:open water"], 9))
            # The music search knows the recording, but not its length. The list has it, so only the mark is added.
            song.clear()
            self.worker.streams.clear()
            self.ask(7, text="open water")
            marked = self.out.last(7)["ok"]
            self.assertEqual((len(marked), marked[0]["id"], marked[0]["title"], marked[0]["duration"], marked[0]["song"]),
                             (9, "5", "T", 200, True))
        keys = {"id", "title", "channel", "uploader", "description", "duration", "live_status", "view_count",
                "channel_is_verified"}
        self.assertEqual([entry["id"] for entry in found], ["5", "0", "1", "2", "3", "4", "6", "7", "8"])
        self.assertEqual((set(found[0]), set(found[1])), (keys | {"song"}, keys))
        self.assertEqual((found[0]["title"], found[0]["channel"], found[0]["song"]), ("Open Water", "Ida, Holm", True))

    def song(self, times, sound="stems", beat=True, **wish):
        """Ask for a song whose recording is in the cache already. Returns (message, answer, recording)."""
        data = drums(times, 4)
        np.save(self.folder / "source.npy", data)
        (self.folder / "source.json").write_text(json.dumps({"title": "Bühne", "channel": "Band"}), encoding="utf-8")
        if beat:
            np.save(self.folder / "beat-3.npy", network(data, times, 4))
        if sound == "stems":
            stems = np.zeros((6, len(data), 2), "<i2")
            stems[1] = data // 2
            stems[4] = data - data // 2
            np.save(self.folder / "stems.npy", stems)
        for old in self.folder.glob("chords-*.npy"):
            old.unlink()
        number = 20 + len(wish)
        self.ask(number, "prepare", source="yt:abcdefghijk", want=dict(WISH, **wish), known=None,
                 folder=str(self.folder), out=str(self.folder / "song.part"))
        return self.out.last(number), data

    def test_a_song_from_the_cache(self):
        times = beat_times(64, 120)
        message, data = self.song(times, "mix")
        ok = message["ok"]
        self.assertEqual(ok["recording"]["frames"], len(data))
        self.assertEqual((ok["recording"]["title"], len(ok["recording"]["print"])), ("Bühne", 64))
        self.assertEqual(ok["made"], dict(WISH, downbeat=0.8, meter=[4, 4], bpm=120, renderer=2))
        chart = ok["chart"]
        self.assertEqual((chart["tier"], chart["analysis"], chart["start"], chart["map"][0]), ("pro", 4, 4.0, [4.0, 0.8]))
        self.assertEqual([row[2:5] for row in chart["chords"]], [[0, 0, "maj"]])
        self.assertEqual(chart["chords"][0][0], chart["start"])
        self.assertEqual(chart["chords"][-1][1], chart["beats"])
        for one, two in zip(chart["chords"], chart["chords"][1:]):
            self.assertEqual(one[1], two[0])
        with wave.open(str(self.folder / "song.part"), "rb") as file:
            self.assertEqual(file.getnframes(), ok["wav"]["frames"])
            self.assertFalse(any(file.readframes(2 * RATE - 2)))
        self.assertEqual((self.folder / "song.part").stat().st_size, 44 + 4 * ok["wav"]["frames"])

    def test_the_recording_comes_before_anybody_listens_to_it(self):
        """The song is in Live as soon as it is downloaded. Beat and chords take many times longer."""
        data = drums(beat_times(32, 120), 4)
        info = {"title": "Bühne", "channel": "Band"}
        asked = []

        def decode(job, sound, file):
            asked.append(sound)
            file.write(bytes(128) + data.tobytes())
            return len(data)

        with patch.object(self.worker, "find", return_value=info), patch.object(self.worker, "download", return_value=b"m4a"), \
                patch.object(studio_daemon, "decode", decode), patch("song_audio.hear", side_effect=AssertionError):
            wish = dict(source="yt:abcdefghijk", known=None, folder=str(self.folder))
            self.ask(40, "fetch", offset=1.5, out=str(self.folder / "draft.part"), **wish)
            ok = self.out.last(40)["ok"]
            self.assertEqual((ok["recording"]["title"], ok["recording"]["frames"]), ("Bühne", len(data)))
            with wave.open(str(self.folder / "draft.part"), "rb") as file:
                self.assertEqual((file.getnframes(), file.getframerate()), (ok["wav"]["frames"], RATE))
                self.assertEqual(file.readframes(9999999), data[round(1.5 * RATE):].tobytes())
            self.ask(41, "fetch", offset=0.0, out=None, **wish)  # Only into the cache, where it is already.
            self.assertEqual(self.out.last(41)["ok"]["wav"]["frames"], len(data))
            self.ask(42, "fetch", offset=9.0, out=None, **wish)
            self.assertEqual(self.out.last(42)["error"], "audio")  # Hardly anything would be left of it.
        self.assertEqual((asked, self.listened), ([b"m4a"], []))
        self.assertEqual(sorted(path.name for path in self.folder.iterdir()), ["draft.part", "source.json", "source.npy"])

    def test_a_recording_is_listened_to_once(self):
        times = beat_times(64, 120)
        self.song(times, "mix")
        self.assertEqual(len(self.listened), 1)
        self.ask(60, "prepare", source="yt:abcdefghijk", want=dict(WISH, downbeat=1.3), known=None,
                 folder=str(self.folder), out=str(self.folder / "song.part"))
        self.assertIn("ok", self.out.last(60))
        self.assertEqual(len(self.listened), 1)

    def test_muting_changes_the_music_but_not_the_chart(self):
        times = beat_times(64, 120)
        plain, _ = self.song(times)
        loud = (self.folder / "song.part").read_bytes()
        muted, _ = self.song(times, mute=["bass"])
        self.assertNotEqual(loud, (self.folder / "song.part").read_bytes())
        self.assertEqual(muted["ok"]["chart"], plain["ok"]["chart"])
        self.assertEqual(plain["ok"]["chart"]["tier"], "pro")

    def test_refine_keeps_the_time_and_changes_the_chords(self):
        times = beat_times(64, 120)
        first, _ = self.song(times, "mix")
        stems = np.zeros((6, len(np.load(self.folder / "source.npy")), 2), "<i2")
        np.save(self.folder / "stems.npy", stems)
        self.ask(50, "refine", source="yt:abcdefghijk", made=first["ok"]["made"], chart=first["ok"]["chart"], folder=str(self.folder))
        chart = self.out.last(50)["ok"]["chart"]
        self.assertEqual(chart["tier"], "pro")
        for name in ("bpm", "meter", "beats", "start", "lock", "map"):
            self.assertEqual(chart[name], first["ok"]["chart"][name])

    def test_a_file_that_missed_the_grid_keeps_its_own_time(self):
        # A plain function: a Mock would remember the mapped file, and Windows can't write a file that is still mapped.
        with patch("song_audio.measure", lambda *args: (3.0, 40.0, 30)):
            message, _ = self.song(beat_times(64, lambda k: 118 + k / 16), "mix")
        self.assertFalse(message["ok"]["made"]["lock"])
        self.assertFalse(message["ok"]["chart"]["lock"])
        self.assertIn("alignment", message["ok"]["unsure"])

    def test_a_changed_source_is_fetched_again(self):
        times = beat_times(64, 120)
        data = drums(times, 4)
        np.save(self.folder / "source.npy", data)
        (self.folder / "source.json").write_text('{"title": "", "channel": ""}', encoding="utf-8")
        seen = {"frames": len(data), "print": studio_daemon.fingerprint(data)}
        job = studio_daemon.Job(self.worker, {"id": 30})
        self.assertEqual(self.worker.recording(job, "yt:abcdefghijk", self.folder, seen)[1]["frames"], len(data))
        with patch.object(self.worker, "find", side_effect=Trouble("refused")), self.assertRaises(Trouble):
            self.worker.recording(job, "yt:abcdefghijk", self.folder, dict(seen, frames=len(data) + 99999))

    def test_the_header_of_a_growing_file(self):
        path = self.folder / "x.npy"
        path.write_bytes(studio_daemon.header(3) + np.arange(6, dtype="<i2").tobytes())
        self.assertEqual(np.load(path).tolist(), [[0, 1], [2, 3], [4, 5]])


@unittest.skipUnless(NUMPY, "Optional Studio analysis dependency")
class Sections(unittest.TestCase):
    def music(self, seconds):
        """A deep note and a high chord."""
        t = np.arange(RATE) / RATE
        return [stereo(np.tile(level * sum(np.sin(2 * np.pi * f * t) for f in notes), seconds))
                for level, notes in ((0.1, (65.4,)), (0.2, (246.9, 293.7, 392.0)))]

    def test_parts_that_sound_alike_get_the_same_letter(self):
        """From the first full bar to the end of the music."""
        quiet, loud = self.music(16)
        data = np.concatenate([quiet, loud, quiet])
        chart = {"meter": [4, 4], "start": 4.0, "beats": 98.5, "map": [[4.0, 0.0], [98.5, 47.25]]}
        self.assertEqual(song_audio.sections(data, chart), [[4.0, 36.0, "A"], [36.0, 68.0, "B"], [68.0, 98.5, "A"]])

    def test_a_song_of_many_parts_and_one_of_a_few_beats(self):
        chart = {"meter": [4, 4], "start": 4.0, "beats": 4 + 20 * 16, "map": [[4.0, 0.0], [324.0, 160.0]]}
        self.assertEqual(len(song_audio.sections(np.concatenate(self.music(8) * 10), chart)), 16)
        chart = {"meter": [12, 4], "start": 12.0, "beats": 17.0, "map": [[12.0, 0.0], [17.0, 2.5]]}
        with warnings.catch_warnings():
            warnings.simplefilter("error")  # Not even half a bar, so there was nothing to compare.
            self.assertEqual(song_audio.sections(self.music(8)[0], chart), [[12.0, 17.0, "A"]])


class Answer(io.BytesIO):
    """A piece of a file as the sound server sends it."""

    def __init__(self, data, status, headers, url):
        super().__init__(data)
        self.status, self.headers, self.url = status, headers, url


@unittest.skipUnless(NUMPY, "Optional Studio analysis dependency")
class Download(unittest.TestCase):
    URL = "https://r1.googlevideo.com/x"

    def setUp(self):
        self.data = np.random.default_rng(1).bytes(300_001)
        self.info = {"url": self.URL, "filesize": len(self.data), "http_headers": {"User-Agent": "x"}}
        self.worker = studio_daemon.Worker(Lines())
        self.job = studio_daemon.Job(self.worker, {"id": 1})
        self.ranges = self.lie = self.moved = False
        self.asked = []

    def serve(self, request, timeout):
        part = request.get_header("Range")
        self.asked.append(part)
        url = "https://elsewhere.example/x" if self.moved else self.URL
        if part and self.ranges:
            a, b = (int(n) for n in part[6:].split("-"))
            where = f"bytes {a + self.lie}-{b}/{len(self.data)}"
            return Answer(self.data[a : b + 1], 206, {"Content-Range": where}, url)
        return Answer(self.data, 200, {"Content-Length": str(len(self.data))}, url)

    def get(self):
        with patch("urllib.request.urlopen", self.serve), patch.object(studio_daemon, "with_client", return_value=b"client"):
            return bytes(self.worker.download(self.job, self.info))

    def test_eight_parts(self):
        self.ranges = True
        self.assertEqual(self.get(), self.data)
        self.assertEqual(len(self.asked), 8)

    def test_one_piece_if_parts_are_not_served_or_wrong(self):
        self.assertEqual(self.get(), self.data)
        self.assertIsNone(self.asked[-1])
        self.ranges = self.lie = True
        self.assertEqual(self.get(), self.data)

    def test_no_other_server_is_trusted(self):
        self.ranges = self.moved = True
        self.assertEqual(self.get(), b"client")
        self.info["url"] = "http://r1.googlevideo.com/x"
        self.asked.clear()
        self.assertEqual(self.get(), b"client")
        self.assertEqual(self.asked, [])

    def test_a_download_that_stands_still_goes_another_way(self):
        """A server that keeps the line open and sends nothing. The song after this one would wait for ever."""
        free, waited = threading.Event(), []
        clock = type("clock", (), {"monotonic": staticmethod(lambda: 20 * time.monotonic()), "sleep": time.sleep})
        self.addCleanup(free.set)

        class Dead(Answer):
            def read1(self, size):
                if not free.wait(5):
                    waited.append(1)
                raise TimeoutError

        serve = self.serve

        def dead(request, timeout):
            answer = serve(request, timeout)
            return Dead(b"", 206, answer.headers, answer.url) if answer.status == 206 else answer

        self.ranges, self.serve = True, dead
        with patch.object(studio_daemon, "time", clock):
            self.assertEqual(self.get(), self.data)
        self.assertIsNone(self.asked[-1])  # In one piece, after the eight.
        self.assertEqual(waited, [])  # It didn't sit there until the lines gave up by themselves.

    def test_a_cancelled_download_ends(self):
        self.ranges = True
        self.worker.cancelled.add(1)
        with self.assertRaises(studio_daemon.Cancelled):
            self.get()


@unittest.skipUnless(NUMPY and get_ffmpeg_exe, "needs numpy and imageio-ffmpeg")
class Sound(unittest.TestCase):
    """What goes through FFmpeg, with the real program."""

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        shutil.copy(get_ffmpeg_exe(), Path(folder.name) / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg"))
        tools = patch.object(studio_audio, "TOOLS", Path(folder.name))
        tools.start()
        cls.addClassCleanup(tools.stop)

    RAW = ["-f", "s16le", "-ar", "44100", "-ac", "2", "-i", "pipe:0"]

    def setUp(self):
        self.started = started = []

        class Program(subprocess.Popen):
            def __init__(self, command, **more):
                self.command, self.more = command, more
                started.append(self)
                super().__init__(command, **more)

        programs = patch.object(subprocess, "Popen", Program)
        programs.start()
        self.addCleanup(programs.stop)

    def test_every_recording_becomes_stereo_at_44_1_khz(self):
        """Here from one channel at 24 kHz: a second of a tone at 441 Hz, so 882 times through zero."""
        file = io.BytesIO()
        with wave.open(file, "wb") as sound:
            sound.setparams((1, 2, 24000, 0, "NONE", "NONE"))
            sound.writeframes(np.rint(9000 * np.sin(2 * np.pi * 441 * np.arange(24000) / 24000)).astype("<i2").tobytes())
        out = np.concatenate(list(studio_audio.ffmpeg(["-i", "pipe:0"], [file.getvalue()])))
        self.assertEqual(out.shape, (RATE, 2))
        self.assertTrue(np.array_equal(out[:, 0], out[:, 1]))
        self.assertAlmostEqual(np.count_nonzero(np.diff(np.sign(out[100:-100, 0] + 0.5))), 878, delta=2)

    def test_a_file_that_is_no_music(self):
        with self.assertRaises(Trouble) as caught:
            list(studio_audio.ffmpeg(["-i", "pipe:0"], [b"<html>Not found</html>" * 999]))
        self.assertEqual(caught.exception.code, "audio")

    def test_a_download_can_not_send_ffmpeg_anywhere(self):
        """A file can name other files and addresses. FFmpeg may open nothing but the pipe, and shows no window."""
        list(studio_audio.ffmpeg(self.RAW, [bytes(400)]))
        program, = self.started
        self.assertEqual(program.command[program.command.index("-protocol_whitelist") + 1], "pipe")
        self.assertLess(program.command.index("-protocol_whitelist"), program.command.index("-i"))  # Later it means the output.
        self.assertEqual(program.more["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def test_a_song_that_is_stopped_leaves_nothing_behind(self):
        """No FFmpeg, no pipe and no thread, wherever it was."""
        class Stopped(Exception):
            pass

        def check():
            asked.append(1)
            if len(asked) == 3:
                raise Stopped

        asked, before = [], set(threading.enumerate())
        with self.assertRaises(Stopped):
            for _ in studio_audio.ffmpeg(self.RAW, (bytes(4 * RATE) for _ in range(60)), check):
                pass
        program, = self.started
        self.assertIsNotNone(program.poll())
        self.assertTrue(program.stdin.closed and program.stdout.closed)
        self.assertEqual(set(threading.enumerate()) - before, set())

    def test_music_in_another_key_keeps_its_time(self):
        """The filter gives some music too late and some too early. A stroke every half second, on a held tone of 441 Hz."""
        data = strokes(np.arange(0.5, 6), [(0, 0.5), (0.5, 0.5)])
        t = np.arange(round(5.5 * RATE)) / RATE
        data[: len(t)] += np.rint(1500 * np.sin(2 * np.pi * 441 * t)).astype("<i2")[:, None]
        for half_tones, times_through_zero in ((-12, 0.5), (-5, 0.749), (5, 1.335), (12, 2)):
            with self.subTest(half_tones=half_tones):
                out = np.concatenate(list(studio_audio.pitched([data[: 3 * RATE], data[3 * RATE :]], half_tones)))[:, 0].astype(int)
                late = [np.argmax(abs(out[round((at - 0.05) * RATE) :][:9000]) > 6000) / RATE - 0.05 for at in np.arange(0.5, 5, 0.5)]
                self.assertLess(abs(np.median(late)), 0.004)
                held = out[round(0.7 * RATE) : round(0.95 * RATE)]
                self.assertAlmostEqual(np.count_nonzero(np.diff(np.sign(held + 0.5))) / 220.5, times_through_zero, delta=0.03)

    def test_an_error_of_the_source_is_not_the_end_of_the_music(self):
        """FFmpeg can't tell. It would finish a song that stops in the middle, and nobody would know."""
        def blocks():
            yield bytes(4 * RATE)
            raise OSError("the disk is gone")

        with self.assertRaisesRegex(OSError, "the disk is gone"):
            list(studio_audio.ffmpeg(self.RAW, blocks()))


class Runtime:
    """Stands in for ONNX Runtime where a test brings its own networks."""

    class RunOptions:
        terminate = False

        def add_run_config_entry(self, name, value):
            pass


@unittest.skipUnless(NUMPY, "Optional Studio analysis dependency")
class Parts(unittest.TestCase):
    def test_separated_parts_join_without_seams(self):
        class Network:
            def run(self, _, feed):
                return [np.repeat(feed["mix"][:, None] / 6, 6, axis=1)]

        rng = np.random.default_rng(2)
        data = rng.integers(-20000, 20000, (700_000, 2)).astype("<i2")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "stems.npy"
            steps = []
            separate(data, path, Network(), steps.append)
            stems = np.load(path)
            self.assertEqual(stems.shape, (6, 700_000, 2))
            self.assertLessEqual(abs(Mix(stems, ("drums", "bass", "other", "vocals", "guitar", "keys"))[:] - data).max(), 4)
            self.assertEqual([p.name for p in Path(folder).iterdir()], ["stems.npy"])
        self.assertEqual(steps[0], 0)

    def test_two_parts_that_differ_go_over_into_each_other(self):
        """And what the note calls finished is on the disk, because this process can be ended at any moment."""
        class Network:
            runs = 0

            def run(self, _, feed):
                self.runs += 1
                if self.runs == 2:  # The first part of the last instrument.
                    written.extend(np.fromfile(folder / "stems.npy.part", "<i2")[-2 * 1300 :][: 2 * 1000])
                return [np.full((1, 6, 2, 1000), 0.1 * self.runs, "f")]

        written = []
        with tempfile.TemporaryDirectory() as folder, patch.multiple(studio_audio, SIZE=1000, OVERLAP=250):
            folder = Path(folder)
            separate(np.ones((1300, 2), "<i2"), folder / "stems.npy", Network())
            stems = np.load(folder / "stems.npy")
        self.assertEqual(written, [3277] * 2000)
        self.assertLess(abs(np.diff(stems.astype(int), axis=1)).max(), 15)  # 3277 in 250 steps.
        self.assertEqual((stems[0, 0, 0], stems[0, -1, 0]), (3277, 6553))

    def test_an_interrupted_separation_goes_on_from_the_finished_parts(self):
        class Network:
            def __init__(self, fail_at=0):
                self.runs, self.fail_at = 0, fail_at

            def run(self, _, feed):
                self.runs += 1
                if self.runs == self.fail_at:
                    raise Trouble("memory")
                mix = feed["mix"]
                return [mix[:, None] * np.linspace(0.05, 0.3, 6, dtype="f")[None, :, None, None]]

        data = np.random.default_rng(5).integers(-20000, 20000, (1_100_000, 2)).astype("<i2")
        with tempfile.TemporaryDirectory() as folder:
            whole = Network()
            separate(data, Path(folder) / "whole.npy", whole)
            path = Path(folder) / "stems.npy"
            with self.assertRaises(Trouble):
                separate(data, path, Network(fail_at=3))
            self.assertFalse(path.exists())
            again, steps = Network(), []
            separate(data, path, again, steps.append)
            self.assertEqual(again.runs, whole.runs - 2)
            self.assertGreater(steps[0], 0)  # The bar starts where the work stopped.
            self.assertTrue(np.array_equal(np.load(path), np.load(Path(folder) / "whole.npy")))
            self.assertEqual(sorted(p.name for p in Path(folder).iterdir()), ["stems.npy", "whole.npy"])
            # What is left of another recording is not used.
            path.unlink()
            with self.assertRaises(Trouble):
                separate(data, path, Network(fail_at=3))
            fresh = Network()
            separate(data[:900_000], path, fresh)
            self.assertEqual(np.load(path).shape, (6, 900_000, 2))
            self.assertEqual(fresh.runs, 4)

    def test_what_a_separation_leaves_behind(self):
        """Nothing on a full disk, where it would only keep the disk full, and no scraps of one that was killed."""
        class Network:
            runs = 0

            def run(self, _, feed):
                self.runs += 1
                if self.runs == self.full:
                    raise OSError(errno.ENOSPC, "full")
                return [np.repeat(feed["mix"][:, None], 6, axis=1)]

        data = np.random.default_rng(5).integers(-9000, 9000, (700_000, 2)).astype("<i2")
        with tempfile.TemporaryDirectory() as folder:
            path, network = Path(folder) / "stems.npy", Network()
            network.full = 3
            with self.assertRaises(OSError):
                separate(data, path, network)
            self.assertEqual(list(Path(folder).iterdir()), [])
            (Path(folder) / "stems.npy.done.new").write_bytes(b"half a note")
            separate(data[:300_000], path, network)
            self.assertEqual([left.name for left in Path(folder).iterdir()], ["stems.npy"])

    def test_a_note_that_can_not_be_used_starts_from_the_beginning(self):
        class Network:
            def __init__(self, fail_at=0):
                self.runs, self.fail_at = 0, fail_at

            def run(self, _, feed):
                self.runs += 1
                if self.runs == self.fail_at:
                    raise Trouble("memory")
                return [np.repeat(feed["mix"][:, None] / 6, 6, axis=1)]

        data = np.random.default_rng(5).integers(-9000, 9000, (700_000, 2)).astype("<i2")
        louder = data // 2 * 3
        with tempfile.TemporaryDirectory() as folder:
            path, part, note = (Path(folder) / name for name in ("stems.npy", "stems.npy.part", "stems.npy.done"))
            for name, damage in (("a damaged note", lambda: note.write_bytes(b"PK\3\4" + bytes(99))),
                                 ("an empty note", lambda: note.write_bytes(b"")),
                                 ("a sound that is too short", lambda: os.truncate(part, 999))):
                with self.subTest(name):
                    with self.assertRaises(Trouble):
                        separate(data, path, Network(fail_at=3))
                    damage()
                    network = Network()
                    with warnings.catch_warnings(record=True) as said:
                        warnings.simplefilter("always")
                        separate(data, path, network)
                    self.assertEqual((network.runs, [str(one.message) for one in said]), (3, []))  # Windows can't delete an open file.
            with self.assertRaises(Trouble):
                separate(data, path, Network(fail_at=3))
            separate(louder, path, Network())  # As long as the other recording, but not the same.
            self.assertLessEqual(abs(np.load(path)[:, ::1000].astype(int).sum(0) - louder[::1000]).max(), 4)

    def test_some_instruments_together(self):
        stems = np.arange(6 * 20 * 2).reshape(6, 20, 2).astype("<i2") * 50
        both = Mix(stems, ("bass", "keys"))
        self.assertEqual(len(both), 20)
        self.assertEqual(both[3:5].tolist(), (stems[1, 3:5] + stems[5, 3:5]).tolist())
        self.assertEqual(Mix(np.full((6, 4, 2), 20000, "<i2"), ("drums", "vocals"))[:].max(), 32767)  # Loud, but no crack.

    def test_a_new_recording_drops_the_parts_of_the_old_one(self):
        worker = studio_daemon.Worker(io.StringIO())
        with tempfile.TemporaryDirectory() as folder:
            for name in ("stems.npy.part", "stems.npy.done", "beat-3.npy"):
                (Path(folder) / name).write_bytes(b"old")
            with self.assertRaises(Trouble):  # Not an address it knows, so nothing is fetched.
                worker.recording(None, "file:x", Path(folder), None)
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_no_memory_is_called_no_memory(self):
        self.assertEqual(studio_daemon.reason(MemoryError()), "memory")

        class Session:
            def run(self, *_):
                raise RuntimeError("Failed to allocate memory for requested buffer of size 123456")

        with patch.dict(sys.modules, onnxruntime=Runtime):
            for words, make in (("while it works", lambda *key: Session()), ("while it loads", RuntimeError("bad allocation")),
                                ("in Python", MemoryError())):
                with self.subTest(words), patch("studio_audio.session_for", side_effect=make), self.assertRaises(Trouble) as caught:
                    Networks("cpu")("x").run(None, {})
                self.assertEqual(caught.exception.code, "memory")

    @unittest.skipUnless(importlib.util.find_spec("onnxruntime"), "needs onnxruntime")
    def test_how_a_network_is_started(self):
        """With the real ONNX Runtime and a network that hands on what it gets. The separator gets no arena: that keeps what a
        run needed, also while the separation waits for Live."""
        from cover_card import FLOAT, _int, _node, _port, _put

        graph = [_node("Identity", "mix", "stems"), _put(2, "g"), _port(11, "mix", FLOAT, (1, 2)), _port(12, "stems", FLOAT, (1, 2))]
        network, cuts = b"".join([_int(1, 8), _put(7, *graph), _put(8, _int(2, 13))]), []
        with tempfile.TemporaryDirectory() as folder, patch.object(studio_audio, "TOOLS", Path(folder)), \
                patch("song_chords.cut", lambda file, many: cuts.append(many) or file):
            for name, arena in (("logmel.onnx", True), (SEPARATOR, False), (CHORDS, True)):
                (Path(folder) / name).write_bytes(network)
                session = studio_audio.session_for(name, threads=3, many=4)
                about = session.get_session_options()
                self.assertEqual((about.intra_op_num_threads, about.enable_cpu_mem_arena, about.enable_mem_pattern), (3, arena, False))
                self.assertEqual(session.run(None, {"mix": np.float32([[1, 2]])})[0].tolist(), [[1, 2]])
        self.assertEqual(cuts, [4])  # Only the file with the chord networks holds more than one.

    @unittest.skipUnless(sys.platform == "linux" and importlib.util.find_spec("onnxruntime"), "needs onnxruntime and /proc")
    def test_the_memory_of_a_run_is_given_back(self):
        """This process stays as long as Third Hand is open, beside Live. Here a network needs 200 MB for a moment."""
        from cover_card import FLOAT, LONG, _int, _node, _port, _put

        def memory():
            return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1e6

        # The first piece that a network takes always stays with it. Here that is the small answer of Abs.
        graph = [_node("Abs", "size", "n"), _node("ConstantOfShape", "n", "big"), _node("ReduceMax", "big", "stems"), _put(2, "g"),
                 _port(11, "size", LONG, (1,)), _port(12, "stems", FLOAT, (1,))]
        with tempfile.TemporaryDirectory() as folder, patch.object(studio_audio, "TOOLS", Path(folder)):
            for name in ("logmel.onnx", SEPARATOR):
                with self.subTest(name):
                    (Path(folder) / name).write_bytes(b"".join([_int(1, 8), _put(7, *graph), _put(8, _int(2, 13))]))
                    networks = Networks()
                    networks.load(name)
                    before = memory()
                    self.assertEqual(networks(name).run(None, {"size": np.int64([50_000_000])})[0].tolist(), [0])
                    self.assertLess(memory() - before, 50)

    def test_only_the_separator_gets_the_card_and_only_with_enough_memory(self):
        """The fast way needs 5 GB for a moment, on a graphics card too. An 8 GB PC with Live open does not have them."""
        built = []

        def build(name, card, threads, small, **more):
            built.append((name, card, threads, small, more))
            return object()

        with patch("studio_audio.session_for", build):
            for left, provider, name, gentle in (
                    (2500, "cpu", SEPARATOR, False), (9000, "cpu", SEPARATOR, False), (None, "cpu", SEPARATOR, False),
                    (2500, "dml", SEPARATOR, False), (9000, "dml", SEPARATOR, False), (9000, "dml", SEPARATOR, True),
                    (2500, "dml", "logmel.onnx", False), (9000, None, CHORDS, True)):
                networks = Networks(provider, 4)
                networks.gentle = gentle
                with patch("studio_audio.free_memory", lambda: left):
                    networks.load(name)
        self.assertEqual(built, [
            (SEPARATOR, "", 4, True, {}), (SEPARATOR, "", 4, False, {}), (SEPARATOR, "", 4, False, {}),
            (SEPARATOR, "", 4, True, {}), (SEPARATOR, "dml", 4, False, {}), (SEPARATOR, "", 1, False, {}),
            ("logmel.onnx", "", 4, False, {}), (CHORDS, "", 1, False, {"many": 5})])
        with patch("studio_audio.session_for", build):
            Networks("cpu", 2).load(CHORDS)
        self.assertEqual(built[-1], (CHORDS, "", 2, False, {"many": 3}))  # A slower PC asks three of the five.

    def test_a_card_that_does_not_start_is_noticed(self):
        """ONNX Runtime goes on with the processor and says nothing."""
        asked = {}

        class Session:
            def __init__(self, model, options, **more):
                asked.update(more)

            def disable_fallback(self):
                asked["fallback"] = False  # Else it would do that in the middle of a song too.

            def get_providers(self):
                return ["CPUExecutionProvider"]

        ort = type("ort", (), {"SessionOptions": type("o", (), {}), "InferenceSession": Session})
        with patch.dict(sys.modules, onnxruntime=ort):
            studio_audio.session_for(SEPARATOR, small=True)
            self.assertEqual(
                asked, {"disabled_optimizers": ["ConstantFolding"], "providers": ["CPUExecutionProvider"], "fallback": False})
            with patch("studio_audio.free_memory", lambda: 9000), self.assertRaises(Trouble) as caught:
                Networks("dml").load(SEPARATOR)
        self.assertEqual(caught.exception.code, "gpu")
        self.assertEqual(asked["providers"], ["DmlExecutionProvider", "CPUExecutionProvider"])

    def test_a_vendor_that_windows_has_does_the_work(self):
        """Windows ML 2 as its package describes it: a catalog, a library that joins the process, and the devices for it."""
        log = []

        class One:
            ready_state, library_path = 0, "nv.dll"

            def __init__(self, name, state=0):
                self.name, self.ready_state = name, state

            def ensure_ready(self):
                log.append(("ready", self.name))

        class Catalog:
            def __init__(self):
                log.append("catalog")

            def find_all_providers(self):
                return [One("NvTensorRTRTXExecutionProvider"), One("OpenVINOExecutionProvider", 2)]

        class Options:
            def add_provider_for_devices(self, devices, options):
                log.append(("card", [d.number for d in devices]))

        class Session:
            def __init__(self, model, options, **more):
                assert not more, more

            disable_fallback = staticmethod(lambda: None)
            get_providers = staticmethod(lambda: ["NvTensorRTRTXExecutionProvider", "CPUExecutionProvider"])

        def card(number, kind, order):
            about = type("about", (), {"type": kind, "metadata": {"DxgiHighPerformanceIndex": order}})
            return type("device", (), {"ep_name": "NvTensorRTRTXExecutionProvider", "device": about, "number": number})

        ort = type("ort", (), {
            "SessionOptions": Options, "InferenceSession": Session, "OrtHardwareDeviceType": type("k", (), {"GPU": 1}),
            "get_ep_devices": lambda: [card(3, 2, "0"), card(1, 1, "1"), card(2, 1, "0")],
            "register_execution_provider_library": lambda name, path: log.append(("library", name, path))})
        wml = type("windowsml", (), {"EpCatalog": Catalog, "EpReadyState": type("s", (), {"NotPresent": 2})})
        with patch.dict(sys.modules, onnxruntime=ort, windowsml=wml), patch.object(studio_audio, "_catalog", None), \
                patch.object(studio_audio, "_joined", set()):
            # Intel's program would have to be downloaded for the whole PC first, so it isn't offered.
            self.assertEqual(list(studio_audio.vendors()), ["nvtensorrtrtxexecutionprovider"])
            for _ in range(2):
                studio_audio.session_for(SEPARATOR, "nvtensorrtrtxexecutionprovider")
            with self.assertRaises(KeyError):
                studio_audio.session_for(SEPARATOR, "openvinoexecutionprovider")
        self.assertEqual(log, ["catalog", ("ready", "NvTensorRTRTXExecutionProvider"),
                               ("library", "NvTensorRTRTXExecutionProvider", "nv.dll"), ("card", [2]), ("card", [2])])

    def test_the_test_of_a_card_compares_with_the_processor(self):
        class Network:
            def __init__(self, error=0.0):
                self.error = error

            def run(self, _, feed):
                return [np.stack([feed["mix"][0] * (share + self.error) for share in (0.1, 0.2, 0.3, 0.1, 0.1, 0.2)])[None]]

        with tempfile.TemporaryDirectory() as folder, patch("studio_audio.free_memory", lambda: 9000):
            file = Path(folder) / "answer.npy"
            with patch("studio_audio.session_for", lambda name, card: Network()):
                self.assertGreater(studio_audio.probe("cpu", file), 0)
                # Ten seconds until the first part is done, two for another.
                with patch("time.perf_counter", side_effect=[100, 110, 112]):
                    self.assertEqual(studio_audio.probe("dml", file), 90)
            for error in (0.05, float("nan")):
                with patch("studio_audio.session_for", lambda name, card: Network(error)), self.assertRaises(ArithmeticError):
                    studio_audio.probe("dml", file)
            with patch("studio_audio.free_memory", lambda: 3000), self.assertRaises(Trouble) as caught:
                studio_audio.probe("cpu", file)  # The card would not be used on this PC either, not today.
            self.assertEqual(caught.exception.code, "memory")

    def test_a_card_that_gives_no_numbers_is_not_believed(self):
        class Session:
            def run(self, *_):
                return [np.float32([0.1, float("nan")])]

        with patch.dict(sys.modules, onnxruntime=Runtime), patch("studio_audio.free_memory", lambda: 9000), \
                patch("studio_audio.session_for", lambda *key: Session()), self.assertRaises(Trouble) as caught:
            Networks("dml")(SEPARATOR).run(None, {})
        self.assertEqual(caught.exception.code, "gpu")

    def test_the_separator_tries_the_small_way_after_the_fast_one_found_no_memory(self):
        tried = []

        def build(name, gpu, threads, small):
            tried.append(small)
            if not small:
                raise RuntimeError(error)
            return "small"

        with patch("studio_audio.session_for", build), patch("studio_audio.free_memory", lambda: 9000):
            error = "bad allocation"
            self.assertEqual(Networks().load(SEPARATOR), ("small", ""))
            self.assertEqual(tried, [False, True])
            for provider, error, code in (("cpu", "the file is damaged", "failed"), ("dml", "out of memory", "gpu")):
                with self.subTest(error), self.assertRaises(Trouble) as caught:
                    Networks(provider).load(SEPARATOR)
                self.assertEqual(caught.exception.code, code)  # The host decides what comes after a card.
            self.assertEqual(tried, [False, True, False, False])

    def test_a_part_that_finds_no_memory_is_made_again_the_small_way(self):
        made = []

        class Session:
            def __init__(self, small):
                self.small = small

            def run(self, *_):
                if not self.small:
                    raise RuntimeError("bad allocation")
                return ["done"]

        def build(name, gpu, threads, small):
            made.append(small)
            return Session(small)

        with patch.dict(sys.modules, onnxruntime=Runtime), patch("studio_audio.session_for", build), \
                patch("studio_audio.free_memory", lambda: 9000):
            networks = Networks()
            self.assertEqual(networks(SEPARATOR).run(None, {}), ["done"])
            self.assertEqual(made, [False, True])
            networks.forget()
            networks.load(SEPARATOR)
            self.assertEqual(made[2:], [False])  # The next song may take the fast way again.

    def test_what_the_program_for_the_cards_answers(self):
        """In one line that stands out, because ONNX Runtime writes there too. An error is an answer, without an end."""
        def says(*words):
            with patch("sys.stdout", io.StringIO()) as out:
                studio_audio.main(*words)
            self.assertTrue(out.getvalue().startswith("RESULT "))
            return json.loads(out.getvalue()[7:])

        with patch("studio_audio.vendors", lambda: {"b": 1, "a": 2}):
            self.assertEqual(says("cards"), {"cards": ["a", "b"]})
        for error, answer in ((Trouble("memory"), "memory"), (RuntimeError("no such device"), "RuntimeError: no such device"),
                              (RuntimeError("x" * 999), "RuntimeError: " + "x" * 186)):
            with patch("studio_audio.probe", side_effect=error):
                self.assertEqual(says("probe", "dml", "file"), {"error": answer})
        with patch("studio_audio.probe", lambda card, file: 12.5):
            self.assertEqual(says("probe", "dml", "file"), {"seconds": 12.5})

    def test_what_belongs_to_a_complete_studio(self):
        """yt-dlp and the beat networks, and the chord network if it is there: an older add-on has none."""
        opened = []
        with tempfile.TemporaryDirectory() as folder, patch.object(studio_audio, "TOOLS", Path(folder)), \
                patch("studio_audio.session_for", opened.append), patch.dict(sys.modules, yt_dlp=type("yt", (), {"YoutubeDL": 1})):
            studio_audio.main("check")
            (Path(folder) / CHORDS).write_bytes(b"")
            studio_audio.main("check")
            self.assertEqual(opened, ["logmel.onnx", "beat_this_small0.onnx", "logmel.onnx", "beat_this_small0.onnx", CHORDS])
            with patch.dict(sys.modules, yt_dlp=None), self.assertRaises(ImportError):
                studio_audio.main("check")

    def test_free_memory_is_known_here(self):
        left = studio_audio.free_memory()
        if sys.platform == "darwin":  # Not known there. The separator starts the fast way, and small if that fails.
            self.assertIsNone(left)
            self.assertFalse(studio_audio.little_memory())
        else:
            self.assertTrue(50 < left < 1_000_000, left)  # MB

    def test_only_one_copy_of_a_network_is_loaded(self):
        networks = Networks()
        with patch("studio_audio.session_for", lambda *key: object()):
            self.assertIs(networks.load("x"), networks.load("x"))
            networks.gentle = True
            networks.load("x")
        self.assertEqual(list(networks._loaded), [("x", True)])

    def test_a_stopped_network_starts_again(self):
        class Session:
            def run(self, outputs, feed, options):
                log.append("run")
                if len(log) == 2:
                    networks.stop()
                if options.terminate:
                    raise RuntimeError
                return ["done"]

        log, networks = [], Networks()
        with patch.dict(sys.modules, onnxruntime=Runtime), patch("studio_audio.session_for", lambda *key: Session()):
            self.assertEqual(networks("x", lambda: log.append("may I")).run(None, {}), ["done"])
        self.assertEqual(log, ["may I", "run", "may I", "run"])

    def test_a_planted_module_is_not_loaded(self):
        """The folder of the app comes last on the path, so a numpy.py in it can't hide the real one."""
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            (app / "scripts").mkdir()
            for name in ("studio_audio.py", "studio_daemon.py", "song_audio.py", "song_chords.py"):
                (app / "scripts" / name).write_bytes((ROOT / "scripts" / name).read_bytes())
            (app / "chords.py").write_bytes((ROOT / "chords.py").read_bytes())
            (app / "numpy.py").write_text("raise SystemExit(9)")
            code = f"import runpy; runpy.run_path({str(app / 'scripts' / 'studio_daemon.py')!r}); print('fine')"
            done = subprocess.run([sys.executable, "-c", code], cwd=tempfile.gettempdir(), capture_output=True, text=True)
            self.assertEqual(done.stdout.strip(), "fine", done.stderr)


if __name__ == "__main__":
    unittest.main()
