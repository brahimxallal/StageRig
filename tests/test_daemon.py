"""The song worker on a bad day: a site that refuses, a line that trickles, a full disk, a host that is gone.

What it makes of a song has its tests in test_song_audio.py.
"""

from contextlib import suppress
import errno
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT)]
NUMPY = importlib.util.find_spec("numpy")
if NUMPY:
    import numpy as np
    import studio_daemon
    from studio_audio import Trouble

SOUND = "https://r1.googlevideo.com/videoplayback"


def fail(error):
    raise error


class Clock:
    """Stands in for the time module of the worker. Time passes when a test says so."""

    def __init__(self):
        self.now, self.looks = 1000.0, 0

    def monotonic(self):
        self.looks += 1
        return self.now

    sleep = staticmethod(lambda seconds: time.sleep(min(seconds, .005)))


class Line(io.BytesIO):
    """An answer of the sound server. Each read brings a few bytes and takes its time."""

    def __init__(self, server, a, b, status, headers):
        super().__init__(server.data[a:b])
        self.server, self.status, self.headers, self.url = server, status, headers, SOUND

    def read1(self, size=-1):
        time.sleep(.001)  # So the thread that watches the eight lines gets its turn, however fast the PC is.
        self.server.clock.now += self.server.seconds
        self.server.meanwhile()
        return super().read1(self.server.bytes)


class Server:
    def __init__(self, clock, bytes_, seconds, ranges=True, size=60_000):
        self.clock, self.bytes, self.seconds, self.ranges = clock, bytes_, seconds, ranges
        self.data, self.asked, self.refuses, self.before, self.stuck = bytes(range(250)) * (size // 250), [], False, 0, 0
        self.headers, self.meanwhile = {"Content-Length": str(len(self.data))}, lambda: None

    def __call__(self, request, timeout):
        part = request.get_header("Range")
        self.asked.append(part)
        assert request.get_header("User-agent") == "as yt-dlp says"
        if self.refuses:
            raise HTTPError(SOUND, 403, "Forbidden", {}, io.BytesIO())
        if part and self.ranges:
            a, b = (int(n) for n in part[6:].split("-"))
            if self.stuck:  # It always answers with as many bytes from there on.
                a, b = self.stuck, b - a + self.stuck
            return Line(self, a, b + 1, 206, {"Content-Range": f"bytes {a}-{b}/{len(self.data)}"})
        return Line(self, 0, None, 200, self.headers)


@unittest.skipUnless(NUMPY, "Optional Studio analysis dependency")
class DaemonTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder, self.out = Path(folder.name), io.StringIO()
        self.worker = studio_daemon.Worker(self.out)
        self.thread = threading.Thread(target=self.worker.work, daemon=True)
        self.thread.start()
        self.addCleanup(self.finish)
        self.numbers = iter(range(1, 99))

    def finish(self):
        self.worker.read([])  # The host is gone.
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())

    def said(self):
        return [json.loads(line) for line in self.out.getvalue().splitlines()]

    def until(self, true):
        end = time.monotonic() + 20
        while not true():
            self.assertTrue(self.thread.is_alive(), "Nobody answers any more")
            self.assertLess(time.monotonic(), end, "Nothing happened")
            time.sleep(.005)

    def begin(self, work):
        """The number of a question. work(job) stands in for what the worker does."""
        number = next(self.numbers)
        self.worker.do_search = lambda job, message: work(job)
        self.worker.hear({"id": number, "op": "search", "text": "x"})
        return number

    def last(self, number):
        """The last word about a question."""
        found = []
        self.until(lambda: found.extend(m for m in self.said() if m.get("id") == number and ("ok" in m or "error" in m)) or found)
        return found[0]

    def ask(self, work):
        return self.last(self.begin(work))

    # --- Answers ---

    def test_an_answer_that_is_no_json_fails_at_once_and_the_next_question_is_answered(self):
        """Without this the host waits for a minute, starts another process, and that one ends the same way."""
        for odd in (float("nan"), np.float32(1), {1}):
            with self.subTest(type(odd)):
                self.assertEqual(self.ask(lambda job: odd)["error"], "failed")
        self.assertEqual(self.ask(lambda job: [])["ok"], [])

    def test_a_site_that_refuses_this_pc_does_not_refuse_the_recording(self):
        """Another version of the song would fail the same way, and so would the next song."""
        def said(text, cause=None):
            """As yt-dlp hands errors on."""
            error = type("DownloadError", (type("YoutubeDLError", (Exception,), {}),), {})(text)
            error.exc_info = (type(cause), cause, None) if cause else None
            return error

        many = HTTPError(SOUND, 429, "Too Many Requests", {}, io.BytesIO())
        for error, code in (
            (many, "blocked"), (said("Unable to download webpage", many), "blocked"),
            (said("This content isn't available, try again later. The current session has been rate-limited by YouTube for "
                  "up to an hour."), "blocked"),
            (said("Playback on other websites is off. YouTube is requiring a captcha challenge before playback"), "blocked"),
            (said("Sign in to confirm you’re not a bot. Use --cookies"), "blocked"),
            (said("Sign in to confirm your age"), "refused"), (said("Private video"), "refused"),
        ):
            with self.subTest(str(error)[:50]):
                self.assertEqual(studio_daemon.reason(error), code)

    def test_the_host_learns_the_kinds_and_the_place_of_a_failure_but_not_its_words(self):
        def work(job):
            try:
                raise KeyError(SOUND + "?key=secret")
            except KeyError as error:
                raise OSError(errno.EACCES, "Access is denied", "C:/Users/Ida/song") from error

        answer = self.ask(work)
        line = work.__code__.co_firstlineno + 2
        self.assertEqual((answer["error"], answer["why"]), ("failed", "PermissionError < KeyError, test_daemon.py line %d" % line))
        answer = self.ask(lambda job: fail(HTTPError(SOUND, 403, "Forbidden", {}, io.BytesIO())))
        self.assertEqual((answer["error"], answer["why"].split(",")[0]), ("refused", "HTTPError 403"))
        self.assertNotIn("secret", self.out.getvalue())
        self.assertNotIn("Ida", self.out.getvalue())

    def test_a_pc_without_memory_is_not_told_that_something_failed(self):
        self.assertEqual(self.ask(lambda job: np.empty(1 << 60, "u1"))["error"], "memory")

    def test_errors_that_name_each_other_as_their_reason_have_an_end(self):
        class Round(Exception):
            asked = 0

            @property
            def cause(self):
                self.asked += 1
                if self.asked > 9:
                    raise AssertionError("It goes round for ever.")
                return self

        self.assertEqual(self.ask(lambda job: fail(Round()))["error"], "failed")

    def test_progress_is_said_when_it_changes_and_otherwise_once_a_second(self):
        """The host takes a long silence for a process that hangs."""
        clock = Clock()
        with patch.object(studio_daemon, "time", clock):
            job = studio_daemon.Job(self.worker, {"id": 99})
            for seconds, percent in ((0, 10.0), (.9, 10.9), (.2, 10.9), (0, 11)):
                clock.now += seconds
                job.step("beat", percent)
        self.assertEqual(self.said(), [{"id": 99, "phase": "beat", "percent": percent} for percent in (10, 10, 11)])

    def test_each_time_that_live_needs_the_pc_is_said_once(self):
        clock, naps = Clock(), []

        def sleep(seconds):
            naps.append(seconds)
            self.worker.pace = "hold" if len(naps) % 3 else "full"

        clock.sleep = sleep
        with patch.object(studio_daemon, "time", clock):
            job = studio_daemon.Job(self.worker, {"id": 99})
            for percent in (1, 2):
                self.worker.pace = "hold"
                job.step("beat", percent)
        self.assertEqual([message.get("percent", "held") for message in self.said()], [1, "held", 2, "held"])

    def test_live_and_a_cancel_reach_a_network_in_the_middle_of_its_run(self):
        """One part of a separation takes seconds. All the rest is light enough to go on beside Live, on one thread."""
        runs = []
        networks = self.worker.networks = SimpleNamespace(gentle=False, stop=lambda: runs.append("ended"))
        for phase, pace, gentle, ended in (("beat", "gentle", True, []), ("separating", "gentle", True, ["ended"]),
                                           ("beat", "hold", True, ["ended"]), ("separating", "full", False, [])):
            with self.subTest(phase=phase, pace=pace):
                runs.clear()
                self.worker.job = SimpleNamespace(phase=phase)
                self.worker.hear({"op": "pace", "pace": pace})
                self.assertEqual((networks.gentle, runs), (gentle, ended))
                self.assertEqual(self.worker.paused(phase), bool(ended))
        self.worker.hear({"op": "cancel", "job": 99})
        self.assertEqual(runs, ["ended"])

    def test_a_job_that_stands_still_for_live_claims_no_progress(self):
        """The phone says what the song waits for, until it goes on."""
        clock = Clock()
        with patch.object(studio_daemon, "time", clock):
            self.worker.pace = "hold"
            number = self.begin(lambda job: job.step("beat", 40))
            self.until(lambda: self.said()[-1:] == [{"id": number, "held": True}])
            clock.now += 9
            looks = clock.looks
            self.until(lambda: clock.looks > looks + 5)
            self.worker.pace = "full"
            self.last(number)
        self.assertEqual(self.said(), [{"id": number, "phase": "beat", "percent": 40}, {"id": number, "held": True},
                                       {"id": number, "ok": None}])

    def test_a_cancelled_job_has_a_moment_to_end_before_the_next_one_begins(self):
        """Both could work on the same files."""
        clock, order, go = Clock(), [], threading.Event()
        self.addCleanup(go.set)

        def slow(job):
            order.append("begins")
            go.wait(20)
            order.append("ends")

        with patch.object(studio_daemon, "time", clock):
            number = self.begin(slow)
            self.until(lambda: order)
            self.worker.hear({"op": "cancel", "job": number})
            following = self.begin(lambda job: order.append("the next one"))
            looks = clock.looks
            self.until(lambda: clock.looks > looks + 3)
            go.set()
            self.assertEqual(self.last(number)["error"], "cancelled")
            self.last(following)
        self.assertEqual(order, ["begins", "ends", "the next one"])

    def test_a_job_that_nobody_waits_for_any_more_ends_at_its_next_step(self):
        """It was cancelled, and a download kept it from hearing that until its answer was sent without it."""
        job = studio_daemon.Job(self.worker, {"id": 99})
        job.over = True
        with self.assertRaises(studio_daemon.Cancelled):
            job.step("beat", 1)
        self.assertEqual(self.said(), [])

    # --- Downloads ---

    def test_yt_dlp_waits_no_longer_than_we_do_and_keeps_nothing_on_the_pc(self):
        with patch.dict(sys.modules, yt_dlp=SimpleNamespace(YoutubeDL=dict)), patch.object(studio_daemon, "TOOLS", self.folder):
            options = studio_daemon.youtube(extract_flat=True)
            self.assertEqual([options[name] for name in ("socket_timeout", "retries", "extractor_retries", "cachedir", "extract_flat")],
                             [8, 1, 1, False, True])
            self.assertEqual({way.split("[")[0] for way in options["format"].split("/")}, {"bestaudio"})  # Never the picture.
            self.assertEqual(options["js_runtimes"], {"deno": {}})  # Without our own Deno it may find one, or do without.
            (self.folder / "deno.exe").write_bytes(b"")
            self.assertEqual(studio_daemon.youtube()["js_runtimes"], {"deno": {"path": str(self.folder / "deno.exe")}})

    def download(self, server, clock, pace="full"):
        """What came. Here yt-dlp's own way is as slow as the others."""
        hooks = []

        class Client:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def process_ie_result(self, info, download):
                got, clock.now = 0, clock.now + server.before
                while got < len(server.data):
                    clock.now += server.seconds
                    got += server.bytes
                    hooks[0]({"downloaded_bytes": got, "total_bytes": len(server.data)})
                Path(self.path).write_bytes(server.data)

        def youtube(**options):
            client = Client()
            client.path, hooks[:] = options["outtmpl"]["default"], options["progress_hooks"]
            self.assertEqual(options["fixup"], "never")  # Else it looks for an FFmpeg on this PC and lets that change the file.
            return client

        info = {"url": SOUND, "filesize": len(server.data), "http_headers": {"User-Agent": "as yt-dlp says"}}
        with patch.object(studio_daemon, "time", clock), patch("urllib.request.urlopen", server), \
                patch.object(studio_daemon, "youtube", youtube):
            job = studio_daemon.Job(self.worker, {"id": next(self.numbers)})
            self.worker.pace = pace
            guard = threading.Timer(15, self.worker.cancelled.add, [job.id])  # Without it a test that fails would never end.
            guard.start()
            try:
                return bytes(self.worker.download(job, info))
            finally:
                guard.cancel()

    def test_a_line_that_only_trickles_is_as_good_as_dead(self):
        """One byte every second on each of eight lines, then on one, then through yt-dlp. A song would take days, and the
        host hears words all the time. The songs after it wait."""
        clock = Clock()
        server = Server(clock, 1, 1)
        with self.assertRaises(TimeoutError):
            self.download(server, clock)
        self.assertEqual((len(server.asked), server.asked[-1]), (9, None))

    def test_a_slow_line_is_given_all_the_time_it_needs(self):
        """4 KB a second."""
        for ranges in (True, False):
            clock = Clock()
            server = Server(clock, 400, .1, ranges)
            with self.subTest(ranges=ranges):
                self.assertEqual(self.download(server, clock), server.data)
                self.assertEqual(None in server.asked, not ranges)
                self.assertGreater(clock.now, 1010)

    def test_a_server_that_refuses_us_may_still_let_yt_dlp_in_which_takes_its_time_to_begin(self):
        clock = Clock()
        server = Server(clock, 400, .1)
        server.refuses, server.before = True, 30
        self.assertEqual(self.download(server, clock), server.data)
        self.assertEqual(self.notes(), ["in_parts: HTTPError 403", "in_one: HTTPError 403"])
        self.assertNotIn("googlevideo", self.out.getvalue())

    def test_the_time_in_which_live_needs_the_pc_is_no_standstill(self):
        clock = Clock()

        def sleep(seconds):
            clock.now += 20
            self.worker.pace = "full"

        server = Server(clock, 400, .1, ranges=False)
        clock.sleep, server.meanwhile = sleep, lambda: self.worker.hear({"op": "pace", "pace": "hold"})
        self.assertEqual(self.download(server, clock), server.data)
        self.assertEqual(self.notes(), ["in_parts: ValueError"])

    def test_a_cancel_or_no_memory_ends_a_download_without_another_try(self):
        clock = Clock()
        server = Server(clock, 400, .1)
        with patch.object(studio_daemon, "in_parts", side_effect=MemoryError), self.assertRaises(MemoryError):
            self.download(server, clock)
        self.assertEqual(server.asked, [])
        server.meanwhile = lambda: self.worker.cancelled.update(range(99))
        with self.assertRaises(studio_daemon.Cancelled):
            self.download(server, clock)
        self.assertEqual(self.notes(), [])

    def notes(self):
        return [message["note"].split(",")[0] for message in self.said() if "note" in message]

    def test_a_file_that_is_too_large_or_never_ends_fills_no_memory(self):
        clock = Clock()
        server = Server(clock, 20_000, .1)
        server.headers = {}
        with patch.object(studio_daemon, "LARGEST", 40_000), self.assertRaises(Trouble) as caught:
            self.download(server, clock)
        self.assertEqual(caught.exception.code, "refused")
        self.assertEqual((self.notes(), server.asked), (["in_parts: ValueError", "in_one: ValueError"], [None]))

    def test_other_bytes_than_the_ones_asked_for_get_into_no_song(self):
        clock = Clock()
        server = Server(clock, 20_000, .1)
        server.stuck = 1
        self.assertEqual(self.download(server, clock), server.data)
        self.assertEqual(self.notes(), ["in_parts: ValueError"])

    def test_a_file_that_broke_off_is_no_song(self):
        clock = Clock()
        server = Server(clock, 20_000, .1, ranges=False)
        server.headers = {"Content-Length": "60250"}
        self.assertEqual(self.download(server, clock), server.data)
        self.assertEqual(self.notes(), ["in_parts: ValueError", "in_one: ValueError"])

    def test_a_song_of_the_music_search_counts_only_with_its_length(self):
        """Without it there is nothing to show, except for the mark of one that the other search has found as well."""
        rows = [{"id": "recording%02d" % number, "title": "T", "duration": 200} for number in range(12)]
        self.worker.search_music = lambda text, songs: songs.append({"id": "recording99"})
        with patch.object(studio_daemon, "youtube") as youtube:
            youtube.return_value.__enter__.return_value.extract_info.return_value = {"entries": rows}
            found = self.worker.do_search(None, {"text": "x"})
        self.assertEqual([row["id"] for row in found], ["recording%02d" % number for number in range(9)])

    def test_only_the_id_of_a_recording_gets_into_an_address(self):
        self.worker.find = lambda name: self.fail(name)
        for source in ("yt:", "yt:abcdefghij", "yt:abcdefghijkl", "yt:abcdefghijk\n", "yt:abc/efghijk", "https://example.net/x"):
            with self.subTest(source), self.assertRaises(Trouble) as caught:
                self.worker.recording(studio_daemon.Job(self.worker, {"id": 99}), source, self.folder, None)
            self.assertEqual(caught.exception.code, "failed")

    def test_a_few_seconds_are_no_song_and_leave_no_file(self):
        job, cache = studio_daemon.Job(self.worker, {"id": 99}), self.folder / "cache"
        self.worker.find, self.worker.download = lambda name: {}, lambda job, info: b"m4a"
        with patch.object(studio_daemon, "decode", lambda job, sound, file: 10 * 44100 - 1), self.assertRaises(Trouble) as caught:
            self.worker.recording(job, "yt:abcdefghijk", cache, None)
        self.assertEqual((caught.exception.code, list(cache.iterdir())), ("audio", []))
        self.worker.recording = lambda *_: (np.zeros((20 * 44100, 2), "<i2"), {})
        with self.assertRaises(Trouble) as caught:
            self.worker.do_prepare(job, {"want": {"offset": 10.01}, "folder": cache, "source": "yt:abcdefghijk"})
        self.assertEqual(caught.exception.code, "audio")

    def test_what_was_heard_in_a_damaged_or_other_recording_counts_no_more(self):
        """Else a new recording would get the beats, the chords and the instruments of the old one."""
        cache = self.folder / "cache"
        cache.mkdir()
        for name in ("source.npy", "beat-3.npy", "chords-4.npy", "stems.npy", "stems.npy.part", "stems.npy.done"):
            (cache / name).write_bytes(b"x")
        self.worker.find, self.worker.download = lambda name: {"title": "Alpha"}, lambda job, info: b"m4a"
        with patch.object(studio_daemon, "decode", lambda job, sound, file: file.write(bytes(128 + 4 * 441_000)) and 441_000):
            about = self.worker.recording(studio_daemon.Job(self.worker, {"id": 99}), "yt:abcdefghijk", cache, None)[1]
            again = self.worker.recording(studio_daemon.Job(self.worker, {"id": 98}), "yt:abcdefghijk", cache, about)[1]
        self.assertEqual((about["frames"], about["title"], again), (441_000, "Alpha", about))
        self.assertEqual(sorted(path.name for path in cache.iterdir()), ["source.json", "source.npy"])

    def test_only_recordings_with_the_length_of_a_song_are_taken(self):
        for name, info, code in (("live", {"duration": 200, "is_live": True}, "refused"), ("endless", {"duration": None}, "refused"),
                                 ("long", {"duration": 901}, "too_long"), ("fine", {"duration": 900}, "")):
            with self.subTest(name), patch.object(studio_daemon, "youtube") as youtube:
                youtube.return_value.__enter__.return_value.extract_info.return_value = info
                try:
                    self.assertEqual((self.worker.find(name), code), (info, ""))
                except Trouble as trouble:
                    self.assertEqual(trouble.code, code)

    def test_what_the_site_said_counts_for_a_minute(self):
        """Its addresses are signed and end after a while."""
        clock, asked = Clock(), []
        with patch.object(studio_daemon, "time", clock), patch.object(studio_daemon, "youtube") as youtube:
            youtube.return_value.__enter__.return_value.extract_info = lambda url, download: asked.append(url) or {"duration": 200}
            for seconds in (0, 59, 2):
                clock.now += seconds
                self.worker.find("abcdefghijk")
        self.assertEqual(asked, ["https://www.youtube.com/watch?v=abcdefghijk"] * 2)

    def test_sound_comes_only_from_the_servers_of_the_site(self):
        for url, good in ((SOUND, True), ("http://r1.googlevideo.com/x", False), ("file:///C:/Users/x", False),
                          ("https://googlevideo.com.example.net/x", False), ("https://r1.googlevideo.com@example.net/x", False),
                          ("https://notgooglevideo.com/x", False), ("https://127.0.0.1/x", False)):
            with self.subTest(url):
                self.assertEqual(studio_daemon.allowed(url), good)

    def test_what_is_cut_off_at_the_beginning_is_missing_everywhere(self):
        """In the sound, in the instruments, in what the networks heard and in the parts of the song. Each number here is its own
        place in the recording, in tenths of a second."""
        job, seen = studio_daemon.Job(self.worker, {"id": 99}), {}
        sound = np.repeat(np.arange(200, dtype="<i2"), 4410)[:, None].repeat(2, 1)
        stems = np.zeros((6, *sound.shape), "<i2")
        stems[4] = sound
        np.save(self.folder / f"beat-{studio_daemon.song_audio.HEARD}.npy", np.stack([np.arange(1000) / 5] * 2))
        np.save(self.folder / f"chords-{studio_daemon.song_chords.ANALYSIS}.npy", np.zeros(1))
        self.worker.recording, self.worker.stems = lambda *_: (sound, {}), lambda *_: stems

        def decide(data, heard, want, step):
            seen.update(sound=data[0, 0], beats=heard[0][0])
            return dict(downbeat=0, meter=[4, 4], factor=1, bpm=120, lock=True, unsure=[])

        def write(job, sound, song, pitch, out):
            seen["instruments"] = sound[:1][0, 0]
            return song, 1

        self.worker.write = write
        want = {"offset": 1.5, "mute": ["bass"], "pitch": 0}
        with patch("song_audio.decide", decide), patch("song_audio.chart_of", lambda song: {}), \
                patch("song_chords.harmony", lambda chart, heard, offset: seen.update(chords=10 * offset) or {}), \
                patch("song_audio.sections", lambda data, chart: seen.update(parts=data[0, 0])):
            self.worker.do_prepare(job, {"want": want, "folder": self.folder, "source": "yt:abcdefghijk", "out": ""})
            self.assertEqual(seen, dict(sound=15, beats=15, instruments=15, chords=15, parts=15))
            seen.clear()
            self.worker.do_refine(job, {"made": want, "chart": {}, "folder": self.folder, "source": "yt:abcdefghijk"})
        self.assertEqual(seen, dict(chords=15, parts=15))

    def test_the_prints_of_saved_songs_go_on_counting(self):
        """2.0 and 2.1 made them this way. With another formula every song in the library would be loaded once more."""
        sound = np.repeat(np.array([0, 33, 3277, -32768], "<i2"), 16 * 320)[:, None].repeat(2, 1)
        self.assertEqual(studio_daemon.fingerprint(sound), [0] * 16 + [40] * 16 + [80] * 16 + [100] * 16)

    def test_another_recording_behind_the_same_link_is_noticed(self):
        """A tenth of a second more or less and 3 dB are the same one, encoded once more."""
        one = {"frames": 4_000_000, "print": [50] * 64}
        for frames, loud, parts, same in ((4_004_410, 53, 64, True), (4_004_411, 50, 64, False), (4_000_000, 54, 64, False),
                                          (4_000_000, 50, 63, False)):
            with self.subTest(frames=frames, loud=loud, parts=parts):
                self.assertEqual(bool(studio_daemon.same(one, {"frames": frames, "print": [loud] * parts})), same)

    # --- The process ---

    def test_the_host_says_which_card_to_use_and_how_many_threads(self):
        with patch.object(self.worker, "warm"):
            self.worker.hear({"id": 1, "op": "hello", "provider": "dml", "threads": 4})
        self.assertEqual((self.worker.networks.card, self.worker.networks.threads), ("dml", 4))

    def test_each_process_loads_beforehand_what_its_part_needs(self):
        loaded = []
        (self.folder / "yt_dlp.py").write_text("LOADED = True")
        with patch.object(studio_daemon.Networks, "load", lambda networks, name: loaded.append(name)), \
                patch.object(sys, "path", [str(self.folder), *sys.path]), patch.dict(sys.modules):
            sys.modules.pop("yt_dlp", None)
            self.worker.warm("hear")
            self.assertEqual((loaded, "yt_dlp" in sys.modules), (["logmel.onnx", "beat_this_small0.onnx", "lv_chordia.onnx"], False))
            self.worker.warm("get")
            self.assertEqual((len(loaded), sys.modules["yt_dlp"].LOADED), (3, True))
            sys.modules["yt_dlp"] = None
            self.worker.warm("get")  # What is missing is reported by the question that needs it.

    def test_the_worker_ends_with_its_host_also_in_the_middle_of_a_download(self):
        """However the host ended, the pipe to the worker closes with it. Here every line of the download hangs for ten minutes."""
        (self.folder / "yt_dlp.py").write_text(
            "class YoutubeDL:\n"
            "    def __init__(self, options): pass\n"
            "    def __enter__(self): return self\n"
            "    def __exit__(self, *_): pass\n"
            "    def extract_info(self, *_, **more):\n"
            "        print('Something that a library prints', flush=True)\n"
            "        return dict(title='', duration=200, filesize=800000, url='%s')\n" % SOUND)
        (self.folder / "sitecustomize.py").write_text(
            "import sys, time, urllib.request\n"
            "def urlopen(request, timeout):\n"
            "    print('hanging', file=sys.stderr, flush=True)\n"
            "    time.sleep(600)\n"
            "urllib.request.urlopen = urlopen\n")
        proc = subprocess.Popen([sys.executable, ROOT / "scripts" / "studio_daemon.py"], env=dict(os.environ, PYTHONPATH=str(self.folder)),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.wait, 5)
        self.addCleanup(proc.kill)
        with proc.stdout, proc.stderr:
            for message in ({"id": 1, "op": "hello", "provider": "cpu", "role": "get", "threads": 1},
                            {"id": 2, "op": "fetch", "source": "yt:abcdefghijk", "folder": str(self.folder / "cache"), "offset": 0.0}):
                print(json.dumps(message), file=proc.stdin, flush=True)
            for line in proc.stderr:
                if line == "hanging\n":
                    break
            proc.stdin.close()
            self.assertEqual(proc.wait(20), 0)
            said = [json.loads(line) for line in proc.stdout]  # Nothing else may get there.
        self.assertEqual(([message["id"] for message in said][:2], said[0]["ok"]["protocol"]), ([1, 2], 3))

    def test_both_processes_end_when_third_hand_is_killed(self):
        """In the task manager, for example. Each process holds a line to this test, which breaks when the process is gone."""
        (self.folder / "sitecustomize.py").write_text(
            "import os, socket\n"
            "line = socket.create_connection(('127.0.0.1', int(os.environ['LINE'])))\n")
        host = ("import sys, time\n"
                "from studio import Studio\n"
                "one = Studio(sys.argv[1], sys.argv[1])\n"
                "one.tools.mkdir(parents=True)\n"
                "one.command = lambda tools: [sys.executable, sys.argv[2]]\n"
                "one.worker.start()\n"
                "one.ears.start()\n"
                "print('ready', flush=True)\n"
                "time.sleep(600)\n")
        with socket.create_server(("127.0.0.1", 0)) as server:
            server.settimeout(60)
            proc = subprocess.Popen(
                [sys.executable, "-c", host, self.folder, ROOT / "scripts" / "studio_daemon.py"], stdout=subprocess.PIPE,
                env=dict(os.environ, PYTHONPATH=os.pathsep.join((str(self.folder), str(ROOT))), LINE=str(server.getsockname()[1])))
            self.addCleanup(proc.wait, 5)
            self.addCleanup(proc.kill)
            with proc.stdout:
                self.assertEqual(proc.stdout.readline().strip(), b"ready")
            lines = [server.accept()[0] for _ in range(3)]
            proc.kill()
            for line in lines:
                with line, suppress(ConnectionResetError):  # Windows says it this way.
                    line.settimeout(20)
                    self.assertEqual(line.recv(1), b"")

    # --- Files ---

    def test_the_sound_becomes_samples_behind_a_free_place_for_the_header(self):
        asked = []

        def ffmpeg(options, blocks, check):
            asked.append((options, b"".join(blocks), check))
            yield np.ones((3, 2), "<i2")
            yield np.ones((2, 2), "<i2")

        job, file = studio_daemon.Job(self.worker, {"id": 99}), io.BytesIO()
        with patch.object(studio_daemon, "ffmpeg", ffmpeg):
            self.assertEqual(studio_daemon.decode(job, bytearray(b"m4a" * 100_000), file), 5)
        self.assertEqual(file.getvalue(), bytes(128) + b"\1\0" * 10)
        self.assertEqual(asked, [(["-i", "pipe:0", "-t", "900"], b"m4a" * 100_000, job.wait)])

    def test_a_step_that_fails_tells_its_own_place(self):
        """And not that of the missing file, because of which it was worked out."""
        answer = self.ask(lambda job: studio_daemon.kept(self.folder / "beat.npy", lambda: {}["beat"]))
        self.assertEqual(answer["error"], "failed")
        self.assertRegex(answer["why"], r"^KeyError, test_daemon\.py line \d+$")

    def test_a_separation_that_fails_gives_the_memory_back(self):
        """Its network needs more than a gigabyte, and the full mix is the next thing that a PC with little memory tries."""
        with patch.object(studio_daemon, "separate", side_effect=Trouble("memory")), \
                patch.object(studio_daemon.Networks, "forget") as forget, self.assertRaises(Trouble):
            self.worker.stems(studio_daemon.Job(self.worker, {"id": 99}), None, self.folder)
        self.assertEqual(forget.call_count, 2)

    def test_a_separation_gets_the_memory_of_all_networks_and_is_made_once(self):
        steps, folder = [], self.folder

        class Networks:
            def __call__(self, name, wait):
                return name

            def forget(self):
                steps.append("forget")

        def separate(source, path, network, step):
            steps.append(network)
            np.save(path, np.zeros((6, 4, 2), "<i2"))

        self.worker.networks = Networks()
        with patch.object(studio_daemon, "separate", separate):
            for _ in range(2):
                self.assertEqual(self.worker.stems(studio_daemon.Job(self.worker, {"id": 99}), None, folder).shape, (6, 4, 2))
        self.assertEqual(steps, ["forget", "htdemucs_6s_fp16weights.onnx", "forget"])

    def test_bars_that_miss_their_place_by_too_much_leave_the_recording_its_own_time(self):
        """Milliseconds of the first bar and of the worst one. The filter for another key makes the clicks softer."""
        song, sound, out = {"lock": True}, np.zeros((8, 2), "<i2"), str(self.folder / "song.wav")
        with patch("song_audio.render", lambda sound, song: iter([sound])), \
                patch("song_audio.unlocked", lambda song: {"lock": False}), \
                patch.object(studio_daemon, "pitched", lambda blocks, pitch, check: blocks):
            for first, worst, pitch, kept in ((10, 15, 0, True), (10.1, 1, 0, False), (1, 15.1, 0, False), (1, 30, 2, True),
                                              (1, 30.1, 2, False)):
                with self.subTest(first=first, worst=worst, pitch=pitch), \
                        patch("song_audio.measure", lambda *_: (first, worst, 9)):
                    made, frames = self.worker.write(studio_daemon.Job(self.worker, {"id": 99}), sound, song, pitch, out)
                    self.assertEqual((made["lock"], frames), (kept, 8))

    def test_a_virus_scanner_may_hold_a_finished_file_for_a_moment(self):
        """Windows doesn't let anybody rename or delete it meanwhile, and the work of a minute would be lost."""
        held, real = [3], os.replace

        def replace(source, target):
            if held[0]:
                held[0] -= 1
                raise PermissionError(errno.EACCES, "The process cannot access the file because it is being used by another process")
            real(source, target)

        with patch.object(studio_daemon.os, "replace", replace):
            made = studio_daemon.kept(self.folder / "beat-3.npy", lambda: np.arange(4))
        self.assertEqual((made.tolist(), np.load(self.folder / "beat-3.npy").tolist(), held), ([0, 1, 2, 3], [0, 1, 2, 3], [0]))
        self.assertEqual([path.name for path in self.folder.iterdir()], ["beat-3.npy"])

    def test_a_file_that_was_not_finished_leaves_nothing_and_the_old_one_stays(self):
        path = self.folder / "source.npy"
        path.write_bytes(b"the old one")
        with self.assertRaises(ZeroDivisionError), studio_daemon.open_new(path) as file:
            file.write(b"half")
            1 / 0
        self.assertEqual({one.name: one.read_bytes() for one in self.folder.iterdir()}, {"source.npy": b"the old one"})

    def test_what_was_heard_is_heard_again_after_the_file_was_damaged(self):
        path, made = self.folder / "chords-4.npy", []
        for _ in range(2):
            self.assertEqual(studio_daemon.kept(path, lambda: made.append(1) or np.arange(3)).tolist(), [0, 1, 2])
        path.write_bytes(path.read_bytes()[:-8])
        self.assertEqual(studio_daemon.kept(path, lambda: made.append(1) or np.arange(3)).tolist(), [0, 1, 2])
        self.assertEqual((len(made), np.load(path).tolist()), (2, [0, 1, 2]))


if __name__ == "__main__":
    unittest.main()
