"""Getting the add-on: every way to stop in the middle leaves the one that worked."""

import errno
import hashlib
import http.client
import http.server
import importlib.util
import io
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.error
import zipfile

import studio
from studio import Stopped, Studio
import studio_device
from studio_device import Trouble

FAKE = Path(__file__).parent / "fake_worker.py"


def packed(**files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data in files.items():
            archive.writestr(name.replace("__", "/"), data)
    return out.getvalue()


def item(url, data, size=None):
    return url, hashlib.sha256(data).hexdigest(), len(data) if size is None else size


class Lost(io.BytesIO):
    """An answer whose line is dead after the last byte."""

    def read1(self, size=-1):
        return super().read1(size) or self.end()

    def end(self):
        raise TimeoutError("The read operation timed out")


class Net:
    """The internet: addresses with their bytes, and how it breaks."""

    def __init__(self, files):
        self.files, self.asked, self.cut, self.lost, self.gone, self.ranges = files, [], {}, {}, False, True

    def __call__(self, request, timeout):
        assert timeout == 30
        begin = int((request.get_header("Range") or "bytes=0-")[6:-1])
        self.asked.append((request.full_url, begin))
        if self.gone:
            raise NO_INTERNET if self.gone is True else self.gone
        data = self.files[request.full_url]
        if begin and begin >= len(data):
            raise urllib.error.HTTPError(request.full_url, 416, "", {}, None)
        begin = begin if self.ranges else 0
        cut, lost = self.cut.pop(request.full_url, None), self.lost.pop(request.full_url, None)
        answer = Lost(data[begin:lost]) if lost else io.BytesIO(data[begin:cut])
        if lost:  # From here on the PC has no internet.
            self.gone = True
        answer.status = 206 if begin else 200
        return answer


NO_INTERNET = urllib.error.URLError(socket.gaierror(11001, "getaddrinfo failed"))
URLOPEN = studio.urllib.request.urlopen


def pinned():
    """studio.py once more, as it is in the program. The tests put small files in the place of its lists."""
    spec = importlib.util.spec_from_file_location("pinned", studio.__file__)
    real = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real)
    return real


class StudioTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "Bühne 音楽"
        python = packed(**{"python.exe": b"python", "deno.exe": b"deno",
                           "imageio_ffmpeg__binaries__ffmpeg-win-x86_64-v9.0.2.exe": b"ffmpeg"})
        self.files = {"https://a.test/tools.zip": python, "https://a.test/logmel.onnx": b"mel" * 90_000,
                      "https://a.test/beat_this_small0.onnx": b"beat" * 90_000}
        self.stem = item("https://a.test/stems.onnx", b"stems" * 1000)
        self.chord = item("https://a.test/chords.onnx", b"chords" * 1000)
        self.net = Net(dict(self.files, **{self.stem[0]: b"stems" * 1000, self.chord[0]: b"chords" * 1000}))
        self.pack([item(url, data) for url, data in self.files.items()])
        self.plan = self.root / "plan.json"
        self.root.mkdir()
        self.plan.write_text("{}")
        self.ran = []
        for patcher in (patch.object(studio, "WINDOWS", True), patch.object(studio, "STEM", self.stem),
                        patch.object(studio, "CHORD", self.chord),
                        patch.object(studio.urllib.request, "urlopen", self.net),
                        patch.dict(os.environ, APPDATA=str(self.root / "Roaming")),
                        patch.object(Studio, "_run", lambda studio, args, stop, out=None: self.ran.append(args)),
                        patch.object(Studio, "command", lambda studio, tools: [sys.executable, FAKE, self.plan]),
                        patch.object(studio_device, "free", return_value=10 ** 12)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.stop = threading.Event()
        self.waits = []
        self.stop.wait = lambda seconds: self.waits.append(seconds) or self.stop.is_set()
        self.told = []
        self.pc = SimpleNamespace(look=dict, log=lambda event, **more: self.told.append((event, more)))
        self.studio = Studio(self.root, self.root / "Music", self.pc)
        self.addCleanup(self.studio.close)

    def pack(self, items):
        for name, value in (("PACK", items), ("PACK_ID", studio.mark("", [sha for _, sha, _ in items], 12))):
            patcher = patch.object(studio, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def leftovers(self):
        return sorted(p.name for p in self.studio.base.iterdir() if p.name.startswith("studio-2"))

    def test_nothing_is_touched_before_it_is_asked_for(self):
        self.assertEqual((self.studio.state(), self.studio.worker.starts), ("off", 0))
        self.assertFalse(self.studio.base.exists())
        with patch.object(studio, "WINDOWS", False):
            self.assertEqual(Studio(self.root, self.root).look(), "none")

    def test_enable_checks_every_file_and_the_process(self):
        percents = []
        self.studio.look()
        self.assertEqual(self.studio.size(), 1)
        self.studio.install(self.stop, percents.append)
        self.assertEqual((self.studio.state(), self.studio.size(), self.leftovers()), ("ready", 0, ["studio-2"]))
        self.assertEqual((percents, percents[-1]), (sorted(percents), 99))  # The checks come after the last byte.
        self.assertEqual([args[0].name for args in self.ran], ["ffmpeg.exe", "deno.exe", "python.exe", "python.exe"])
        self.assertIn("yt_dlp_ejs", self.ran[2][-1])
        self.assertTrue(self.studio.has("chords"))  # So the first song waits for nothing more.
        self.assertFalse(self.studio.has("stems"))
        # The processes start with the first song.
        self.assertFalse(self.studio.worker.alive() or self.studio.ears.alive())
        self.assertEqual(Studio(self.root, self.root).look(), "ready")

    def test_a_look_in_the_middle_of_an_install_changes_nothing(self):
        """Between its two renames the new add-on would lose its place to the old one."""
        self.studio.install(self.stop)
        (self.studio.tools / "mine.txt").write_text("old one")
        looks, real = [], studio._rename

        def rename(source, target):
            if source == self.studio.new:
                looks.append(self.studio.look())
            real(source, target)

        with patch.object(studio, "_rename", rename):
            self.studio.install(self.stop)
        self.assertEqual((looks, self.studio.state()), (["installing"], "ready"))
        self.assertFalse((self.studio.tools / "mine.txt").exists())

    def test_no_process_of_the_add_on_runs_while_its_folder_gets_its_name(self):
        """Windows would refuse to rename it. The new add-on was just tried, and the old one may still have both processes."""
        self.studio.install(self.stop)
        self.studio.worker.start()
        self.studio.ears.start()
        started, running, real, rename = [self.studio.worker.proc, self.studio.ears.proc], [], subprocess.Popen, studio._rename

        def start(*args, **more):
            started.append(real(*args, **more))
            return started[-1]

        def look(source, target):
            if Path(target) in (self.studio.previous, self.studio.tools):
                running.append([proc.poll() is None for proc in started])
            rename(source, target)

        with patch.object(studio.subprocess, "Popen", start), patch.object(studio, "_rename", look):
            self.studio.install(self.stop)
        self.assertEqual(running, [[False] * 3] * 2)

    def test_tools_that_speak_another_language_count_as_broken_until_there_are_new_ones(self):
        self.studio.install(self.stop)
        self.studio.outdated = True  # Songs says so after a process answered that way.
        self.assertEqual(self.studio.look(), "broken")
        self.studio.install(self.stop)
        self.assertEqual(self.studio.state(), "ready")

    def test_a_folder_with_an_odd_note_in_it_is_no_add_on(self):
        self.studio.install(self.stop)
        for text in ("", "{", "[]", '{"pack": ["2e967f570774"]}', '{"pack": null}'):
            (self.studio.tools / "installed").write_text(text)
            with self.subTest(text):
                self.assertEqual(self.studio.look(), "off")

    def test_only_two_files_of_the_large_c_package_become_part_of_the_add_on(self):
        name = "msvc_runtime-14.51.36231"
        wheel = packed(**{name + ".data__data__" + dll: dll.encode() for dll in ("msvcp140.dll", "msvcp140_1.dll", "mfc140.dll")})
        url = "https://a.test/" + name + "-cp314-cp314-win_amd64.whl"
        self.net.files[url] = wheel
        self.pack([item(url, wheel), *studio.PACK])
        self.studio.install(self.stop)
        self.assertEqual((self.studio.tools / "msvcp140_1.dll").read_bytes(), b"msvcp140_1.dll")
        self.assertEqual([path.name for path in self.studio.tools.rglob("*140*")].count("mfc140.dll"), 0)
        self.assertTrue((self.studio.tools / "msvcp140.dll").exists())

    def test_the_real_list_is_pinned(self):
        real = pinned()
        for url, sha, size in real.PACK + [real.STEM, real.CHORD]:
            self.assertRegex(url, r"^https://(files\.pythonhosted\.org|github\.com|www\.python\.org|huggingface\.co)/")
            self.assertRegex(sha, r"^[0-9a-f]{64}$")
            self.assertGreater(size, 20_000)  # So the percent is right.
            self.assertTrue("huggingface" not in url or re.search("/resolve/[0-9a-f]{40}/", url), url)
        self.assertTrue(any("yt_dlp_ejs-0.9.0" in url for url, _, _ in real.PACK))
        self.assertEqual(real.PACK_OK & {real.PACK_ID}, set())

    def test_an_add_on_of_2_0_or_2_1_goes_on_and_lacks_only_the_chords(self):
        """With the real lists, and with the note that both versions left in the folder of the add-on."""
        real = pinned()
        real.WINDOWS = True
        mine = real.Studio(self.root, self.root)
        mine.tools.mkdir(parents=True)
        for name in ("python.exe", "ffmpeg.exe", "deno.exe", "logmel.onnx", "beat_this_small0.onnx"):
            (mine.tools / name).write_bytes(b"x")
        (mine.tools / "installed").write_text('{"stagerig_pack": 1, "pack": "2e967f570774", "at": 1764000000}')
        self.assertEqual((mine.look(), mine.size(), mine.has("chords"), mine.unsettled), ("ready", 0, False, False))

    def test_an_add_on_from_before_the_chord_networks_fetches_only_them(self):
        """Nobody downloads 160 MB again for 10 MB that are new."""
        self.studio.install(self.stop)
        self.studio.settle()
        (self.studio.tools / "chords.onnx").unlink()
        before = studio.PACK_ID
        self.pack(studio.PACK[::-1])
        with patch.object(studio, "PACK_OK", {before}):
            self.assertEqual((self.studio.look(), self.studio.has("chords")), ("ready", False))
            self.net.asked.clear()
            percents = []
            self.studio.get("chords", self.stop, percents.append)
            self.assertEqual(([url for url, _ in self.net.asked], self.studio.has("chords")), ([self.chord[0]], True))
            self.assertEqual(percents, [99])
            self.assertEqual(list(self.studio.downloads.iterdir()), [])

    def test_a_package_in_the_other_folder_of_a_wheel_is_found(self):
        wheel = packed(**{"small-1.data__purelib__small__code.py": b"x = 1"})
        self.net.files["https://a.test/small.zip"] = wheel
        self.pack([*studio.PACK, item("https://a.test/small.zip", wheel)])
        self.studio.install(self.stop)
        self.assertEqual((self.studio.tools / "small" / "code.py").read_bytes(), b"x = 1")

    def test_a_download_goes_on_where_it_broke_off(self):
        url = "https://a.test/logmel.onnx"
        self.net.cut[url] = 100_000
        self.studio.install(self.stop)
        self.assertEqual([begin for asked, begin in self.net.asked if asked == url], [0, 100_000])
        self.assertEqual((self.studio.tools / "logmel.onnx").read_bytes(), self.files[url])

    def test_internet_that_is_lost_in_the_middle_is_no_slow_line_and_later_the_download_goes_on(self):
        """Song requests wait for the internet by themselves. After a slow line the player has to tap."""
        url = "https://a.test/logmel.onnx"
        self.net.lost[url] = 100_000
        with self.assertRaises(Trouble) as caught:
            self.studio.install(self.stop)
        self.assertEqual((caught.exception.code, self.studio.state(), self.leftovers()), ("offline", "off", []))
        self.net.gone = False
        self.net.asked.clear()
        self.studio.close()
        later = Studio(self.root, self.root)  # Third Hand was started again in the meantime.
        self.addCleanup(later.close)
        later.look()
        later.install(self.stop)
        self.assertEqual((self.net.asked[0], later.state()), ((url, 100_000), "ready"))

    def test_the_last_try_tells_no_internet_and_a_slow_line_apart(self):
        for error, code in ((NO_INTERNET, "offline"), (urllib.error.URLError(ConnectionRefusedError()), "offline"),
                            (urllib.error.URLError(OSError(errno.ENETUNREACH, "Network is unreachable")), "offline"),
                            (OSError(errno.EHOSTUNREACH, "No route to host"), "offline"),
                            (urllib.error.URLError(TimeoutError()), "slow"), (ConnectionResetError(), "slow"),
                            (http.client.IncompleteRead(b""), "slow"), (http.client.BadStatusLine("?"), "slow"),
                            (urllib.error.HTTPError("https://a.test", 503, "", {}, None), "slow")):
            self.net.gone = error
            self.waits.clear()
            with self.subTest(error):
                with self.assertRaises(Trouble) as caught:
                    self.studio.install(self.stop)
                self.assertEqual((caught.exception.code, self.waits), (code, [0, 2, 5, 10]))

    def test_the_log_says_which_file_was_given_up_and_why(self):
        self.net.gone = True
        with self.assertRaises(Trouble):
            self.studio.install(self.stop)
        self.net.gone = False
        self.net.files["https://a.test/logmel.onnx"] = b"bad" * 90_000
        with self.assertRaises(Trouble):
            self.studio.install(self.stop)
        self.assertEqual(self.told, [
            ("studio-download-failed", dict(level="warn", what="tools.zip", code="offline",
                                            reason="<urlopen error [Errno 11001] getaddrinfo failed>")),
            ("studio-download-failed", dict(level="warn", what="logmel.onnx", code="damaged", reason="Other bytes than the pinned ones"))])

    def test_a_server_without_ranges_starts_again(self):
        url = "https://a.test/logmel.onnx"
        self.net.cut[url], self.net.ranges = 100_000, False
        self.studio.install(self.stop)
        self.assertEqual((self.studio.tools / "logmel.onnx").read_bytes(), self.files[url])
        self.assertEqual([asked for asked, _ in self.net.asked].count(url), 2)  # And not a third time after wrong bytes.

    def test_stop_and_the_percent_need_no_whole_block_from_a_slow_line(self):
        """Against a real server, because it is the way of reading that waits."""
        going = threading.Event()

        class Slow(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "1000000")
                self.end_headers()
                self.wfile.write(b"x" * 1000)
                going.wait(20)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(going.set)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.studio.downloads.mkdir(parents=True)
        seen, stop, ended = [], threading.Event(), []

        def step(got):
            seen.append(got)
            stop.set()
            going.set()  # The line is dead from here on, and the loop must not wait for it.

        def load():
            try:
                self.studio._load("http://127.0.0.1:%d/file" % server.server_port, self.studio.downloads / "part", 1_000_000, stop, step)
            except Exception as error:
                ended.append(type(error))

        with patch.object(studio.urllib.request, "urlopen", URLOPEN), patch.dict(os.environ, no_proxy="*"):
            work = threading.Thread(target=load)
            work.start()
            work.join(10)
        self.assertEqual((seen, ended), ([1000], [Stopped]))

    def test_stop_ends_a_download_in_the_middle_and_between_two_tries(self):
        with self.assertRaises(Stopped):
            self.studio.install(self.stop, lambda percent: self.stop.set())
        self.assertEqual(len(self.net.asked), 1)
        self.net.asked.clear()
        self.stop.clear()
        self.net.gone = True
        self.stop.wait = lambda seconds: bool(seconds)
        with self.assertRaises(Stopped):
            self.studio.install(self.stop)
        self.assertEqual(len(self.net.asked), 1)

    def test_a_rest_that_is_longer_than_the_file_starts_again(self):
        url, sha, size = studio.PACK[1]
        self.studio.downloads.mkdir(parents=True)
        (self.studio.downloads / (sha + ".part")).write_bytes(b"?" * (size + 5))
        self.studio.install(self.stop)
        self.assertEqual((self.studio.tools / "logmel.onnx").read_bytes(), self.files[url])

    def test_a_server_that_never_stops_sending_fills_no_disk(self):
        url, _, size = studio.PACK[1]
        self.net.files[url] = self.files[url] + bytes(5_000_000)
        most = []

        def look(percent):
            most.append(sum(path.stat().st_size for path in self.studio.downloads.glob("*.part")))

        with self.assertRaises(Trouble) as caught:
            self.studio.install(self.stop, look)
        self.assertEqual(caught.exception.code, "damaged")
        self.assertLess(max(most), size + 300_000)

    def test_an_interrupted_install_keeps_what_was_checked(self):
        """The app was closed in the middle. The next try loads only the rest."""
        def break_off(args, stop):
            raise Stopped
        with patch.object(Studio, "_run", side_effect=break_off), self.assertRaises(Stopped):
            self.studio.install(self.stop)
        self.assertEqual((self.studio.state(), self.leftovers()), ("off", []))
        self.net.asked.clear()
        self.studio.look()
        self.assertEqual(self.studio.size(), 0)
        self.studio.install(self.stop)
        self.assertEqual((self.net.asked, self.studio.state()), ([], "ready"))

    def test_a_download_that_a_power_cut_has_damaged_is_loaded_again(self):
        url, sha, _ = studio.PACK[1]
        self.studio.downloads.mkdir(parents=True)
        (self.studio.downloads / sha).write_bytes(bytes(270_000))
        self.studio.install(self.stop)
        self.assertEqual((self.studio.tools / "logmel.onnx").read_bytes(), self.files[url])

    def test_wrong_bytes_never_become_part_of_the_add_on(self):
        url = "https://a.test/logmel.onnx"
        self.net.files[url] = b"bad" * 90_000
        with self.assertRaises(Trouble) as caught:
            self.studio.install(self.stop)
        self.assertEqual(caught.exception.code, "damaged")
        self.assertEqual(len([1 for asked, _ in self.net.asked if asked == url]), 2)  # Once more from the start.
        self.assertEqual((self.studio.state(), self.leftovers()), ("off", []))

    def test_a_zip_cannot_write_outside_its_folder(self):
        for name in ("..__evil.txt", "__evil.txt", "C:evil.txt"):
            bad = packed(**{name: b"x"})
            self.pack([item("https://a.test/bad.zip", bad)])
            self.net.files["https://a.test/bad.zip"] = bad
            with self.subTest(name), self.assertRaises(Trouble):
                self.studio.install(self.stop)
        self.assertFalse(list(self.root.rglob("evil.txt")))

    def test_a_disk_that_fills_up_in_the_middle_asks_for_space_and_not_for_another_try(self):
        def full(*args, **more):
            raise OSError(errno.ENOSPC, "No space left on device")

        class Full(io.FileIO):
            write = full

        def open_(path, mode):
            return Full(path, "ab") if str(path).endswith(".part") else open(path, mode)

        self.studio.install(self.stop)  # The one that works has to stay.
        (self.studio.tools / "mine.txt").write_text("old one")
        self.studio.settle()
        left = [10 ** 12]
        for where in (patch.object(studio, "open", open_, create=True), patch.object(studio.zipfile.ZipFile, "extractall", full)):
            left[:] = [10 ** 12, 260_000_000]  # Before the work, and when nothing more fits.
            self.waits.clear()
            with self.subTest(where.attribute), where, \
                    patch.object(studio_device, "free", lambda path: left.pop(0) if len(left) > 1 else left[0]):
                with self.assertRaises(Trouble) as caught:
                    self.studio.install(self.stop)
                self.assertEqual((caught.exception.code, caught.exception.amount), ("space", 750))
                self.assertLessEqual(set(self.waits), {0})
                self.assertEqual((self.studio.state(), self.leftovers()), ("ready", ["studio-2"]))
                self.assertTrue((self.studio.tools / "mine.txt").exists())

    def test_another_trouble_with_the_disk_is_not_called_a_full_one(self):
        with patch.object(studio.zipfile.ZipFile, "extractall", side_effect=OSError(errno.EIO, "Input/output error")), \
                self.assertRaises(OSError) as caught:
            self.studio.install(self.stop)
        self.assertEqual((caught.exception.errno, self.leftovers()), (errno.EIO, []))

    def test_a_network_for_which_the_disk_has_no_room_leaves_nothing_half(self):
        self.studio.install(self.stop)
        before = sorted(path.name for path in self.studio.tools.iterdir())

        def full(source, target):
            Path(target).write_bytes(b"half")
            raise OSError(errno.ENOSPC, "No space left on device")

        with patch.object(studio.shutil, "copyfile", full), self.assertRaises(Trouble) as caught:
            self.studio.get("stems", self.stop)
        self.assertEqual((caught.exception.code, caught.exception.amount), ("space", 50))
        self.assertEqual(sorted(path.name for path in self.studio.tools.iterdir()), before)
        self.net.asked.clear()
        self.studio.get("stems", self.stop)  # What was downloaded is still there.
        self.assertEqual((self.studio.has("stems"), self.net.asked), (True, []))

    def test_a_virus_scanner_may_read_every_new_file_for_a_moment(self):
        """Until it is done, Windows refuses to rename the file, and the folder that it is in."""
        wheel = packed(**{"small-1.data__purelib__small__code.py": b"x = 1"})
        self.net.files["https://a.test/small.zip"] = wheel
        self.pack([*studio.PACK, item("https://a.test/small.zip", wheel)])
        self.studio.install(self.stop)
        self.studio.settle()
        refused, real = [], {name: getattr(os, name) for name in ("rename", "replace", "unlink")}

        def slowly(name):
            def step(path, *more, **options):
                if (name, str(path)) not in refused:
                    refused.append((name, str(path)))
                    raise PermissionError(13, "The process cannot access the file because it is being used by another process")
                return real[name](path, *more, **options)
            return step

        with patch.object(os, "rename", slowly("rename")), patch.object(os, "replace", slowly("replace")), \
                patch.object(studio.time, "sleep"):
            self.studio.install(self.stop)
            self.studio.get("stems", self.stop)
        self.assertEqual((self.studio.state(), self.studio.has("stems")), ("ready", True))
        self.assertEqual({Path(path).name for name, path in refused if name == "rename"},
                         {"ffmpeg-win-x86_64-v9.0.2.exe", "small", "studio-2", "studio-2.new"})

    def test_little_space_stops_before_the_download(self):
        with patch.object(studio_device, "free", return_value=1), self.assertRaises(Trouble) as caught:
            self.studio.install(self.stop)
        self.assertEqual((caught.exception.code, self.net.asked), ("space", []))
        self.studio.install(self.stop)
        self.net.asked.clear()
        with patch.object(studio_device, "free", return_value=1), self.assertRaises(Trouble) as caught:
            self.studio.get("stems", self.stop)
        self.assertEqual((caught.exception.code, self.net.asked), ("space", []))

    def test_cancel_failed_checks_and_a_dead_process_leave_the_old_add_on(self):
        self.studio.install(self.stop)
        (self.studio.tools / "mine.txt").write_text("old one")
        def cancel(args, stop):
            self.stop.set()
        broken = [patch.object(Studio, "_run", side_effect=Trouble("start")),
                  patch.object(Studio, "_run", side_effect=cancel),
                  patch.object(studio.Worker, "ask", lambda worker, op, stop: stop.set()),  # Cancelled after the last check.
                  patch.object(Studio, "command", return_value=[sys.executable, "-c", "import os; os._exit(71)"]),
                  patch.object(Studio, "command", return_value=[str(self.root / "missing.exe")])]
        for trouble in broken:
            with trouble, self.assertRaises((Trouble, Stopped)):
                self.studio.install(self.stop)
            self.stop.clear()
            self.assertEqual((self.studio.state(), self.leftovers()), ("ready", ["studio-2"]))
            self.assertTrue((self.studio.tools / "mine.txt").exists())

    def test_a_locked_folder_gives_the_old_add_on_its_name_back(self):
        self.studio.install(self.stop)
        (self.studio.tools / "mine.txt").write_text("old one")
        real = os.rename

        def rename(source, target):
            if Path(source).name == "studio-2.new":
                raise PermissionError
            real(source, target)

        with patch.object(studio.os, "rename", rename), patch.object(studio.time, "sleep"), self.assertRaises(Trouble):
            self.studio.install(self.stop)
        self.assertEqual((self.studio.state(), self.leftovers()), ("ready", ["studio-2"]))
        self.assertTrue((self.studio.tools / "mine.txt").exists())

    def test_a_program_of_the_add_on_that_still_runs_keeps_the_old_one(self):
        """Windows doesn't rename a folder while a finished video is made with the FFmpeg in it."""
        self.studio.install(self.stop)
        (self.studio.tools / "mine.txt").write_text("old one")
        real = os.rename

        def rename(source, target):
            if Path(source) == self.studio.tools:
                raise PermissionError(13, "Access is denied")
            real(source, target)

        with patch.object(studio.os, "rename", rename), patch.object(studio.time, "sleep"), self.assertRaises(Trouble) as caught:
            self.studio.install(self.stop)
        self.assertEqual((caught.exception.code, self.studio.state(), self.leftovers()), ("start", "ready", ["studio-2"]))
        self.assertTrue((self.studio.tools / "mine.txt").exists())
        self.assertEqual(self.told, [("studio-not-swapped", dict(level="warn", reason="[Errno 13] Access is denied"))])

    def test_third_hand_may_be_killed_at_any_step(self):
        """Looks at the disk as it is after each step of a first install and of an update, and goes on from there."""
        shots = []

        def after(step):
            def done(*args, **more):
                value = step(*args, **more)
                shots.append(self.root.parent / ("shot %d %d" % (update, len(shots))))
                shutil.copytree(self.root, shots[-1])
                return value
            return done

        for update in (False, True):
            if update:
                (self.studio.tools / "mine.txt").write_text("old one")
                self.studio.settle()
                self.pack(studio.PACK[::-1])
            shots.clear()
            with patch.object(studio, "_unpack", after(studio._unpack)), patch.object(studio, "_rename", after(studio._rename)):
                self.studio.install(self.stop)
            self.assertEqual(len(shots), 4 + 2 + update)  # Four files, FFmpeg's name, and one or two renames of the add-on.
            for number, shot in enumerate(shots):
                with self.subTest(update=update, step=number), patch.dict(os.environ, APPDATA=str(shot / "Roaming")):
                    self.net.asked.clear()
                    again = Studio(shot, shot)
                    self.addCleanup(again.close)
                    state, old = again.look(), (again.tools / "mine.txt").exists()
                    done = number == len(shots) - 1
                    self.assertEqual((state, old), ("ready" if done else "off", update and not done))
                    self.assertEqual(again.unsettled, done)
                    again.install(self.stop)
                    missing = number < 2 if update else max(0, 3 - number)  # An update takes the networks from the old one.
                    self.assertEqual((again.state(), len(self.net.asked)), ("ready", missing))
                    again.settle()
                    self.assertEqual([path.name for path in again.base.iterdir() if path.name.startswith("studio-2")], ["studio-2"])
                    self.assertFalse(again.look() != "ready" or again.unsettled)

    def test_an_update_that_was_killed_leaves_nothing_big_beside_an_add_on_that_still_works(self):
        """An add-on of 2.1 is good enough, so nobody may ever install again."""
        self.studio.install(self.stop)
        self.studio.settle()
        half = self.studio.base / "studio-2.new" / "python"
        half.mkdir(parents=True)
        (half / "python314.dll").write_bytes(b"x")
        self.assertEqual((self.studio.look(), self.studio.unsettled), ("ready", True))
        self.studio.settle()
        self.assertEqual(self.leftovers(), ["studio-2"])

    def test_an_add_on_that_cant_get_its_name_back_yet_gets_it_later(self):
        self.studio.install(self.stop)
        os.rename(self.studio.tools, self.studio.previous)
        with patch.object(studio.os, "rename", side_effect=PermissionError(13, "Access is denied")), patch.object(studio.time, "sleep"):
            self.assertEqual(self.studio.look(), "off")
        self.assertEqual(self.studio.look(), "ready")

    def test_repair_keeps_the_model_and_the_choice_of_the_processor(self):
        self.studio.install(self.stop)
        self.studio.get("stems", self.stop)
        studio_device.save_device(self.studio.tools, "dml", "Tested")
        (self.studio.tools / "ffmpeg.exe").unlink()
        self.assertEqual(self.studio.look(), "broken")
        self.net.asked.clear()
        self.studio.install(self.stop)
        self.assertEqual((self.studio.look(), self.net.asked, self.studio.has("stems")), ("ready", [], True))
        self.assertEqual(studio_device.device(self.studio.tools)["provider"], "dml")

    def test_the_choice_of_the_processor_is_saved_while_windows_holds_the_file_for_a_moment(self):
        self.studio.install(self.stop)
        held, replace = [PermissionError(13, "Access is denied")], os.replace

        def busy(part, target):  # Another part of Third Hand reads the file at this moment.
            if held:
                raise held.pop()
            replace(part, target)

        with patch("library.os.replace", busy), patch("library.time.sleep"):
            self.assertEqual(studio_device.save_device(self.studio.tools, "dml", "Tested")["provider"], "dml")
        self.assertEqual(held, [])

    def test_a_choice_of_the_processor_that_cant_be_saved_leaves_no_file_behind(self):
        self.studio.install(self.stop)
        before = sorted(self.studio.tools.iterdir())
        with patch("library.os.replace", side_effect=PermissionError(13, "Access is denied")), patch("library.time.sleep"), \
                self.assertRaises(PermissionError):
            studio_device.save_device(self.studio.tools, "dml", "Tested")
        self.assertEqual(sorted(self.studio.tools.iterdir()), before)

    def test_an_update_tests_the_card_again_and_cleans_up_after_the_first_song(self):
        self.studio.install(self.stop)
        studio_device.save_device(self.studio.tools, "dml", "Tested")
        self.pack(studio.PACK[::-1])
        self.assertEqual(self.studio.look(), "off")
        self.studio.install(self.stop)
        self.assertFalse(studio_device.device(self.studio.tools)["tested"])
        self.assertEqual((self.leftovers(), self.studio.unsettled), (["studio-2", "studio-2.previous"], True))
        self.studio.settle()
        self.assertFalse(self.studio.unsettled)  # So the next song doesn't look again.
        self.assertEqual((self.leftovers(), list(self.studio.downloads.iterdir())), (["studio-2"], []))
        self.studio.look()
        self.assertFalse(self.studio.unsettled)

    def test_beta_3_gives_its_models(self):
        """Its folder is not a finished add-on, but 136 MB of it need no second download."""
        for old in (self.studio.base / "studio-1", self.root / "Roaming" / "StageRig" / "runtime" / "studio-1"):
            old.mkdir(parents=True)
        (old / "stems.onnx").write_bytes(b"stems" * 1000)
        (old / "logmel.onnx").write_bytes(b"damaged")
        self.assertEqual(self.studio.look(), "off")
        self.studio.install(self.stop)
        asked = {url for url, _ in self.net.asked}
        self.assertNotIn(self.stem[0], asked)
        self.assertIn("https://a.test/logmel.onnx", asked)
        self.assertTrue(self.studio.has("stems"))
        self.studio.settle()
        self.assertFalse(old.exists())

    def test_an_installed_beta_kept_them_next_to_the_program(self):
        with patch.object(studio.sys, "frozen", True, create=True), \
                patch.object(studio.sys, "executable", str(self.root / "Programs" / "ThirdHand.exe")):
            old = studio.Studio(self.root, self.root).old[-1]
        self.assertEqual(old, (self.root / "Programs" / "runtime" / "studio-1").resolve())

    def test_what_a_network_has_loaded_outlives_the_clean_up(self):
        """Without this, a song that is finished meanwhile throws away most of 136 MB."""
        self.studio.install(self.stop)
        self.net.lost[self.stem[0]] = 3000
        with self.assertRaises(Trouble):
            self.studio.get("stems", self.stop)
        self.studio.settle()
        self.net.gone = False
        self.net.asked.clear()
        self.studio.get("stems", self.stop, lambda percent: self.studio.settle())  # And in the middle, from another thread.
        self.assertEqual((self.net.asked, self.studio.has("stems")), ([(self.stem[0], 3000)], True))
        self.studio.settle()
        self.assertEqual(list(self.studio.downloads.iterdir()), [])

    def test_a_second_third_hand_leaves_the_add_on_to_the_first(self):
        self.studio.install(self.stop)
        self.studio.worker.start()
        song, update = self.studio.base / "scratch" / "loading.webm", self.studio.new / "python.exe"
        self.studio.new.mkdir()
        for file in (song, update):
            file.write_bytes(b"x")
        second = Studio(self.root, self.root)
        second.hardware = SimpleNamespace(look=lambda: {"windows": 26200, "gpus": [{"name": "A", "driver": "1"}]},
                                          log=lambda *a, **more: None)
        self.addCleanup(second.close)
        self.assertEqual(second.look(), "ready")
        self.net.asked.clear()
        for use in (lambda: second.install(self.stop), lambda: second.get("stems", self.stop), lambda: second.try_card(self.stop),
                    lambda: second.worker.ask("search", text="one")):
            with self.assertRaises(Trouble) as caught:
                use()
            self.assertEqual(caught.exception.code, "in_use")
        self.assertEqual((song.exists(), update.exists(), self.net.asked), (True, True, []))
        self.assertFalse(second.processor()["tested"])
        self.assertTrue(self.studio.worker.ask("search", text="one"))
        self.studio.close()
        self.assertTrue(second.worker.ask("search", text="one"))

    def test_the_model_comes_later_and_can_be_left_out(self):
        self.studio.install(self.stop)
        self.assertFalse(self.studio.has("stems"))
        self.studio.get("stems", self.stop)
        self.assertTrue(self.studio.has("stems"))
        file = os.stat(self.studio.tools / "stems.onnx").st_ino
        self.studio.get("stems", self.stop)  # Each song asks. It is neither loaded nor copied again.
        self.assertEqual(os.stat(self.studio.tools / "stems.onnx").st_ino, file)
        with patch.object(studio, "STEM", None):
            self.assertFalse(self.studio.stems() or self.studio.has("stems"))
            self.studio.install(self.stop)


if __name__ == "__main__":
    unittest.main()
