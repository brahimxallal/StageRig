"""Bars, music and chords of the song worker, on generated songs whose answers are known.

The beat network is replaced by what it would say: a bump on every beat, about 10 ms late and never exact.
"""

import errno
import importlib.util
import io
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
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
    from song_audio import FPS, RATE, decide, frames_of, harmony, hear, listen, measure, render, tuning_of
    from studio_audio import Mix, Networks, Trouble, separate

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

    def finish(self):
        self.worker.pace = "full"
        self.worker.cancelled.update(range(100))
        self.worker.jobs.put(None)
        self.thread.join(5)

    def ask(self, number, op="search", **fields):
        self.worker.hear(dict(fields, id=number, op=op))

    def test_hello_and_ping_and_rubbish(self):
        self.assertEqual(self.out.last(1)["ok"], {"protocol": 2, "analysis": 3, "renderer": 2})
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
        self.assertEqual((chart["tier"], chart["analysis"], chart["start"], chart["map"][0]), ("fast", 3, 4.0, [4.0, 0.8]))
        self.assertEqual(chart["chords"][0][0], chart["start"])
        self.assertEqual(chart["chords"][-1][1], chart["beats"])
        for one, two in zip(chart["chords"], chart["chords"][1:]):
            self.assertEqual(one[1], two[0])
        with wave.open(str(self.folder / "song.part"), "rb") as file:
            self.assertEqual(file.getnframes(), ok["wav"]["frames"])
            self.assertFalse(any(file.readframes(2 * RATE - 2)))
        self.assertEqual((self.folder / "song.part").stat().st_size, 44 + 4 * ok["wav"]["frames"])

    def test_the_notes_are_heard_while_the_beat_is(self):
        times = beat_times(64, 120)
        began, real_listen, heard = threading.Event(), song_audio.listen, network(drums(times, 4), times, 4)
        order = []

        def listening(*args, **more):
            began.set()
            return real_listen(*args, **more)

        def hearing(*args, **more):
            order.append(began.wait(5 if pace == "full" else 0.3))
            return heard

        charts = []
        for pace in ("full", "gentle"):
            began.clear()
            for old in self.folder.glob("*-*.npy"):
                old.unlink()
            self.out.seek(0)
            self.out.truncate()
            self.worker.pace = pace
            with patch("song_audio.listen", listening), patch("song_audio.hear", hearing):
                charts.append(self.song(times, "mix", beat=False)[0]["ok"]["chart"])
        self.assertEqual(order, [True, False])  # While Live plays, one thing after the other.
        self.assertEqual(charts[0], charts[1])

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


def tones(chords, detune=0.0, second=1.0, bass=True):
    """(chord part, bass part) as int16 stereo: one chord of `second` seconds per entry, None is silence."""
    t = np.arange(round(second * RATE)) / RATE
    fade = np.minimum(1, np.minimum(t, second - t) / 0.01) * np.exp(-t)

    def note(key):
        pitch = 440 * 2 ** ((key + detune - 69) / 12)
        return fade * sum(np.sin(2 * np.pi * pitch * h * t) * 0.5**h for h in range(1, 6))

    def part(which):
        blocks = [sum(note(key) for key in chord[which]) if chord else np.zeros(len(t)) for chord in chords]
        return np.repeat(np.rint(np.concatenate(blocks) * 3500).astype("<i2")[:, None], 2, axis=1)

    return part(0), part(1)


@unittest.skipUnless(NUMPY, "Optional Studio analysis dependency")
class Harmony(unittest.TestCase):
    C, F, G, AM = ([60, 64, 67], [36]), ([60, 65, 69], [41]), ([59, 62, 67], [43]), ([60, 64, 69], [45])

    def hear(self, chords, parts=True, detune=0.0, meter=(4, 4)):
        """The chart of chords that last two beats each at 120 BPM, as (root, bass, quality, beats)."""
        chord, bass = tones(chords, detune)
        chart = {"meter": list(meter), "start": 0.0, "beats": len(chords) * 2.0, "map": [[0.0, 0.0], [len(chords) * 2.0, len(chords)]]}
        tuning = tuning_of(chord + bass)
        heard = [listen(x, tuning) for x in (chord, bass)] if parts else None
        found = harmony(chart, listen(chord + bass, tuning), heard)
        spans = found["chords"]
        self.assertEqual((spans[0][0], spans[-1][1]), (0, chart["beats"]))
        for one, two in zip(spans, spans[1:]):
            self.assertEqual(one[1], two[0])
        self.assertTrue(all(0 <= span[5] <= 1 for span in spans))
        self.assertEqual(found["tier"], "pro" if parts else "fast")
        return found, [(root, low, quality, end - begin) for begin, end, root, low, quality, _ in spans]

    def test_plain_chords_and_the_key(self):
        for parts in (True, False):
            with self.subTest(parts=parts):
                found, spans = self.hear([self.C, self.AM, self.F, self.G, self.C, self.C], parts)
                self.assertEqual(spans, [(0, 0, "maj", 2), (9, 9, "min", 2), (5, 5, "maj", 2), (7, 7, "maj", 2), (0, 0, "maj", 4)])
                self.assertEqual((found["tonic"], found["mode"]), (0, "major"))

    def test_sevenths(self):
        chords = [([60, 64, 67, 71], [36]), ([57, 60, 64, 67], [45]), ([62, 65, 69, 72], [38]), ([59, 62, 65, 67], [43])]
        _, spans = self.hear(chords)
        self.assertEqual([s[:3] for s in spans], [(0, 0, "maj7"), (9, 9, "min7"), (2, 2, "min7"), (7, 7, "7")])

    def test_inversions(self):
        # The bass is decided once per chord and bar, so C and C/E get a bar each.
        over_e = (self.C[0], [40])
        _, spans = self.hear([self.C, self.C, over_e, over_e, self.F, (self.G[0], [47])])
        self.assertEqual([s[:3] for s in spans], [(0, 0, "maj"), (0, 4, "maj"), (5, 5, "maj"), (7, 11, "maj")])

    def test_a_minor_key(self):
        dm, e = ([57, 62, 65], [38]), ([56, 59, 64], [40])
        found, _ = self.hear([self.AM, dm, self.AM, e, self.AM, self.F, e, self.AM])
        self.assertEqual((found["tonic"], found["mode"]), (9, "minor"))

    def test_an_instrument_between_the_keys(self):
        _, spans = self.hear([self.C, self.F, self.G, self.C], parts=False, detune=0.4)
        self.assertEqual([s[:3] for s in spans], [(0, 0, "maj"), (5, 5, "maj"), (7, 7, "maj"), (0, 0, "maj")])

    def test_silence_is_a_rest(self):
        _, spans = self.hear([self.C, self.G, None, None, self.C, self.G])
        self.assertIn((-1, -1, "maj", 4), spans)

    def test_a_walking_bass_and_a_place_nobody_can_name(self):
        beats = np.arange(17) / 2
        score = np.zeros((16, len(song_audio.STATES)))
        path = np.zeros(16, int)  # state 0: C major over C
        bass = np.zeros((16, 12, 12))
        for step, low in enumerate([0, 0, 4, 4, 7, 7, 9, 9] * 2):
            bass[step, 0, low] = 5
        spans = song_audio._spans(beats, path, score, bass, beats[:-1] % 4, np.zeros(16, bool), np.ones(16), (0, 1))
        self.assertEqual([s[:5] for s in spans], [[0.0, 8.0, 0, 0, "maj"]])
        # If most of what sounds is foreign to the best chord, nobody can tell the chord.
        spans = song_audio._spans(beats, path, score, bass, beats[:-1] % 4, np.zeros(16, bool), np.full(16, 0.3), (0, 1))
        self.assertEqual(spans, [[0.0, 8.0, -2, -2, "maj", 0.0]])

    def test_no_strength_is_too_small_to_calculate_fast(self):
        """A processor takes many times longer for numbers below 1e-38, and the steps drive weak notes there."""
        chord, bass = tones([self.C, self.F, None, self.G])
        notes = listen(chord + bass)
        self.assertFalse(((notes > 0) & (notes < 1e-30)).any())
        self.assertGreater(notes[:, :-1].max(), 0.1)

    def test_sections(self):
        quiet, loud = tones([self.C] * 16)[1], tones([self.G] * 16)[0]
        data = np.concatenate([quiet, loud, quiet])
        chart = {"meter": [4, 4], "start": 0.0, "beats": 96.0, "map": [[0.0, 0.0], [96.0, 48.0]]}
        self.assertEqual(song_audio.sections(data, chart), [[0.0, 32.0, "A"], [32.0, 64.0, "B"], [64.0, 96.0, "A"]])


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

    def test_a_cancelled_download_ends(self):
        self.ranges = True
        self.worker.cancelled.add(1)
        with self.assertRaises(studio_daemon.Cancelled):
            self.get()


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

        class Options:
            terminate = False

        class Session:
            def run(self, *_):
                raise RuntimeError("Failed to allocate memory for requested buffer of size 123456")

        def build(*key):
            raise RuntimeError("bad allocation")

        with patch.dict(sys.modules, onnxruntime=type("ort", (), {"RunOptions": Options})):
            for make in (lambda *key: Session(), build):
                with patch("studio_audio.session_for", make), self.assertRaises(Trouble) as caught:
                    Networks("cpu")("x").run(None, {})
                self.assertEqual(caught.exception.code, "memory")

    def test_the_separator_gets_no_memory_arena(self):
        """The arena keeps what a run needed, also while the separation waits for Live."""
        made = {}

        class Options:
            enable_cpu_mem_arena = True

        class Session:
            def __init__(self, path, options, providers):
                made[Path(path).name] = options.enable_cpu_mem_arena

            def disable_fallback(self):
                pass

        ort = type("ort", (), {"SessionOptions": Options, "InferenceSession": Session,
                               "ExecutionMode": type("m", (), {"ORT_SEQUENTIAL": 0})})
        with patch.dict(sys.modules, onnxruntime=ort):
            for name in ("logmel.onnx", "htdemucs_6s_fp16weights.onnx"):
                studio_audio.session_for(name, False)
        self.assertEqual(made, {"logmel.onnx": True, "htdemucs_6s_fp16weights.onnx": False})

    def test_the_separator_loads_the_small_way_when_little_memory_is_free(self):
        """The fast way needs 4.7 GB for a moment, which an 8 GB PC with Live open does not have."""
        built = []

        def build(name, gpu, threads, small):
            built.append((name, gpu, small))
            return object()

        with patch("studio_audio.session_for", build):
            for left, provider, name in ((2500, "cpu", studio_audio.SEPARATOR), (9000, "cpu", studio_audio.SEPARATOR),
                                         (None, "cpu", studio_audio.SEPARATOR), (2500, "dml", studio_audio.SEPARATOR),
                                         (2500, "cpu", "logmel.onnx")):
                with patch("studio_audio.free_memory", lambda: left):
                    Networks(provider).load(name)
        self.assertEqual([small for _, _, small in built], [True, False, False, False, False])

    def test_the_separator_tries_the_small_way_after_the_fast_one_found_no_memory(self):
        tried = []

        def build(name, gpu, threads, small):
            tried.append(small)
            if not small:
                raise RuntimeError(error)
            return "small"

        with patch("studio_audio.session_for", build), patch("studio_audio.free_memory", lambda: 9000):
            error = "bad allocation"
            self.assertEqual(Networks().load(studio_audio.SEPARATOR), ("small", False))
            self.assertEqual(tried, [False, True])
            error = "the file is damaged"
            with self.assertRaises(Trouble) as caught:
                Networks().load(studio_audio.SEPARATOR)
            self.assertEqual((caught.exception.code, len(tried)), ("failed", 3))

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

        ort = type("ort", (), {"RunOptions": type("o", (), {"terminate": False})})
        with patch.dict(sys.modules, onnxruntime=ort), patch("studio_audio.session_for", build), \
                patch("studio_audio.free_memory", lambda: 9000):
            networks = Networks()
            self.assertEqual(networks(studio_audio.SEPARATOR).run(None, {}), ["done"])
            self.assertEqual(made, [False, True])
            networks.forget()
            networks.load(studio_audio.SEPARATOR)
            self.assertEqual(made[2:], [False])  # The next song may take the fast way again.

    def test_free_memory_is_known_here(self):
        left = studio_audio.free_memory()
        if sys.platform == "darwin":  # Not known there. The separator starts the fast way, and small if that fails.
            self.assertIsNone(left)
            self.assertFalse(studio_audio.small_memory(studio_audio.SEPARATOR, False))
        else:
            self.assertGreater(left, 50)

    def test_only_one_copy_of_a_network_is_loaded(self):
        networks = Networks()
        with patch("studio_audio.session_for", lambda *key: object()):
            networks.load("x")
            networks.gentle = True
            networks.load("x")
        self.assertEqual(list(networks._loaded), [("x", False, 1)])

    def test_a_stopped_network_starts_again(self):
        class Options:
            terminate = False

        class Session:
            def run(self, outputs, feed, options):
                runs.append(1)
                if len(runs) == 1:
                    networks.stop()
                if options.terminate:
                    raise RuntimeError
                return ["done"]

        runs, networks = [], Networks()
        with patch.dict(sys.modules, onnxruntime=type("ort", (), {"RunOptions": Options})), \
                patch("studio_audio.session_for", lambda *key: Session()):
            self.assertEqual(networks("x").run(None, {}), ["done"])
        self.assertEqual(len(runs), 2)

    def test_a_planted_module_is_not_loaded(self):
        """The folder of the app comes last on the path, so a numpy.py in it can't hide the real one."""
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder)
            (app / "scripts").mkdir()
            for name in ("studio_audio.py", "studio_daemon.py", "song_audio.py"):
                (app / "scripts" / name).write_bytes((ROOT / "scripts" / name).read_bytes())
            (app / "chords.py").write_bytes((ROOT / "chords.py").read_bytes())
            (app / "numpy.py").write_text("raise SystemExit(9)")
            code = f"import runpy; runpy.run_path({str(app / 'scripts' / 'studio_daemon.py')!r}); print('fine')"
            done = subprocess.run([sys.executable, "-c", code], cwd=tempfile.gettempdir(), capture_output=True, text=True)
            self.assertEqual(done.stdout.strip(), "fine", done.stderr)


if __name__ == "__main__":
    unittest.main()
