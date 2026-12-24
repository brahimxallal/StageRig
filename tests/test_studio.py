"""Getting the add-on: every way to stop in the middle leaves the one that worked."""

import hashlib
import importlib.util
import io
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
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


class Net:
    """The internet: addresses with their bytes, and how it breaks."""

    def __init__(self, files):
        self.files, self.asked, self.cut, self.gone, self.ranges = files, [], {}, False, True

    def __call__(self, request, timeout):
        assert timeout == 30
        begin = int((request.get_header("Range") or "bytes=0-")[6:-1])
        self.asked.append((request.full_url, begin))
        if self.gone:
            raise urllib.error.URLError(socket.gaierror())
        data = self.files[request.full_url]
        if begin and begin >= len(data):
            raise urllib.error.HTTPError(request.full_url, 416, "", {}, None)
        begin = begin if self.ranges else 0
        cut = self.cut.pop(request.full_url, None)
        answer = io.BytesIO(data[begin:] if cut is None else data[begin:cut])
        answer.status = 206 if begin else 200
        return answer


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
        self.net = Net(dict(self.files, **{self.stem[0]: b"stems" * 1000}))
        self.pack([item(url, data) for url, data in self.files.items()])
        self.plan = self.root / "plan.json"
        self.root.mkdir()
        self.plan.write_text("{}")
        self.ran = []
        for patcher in (patch.object(studio, "WINDOWS", True), patch.object(studio, "STEM", self.stem),
                        patch.object(studio.urllib.request, "urlopen", self.net),
                        patch.dict(os.environ, APPDATA=str(self.root / "Roaming")),
                        patch.object(Studio, "_run", lambda studio, args, stop: self.ran.append(args)),
                        patch.object(Studio, "command", lambda studio, tools: [sys.executable, FAKE, self.plan]),
                        patch.object(studio_device, "free", return_value=10 ** 12)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.stop = threading.Event()
        self.waits = []
        self.stop.wait = lambda seconds: self.waits.append(seconds) or self.stop.is_set()
        self.studio = Studio(self.root, self.root / "Music")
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
        self.assertEqual(percents, sorted(percents))
        self.assertEqual([args[0].name for args in self.ran], ["ffmpeg.exe", "deno.exe", "python.exe", "python.exe"])
        self.assertIn("yt_dlp_ejs", self.ran[2][-1])
        self.assertFalse(self.studio.worker.alive())  # The process starts with the first song.
        self.assertEqual(Studio(self.root, self.root).look(), "ready")

    def test_the_real_list_is_pinned(self):
        spec = importlib.util.spec_from_file_location("pinned", studio.__file__)
        real = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(real)
        for url, sha, size in real.PACK + [real.STEM]:
            self.assertRegex(url, r"^https://(files\.pythonhosted\.org|github\.com|www\.python\.org|huggingface\.co)/")
            self.assertRegex(sha, r"^[0-9a-f]{64}$")
            self.assertGreaterEqual(size, 0)
        self.assertTrue(any("yt_dlp_ejs-0.9.0" in url for url, _, _ in real.PACK))

    def test_a_download_goes_on_where_it_broke_off(self):
        url = "https://a.test/logmel.onnx"
        self.net.cut[url] = 100_000
        self.studio.install(self.stop)
        self.assertEqual([begin for asked, begin in self.net.asked if asked == url], [0, 100_000])
        self.assertEqual((self.studio.tools / "logmel.onnx").read_bytes(), self.files[url])

    def test_a_server_without_ranges_starts_again(self):
        url = "https://a.test/logmel.onnx"
        self.net.cut[url], self.net.ranges = 100_000, False
        self.studio.install(self.stop)
        self.assertEqual((self.studio.tools / "logmel.onnx").read_bytes(), self.files[url])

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

    def test_no_internet_and_a_slow_line_are_told_apart(self):
        self.net.gone = True
        with self.assertRaises(Trouble) as caught:
            self.studio.install(self.stop)
        self.assertEqual((caught.exception.code, self.waits), ("offline", [0, 2, 5, 10]))
        self.net.gone = False
        with patch.object(Studio, "_load", side_effect=TimeoutError), self.assertRaises(Trouble) as caught:
            self.studio.install(self.stop)
        self.assertEqual(caught.exception.code, "slow")

    def test_little_space_stops_before_the_download(self):
        with patch.object(studio_device, "free", return_value=1), self.assertRaises(Trouble) as caught:
            self.studio.install(self.stop)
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

    def test_a_power_cut_between_the_two_renames(self):
        self.studio.install(self.stop)
        os.rename(self.studio.tools, self.studio.previous)
        self.assertEqual(Studio(self.root, self.root).look(), "ready")

    def test_repair_keeps_the_model_and_the_choice_of_the_processor(self):
        self.studio.install(self.stop)
        self.studio.model(self.stop)
        studio_device.save_device(self.studio.tools, "dml", "Tested")
        (self.studio.tools / "ffmpeg.exe").unlink()
        self.assertEqual(self.studio.look(), "broken")
        self.net.asked.clear()
        self.studio.install(self.stop)
        self.assertEqual((self.studio.look(), self.net.asked, self.studio.has_model()), ("ready", [], True))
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

    def test_an_update_tests_the_card_again_and_cleans_up_after_the_first_song(self):
        self.studio.install(self.stop)
        studio_device.save_device(self.studio.tools, "dml", "Tested")
        self.pack(studio.PACK[::-1])
        self.assertEqual((self.studio.look(), self.studio.older), ("off", True))
        self.studio.install(self.stop)
        self.assertFalse(studio_device.device(self.studio.tools)["tested"])
        self.assertEqual((self.leftovers(), self.studio.unsettled), (["studio-2", "studio-2.previous"], True))
        self.studio.settle()
        self.assertEqual((self.leftovers(), self.studio.downloads.exists()), (["studio-2"], False))
        self.studio.look()
        self.assertFalse(self.studio.unsettled)

    def test_beta_3_gives_its_models(self):
        """Its folder is not a finished add-on, but 136 MB of it need no second download."""
        for old in (self.studio.base / "studio-1", self.root / "Roaming" / "StageRig" / "runtime" / "studio-1"):
            old.mkdir(parents=True)
        (old / "stems.onnx").write_bytes(b"stems" * 1000)
        (old / "logmel.onnx").write_bytes(b"damaged")
        self.assertEqual((self.studio.look(), self.studio.older), ("off", True))
        self.studio.install(self.stop)
        asked = {url for url, _ in self.net.asked}
        self.assertNotIn(self.stem[0], asked)
        self.assertIn("https://a.test/logmel.onnx", asked)
        self.assertTrue(self.studio.has_model())
        self.studio.settle()
        self.assertFalse(old.exists())

    def test_an_installed_beta_kept_them_next_to_the_program(self):
        with patch.object(studio.sys, "frozen", True, create=True), \
                patch.object(studio.sys, "executable", str(self.root / "Programs" / "ThirdHand.exe")):
            old = studio.Studio(self.root, self.root).old[-1]
        self.assertEqual(old, (self.root / "Programs" / "runtime" / "studio-1").resolve())

    def test_the_model_comes_later_and_can_be_left_out(self):
        self.studio.install(self.stop)
        self.assertFalse(self.studio.has_model())
        self.studio.model(self.stop)
        self.assertTrue(self.studio.has_model())
        self.net.asked.clear()
        self.studio.model(self.stop)
        self.assertEqual(self.net.asked, [])
        with patch.object(studio, "STEM", None):
            self.assertFalse(self.studio.stems() or self.studio.has_model())
            self.studio.install(self.stop)


if __name__ == "__main__":
    unittest.main()
