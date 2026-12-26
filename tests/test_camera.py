"""The camera phone, with a stand-in for the phone. No real network but this computer's own address."""

import contextlib
import errno
import http.client
import io
import json
import random
import socket
import ssl
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import camera
import camera_ingest
import cover
import server
from camera import Camera
from camera_ingest import fit_clock, look_inside
from tests.film_file import box, film, pictures
from tests.test_pages import PageCase
from tests.test_performance import Take

try:
    from cryptography import x509
except ImportError:
    x509 = None


class FileTests(unittest.TestCase):
    def look(self, data, **more):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "film.mp4").write_bytes(data)
            return look_inside(Path(folder, "film.mp4"), **more)

    def test_only_the_pictures_of_a_film_count_and_not_its_sound(self):
        for sound in (False, True):
            found = self.look(film(3840, 2160, pictures(10), sound=sound))
            self.assertEqual((found["width"], found["height"], found["frames"], found["missing"]), (3840, 2160, 300, 0))
            self.assertAlmostEqual(found["seconds"], 10, places=3)
            self.assertAlmostEqual(found["pause"], 1 / 30, places=3)

    def test_a_film_says_where_its_first_picture_stands_and_when_that_was(self):
        found = self.look(film(1280, 720, [1.02 + t for t in pictures(3)], sound=True, ntp=1798166296.25))
        self.assertAlmostEqual(found["first"], 1.02, places=3)
        self.assertAlmostEqual(found["ntp"], 1798166296.25, places=3)
        self.assertTrue(found["whole"])
        found = self.look(film(1280, 720, pictures(3), whole=False))
        self.assertEqual((found["whole"], found["ntp"], found["first"]), (False, None, 0))

    def test_holes_are_missing_pictures_but_a_slow_or_a_trembling_camera_loses_nothing(self):
        self.assertEqual(self.look(film(64, 64, pictures(10, without={40, 41, 42, 200})))["missing"], 4)
        self.assertAlmostEqual(self.look(film(64, 64, pictures(10, without={40, 41, 42, 200})))["pause"], 4 / 30, places=3)
        self.assertEqual(self.look(film(64, 64, pictures(300, 29.97)))["missing"], 0)
        dice = random.Random(1)
        late = [t + dice.uniform(0, .03) for t in pictures(60)]  # Each one gets its time when it arrives.
        self.assertEqual(self.look(film(64, 64, late))["missing"], 0)
        self.assertEqual(self.look(film(64, 64, pictures(10, 24)), fps=24)["missing"], 0)
        self.assertEqual(self.look(film(64, 64, pictures(10, 15)))["missing"], 149)  # Every second one, but for the end.

    def test_a_film_that_is_still_written_is_read_as_far_as_it_goes(self):
        whole = film(1920, 1080, pictures(3), whole=False)
        last = whole.rindex(b"moof")
        self.assertEqual(self.look(whole[:last + 60])["frames"], 60)
        self.assertEqual(self.look(whole[:200])["frames"], 0)
        self.assertEqual(self.look(b"")["frames"], 0)


class ClockTests(unittest.TestCase):
    def test_slow_trips_and_a_fast_clock_are_taken_out(self):
        dice = random.Random(1)
        samples = []
        for second in range(300):
            there, back = .002 + abs(dice.gauss(0, .004)), .002 + abs(dice.gauss(0, .001))
            if second % 7 == 0:
                there += .2  # A trip that was held up on its way to the PC.
            phone = 50 + second
            samples.append([(phone + (there + back) / 2) * 1000, 7000 + phone * 1.00008 + there, (there + back) * 1000])
        offset, rate, unsure = fit_clock(samples)
        self.assertAlmostEqual(rate, 1.00008, delta=.00001)
        for phone in (50, 200, 349):
            self.assertLess(abs(offset + rate * phone - 7000 - phone * 1.00008), .003)
        self.assertLess(unsure, .01)

    def test_the_quickest_look_counts_whenever_it_came(self):
        slow, quick = [1100, 101.0, 200], [2001, 102.001, 2]  # The slow one lost its 200 ms on the way back to the phone.
        for looks in ([slow, quick], [quick, slow]):
            offset, _, unsure = fit_clock(looks)
            self.assertAlmostEqual(offset, 100, delta=.001)
            self.assertLess(unsure, .002)

    def test_quick_looks_before_and_after_a_film_are_enough_for_the_line(self):
        def look(phone, there, back):  # The clock of the phone runs 40 millionths too slow.
            return [(phone + (there + back) / 2) * 1000, 500 + phone * 1.00004 + there, (there + back) * 1000]

        quiet = [look(start + n / 20, .002, .002) for start in (0, 302) for n in range(20)]
        full = [look(second, .06, .002) for second in range(2, 302)]  # The film itself fills the way to the PC.
        offset, rate, unsure = fit_clock(quiet[:20] + full + quiet[20:])
        for phone in (1, 151, 302):
            self.assertAlmostEqual(offset + rate * phone, 500 + phone * 1.00004, delta=.001)
        self.assertLess(unsure, .005)

    def test_a_clock_that_jumped_is_not_trusted(self):
        samples = [[s * 1000, 900 + s + (3 if s > 60 else 0), 4] for s in range(120)]
        self.assertGreater(fit_clock(samples)[2], 1)
        self.assertIsNone(fit_clock([]))
        self.assertEqual(fit_clock([[2000, 12, 6]]), (10, 1.0, .003))


class Phone(unittest.TestCase):
    """A camera whose clock only moves when a test says so."""

    def setUp(self):
        self.now = 1000.0
        self.clock = Mock(wraps=time, monotonic=lambda: self.now, perf_counter=lambda: self.now,
                          time=lambda: self.now + 5e8)
        for target in (patch.object(camera, "time", self.clock), patch.object(camera_ingest, "time", self.clock), patch.object(camera, "POLL", 0)):
            target.start()
            self.addCleanup(target.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.started = []
        self.camera = self.start()

    def start(self):
        made = Camera(self.folder / "camera", [self.folder / "videos", self.folder / "other"], started=self.started.append)
        made.open()
        return made

    def say(self, page="one", phone="p", **more):
        return self.camera.talk({"page": page, "phone": phone, "state": "ready", **more}, "192.168.1.20")

    def film(self, title="Blue Moon", **more):
        """A film whose first picture is there."""
        self.say(hello=True)
        key = self.camera.roll(title, **more)
        self.assertEqual(self.say()["roll"], key)
        self.say(rolling=key)
        return key

    def finish(self, key, size, **more):
        return self.camera.done({"key": key, "size": size, "seconds": 3.5, "frames": 105, "width": 1920, "height": 1080,
                                 "began": 2000, "clock": [[2000, 900, 4]], "codec": "avc", **more})

    def videos(self):
        return sorted(p.name.split(" ", 2)[-1] for p in (self.folder / "videos").iterdir())


class FilmTests(Phone):
    def test_a_video_whose_phone_died_still_fits_the_sound(self):
        key = self.film()
        self.say(rolling=key, film={"key": key, "began": 2000, "clock": [[2000, 900, 4], [7000, 905.001, 6], ["x", 1, 2]]})
        self.say(rolling=key, film={"key": key, "began": 2000, "clock": [[7000, 905.001, 6], [9000, 907, 4]]})
        self.say(rolling=key, film={"key": "other", "began": 9, "clock": [[1, 2, 3]]})
        self.say(rolling=key, film="nonsense")
        self.camera.piece(key, 0, b"abcd", 8)
        self.say(page="two", hello=True)  # The page was loaded again, so its film is gone.
        self.now += 600
        self.camera.tick()
        self.assertFalse(self.camera.films)
        facts = json.loads(next((self.folder / "videos").glob("*.json")).read_text())
        self.assertFalse(facts["whole"])
        self.assertAlmostEqual(facts["began"], 900 + 5e8, delta=.01)

    def test_a_take_becomes_a_video_with_its_song_and_its_place_in_time(self):
        key = self.film()
        self.assertEqual(self.started, [key])
        self.assertEqual(self.camera.view()["film"], "Filming")
        self.assertEqual(self.camera.piece(key, 0, b"abcd", 2), (4, ""))
        self.camera.cut(key)
        self.assertIsNone(self.say()["roll"])
        self.assertTrue(self.camera.busy())
        self.camera.piece(key, 4, b"ef", 3.5, 8)
        self.assertEqual(self.camera.view()["film"], "Saving the video, 75 %")
        self.assertEqual(self.finish(key, 8), (6, "more"))
        self.camera.piece(key, 6, b"gh", 3.5, 8)
        self.assertEqual(self.finish(key, 8), (8, ""))
        self.assertEqual(self.finish(key, 8), (0, ""))  # The answer got lost, so the phone asks again.
        self.assertEqual((self.camera.view()["film"], self.camera.busy()), ("Video saved", False))
        self.assertEqual(self.videos(), ["Blue Moon.json", "Blue Moon.mp4"])
        self.assertEqual(self.camera.last.path.read_bytes(), b"abcdefgh")
        facts = json.loads(self.camera.last.path.with_suffix(".json").read_text())
        self.assertEqual((facts["began"], facts["unsure"], facts["whole"], facts["seconds"]), (900 + 5e8, .002, True, 3.5))

    def test_pieces_that_come_twice_or_too_early_do_no_harm(self):
        key = self.film()
        self.assertEqual(self.camera.piece(key, 4, b"late"), (0, ""))
        self.camera.piece(key, 0, b"abcd")
        self.assertEqual(self.camera.piece(key, 0, b"abcd"), (4, ""))
        self.assertEqual(self.camera.piece(key, 4, b"ef"), (6, ""))
        self.assertEqual(self.camera.films[key].part.read_bytes(), b"abcdef")
        self.assertIsNone(self.camera.piece("unknown", 0, b"abcd"))

    def test_a_phone_may_try_how_fast_its_way_to_the_pc_is(self):
        self.say(hello=True)
        self.assertEqual(self.camera.piece("trial", 0, b"abcd"), (0, ""))
        self.assertEqual(self.videos(), [])

    def test_a_take_that_never_began_leaves_nothing(self):
        key = self.film()
        self.camera.piece(key, 0, b"abcd")
        self.camera.cut(key, False)
        self.assertNotIn(key, self.say()["films"])
        self.assertIsNone(self.camera.piece(key, 4, b"ef"))
        self.assertEqual(self.videos(), [])
        self.assertEqual(self.camera.view()["film"], "")
        self.camera.cut(self.camera.roll("Fly"))  # The phone had not even started.
        self.assertFalse(self.camera.busy())

    def test_a_film_that_ends_without_a_picture_leaves_neither_a_note_nor_its_sound(self):
        def copied(report, target):
            target.with_suffix(".wav").write_bytes(b"RIFF")
            return target.with_suffix(".wav")

        for early in (True, False):  # Live's sound comes before the end of the film, or after it.
            key = self.film()
            film = self.camera.films[key]
            self.camera.cut(key)
            self.camera.wants_sound(key)
            self.assertTrue(self.videos())  # The note.
            with patch.object(cover, "copy_sound", copied):
                if early:
                    self.camera._fetch(film, {}, 0, lambda: None, lambda: None)
                    self.assertEqual(film.sound, "here")
                self.say(page="two" if early else "three", hello=True)  # The page was loaded again before it had sent anything.
                if not early:
                    self.camera._fetch(film, {}, 0, lambda: None, lambda: None)
            self.assertEqual((early, self.videos()), (early, []))
            self.assertEqual(self.camera.view()["film"], "No video of this take. " + camera.WHY["closed"])
            self.camera = self.start()
            self.assertFalse(self.camera.busy())

    def test_two_takes_with_one_name_keep_both_videos(self):
        for data in (b"one", b"two"):
            key = self.film('A/B: "C"?')
            self.camera.piece(key, 0, data, 1)
            self.camera.cut(key)
            self.finish(key, 3)
        self.assertEqual([n for n in self.videos() if n.endswith("mp4")], ["A B C 2.mp4", "A B C.mp4"])

    def test_a_full_disk_loses_nothing(self):
        key = self.film()
        self.camera.piece(key, 0, b"abcd", 1)
        real = open

        class Full(io.FileIO):
            def write(self, data):
                super().write(data[:1])
                raise OSError(errno.ENOSPC, "full")

        with patch("builtins.open", lambda p, m: Full(p, m) if str(p).endswith(".part") else real(p, m)):
            self.assertEqual(self.camera.piece(key, 4, b"efgh"), (4, "full"))
        self.assertEqual(self.camera.trouble(), camera.TROUBLE["full"])
        self.camera.cut(key)
        self.assertIn("Free some space", self.camera.view()["film"])
        self.assertEqual(self.camera.piece(key, 4, b"efgh", 2), (8, ""))
        self.finish(key, 8)
        self.assertEqual(self.camera.last.path.read_bytes(), b"abcdefgh")

    def test_little_room_stops_the_camera_before_it_films(self):
        self.say(hello=True)
        with patch.object(camera.shutil, "disk_usage", return_value=Mock(free=5e8)):
            self.now += 6
            self.say()
            self.assertTrue(self.camera.view()["ready"])  # Whoever asks may hold a lock, so nobody waits for the disk here.
            self.camera.tick()
            self.assertEqual(self.camera.view()["text"], camera.TROUBLE["full"])
            self.assertEqual(self.say()["wrong"], camera.TROUBLE["full"])  # The phone that films says it as well.
        self.now += 6
        self.say()
        self.camera.tick()
        self.assertTrue(self.camera.view()["ready"])
        self.assertEqual(self.say()["wrong"], "")

    def test_a_film_that_never_ends_stops_before_the_disk_is_full(self):
        key = self.film()
        with patch.object(camera_ingest, "FILM_LIMIT", 6):
            self.assertEqual(self.camera.piece(key, 0, b"abcd", 5), (4, ""))
            self.assertIsNone(self.camera.piece(key, 4, b"efgh", 9))  # The phone lets go of it instead of asking for ever.
        self.assertIsNone(self.say(rolling=key)["roll"])
        self.assertEqual(self.camera.view()["film"], "The video ends at 0:05. It was longer than the PC saves in one video.")
        self.assertEqual(self.camera.last.path.read_bytes(), b"abcd")

    def test_a_five_minute_take_fits_on_the_disk_before_it_starts(self):
        minutes = 5 * 60 * 40e6 / 8  # At the most that a phone sends.
        self.assertGreater(camera.ROOM, 3 * minutes + 3e8)  # The film, a copy of it with each sound, and the finished video.
        self.assertGreater(camera_ingest.FILM_LIMIT, 10 * minutes)
        self.assertIn(f"{camera.ROOM / 1e9:.0f} GB", camera.TROUBLE["full"])

    def test_the_window_says_how_much_room_the_videos_take(self):
        self.say(hello=True)
        with patch.object(camera.shutil, "disk_usage", return_value=Mock(free=71.4e9)):
            self.assertEqual(self.camera.window()["disk"], "71.4 GB are free there.")
            (self.camera.videos / "take.mp4").write_bytes(bytes(3_000_000))
            self.now += 31
            self.assertEqual(self.camera.window()["disk"], "They take 3 MB, and 71.4 GB are free. Third Hand never deletes one.")

    def test_a_folder_that_windows_protects_is_replaced(self):
        (self.folder / "videos").rmdir()
        (self.folder / "videos").write_text("a file is in the way")
        self.camera = self.start()
        self.assertEqual(self.camera.videos, self.folder / "other")


class FinishedTests(Phone):
    """The finished videos go to the phone that films, because they are posted from there."""

    def make(self, key):
        """What the PC does after a take: the maker writes the video and says so."""
        made = cover.Cover(key, self.folder / "videos" / f"{key}.mp4", {})
        made.taken = self.taken.index(key)
        made.out.write_bytes(b"0123456789")
        self.camera.covers.done[key] = made
        self.camera._made()

    def take(self, **more):
        key = self.film(**more)
        self.camera.cut(key)
        self.camera.piece(key, 0, b"film", 3.5)
        self.finish(key, 4)
        self.taken.append(key)
        return key

    def setUp(self):
        super().setUp()
        self.taken = []

    def offered(self):
        return [v["key"] for v in self.say()["videos"]]

    def test_the_phone_hears_of_every_finished_video_newest_first(self):
        first, second = self.take(), self.take()
        self.assertEqual(self.offered(), [])
        before = self.say()["seen"]
        self.make(second)
        self.make(first)  # The older take was ready later.
        self.assertGreater(self.say()["seen"], before)  # A phone that waits for news gets its answer.
        self.assertEqual(self.offered(), [second, first])
        newest = self.say()["videos"][0]
        self.assertEqual((newest["name"], newest["size"]), (f"{second} cover.mp4", 10))
        same = self.say()["seen"]
        self.camera._made()  # Only the percent went up.
        self.assertEqual(self.say()["seen"], same)
        (self.folder / "videos" / f"{first} cover.mp4").unlink()
        self.assertEqual(self.offered(), [second])

    def test_a_take_that_was_recorded_again_is_not_offered(self):
        first = self.take()
        self.make(first)
        again = self.film(instead=first)
        self.camera.cut(again, False)  # Cancelled while Live counted in, so the first one stays.
        self.assertEqual(self.offered(), [first])
        again = self.take(instead=first)
        self.assertEqual(self.offered(), [])
        self.make(again)
        self.assertEqual(self.offered(), [again])


class ShelfTests(Phone):
    """The videos of older takes: open again, deleted, and back."""

    def take(self, number, sound=True, arrive=True, **more):
        key = self.film(**more)
        self.camera.belongs(key, number)
        self.camera.wants_sound(key)
        self.camera.cut(key)
        if arrive:
            self.arrive(key, sound)
        return key

    def arrive(self, key, sound=True):
        self.camera.piece(key, 0, b"film", 3.5)
        film = self.camera.films[key]
        if sound:
            film.sound_file = film.part.with_suffix(".wav")
            film.sound_file.write_bytes(b"wave")
            film.sound, film.sound_facts = "here", {"began": 900.0, "rate": 1.0, "unsure": .001}
        self.finish(key, 4)

    def make(self, key):
        """What the maker does, without FFmpeg."""
        made = self.camera.covers.known[key]
        made.out.write_bytes(b"cover")
        with self.camera.covers.cond:
            self.camera.covers.line = [c for c in self.camera.covers.line if c is not made]
            made.state = "ready"
            self.camera.covers.done[key] = made
        self.camera.covers._keep(made)

    def test_a_late_upload_does_not_push_aside_the_newer_take(self):
        old = self.take(7, arrive=False)
        self.now += 60
        new = self.take(8)
        self.make(new)
        self.now += 60
        self.arrive(old)
        self.assertEqual((self.camera.last.key, self.camera.view()["take"]), (new, 8))
        self.assertEqual(self.camera.view()["cover"]["state"], "ready")
        self.assertIsNotNone(self.camera.covers.file(new, "video"))
        self.make(old)
        self.assertEqual([v["key"] for v in self.camera.finished()["videos"]], [new, old])

    def test_a_cancelled_redo_leaves_the_video_of_the_take_before(self):
        first = self.take(7)
        again = self.film(instead=first)
        self.camera.cut(again, False)
        self.assertEqual(self.camera.last.key, first)

    def test_an_older_take_opens_with_its_video_even_after_a_restart(self):
        first, second = self.take(7), self.take(8)
        self.make(first)
        for restart in (False, True):
            with self.subTest(restart=restart):
                if restart:
                    self.camera = self.start()
                self.assertTrue(self.camera.has_video(7))
                key = self.camera.show_take(7)
                self.assertEqual((self.camera.view()["take"], self.camera.view()["cover"]["key"]), (7, key))
                self.assertEqual(self.camera.view()["cover"]["state"], "ready")
                self.assertEqual(self.camera.covers.file(key, "video").read_bytes(), b"cover")
                self.assertIsNone(self.camera.show_take(99))  # Not filmed, so no other video is shown for it.
                self.assertIsNone(self.camera.last)
        self.assertNotEqual(first, second)

    def test_a_deleted_take_takes_its_files_along_and_undo_brings_them_back(self):
        self.make(self.take(7))
        kept = self.take(8)
        files = self.videos()
        self.assertTrue(self.camera.put_away(7, True))
        away = self.folder / "videos" / "Deleted takes"
        self.assertEqual(len(list(away.iterdir())), 4)
        self.assertEqual(self.camera.last.key, kept)
        self.camera = self.start()  # Undo works after a restart too.
        self.assertTrue(self.camera.put_away(7, True))
        self.assertTrue(self.camera.put_away(7, False))
        away.rmdir()
        self.assertEqual(self.videos(), files)

    def test_files_that_are_in_use_are_moved_later(self):
        key = self.take(7, arrive=False)
        self.assertFalse(self.camera.put_away(7, True))
        self.arrive(key)
        self.camera.covers.now = self.camera.covers.known[key]
        self.assertFalse(self.camera.put_away(7, True))
        self.camera.covers.now = None
        with patch.object(Path, "replace", side_effect=PermissionError):
            self.assertFalse(self.camera.put_away(7, True))
        self.assertTrue(self.camera.put_away(7, True))
        self.assertFalse(self.camera.has_video(7) and self.camera.shelf[7].parent.name != camera.AWAY)

    def test_undo_brings_back_every_file_of_a_move_that_stopped_halfway(self):
        self.make(self.take(7))
        before, real = self.videos(), Path.replace

        def locked(path, target):
            if path.name.endswith("cover.mp4"):
                raise PermissionError
            return real(path, target)

        with patch.object(Path, "replace", locked):
            self.assertFalse(self.camera.put_away(7, True))
        self.assertTrue(self.camera.put_away(7, False))
        (self.folder / "videos" / camera.AWAY).rmdir()
        self.assertEqual(self.videos(), before)

    def test_a_video_that_was_deleted_by_hand_is_no_trouble(self):
        self.take(7)
        self.take(8)
        self.camera = self.start()
        for about in self.camera.shelf.values():
            about.with_suffix(".mp4").unlink()
        self.assertIsNone(self.camera.show_take(7))
        self.assertEqual(self.camera.view()["film"], "")  # Every phone reads this.
        self.assertFalse(self.camera.has_video(7))
        self.camera = self.start()
        self.assertFalse(self.camera.has_video(8))

    def test_undo_never_lays_an_old_video_over_a_new_one(self):
        self.clock.strftime = lambda text, *at: "2026-12-24 20-15 "  # All within one minute.
        first = self.take(7)
        before = self.camera.shelf[7].with_suffix(".mp4").name
        self.assertTrue(self.camera.put_away(7, True))
        second = self.take(8)
        self.assertNotEqual(self.camera.shelf[8].with_suffix(".mp4").name, before)
        self.assertTrue(self.camera.put_away(7, False))
        self.assertEqual(len(list((self.folder / "videos").glob("*.mp4"))), 2)
        self.assertNotEqual(first, second)

    def test_a_full_disk_keeps_the_note_that_names_the_take(self):
        key = self.take(7)

        def full(path, *_):
            open(path, "w").close()  # The old words are gone, and there is no room for the new ones.
            raise OSError(errno.ENOSPC, "full")

        with patch("library.os.fsync", side_effect=OSError(errno.ENOSPC, "full")), patch.object(Path, "write_text", full):
            self.make(key)
        self.camera = self.start()
        self.assertTrue(self.camera.has_video(7))

    def test_after_a_restart_one_video_is_made_once(self):
        self.take(7)
        with patch.object(cover.Covers, "_start", lambda covers: None):
            self.camera = self.start()
            self.assertEqual(len(self.camera.covers.line), 1)
            key = self.camera.show_take(7)
            self.assertEqual([made.key for made in self.camera.covers.line], [key])

    def test_a_cancelled_redo_whose_film_had_ended_brings_the_first_video_back(self):
        first = self.take(7)
        self.make(first)
        second = self.film(instead=first)
        self.camera.piece(second, 0, b"film", 3.5)
        self.say(page="two", hello=True)  # The camera page was loaded again.
        self.camera.cut(second, False)
        self.assertEqual(self.camera.last.key, first)
        self.assertIn(first, [video["key"] for video in self.camera.finished()["videos"]])


class TroubleTests(Phone):
    def test_a_camera_that_nobody_uses_waits_for_its_phone_and_is_no_trouble(self):
        nobody = {"ready": False, "here": False, "text": "", "format": "", "film": "", "state": "", "take": 0, "cover": None}
        self.assertEqual(self.camera.view(), nobody)
        self.say(hello=True)
        self.assertEqual(self.camera.view(), dict(nobody, ready=True, here=True))
        self.say(state="left")  # Somebody closed the page on purpose.
        self.assertEqual(self.camera.view(), nobody)
        self.assertFalse(self.camera.expected())
        self.camera.close()
        self.assertIsNone(self.camera.view())

    def test_a_page_that_was_closed_says_nothing_more(self):
        """A browser hides a page right after it has closed it, and the page tells that too."""
        self.say(hello=True)
        self.say(state="left")
        self.say(state="hidden")
        self.assertFalse(self.camera.expected())
        self.say("two", hello=True)  # Somebody opens it again.
        self.assertTrue(self.camera.view()["ready"])

    def test_the_button_says_in_short_what_the_phone_films_in(self):
        for width, height, fps, short in ((3840, 2160, 30, "4K 30"), (1080, 1920, 60, "Full HD 60"), (1280, 720, 24, "720p 24")):
            self.say(hello=True, width=width, height=height, fps=fps)
            self.assertEqual(self.camera.view()["format"], short)

    def test_less_than_4k_is_said_and_never_hidden(self):
        best = {"width": 3840, "height": 2160, "fps": 30, "codec": "hevc", "limit": ""}
        for more, picture, why in (
                ({}, "4K (3840 × 2160) at 30", ""),
                ({"width": 1920, "height": 1080, "limit": "camera"}, "Full HD (1920 × 1080) at 30", "This camera can't do 4K."),
                ({"width": 1920, "height": 1080, "limit": "phone"}, "Full HD (1920 × 1080) at 30", "The phone can't keep up in 4K."),
                ({"width": 1920, "height": 1080}, "Full HD (1920 × 1080) at 30", "This camera can't do 4K."),
                ({"width": 1280, "height": 720, "limit": "camera"}, "1280 × 720 at 30", "This camera can't do 4K."),
                ({"fps": 20}, "4K (3840 × 2160) at 20", "The camera gives only 20 pictures a second. More light can help.")):
            with self.subTest(more):
                self.say(hello=True, **dict(best, **more))
                self.assertEqual(self.camera.window()["picture"], f"It films in {picture} pictures a second.{why and ' ' + why}")
                view = self.camera.view()
                self.assertEqual((view["ready"], view["text"]), (True, why and "Camera ready. " + why))

    def test_the_player_reads_what_is_wrong(self):
        for state, words in (("asking", "Tap Allow"), ("denied", "Allow the camera"), ("taken", "app"), ("hidden", "locked or shows another page"),
                             ("broken", "reload"), ("old", "iOS")):
            with self.subTest(state):
                self.say(hello=True, state=state)
                view = self.camera.view()
                self.assertEqual((view["here"], view["ready"], view["text"]), (True, False, camera.TROUBLE[state]))
                self.assertIn(words, view["text"])
                self.assertEqual(view["text"].count(". "), 0)  # One sentence.
        self.say(state="ready")
        self.now += camera.SILENT + 1
        view = self.camera.view()
        self.assertEqual((view["here"], view["ready"], view["text"]), (False, False, camera.TROUBLE["away"]))
        self.assertIn("network", view["text"])
        changed = self.camera.changed = Mock()
        self.camera.tick()
        self.camera.tick()
        self.assertEqual(changed.call_count, 1)  # The phones hear about it once.

    def test_a_break_in_the_wifi_only_delays_the_video(self):
        key = self.film()
        self.camera.piece(key, 0, b"abcd", 2)
        self.now += 60
        self.assertIn("films on and sends the video later", self.camera.view()["film"])
        self.camera.cut(key)
        self.assertIn("comes when it is back", self.camera.view()["film"])
        self.now += camera.PATIENCE - 1
        self.camera.tick()
        self.assertIsNone(self.say()["roll"])
        self.assertEqual(self.camera.piece(key, 4, b"ef", 3.5), (6, ""))
        self.finish(key, 6)
        self.assertEqual(self.camera.view()["film"], "Video saved")

    def test_a_phone_that_never_comes_back_leaves_what_it_sent(self):
        key = self.film()
        self.camera.piece(key, 0, b"abcd", 83.2)
        self.camera.cut(key)
        self.now += camera.PATIENCE + 1
        self.camera.tick()
        self.assertEqual(self.camera.view()["film"], "The video ends at 1:23. The camera phone did not come back.")
        self.assertFalse(json.loads(self.camera.last.path.with_suffix(".json").read_text())["whole"])

    def test_a_reloaded_page_ends_its_film_but_can_make_the_next(self):
        key = self.film()
        self.camera.piece(key, 0, b"abcd", 5)
        self.assertIsNone(self.say("two", hello=True)["roll"])
        self.assertEqual(self.camera.view()["film"], "The video ends at 0:05. The page on the camera phone was closed.")
        self.assertEqual(self.say("one"), {"elsewhere": True})
        self.assertTrue(self.camera.view()["ready"])

    def test_a_closed_page_ends_its_film(self):
        key = self.film()
        self.say(state="left")
        self.assertNotIn(key, self.camera.films)
        self.assertEqual(self.camera.view()["film"], "No video of this take. The page on the camera phone was closed.")

    def test_a_second_phone_takes_over_but_not_during_a_take(self):
        key = self.film()
        self.assertEqual(self.say("two", "q", hello=True), {"elsewhere": True, "filming": True})
        self.camera.piece(key, 0, b"abcd", 5)
        self.camera.cut(key)
        self.assertIn("seen", self.say("two", "q", hello=True))
        self.assertEqual(self.say("one"), {"elsewhere": True})
        self.finish(key, 4)  # The first phone still brings its video home.
        self.assertEqual(self.camera.view()["film"], "Video saved")

    def test_a_restart_of_stagerig_finds_the_video_again(self):
        key = self.film()
        self.camera.piece(key, 0, b"abcd", 5)
        self.camera = self.start()
        answer = self.say(rolling=key)
        self.assertEqual((answer["roll"], answer["films"]), (None, [key]))
        self.assertEqual(self.camera.piece(key, 4, b"ef", 6), (6, ""))
        self.finish(key, 6)
        self.assertEqual(self.videos(), ["Blue Moon.json", "Blue Moon.mp4"])

    def test_forgetting_phones_needs_a_new_scan(self):
        self.say(hello=True)
        before = self.camera.code
        self.assertEqual(self.start().code, before)
        self.camera.forget()
        self.assertNotEqual(self.camera.code, before)
        self.assertFalse(self.camera.expected())
        self.assertTrue(Camera.was_on(self.folder / "camera"))
        self.camera.close()
        self.assertFalse(Camera.was_on(self.folder / "camera"))

    def test_the_camera_test_ends_by_itself_and_says_what_arrived(self):
        self.say(hello=True)
        key = self.camera.roll(test=True)
        self.say(rolling=key, browser="iPhone Version/26.1 Mobile/15E148 Safari/604.1")
        self.assertEqual(self.started, [])  # No take waits for it.
        self.camera.piece(key, 0, b"abcd", 5)
        self.assertEqual(self.camera.window()["test"]["state"], "running")
        self.now += camera.TEST_SECONDS + 1
        self.camera.tick()
        self.assertIsNone(self.camera.roll_key)
        self.finish(key, 4, pause=.1)
        test = self.camera.window()["test"]
        self.assertEqual((test["state"], test["video"]), ("done", True))
        self.assertIn("Picture 1920 × 1080 (Full HD), 30.0 pictures a second, H.264.", test["lines"])
        self.assertIn("Phone: Safari 26.1.", test["lines"])
        self.assertEqual(self.videos(), [])

    def test_the_camera_test_counts_what_is_really_in_the_file(self):
        def tested(data, **more):
            self.say(hello=True, width=3840, height=2160, fps=30)
            key = self.camera.roll(test=True)
            self.say(rolling=key)
            self.camera.piece(key, 0, data, 5)
            self.camera.cut(key)
            self.finish(key, len(data), **{"seconds": 10, "width": 3840, "height": 2160, "codec": "hevc", "frames": 301, **more})
            return "\n".join(self.camera.window()["test"]["lines"])

        lines = tested(film(3840, 2160, pictures(10, 29.8)))
        self.assertIn("Picture 3840 × 2160 (4K), 29.8 pictures a second, HEVC.", lines)
        self.assertIn("No picture is missing.", lines)  # Two less in ten seconds is only the camera's own clock.
        self.assertNotIn("too slow", lines)
        # The phone says that all is well, and the file says something else.
        lines = tested(film(1920, 1080, pictures(10, without={*range(100, 111), *range(200, 265)})), pause=.4)
        self.assertIn("Picture 1920 × 1080 (Full HD), 22.4 pictures a second, HEVC.", lines)
        self.assertIn("76 of 300 pictures are missing. The longest pause was 2.20 s.", lines)
        self.assertIn("switch off Low Power Mode", lines)  # Nothing gets lost on the way, so the phone was too slow.
        lines = tested(film(3840, 2160, pictures(10)), sharp=.42)
        self.assertIn("The connection was too slow, so the video has 42 % of the best quality.", lines)
        # An upright video lies on its side in the file.
        self.assertIn("Picture 2160 × 3840 (4K)", tested(film(3840, 2160, pictures(10)), width=2160, height=3840))
        self.assertIn("Picture 3840 × 2160 (4K), 30.1", tested(b"no video"))
        nested = b""
        for _ in range(3000):
            nested = box(b"moov", nested)
        self.assertIn("Picture 3840 × 2160 (4K), 30.1", tested(nested))


class PhaseTests(Phone):
    """What the camera phone shows in letters that can be read from the other end of the room."""

    def setUp(self):
        super().setUp()
        self.take, self.making = "", None
        self.camera.stage = lambda: self.take
        self.camera.covers.progress = lambda: self.making

    def phase(self, **more):
        answer = self.say(**more)
        return answer["phase"], answer["since"]

    def test_the_phone_follows_a_take_from_the_count_in_to_the_finished_video(self):
        self.assertEqual(self.phase(hello=True, state="trying"), ("idle", 0))
        self.now += 2
        self.assertEqual(self.phase(), ("ready", 0))
        self.take, key = "count_in", self.camera.roll("Blue Moon")
        self.assertEqual(self.phase(rolling=key), ("count_in", 0))
        self.now += 2
        self.take, seen = "recording", self.camera.number
        self.camera.view()  # The rig asks for it after every change in Live, long before the phone asks again.
        self.assertGreater(self.camera.number, seen)
        self.now += 12
        self.assertEqual(self.phase(rolling=key), ("recording", 12))
        self.take = ""
        self.camera.wants_sound(key)
        self.camera.cut(key)
        self.assertEqual(self.phase(), ("uploading", 0))
        self.camera.piece(key, 0, b"abcd", 5)
        self.finish(key, 4)
        answer = self.say()
        self.assertEqual((answer["phase"], answer["making"]), ("editing", {"step": "audio", "percent": 0}))  # Live's sound is still on its way.
        self.camera.last.sound = "here"
        for step, percent in (("", 0), ("frame", 40), ("export", 9)):
            self.making = {"step": step, "percent": percent}
            answer = self.say()
            self.assertEqual((answer["phase"], answer["making"]), ("editing", {"step": step or "audio", "percent": percent}))
        self.now += 5
        self.making = None
        self.assertEqual(self.phase(), ("saved", 0))
        self.now += 5
        self.assertEqual(self.phase(), ("saved", 5))
        self.assertEqual(self.phase(state="taken")[0], "idle")
        self.assertEqual(self.phase()[0], "saved")
        self.take = "count_in"
        self.camera.roll("Blue Moon")
        self.assertEqual(self.phase()[0], "count_in")

    def test_a_take_without_the_camera_is_none_of_its_business(self):
        self.say(hello=True)
        self.take = "recording"
        self.assertEqual(self.phase()[0], "ready")

    def test_between_the_camera_and_the_count_in_of_live_the_letters_stay(self):
        key = self.film()  # Live has been asked, and has not answered yet.
        self.assertEqual(self.phase(rolling=key)[0], "count_in")

    def test_a_live_film_has_nothing_to_upload(self):
        key = self.film()
        self.camera.films[key].way = Mock()
        self.camera.films[key].way.name = "whip"
        self.camera.cut(key)
        self.assertEqual(self.phase()[0], "editing")

    def test_a_take_without_a_picture_is_not_called_saved(self):
        key = self.film()
        self.camera.cut(key)
        self.finish(key, 0, seconds=0)
        self.assertEqual(self.phase()[0], "ready")

    def test_a_page_that_was_just_opened_is_ready_and_another_phone_does_not_upload_for_it(self):
        key = self.film()
        self.camera.piece(key, 0, b"abcd", 5)
        self.camera.cut(key)
        self.assertEqual(self.phase()[0], "uploading")
        self.assertEqual(self.say("two", "q", hello=True)["phase"], "ready")
        self.finish(key, 4)
        self.assertEqual(self.say("two", "q")["phase"], "ready")

    def test_a_camera_test_counts_its_seconds_and_is_not_a_take(self):
        self.say(hello=True)
        key = self.camera.roll(test=True)
        self.assertEqual(self.phase()[0], "ready")
        self.assertEqual(self.phase(rolling=key), ("recording", 0))
        self.camera.piece(key, 0, b"abcd", 5)
        self.camera.cut(key)
        self.assertEqual(self.phase()[0], "uploading")
        self.finish(key, 4)
        self.assertEqual(self.phase()[0], "ready")

    def test_a_camera_test_that_comes_live_is_not_edited(self):
        self.say(hello=True)
        key = self.camera.roll(test=True)
        self.camera.films[key].way = Mock()
        self.camera.begun(self.camera.films[key], self.camera.page)
        self.camera.cut(key)
        self.assertEqual((list(self.camera.films), self.phase()[0]), ([key], "ready"))

    def test_the_rig_never_waits_for_the_camera(self):
        """It asks with its own lock in its hand, and the camera may just be deleting a film."""
        held, done = threading.Event(), threading.Event()

        def delete():
            with self.camera.cond:
                held.set()
                done.wait(3)
        busy = threading.Thread(target=delete)
        busy.start()
        held.wait(3)
        self.camera.view()
        self.assertTrue(busy.is_alive())
        done.set()
        busy.join()


class TakeWithCamera(Take):
    """The recorder and the camera together. The camera's part is a stand-in."""

    def setUp(self):
        super().setUp()
        self.camera = self.rig.camera = Mock()
        self.camera.trouble.return_value = ""
        self.camera.roll.side_effect = ["film1", "film2"]

    def test_the_camera_films_before_live_counts_in(self):
        self.tap("recordTake", film=True)
        self.assertEqual((self.sent, self.p.snapshot()["take"]), ([], "countIn"))
        self.camera.roll.assert_called_once_with("Blue Moon")
        self.tap("recordTake", film=True)  # A second tap.
        self.p.film_started("other")
        self.assertEqual(self.sent, [])
        self.p.film_started("film1")
        self.assertEqual(self.asked(), ("record", 0.0, 128.0, 144.0, 2.0, 2))
        number = self.number()
        for state in ("countIn", "recording"):
            self.stat(state, number)
        self.camera.cut.assert_not_called()
        self.stat("playing", number)
        self.stat("review", number)
        self.camera.cut.assert_called_once_with("film1", True)
        self.tap("retake", film=True)
        self.p.film_started("film2")
        self.assertEqual(self.asked(), ("redo", 2))
        self.camera.roll.assert_called_with("Blue Moon", instead="film1")

    def test_a_cancelled_count_in_leaves_no_video(self):
        self.tap("recordTake", film=True)
        self.tap("stopTake")
        self.camera.cut.assert_called_once_with("film1", False)
        self.p.film_started("film1")
        self.assertEqual((self.sent, self.p.snapshot()["take"]), ([], "idle"))
        self.tap("recordTake", film=True)
        self.p.film_started("film2")
        self.stat("countIn", self.number())
        self.stat("idle", 0)
        self.camera.cut.assert_called_with("film2", False)

    def test_a_camera_that_cannot_film_leaves_the_choice_to_the_player(self):
        self.camera.trouble.return_value = "Tap Allow on the camera phone."
        self.tap("recordTake", film=True)
        self.assertEqual(self.p.snapshot()["film_failed"], "Tap Allow on the camera phone.")
        self.assertEqual((self.sent, self.p.take), ([], "idle"))
        self.tap("recordTake", film=False)
        self.assertEqual((self.p.snapshot()["film_failed"], self.asked()[0]), ("", "record"))

    def test_a_camera_that_says_nothing_does_not_hold_up_the_player(self):
        self.review()
        self.sent.clear()
        self.tap("retake", film=True)
        self.now += 6
        self.assertTrue(self.p.poll())
        state = self.p.snapshot()
        self.assertEqual((state["film_failed"], state["take"]), ("The camera did not start.", "review"))
        self.camera.cut.assert_called_once_with("film1", False)
        self.tap("stopTake")
        self.assertEqual((self.p.snapshot()["film_failed"], self.p.take), ("", "review"))

    def test_live_can_change_its_mind_while_the_camera_starts(self):
        self.tap("recordTake", film=True)
        self.rig.is_playing = True
        self.p.film_started("film1")
        self.assertEqual((self.sent, self.p.error), ([], "Stop playback first."))
        self.camera.cut.assert_called_once_with("film1", False)

    def test_an_empty_redo_leaves_no_video_and_goes_back_to_the_first(self):
        self.tap("recordTake", film=True)
        self.p.film_started("film1")
        first = self.number()
        for state in ("recording", "playing", "review"):
            self.stat(state, first)
        self.tap("retake", film=True)
        self.p.film_started("film2")
        again = self.number()
        self.camera.belongs.assert_called_with("film2", again)
        self.stat("recording", again)
        self.stat("review", first, message="Nothing was recorded. The take before is back.")
        self.camera.cut.assert_called_with("film2", False)
        self.assertEqual((self.p.take, self.p._take_id), ("review", first))
        self.stat("recording", again)  # A late report.
        self.assertEqual(self.p.take, "review")
        self.camera.roll.side_effect = ["film3"]
        self.tap("retake", film=True)
        self.camera.roll.assert_called_with("Blue Moon", instead="film1")

    def test_an_open_take_brings_its_video_and_redo_replaces_that_one(self):
        self.camera.show_take.return_value = "old"
        self.camera.put_away.return_value = False
        self.review()
        self.p.receive("/stagerig/takes", [1, json.dumps({"key": 1, "part": 1, "parts": 1, "takes": [
            dict(id=5, name="Take 1", at=1, song="", start=0, end=8, on=False, gone=False)]})])
        self.tap("openTake", id=5)
        self.assertEqual(self.asked(), ("open", 5))
        self.camera.show_take.assert_not_called()
        for state in ("playing", "review"):
            self.stat(state, 5)
        self.camera.show_take.assert_called_once_with(5)
        self.assertTrue(self.p.snapshot()["takes"][0]["open"])
        self.tap("retake", film=True)
        self.camera.roll.assert_called_with("Blue Moon", instead="old")

    def test_panic_keeps_what_was_filmed(self):
        self.tap("recordTake", film=True)
        self.p.film_started("film1")
        self.stat("recording", self.number())
        self.p.panic()
        self.camera.cut.assert_called_once_with("film1", True)

    def test_without_a_camera_nothing_changes(self):
        self.camera.expected.return_value = False
        self.tap("recordTake", film=True)
        self.assertEqual(self.asked()[0], "record")
        self.rig.camera = None
        self.stat("review", self.number())
        self.tap("retake", film=True)
        self.assertEqual(self.asked()[0], "redo")


def slowly():
    """40,000 bytes that take a while. A server that closes before their end resets the connection, and its answer is lost."""
    for _ in range(2):
        time.sleep(.1)
        yield b"x" * 20000


@unittest.skipUnless(x509, "needs cryptography")
class SecureTests(PageCase):
    """The real HTTPS server on this computer's own address."""

    def setUp(self):
        super().setUp()
        self.data = Path(self.folder)
        with socket.create_server(("127.0.0.1", 0)) as free:
            port = free.getsockname()[1]
        here = [{"kind": "wifi", "ip": "127.0.0.1"}, {"kind": "bluetooth", "ip": "192.0.2.8"}]
        for target in (patch.object(server, "RUNTIME_DIR", self.folder), patch.object(server, "HOST", "127.0.0.1"),
                       patch.object(server, "rig", self.rig), patch.object(server, "camera_port", lambda: port),
                       patch.object(server, "cached_endpoints", lambda _: here),
                       patch.object(server.Path, "home", return_value=self.data / "home")):
            target.start()
            self.addCleanup(target.stop)
        self.port = port

    def turn_on(self):
        self.assertEqual(server.camera_on(), {"ok": True})
        self.addCleanup(server.camera_off)
        return self.rig.camera

    def phone(self, method, path, body=None, trust=True, **headers):
        secure = ssl.create_default_context()
        if trust:
            secure.load_verify_locations(self.data / "camera" / "certificate.pem")
        connection = http.client.HTTPSConnection("127.0.0.1", self.port, timeout=5, context=secure)
        self.addCleanup(connection.close)
        kind = "application/octet-stream" if isinstance(body, bytes) else "application/json"
        send = {"Origin": f"https://127.0.0.1:{self.port}", "Content-Type": kind,
                "Cookie": "stagerig_camera=" + self.rig.camera.code, **headers}
        connection.request(method, path, json.dumps(body) if isinstance(body, (dict, list)) else body, send)
        response = connection.getresponse()
        return response.status, response.read(), response

    def test_nothing_is_there_until_somebody_turns_it_on(self):
        threads = threading.active_count()
        self.assertEqual(server.camera_window(), {"on": False})
        self.assertFalse((self.data / "camera").exists())
        self.assertIsNone(self.rig.get_snapshot()["camera"])
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.port), 1).close()
        self.assertEqual(threading.active_count(), threads)

    def test_a_browser_that_does_not_know_the_certificate_refuses_it(self):
        self.turn_on()
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.phone("GET", "/", trust=False)
        self.assertEqual(self.phone("GET", "/")[0], 200)  # Known, it is right for this address to the letter.
        with contextlib.closing(socket.create_connection(("127.0.0.1", self.port), 5)) as plain:
            plain.sendall(b"GET / HTTP/1.1\r\n\r\n")
            with contextlib.suppress(ConnectionError):
                self.assertNotIn(b"HTTP/", plain.recv(100))

    def test_the_code_opens_the_camera_and_nothing_else(self):
        camera_ = self.turn_on()
        status, _, response = self.phone("GET", "/pair/" + camera_.code, Cookie="")
        self.assertEqual((status, response.headers["Location"]), (303, "/"))
        for word in ("Secure", "HttpOnly", "SameSite=Lax"):
            self.assertIn(word, response.headers["Set-Cookie"])
        self.assertIsNone(self.phone("GET", "/pair/wrong", Cookie="")[2].headers["Set-Cookie"])
        self.assertEqual(self.phone("GET", "/api/clock")[0], 200)
        self.assertEqual(self.phone("GET", "/api/clock", Cookie="")[0], 404)
        for path in ("/api/state", "/api/songs", "/api/network", "/connect", "/server.py", "/fonts/../server.py"):
            self.assertEqual(self.phone("GET", path)[0], 404, path)
        self.assertEqual(self.phone("POST", "/api/perform", {"type": "panic"})[0], 410)
        # Its cookie is worth nothing on the pages for playing, and theirs nothing here.
        self.assertEqual(self.request("GET", "/api/state", who="x", headers={"Cookie": "stagerig=" + camera_.code}).status, 401)
        self.assertEqual(self.phone("GET", "/api/clock", Cookie="stagerig_camera=" + self.http.pairing["control"])[0], 404)

    def test_other_websites_and_wrong_pieces_are_turned_away(self):
        camera_ = self.turn_on()
        hello = {"page": "a", "phone": "b", "hello": True, "state": "ready"}
        self.assertEqual(self.phone("POST", "/api/camera", hello, Origin="https://example.com")[0], 403)
        self.assertEqual(self.phone("POST", "/api/camera", hello, Cookie="")[0], 403)
        self.assertEqual(self.phone("POST", "/api/camera", hello)[0], 200)
        key = camera_.roll("Song")
        self.phone("POST", "/api/camera", {**hello, "hello": False, "rolling": key})
        self.assertEqual(self.phone("POST", f"/api/piece?key={key}&at=0&seconds=1", b"")[0], 400)
        self.assertEqual(self.phone("POST", f"/api/piece?key={key}&at=x", slowly(), **{
            "Content-Type": "application/octet-stream", "Content-Length": "40000"})[0], 400)
        status, body, _ = self.phone("POST", f"/api/piece?key={key}&at=0&seconds=1", b"abc")
        self.assertEqual((status, json.loads(body)), (200, {"size": 3, "trouble": ""}))
        self.assertEqual(self.phone("POST", "/api/piece?key=other&at=0", b"abc")[0], 410)
        self.assertEqual(self.phone("POST", "/api/camera", ["a"])[0], 400)

    def test_the_camera_knows_where_the_take_is(self):
        stage, performance = self.turn_on().stage, self.rig.performance
        self.assertEqual(stage(), "")
        with patch.object(performance, "_film_wait", ("record", {}, "film", 0)):
            self.assertEqual(stage(), "count_in")
        for take, phase in (("countIn", "count_in"), ("recording", "recording"), ("review", "")):
            with patch.object(performance, "take", take):
                self.assertEqual(stage(), phase)

    def test_only_the_page_that_films_sends_its_picture_live(self):
        camera_ = self.turn_on()
        offer, word = {"Content-Type": "application/sdp"}, "0f8fad5b-d9cb-469f-a165-70867728950e"
        self.phone("POST", "/api/camera", {"page": "a", "phone": "b", "hello": True, "state": "ready"})
        status, body, _ = self.phone("POST", "/whip?page=a", b"v=0", **offer)
        self.assertEqual((status, json.loads(body)["error"]["code"]), (503, "not_ready"))  # This PC has no program for it.
        camera_.whip.close()
        camera_.whip = Mock(post=Mock(return_value=(201, b"v=0 the answer", word)), gets=lambda: None, ready=lambda: True, rolling=None)
        for turned_away in ({"Cookie": ""}, {"Origin": "https://example.com"}, {"Origin": ""}, {"Content-Type": "application/json"}):
            self.assertEqual(self.phone("POST", "/whip?page=a", b"v=0", **{**offer, **turned_away})[0], 403)
        self.assertEqual(self.phone("POST", "/whip?page=other", b"v=0", **offer)[0], 409)
        self.assertEqual(self.phone("POST", "/whip?page=a", slowly(), **{**offer, "Content-Length": "40000"})[0], 400)
        camera_.whip.post.assert_not_called()
        status, body, response = self.phone("POST", "/whip?page=a", b"v=0", **offer)
        self.assertEqual((status, body, response.headers["Content-Type"], response.headers["Location"]),
                         (201, b"v=0 the answer", "application/sdp", "/whip/" + word))
        camera_.whip.post.assert_called_once_with(b"v=0")
        camera_.whip.post.return_value = (401, b"", "")  # Our own word was wrong. The phone would take that for a new pairing.
        self.assertEqual(self.phone("POST", "/whip?page=a", b"v=0", **offer)[0], 503)
        self.assertEqual(self.phone("DELETE", "/whip/" + word, Cookie="")[0], 403)
        self.assertEqual(self.phone("DELETE", "/whip/" + word, Origin="https://example.com")[0], 403)
        self.assertEqual(self.phone("DELETE", "/whip/../v3/config")[0], 404)
        camera_.whip.leave.assert_not_called()
        self.assertEqual(self.phone("DELETE", "/whip/" + word)[0], 200)
        camera_.whip.leave.assert_called_once_with(word)

    def test_the_players_phone_runs_the_camera_too(self):
        self.addCleanup(server.camera_off)
        self.assertEqual(self.answer("POST", "/api/camera", {"do": "on"}), (200, {"ok": True}))
        self.assertIsNone(server.camera_srv)  # In the demo a stand-in answers, and no port opens.
        self.assertEqual(self.answer("POST", "/api/camera", {"do": "off"}), (200, {"ok": True}))
        no_demo = patch.object(server, "DEMO", False)
        no_demo.start()
        self.addCleanup(no_demo.stop)
        self.assertEqual(self.answer("GET", "/api/camera"), (200, {"on": False}))
        self.assertEqual(self.request("GET", "/api/camera/code.svg").status, 404)
        asked = threading.Event()  # Only somebody at the PC can let the phone through its firewall.
        with patch.object(server, "ensure_firewall", lambda *a, **k: asked.set()), \
                patch.object(server, "check_firewall_ok", lambda port: False):
            self.assertEqual(self.answer("POST", "/api/camera", {"do": "on"}), (200, {"ok": True}))
            self.assertTrue(asked.wait(5))
            status, seen = self.answer("GET", "/api/camera")
        self.assertEqual((status, seen["on"], seen["firewall_ok"], seen["text"]), (200, True, False, "Scan the code with the phone that will film."))
        self.assertNotIn(str(self.data), json.dumps(seen))  # Folders of the PC are nobody's business.
        with patch.object(server, "qr_svg", side_effect=lambda text: "<svg/>") as drawn:
            self.assertEqual(self.request("GET", "/api/camera/code.svg").status, 200)
        drawn.assert_called_once_with(f"https://127.0.0.1:{self.port}/pair/{self.rig.camera.code}")
        for who, status in (("band", 403), ("stranger", 401)):
            for method, path, body in (("GET", "/api/camera", None), ("GET", "/api/camera/code.svg", None), ("POST", "/api/camera", {"do": "off"})):
                self.assertEqual(self.request(method, path, body, who=who).status, status, (who, path))
        status, said = self.answer("POST", "/api/camera", {"do": "test"})
        self.assertEqual((status, said["ok"], said["error"]["message"]), (409, False, "Scan the code with the camera phone first."))
        self.assertEqual(self.answer("POST", "/api/camera", {"do": "forget"})[0], 400)
        self.assertEqual(self.answer("POST", "/api/camera", {"do": "off"}), (200, {"ok": True}))
        self.assertIsNone(self.rig.camera)

    def test_the_window_offers_only_networks_that_are_fast_enough(self):
        self.turn_on()
        window = server.camera_window()
        self.assertEqual((window["addresses"], window["port"]), (["127.0.0.1"], self.port))
        self.assertEqual(self.request("GET", "/api/qr.svg?role=camera&text=127.0.0.1", who="pc").status, 200)
        self.assertEqual(self.request("GET", "/api/qr.svg?role=camera&text=192.0.2.8", who="pc").status, 400)
        self.assertEqual(self.request("GET", "/api/qr.svg?role=camera&text=127.0.0.1").status, 403)
        self.assertEqual(self.request("GET", "/api/local/camera-test.mp4").status, 404)

    def test_a_film_that_is_not_here_yet_keeps_the_camera_on(self):
        filming, coming = "It films now. Stop the take first.", "The video of the last take is still coming in."
        with patch.object(server, "DEMO", False):
            camera_ = self.turn_on()
            for state, said in (("asked", filming), ("filming", filming), ("sending", coming)):
                camera_.view = lambda state=state: {"state": state}
                status, answer = self.answer("POST", "/api/camera", {"do": "off"})
                self.assertEqual((status, answer["error"]["message"]), (409, said))
                self.assertIs(server.rig.camera, camera_)
            camera_.view = lambda: {"state": "done"}
            self.assertEqual(self.answer("POST", "/api/camera", {"do": "off"}), (200, {"ok": True}))
            self.assertIsNone(server.rig.camera)

    def test_the_test_video_can_be_played_in_parts(self):
        self.turn_on().test = Mock(path=self.data / "test.mp4")
        (self.data / "test.mp4").write_bytes(b"0123456789")
        for asked, status, body in (("", 200, b"0123456789"), ("bytes=2-4", 206, b"234"), ("bytes=7-", 206, b"789"),
                                    ("bytes=20-", 416, b"")):
            response = self.request("GET", "/api/local/camera-test.mp4", who="pc", headers={"Range": asked})
            self.assertEqual((response.status, response.read()), (status, body))

    def test_only_the_player_gets_the_video_of_a_take(self):
        camera_ = self.turn_on()
        made = cover.Cover("k1", self.data / "Blue Moön.mp4", {})
        made.state, made.shown = "ready", {"plans": {"studied": [{"keyframes": [[0, 1]]}]}, "late": .5}
        camera_.covers.known["k1"] = made
        made.out.write_bytes(b"0123456789")
        (self.data / "camera" / "k1.preview.mp4").write_bytes(b"abc")
        for who, status in (("control", 200), ("band", 403), ("stranger", 401)):
            for kind in ("plan", "preview", "video"):
                self.assertEqual(self.request("GET", "/api/cover/k1/" + kind, who=who).status, status, (who, kind))
        self.assertEqual(self.answer("GET", "/api/cover/k1/plan")[1], made.shown)
        response = self.request("GET", "/api/cover/k1/video?save", headers={"Range": "bytes=2-4"})
        self.assertEqual((response.status, response.read()), (206, b"234"))
        self.assertEqual(response.headers["Content-Disposition"], "attachment; filename*=UTF-8''Blue%20Mo%C3%B6n%20cover.mp4")
        for path in ("k2/video", "k1/other", "k1", "", "../camera.json", "k1/..%2fcamera.json"):
            self.assertEqual(self.request("GET", "/api/cover/" + path).status, 404, path)

    def test_the_camera_phone_gets_the_finished_video_and_nothing_else(self):
        camera_ = self.turn_on()
        made = cover.Cover("k1", self.data / "Blue Moön.mp4", {})
        made.out.write_bytes(b"0123456789")
        (self.data / "camera" / "k1.preview.mp4").write_bytes(b"abc")
        camera_.covers.done["k1"] = made
        version = camera_.finished()["videos"][0]["version"]
        status, data, response = self.phone("GET", f"/api/video/k1/{version}", Range="bytes=2-4")
        self.assertEqual((status, data, response.headers["Content-Range"]), (206, b"234", "bytes 2-4/10"))
        self.assertEqual(self.phone("GET", f"/api/video/k1/{version}", Cookie="stagerig_camera=x")[0], 404)
        for path in ("k1/1", "k1", "k2/" + version, "", "../camera.json", "k1.preview.mp4"):
            self.assertEqual(self.phone("GET", "/api/video/" + path)[0], 404, path)

    def test_the_sound_of_the_last_video_can_be_moved(self):
        camera_ = self.turn_on()
        camera_.talk({"page": "a", "phone": "b", "hello": True, "state": "ready"})
        camera_.roll("Song")
        for step, now in ((10, 10), (-30, -20), (5000, -20), ("9", -20), (True, -20)):
            status, _ = self.answer("POST", "/api/perform", {"type": "coverSound", "ms": step})
            self.assertEqual((status, camera_.covers.shift), (200, now), step)
        self.assertEqual(self.request("POST", "/api/perform", {"type": "coverSound", "ms": 10}, who="band").status, 403)
        again = camera.Camera(self.data / "camera", [self.data])
        again.open()  # After a restart.
        self.assertEqual((again.covers.shift, again.code), (-20, camera_.code))

    def test_the_player_picks_the_style_of_the_edit(self):
        camera_ = self.turn_on()
        camera_.talk({"page": "a", "phone": "b", "hello": True, "state": "ready"})
        key = camera_.roll("Song")
        camera_.covers.known[key] = made = cover.Cover(key, self.data / "Song.mp4", {})
        with patch.object(camera_.covers, "_start"):
            for style, mix, now in (("downbeats", 3, ("downbeats", 3)), ("wild", 1, ("downbeats", 3)),
                                    ("normal", "1", ("downbeats", 3)), ("normal", 1000, ("downbeats", 3)), ("normal", 0, ("normal", 0))):
                status, _ = self.answer("POST", "/api/perform", {"type": "coverStyle", "style": style, "mix": mix})
                self.assertEqual((status, camera_.covers.style, made.mix), (200, *now), (style, mix))
        self.assertEqual(self.request("POST", "/api/perform", {"type": "coverStyle", "style": "studied", "mix": 0}, who="band").status, 403)
        again = camera.Camera(self.data / "camera", [self.data])
        again.open()  # After a restart.
        self.assertEqual(again.covers.style, "normal")

    def test_an_update_waits_for_the_video(self):
        camera_ = self.turn_on()
        self.rig.connected = False
        with patch.object(server.ableton_setup, "live_running", return_value=False), \
                patch.object(self.rig, "_songs_at_work", return_value=False), patch.object(server, "HTTP_PORT", 8765):
            self.rig.touched = -1e9
            self.assertEqual(self.rig.rest(), server.ALONE)
            camera_.talk({"page": "a", "phone": "b", "hello": True, "state": "ready"})
            self.assertEqual(self.rig.rest(), server.CLOSED)
            camera_.roll("Song")
            self.assertEqual(self.rig.rest(), server.BUSY)


if __name__ == "__main__":
    unittest.main()
