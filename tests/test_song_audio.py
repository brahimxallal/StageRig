"""Bars, music and chords of the song worker, on generated songs whose answers are known.

The beat network is replaced by what it would say: a bump on every beat, about 10 ms late and never exact.
"""

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT)]
NUMPY = importlib.util.find_spec("numpy")
if NUMPY:
    import numpy as np
    from song_audio import FPS, RATE, decide, frames_of, hear, measure, render
    from studio_audio import Trouble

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


def network(data, times, bar, seed=1):
    """(beat, down) as the network answers, for beats at `times` in bars of `bar` beats."""
    rng = np.random.default_rng(seed)
    frames = np.arange(len(data) // (RATE // FPS) + 1) / FPS
    answer = np.full((2, len(frames)), -7.0) + rng.normal(0, 0.3, (2, len(frames)))
    for k, at in enumerate(times[:-1]):
        bump = 11 * np.exp(-0.5 * ((frames - at - 0.010 - rng.normal(0, 0.003)) / 0.016) ** 2)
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
        for bpm, bar, meter in ((100, 3, [3, 4]), (110, 4, [4, 4]), (120, 5, [5, 4]), (180, 6, [6, 8]), (200, 7, [7, 8])):
            with self.subTest(meter=meter):
                times = beat_times(bar * 24, bpm)
                data = drums(times, bar)
                heard = network(data, times, bar)
                if bar == 6:
                    heard[1] += network(data, times[3:], 6, 2)[1] * 0.6 + 4.2  # the lighter accent on four
                song = decide(data, heard, WISH)
                self.assertEqual(song["meter"], meter)
                self.assertLess(line_error(song, times, bar), 3)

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

    def test_a_slow_ending_keeps_its_own_speed(self):
        times = beat_times(100, lambda k: 120 if k < 92 else 120 - 9 * (k - 91))
        data, song = prepared(times, 4)
        self.assertTrue(song["lock"])
        self.assertAlmostEqual(song["bpm"], 120, delta=1.5)

    def test_a_song_without_a_tempo_is_not_forced(self):
        rng = np.random.default_rng(4)
        times = np.cumsum(rng.uniform(0.35, 0.95, 90)) + 0.5
        data, song = prepared(times, 4)
        self.assertFalse(song["lock"])
        self.assertIn("alignment", song["unsure"])
        out = np.concatenate(list(render(data, song)))
        bar, start = round(song["bar"] * 60 * RATE / song["bpm"]), round(song["rows"][0, 1] * RATE)
        self.assertTrue(np.array_equal(out[bar + 999 : bar + 99999], data[start + 999 : start + 99999]))

    def test_no_beat_and_no_sound(self):
        noise = stereo(np.random.default_rng(1).normal(0, 0.1, RATE * 30))
        for data, code in ((noise, "beat"), (np.zeros_like(noise), "audio")):
            with self.assertRaises(Trouble) as caught:
                decide(data, np.full((2, 1501), -6.0), WISH)
            self.assertEqual(str(caught.exception), code)

    def test_corrections_by_the_player(self):
        times = beat_times(96, 120)
        data, song = prepared(times, 4, downbeat=1.33)
        self.assertAlmostEqual(song["downbeat"], 1.3, delta=0.003)
        self.assertEqual(prepared(times, 4, factor=0.5)[1]["bpm"], 60)
        self.assertEqual(prepared(times, 4, factor=2.0)[1]["bpm"], 240)
        self.assertEqual(prepared(times, 4, bpm=60.0)[1]["bpm"], 60)
        self.assertEqual(prepared(times, 4, meter=[3, 4])[1]["meter"], [3, 4])
        self.assertFalse(prepared(times, 4, lock=False)[1]["lock"])

    def test_music_on_one_side_only(self):
        times = beat_times(64, 120)
        data = drums(times, 4)
        data[:, 0] = 0
        song = decide(data, network(data, times, 4), WISH)
        self.assertLess(line_error(song, times, 4), 3)

    def test_the_network_reads_overlapping_windows(self):
        class Fake:
            def run(self, _, feed):
                if "audio" in feed:
                    return [np.zeros((1501, 128), "f")]
                n = feed["mel"].shape[1]
                return np.full((1, n), 2.0), np.full((1, n), -3.0)

        steps = []
        heard = hear(np.zeros((RATE * 65, 2), "<i2"), lambda name: Fake(), steps.append)
        self.assertEqual(heard.shape, (2, 65 * FPS + 1))
        self.assertTrue(np.allclose(heard[0, :3200], 2) and np.allclose(heard[1, :3200], -3))
        self.assertEqual(steps[0], 0)


if __name__ == "__main__":
    unittest.main()
