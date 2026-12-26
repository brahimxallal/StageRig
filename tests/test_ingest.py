"""How a film comes here live. A stand-in answers for MediaMTX, and MediaMTX itself where STAGERIG_MEDIAMTX says where it is."""

import contextlib
import http.client
import json
import os
import socket
import sys
import tempfile
import time
import unittest
import zipfile
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock, patch

import camera_ingest
from camera import Camera
from camera_ingest import MEDIAMTX, TAIL, MediaMTX, Whip
from studio_device import Trouble
from tests.film_file import film, pictures

STAND_IN = [sys.executable, str(Path(__file__).with_name("fake_mediamtx.py"))]
REAL = [[os.environ["STAGERIG_MEDIAMTX"]]] if os.environ.get("STAGERIG_MEDIAMTX") else []


def until(true, what, seconds=30):
    end = time.monotonic() + seconds
    while not (found := true()):
        if time.monotonic() > end:
            raise AssertionError(f"Waited too long for {what}")
        time.sleep(.01)
    return found


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as one:
        one.bind(("127.0.0.1", 0))
        return one.getsockname()[1]


class ProgramTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def program(self, command):
        made = MediaMTX(command, self.folder, free_port())
        self.addCleanup(made.stop)
        return made

    def test_only_this_pc_can_talk_to_it_and_nothing_runs_that_nobody_needs(self):
        for command in [STAND_IN, *REAL]:
            with self.subTest(command=command[-1]):
                program = self.program(command)
                self.assertTrue(program.start(self.folder, ["127.0.0.1"]))
                text = (self.folder / "mediamtx.yml").read_text("utf-8")
                conf = json.loads(text)
                self.assertEqual({name for name in ("rtsp", "rtmp", "hls", "srt", "moq", "api", "webrtc") if conf[name]}, {"api", "webrtc"})
                self.assertFalse({"metrics", "pprof", "playback"} & {name for name, on in conf.items() if on is True})
                for door in ("apiAddress", "webrtcAddress"):
                    self.assertTrue(conf[door].startswith("127.0.0.1:"), conf[door])
                for word in program.words:
                    self.assertNotIn(word, text)  # Only its fingerprint is on the disk.
                line = http.client.HTTPConnection("127.0.0.1", int(conf["apiAddress"].rpartition(":")[2]), timeout=5)
                line.request("GET", "/v3/info")
                self.assertEqual(line.getresponse().status, 401)
                line.close()
                self.assertEqual(program.live(), {})
                program.record("0123456789abcdef")  # It takes the order also while nobody sends.
                program.record("")
                before = program.words
                program.stop()
                self.assertFalse(program.alive())
                self.assertTrue(program.start(self.folder, ["127.0.0.1"]))
                self.assertFalse(set(before) & set(program.words))
                program.stop()

    def test_it_runs_without_the_buffer_that_windows_can_refuse(self):
        program = self.program(STAND_IN)
        with patch.dict(os.environ, NO_BUFFER="1"):
            self.assertTrue(program.start(self.folder, ["127.0.0.1"]))
        self.assertEqual(json.loads((self.folder / "mediamtx.yml").read_text("utf-8"))["udpReadBufferSize"], 0)

    def test_a_program_that_cannot_run_is_no_error(self):
        self.assertFalse(self.program([sys.executable, "-c", "pass"]).start(self.folder, []))
        self.assertFalse(self.program([str(self.folder / "nothing.exe")]).start(self.folder, []))


class LiveCase(unittest.TestCase):
    """A camera phone that sends its picture live, and a program that writes it down."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder, self.started, self.logged = Path(folder.name), [], []
        self.open_door, self.addresses = True, ["127.0.0.1"]
        hurry = patch.object(camera_ingest, "TAIL", .1)
        hurry.start()
        self.addCleanup(hurry.stop)
        self.camera = self.start()

    def start(self, command=STAND_IN):
        made = Camera(self.folder / "camera", [self.folder / "videos"], started=self.started.append,
                      log=lambda event, **more: self.logged.append((event, more)))
        made.whip = Whip(made, self.folder / "mediamtx", None, lambda: self.addresses, lambda program: self.open_door, free_port(), command)
        made.whip.pause = .02
        made.open()
        self.addCleanup(made.close)
        self.addCleanup(made.whip.close)
        return made

    def say(self, page="one", **more):
        return self.camera.talk({"page": page, "phone": "p", "state": "ready", "width": 3840, "height": 2160, "fps": 30, "codec": "avc", **more})

    def send(self, size="3840x2160"):
        """The phone sends its picture, and both sides see that it arrives."""
        until(lambda: self.say(hello=True)["way"] == "whip", "a PC that takes it live")
        status, _, where = self.camera.whip.post(size.encode())
        self.assertEqual(status, 201)
        width, height = (int(n) for n in size.split("x"))
        until(lambda: self.say(way="whip")["gets"] == [width, height], "the picture")
        return where

    def tell(self, **said):
        """Something happens to the program or to the picture."""
        until(self.camera.whip.ready, "the program")
        line = http.client.HTTPConnection("127.0.0.1", self.camera.whip.program.doors[0], timeout=5)
        line.request("POST", "/test", json.dumps(said))
        with contextlib.suppress(OSError, http.client.HTTPException):  # It may have ended.
            line.getresponse().read()
        line.close()

    def roll(self, seconds=.3):
        """A take whose film runs for a while."""
        key = self.camera.roll("Blue Moon")
        self.assertEqual((self.say(way="whip")["roll"], self.say(way="whip")["way"]), (key, "whip"))
        until(lambda: key in self.started, "the first picture")
        time.sleep(seconds)
        return key

    def over(self, key):
        return until(lambda: self.camera.ended.get(key), "the film")

    def left(self):
        return [p for p in self.folder.rglob("*") if p.is_file() and (p.suffix in (".mp4", ".part") or ".part" in p.name)]


class FilmTests(LiveCase):
    @patch.object(camera_ingest, "TAIL", TAIL)
    def test_a_take_is_written_down_here_while_the_phone_films(self):
        self.send()
        self.tell(late=.2)
        key = self.roll()
        self.assertEqual(self.camera.view()["film"], "Filming")
        now = time.perf_counter()
        self.say(way="whip", film={"key": key, "origin": 1.7e12, "clock": [[time.time() * 1000 - 1.7e12, now, 2]]})
        over = time.time()
        self.camera.cut(key)
        made = self.over(key)
        self.assertEqual((made.state, made.why), ("done", ""))
        self.assertEqual((made.facts["width"], made.facts["height"], made.facts["codec"], made.facts["way"]), (3840, 2160, "avc", "whip"))
        self.assertEqual(made.facts["missing"], 0)
        self.assertGreater(made.facts["began"] + made.seconds, over)  # The last pictures were still on their way.
        self.assertEqual([p.name.split(" ", 2)[-1] for p in self.left()], ["Blue Moon.mp4"])
        self.assertEqual(self.say(way="whip")["roll"], None)
        self.assertFalse(self.camera.busy())

    def test_live_does_not_wait_for_a_picture_that_never_comes(self):
        self.send()
        self.tell(blind=True)
        with patch.object(camera_ingest, "FIRST", .3):
            key = self.camera.roll("Blue Moon")
            until(lambda: self.say(way="whip")["way"] == "pieces", "the other way")
        self.assertEqual(self.say()["roll"], key)  # The same film, so nobody who waits for it hears of this.
        self.say(rolling=key)
        self.assertEqual(self.started, [key])
        self.camera.piece(key, 0, film(1920, 1080, pictures(1)))
        self.camera.cut(key)
        self.assertEqual(self.camera.done({"key": key, "size": self.camera.films[key].size, "seconds": 1, "began": 1, "width": 1920,
                                           "height": 1080, "codec": "avc"})[1], "")
        self.assertEqual((self.camera.ended[key].state, self.camera.ended[key].facts["way"]), ("done", "pieces"))

    def test_a_film_whose_connection_just_ended_comes_in_pieces_at_once(self):
        self.send()
        by_pieces, before = self.camera.by_pieces, []
        with patch.object(self.camera.whip, "_look"), \
                patch.object(self.camera, "by_pieces", lambda film: (before.append(film.way.name), by_pieces(film))):
            time.sleep(.05)
            self.tell(session="")  # The last look still saw the picture.
            key = self.camera.roll("Blue Moon")
            until(lambda: self.camera.films[key].way.name == "pieces", "the other way", camera_ingest.FIRST - 1)
        self.assertEqual(before, ["whip"])

    def test_a_film_whose_connection_breaks_is_saved_as_far_as_it_came(self):
        for trouble in ({"session": ""}, {"quiet": True}, {"exit": 3}):
            with self.subTest(trouble=trouble), patch.object(camera_ingest, "LOST", .5):
                self.camera.wary = False
                self.send()
                key = self.roll()
                self.tell(**trouble)
                made = self.over(key)
                self.assertEqual((made.state, made.why), ("short", "broke"))
                self.assertGreater(made.seconds, .2)
                self.assertIn("The connection to the camera phone broke off.", self.camera.view()["film"])
                self.camera.cut(key)
                until(self.camera.whip.ready, "the program")
                self.tell(quiet=False)

    def test_a_film_without_the_end_of_its_take_is_no_whole_film(self):
        """The connection stays, and still no picture comes any more."""
        self.send()
        key = self.roll()
        self.tell(quiet=True)
        time.sleep(1.2)
        with patch.object(camera_ingest, "LATE", .2):
            self.camera.cut(key)
            made = self.over(key)
        self.assertEqual((made.state, made.why), ("short", "broke"))

    def test_the_last_pictures_of_a_take_may_come_late(self):
        self.send()
        key = self.roll()
        self.tell(quiet=True)
        time.sleep(.6)
        over = time.time()
        self.camera.cut(key)
        time.sleep(.3)
        self.tell(quiet=False)
        made = self.over(key)
        self.assertEqual((made.state, made.why), ("done", ""))
        self.assertGreater(made.facts["began"] + made.seconds, over)

    def test_a_film_stays_in_time_when_the_clock_of_the_phone_jumps(self):
        """The program begins another file then, and the longest one is the video."""
        self.send()
        key = self.roll(0)
        now = time.perf_counter()
        self.say(way="whip", film={"key": key, "origin": 1.7e12, "clock": [[time.time() * 1000 - 1.7e12, now, 2]]})
        self.tell(jump=True, ahead=60)
        other = until(lambda: sorted(self.camera.whip._files(key))[1:], "the file after the jump")[0]
        time.sleep(.6)
        self.camera.cut(key)
        made = self.over(key)
        self.assertEqual((made.state, len(self.left())), ("done", 1))
        begun = float(".".join(other.stem.split("-")[-2:]))  # Its name says when. A slow computer begins it later than it was told.
        self.assertLessEqual(made.facts["unsure"], .3)
        self.assertAlmostEqual(made.facts["began"], begun, delta=made.facts["unsure"])

    def test_a_cancelled_take_leaves_nothing(self):
        self.send()
        key = self.camera.roll("Blue Moon")
        self.camera.cut(key, keep=False)
        until(lambda: not self.camera.whip.rolling, "the end of the film")
        key = self.roll()
        self.camera.cut(key, keep=False)
        until(lambda: not self.camera.whip.rolling, "the end of the film")
        self.assertEqual((self.left(), self.camera.films), ([], {}))

    def test_a_page_that_is_closed_ends_its_film(self):
        self.send()
        key = self.roll()
        self.say(state="left")
        made = self.over(key)
        self.assertEqual((made.state, made.why), ("short", "closed"))
        self.assertTrue(made.path.is_file())

    def test_a_phone_that_puts_its_page_aside_ends_its_film(self):
        self.send()
        key = self.roll()
        self.say(state="hidden")
        made = self.over(key)
        self.assertEqual((made.state, made.why), ("short", "hidden"))
        self.assertEqual(self.say(state="hidden")["roll"], None)

    def test_the_camera_test_comes_live_as_well(self):
        self.send()
        key = self.camera.roll(test=True)
        until(lambda: self.camera.films[key].state == "filming", "the first picture")
        time.sleep(.3)
        self.camera.cut(key)
        self.assertEqual(self.over(key).state, "done")
        self.assertEqual([p.name for p in self.left()], ["test.mp4"])
        self.assertIn("It came live.", " ".join(self.camera.window()["test"]["lines"]))

    def test_turning_the_camera_off_ends_the_film_and_the_program(self):
        self.send()
        key = self.roll()
        process = self.camera.whip.program.process
        self.camera.close()
        self.assertIsNotNone(process.poll())
        self.assertEqual(self.camera.ended[key].why, "closed")


class GateTests(LiveCase):
    def test_only_a_picture_that_arrives_in_its_size_is_filmed_live(self):
        def way(**said):
            self.say(**said)
            key = self.camera.roll()
            name = self.camera.films[key].way.name
            self.camera.cut(key, keep=False)
            return name

        self.assertEqual(way(hello=True, way="whip"), "pieces")  # Nothing arrives.
        self.send("1920x1080")
        self.assertEqual(way(way="whip"), "pieces")  # The phone says 4K, and Full HD arrives.
        self.assertEqual(way(way="whip", width=1080, height=1920), "whip")  # Held upright it is the same picture.
        self.assertEqual(way(way="pieces", width=1920, height=1080), "pieces")  # The phone has its reasons.
        self.tell(quiet=True)
        until(lambda: not self.camera.whip.gets(), "the end of the picture")
        self.assertEqual(way(way="whip", width=1920, height=1080), "pieces")

    def test_after_a_film_with_a_hole_the_next_one_goes_by_pieces(self):
        self.send()
        with patch.object(camera_ingest, "LOST", .3):
            self.over(self.trouble())
        self.assertEqual(self.say(way="whip")["way"], "pieces")
        key = self.camera.roll("Next")
        self.assertEqual(self.camera.films[key].way.name, "pieces")
        self.say(rolling=key)
        self.camera.cut(key, keep=False)
        self.assertEqual(self.say()["way"], "pieces")  # That one showed nothing.
        self.by_pieces()
        self.assertEqual(self.say()["way"], "whip")  # Now it may show that it is better.
        self.tell(quiet=False)
        self.send()
        with patch.object(camera_ingest, "LOST", .3):
            self.over(self.trouble())
        self.by_pieces()
        self.assertEqual(self.say()["way"], "pieces")  # Twice is enough for this network.

    def test_a_break_or_many_lost_pictures_count_as_a_hole(self):
        look = camera_ingest.look_inside
        for way, more in (("whip", {"pause": .4, "missing": 26}), ("pieces", {"pause": .6, "missing": 17}), ("pieces", {"pause": .1, "missing": 28})):
            with self.subTest(**more), patch("camera.look_inside", lambda *asked: {**look(*asked), "frames": 900, **more}):
                self.camera.wary = False
                self.send()
                key = self.roll()
                self.camera.cut(key)
                self.assertEqual(self.over(key).state, "done")
                self.assertEqual(self.say()["way"], way)

    def trouble(self):
        key = self.roll()
        self.tell(quiet=True)
        return key

    def by_pieces(self):
        key = self.camera.roll("Next")
        self.say(rolling=key)
        self.camera.piece(key, 0, film(1920, 1080, pictures(1)))
        self.camera.cut(key)
        self.camera.done({"key": key, "size": self.camera.films[key].size, "seconds": 1, "began": 1})

    def test_without_the_program_the_camera_films_and_nobody_is_bothered(self):
        self.camera = self.start(command=[])
        self.say(hello=True)
        self.assertEqual((self.say()["way"], self.camera.trouble(), self.camera.view()["ready"]), ("pieces", "", True))
        self.assertEqual(self.camera.whip.post(b"3840x2160")[0], 503)
        self.assertEqual(self.camera.films[self.camera.roll()].way.name, "pieces")


class PlaceTests(LiveCase):
    """Where the first picture is on the clock of the PC."""

    def filmed(self, ahead, wrong=0):
        """A film of a phone whose wall clock is so far ahead, and when its first picture really was."""
        origin = 1.7e12  # What that clock said when the page of the phone was opened, in ms.
        self.tell(ahead=ahead)
        self.send()
        key = self.camera.roll("Blue Moon")
        until(lambda: key in self.started, "the first picture")
        _, seconds, rest = next((self.folder / "videos" / "parts" / "cam").iterdir()).stem.split("-")
        now, pc = (time.time() + ahead) * 1000 - origin, time.perf_counter()
        self.say(way="whip", film={"key": key, "origin": origin + wrong, "sharp": .8, "clock": [[now, pc, 2], [now + 6000, pc + 6, 2]]})
        time.sleep(.2)
        self.camera.cut(key)
        return self.over(key).facts, int(seconds) + int(rest) / 1e6

    def test_the_file_and_the_phone_say_when_the_first_picture_was(self):
        for ahead in (0, 7.5, -90):  # The wall clock of a phone may stand anywhere.
            with self.subTest(ahead=ahead):
                facts, first = self.filmed(ahead)
                self.assertAlmostEqual(facts["began"], first, delta=.02)
                self.assertLess(facts["unsure"], .02)
                self.assertEqual(facts["sharp"], .8)

    def test_a_clock_that_talks_nonsense_does_not_move_the_film(self):
        facts, first = self.filmed(0, wrong=60000)  # As after the phone has set its clock.
        self.assertAlmostEqual(facts["began"], first, delta=.3)
        self.assertEqual(facts["unsure"], .3)


class CareTests(LiveCase):
    """What looks after the program."""

    def ready(self):
        return until(lambda: self.camera.whip.ready() and self.camera.whip.program.process, "the program")

    def test_it_comes_back_when_it_ends_but_not_for_ever(self):
        for _ in range(3):
            process = self.ready()
            self.tell(exit=3)
            process.wait(5)
            until(lambda: self.camera.whip.program.process is not process or self.camera.whip.tired(), "another one")
        self.assertTrue(self.camera.whip.tired())
        self.assertFalse(self.camera.whip.ready())
        self.assertEqual(self.say(hello=True)["way"], "pieces")
        with patch.object(camera_ingest, "MINUTE", 0):
            self.ready()

    def test_nothing_runs_before_windows_lets_the_phone_in(self):
        self.camera.close()
        self.open_door = False
        self.camera = self.start()
        time.sleep(.2)
        self.assertIsNone(self.camera.whip.program and self.camera.whip.program.process)
        self.assertEqual(self.say(hello=True)["way"], "pieces")
        self.open_door = True
        self.ready()

    def test_another_address_of_the_pc_waits_until_the_film_is_over(self):
        self.send()
        process, key = self.camera.whip.program.process, self.roll()
        self.addresses = ["192.168.7.20"]
        time.sleep(.2)
        self.assertIs(self.camera.whip.program.process, process)
        self.camera.cut(key)
        until(lambda: self.camera.whip.program.process is not process and self.camera.whip.ready(), "the new address")
        self.assertEqual(json.loads((self.folder / "mediamtx" / "mediamtx.yml").read_text("utf-8"))["webrtcAdditionalHosts"], ["192.168.7.20"])

    def test_a_film_that_was_cut_off_with_third_hand_is_found_at_the_next_start(self):
        self.send()
        key = self.roll()
        note = next((self.folder / "videos").glob("*.part.json")).read_bytes()
        self.camera.whip.program.process.kill()
        self.camera.close()
        for path in (self.folder / "videos").iterdir():
            if path.is_file():
                path.unlink()
        parts = self.folder / "videos" / "parts" / "cam"
        parts.mkdir(parents=True, exist_ok=True)
        (self.folder / "videos" / f"{key}.part.json").write_bytes(note)
        (parts / f"{key}-1798166296-000001.mp4").write_bytes(film(3840, 2160, pictures(4), whole=False))
        (parts / f"{key}-1798166200-000001.mp4").write_bytes(film(3840, 2160, pictures(2)))
        (parts / "test-1798166200-000001.mp4").write_bytes(film(3840, 2160, pictures(2)))
        self.camera = self.start()
        self.assertEqual(self.camera.films, {})
        self.assertEqual([(p.name.split(" ", 2)[-1]) for p in self.left()], ["Blue Moon.mp4"])
        self.assertIn("The video ends at 0:04. Third Hand was started again.", self.camera.view()["film"])

    def test_a_film_that_nothing_else_tells_of_is_kept_as_well(self):
        self.camera.close()
        parts = self.folder / "videos" / "parts" / "cam"
        parts.mkdir(parents=True, exist_ok=True)
        (parts / "0123456789abcdef-1798166296-000001.mp4").write_bytes(film(3840, 2160, pictures(4), whole=False))
        self.camera = self.start()
        self.assertTrue(self.camera.on)
        self.assertEqual([p.suffix for p in self.left()], [".mp4"])
        self.assertEqual(self.left()[0].parent, self.folder / "videos")

    def test_a_file_that_something_holds_waits_for_the_next_start(self):
        self.camera.close()
        file = self.folder / "videos" / "parts" / "cam" / "0123456789abcdef-1798166296-000001.mp4"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(film(3840, 2160, pictures(4), whole=False))
        with patch.object(camera_ingest, "publish", side_effect=PermissionError), patch.object(camera_ingest.shutil, "move", side_effect=PermissionError):
            self.camera = self.start()
        self.assertTrue(self.camera.on)
        self.assertEqual((self.camera.films, self.left()), ({}, [file]))


class FetchTests(unittest.TestCase):
    """The program comes from its official place, when the camera is turned on for the first time."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.exe = b"MZ the program"
        self.tools = Mock(downloads=self.folder / "downloads", _fetch=Mock(side_effect=self.release))
        self.guard = ""
        camera = Mock(covers=Mock(guard=lambda: self.guard), videos=self.folder)
        self.whip = Whip(camera, self.folder / "mediamtx", lambda: self.tools, lambda: [], lambda program: True, 0)
        for target in (patch.object(camera_ingest, "WINDOWS", True), patch.object(camera_ingest, "PROGRAM", sha256(self.exe).hexdigest())):
            target.start()
            self.addCleanup(target.stop)

    def release(self, asked, over):
        archive = self.folder / "release.zip"
        with zipfile.ZipFile(archive, "w") as out:
            for name, data in (("mediamtx.exe", self.exe), ("LICENSE", b"MIT"), ("mediamtx.yml", b"rtsp: yes")):
                out.writestr(name, data)
        return archive

    def test_the_program_is_fetched_and_checked_once(self):
        exe = self.folder / "mediamtx" / "mediamtx.exe"
        self.assertEqual(self.whip._get(), [str(exe)])
        self.tools._fetch.assert_called_once_with(MEDIAMTX, self.whip.over)
        self.assertEqual({p.name for p in exe.parent.iterdir()}, {"mediamtx.exe", "LICENSE"})
        self.assertEqual(self.whip._get(), [str(exe)])
        self.assertEqual(self.tools._fetch.call_count, 1)

    def test_a_program_that_somebody_changed_never_starts(self):
        exe = self.folder / "mediamtx" / "mediamtx.exe"
        exe.parent.mkdir()
        exe.write_bytes(b"MZ something else")
        self.assertEqual(self.whip._get(), [str(exe)])
        self.assertEqual(exe.read_bytes(), self.exe)  # It was fetched again.
        self.exe = b"MZ not what it says"
        exe.unlink()
        with self.assertRaises(Trouble):
            self.whip._get()
        self.assertEqual([p.name for p in exe.parent.iterdir()], ["LICENSE"])

    def test_the_download_waits_while_live_plays_or_records(self):
        for self.guard in ("playing", "recording"):
            self.assertIsNone(self.whip._get())
        self.tools._fetch.assert_not_called()
        self.guard = ""
        self.assertTrue(self.whip._get())

    def test_it_is_named_with_its_version_and_its_licence(self):
        notices = (Path(__file__).resolve().parent.parent / "THIRD-PARTY-NOTICES.txt").read_text(encoding="utf-8")
        version = MEDIAMTX[0].split("/")[-2].removeprefix("v")
        self.assertIn(f"MediaMTX {version}", notices)


if __name__ == "__main__":
    unittest.main()
