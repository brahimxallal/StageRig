"""What Third Hand finds out about a PC, and which video encoder it trusts. The PCs are made up, FFmpeg's answers too."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# ruff: noqa: E402
import hardware
import studio

try:
    from imageio_ffmpeg import get_ffmpeg_exe
except ImportError:
    get_ffmpeg_exe = None

PICTURE = b"#software: Lavf\n#tb 0: 1/30\n0,          0,          0,        1,    48211, 0x5f1c33aa\n"
CARD = {"name": "NVIDIA GeForce RTX 3060", "vendor": "NVIDIA", "mb": 12288, "driver": "32.0.15.6094"}
INSIDE = {"name": "Intel(R) UHD Graphics 620", "vendor": "Intel", "mb": 128, "driver": "31.0.101.2111"}


def pc(*cards, cores=8):
    """A PC with these graphics cards."""
    return {"tier": hardware.tier(cards), "windows": 26100, "cpu": "A processor", "cores": cores, "threads": 2 * cores, "avx2": True,
            "avx512": False, "ram_mb": 16000, "gpus": list(cards), "npus": []}


class Driver:
    """FFmpeg on a made-up PC: which encoders make a picture, and which settings an old driver refuses."""

    def __init__(self, *works, refuses=(), hangs=()):
        self.works, self.refuses, self.hangs, self.asked = works, refuses, hangs, []

    def __call__(self, args, timeout, **more):
        name = args[args.index("-c:v") + 1]
        self.asked.append((name, args))
        if name in self.hangs:
            raise subprocess.TimeoutExpired(args, timeout)
        good = name in self.works and not set(self.refuses) & set(args)
        return subprocess.CompletedProcess(args, 0 if good else 1, PICTURE if good else b"",
                                           b"" if good else b"[%s @ 000001] Cannot load it\r\n[out] More\r\n" % name.encode())

    @property
    def names(self):
        return [name for name, _ in self.asked]


class HardwareTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "hardware.json"
        self.ffmpeg = Path(folder.name) / "ffmpeg.exe"
        self.ffmpeg.write_bytes(b"one build")
        self.events = []

    def profiler(self, parts, driver):
        return hardware.HardwareProfiler(self.file, lambda event, **more: self.events.append((event, more)),
                                         lambda log: parts, driver)

    def best(self, parts, driver):
        return [name for name, _ in self.profiler(parts, driver).encoders(self.ffmpeg)]

    def told(self, event):
        return [more for name, more in self.events if name == event]

    def test_three_kinds_of_pc(self):
        for cards, tier, driver, encoder in (
                ([INSIDE, CARD], 1, Driver("h264_nvenc", "h264_qsv", "h264_mf"), "h264_nvenc"),
                ([INSIDE], 2, Driver("h264_qsv", "h264_mf"), "h264_qsv"),
                ([], 3, Driver(), "libx264")):
            with self.subTest(tier=tier):
                parts = pc(*cards)
                self.assertEqual(parts["tier"], tier)
                chain = self.best(parts, driver)
                self.assertEqual((chain[0], chain[-1]), (encoder, "libx264"))
                self.assertEqual(len(chain), 1 if encoder == "libx264" else 2)

    def test_an_encoder_has_to_take_the_settings_of_the_finished_video(self):
        # An old driver encodes, but not with a wanted quality. A question without -cq would have picked it.
        driver = Driver("h264_nvenc", "h264_mf", refuses=("-cq",))
        self.assertEqual(self.best(pc(CARD), driver), ["h264_mf", "libx264"])
        self.assertEqual(driver.names, ["h264_nvenc", "h264_qsv", "h264_amf", "h264_mf"])
        settings = dict(hardware.ENCODERS)
        for name, args in driver.asked:
            at = args.index(name) + 1
            self.assertEqual(tuple(args[at:at + len(settings[name])]), settings[name])
        self.assertIn("-cq", settings["h264_nvenc"])
        self.assertIn("-global_quality", settings["h264_qsv"])
        self.assertEqual(self.told("encoder-selected")[0]["refused"],
                         dict.fromkeys(("h264_nvenc", "h264_qsv", "h264_amf"), "Cannot load it"))

    def test_a_driver_that_hangs_or_makes_nothing_is_passed_over(self):
        driver = Driver("h264_nvenc", "h264_qsv", "h264_amf", hangs=("h264_nvenc",))
        self.assertEqual(self.best(pc(CARD), driver)[0], "h264_qsv")
        self.assertEqual(self.told("encoder-selected")[0]["refused"], {"h264_nvenc": "hung"})
        # An empty picture, and a whole one before an error at the end.
        for code, said in ((0, b"#tb 0: 1/30\n0, 0, 0, 1, 0, 0x0\n"), (1, PICTURE)):
            with self.subTest(code=code):
                self.file.unlink()
                answer = lambda args, timeout, **more: subprocess.CompletedProcess(args, code, said, b"")  # noqa: B023, E731
                self.assertEqual(self.best(pc(CARD), answer), ["libx264"])

    def test_it_is_tried_once_until_the_pc_or_a_driver_changes(self):
        driver = Driver("h264_nvenc")
        for _ in range(3):  # Three starts of Third Hand.
            self.assertEqual(self.best(pc(CARD), driver)[0], "h264_nvenc")
        self.assertEqual(driver.names, ["h264_nvenc"])
        newer = dict(CARD, driver="32.0.15.9999")
        self.assertEqual(self.best(pc(newer), driver)[0], "h264_nvenc")
        self.assertEqual(len(driver.asked), 2)
        self.ffmpeg.write_bytes(b"another build")
        self.best(pc(newer), driver)
        self.assertEqual(len(driver.asked), 3)
        name, settings = hardware.ENCODERS[0]
        with patch.object(hardware, "ENCODERS", ((name, (*settings, "-new", "1")), *hardware.ENCODERS[1:])):
            self.best(pc(newer), driver)  # A new version of Third Hand asks more of the encoder.
        self.assertEqual(len(driver.asked), 4)
        self.assertEqual(self.best(pc(), Driver())[0], "libx264")  # The card was taken out.

    def test_an_encoder_that_broke_in_a_video_gets_no_other_one(self):
        driver = Driver("h264_nvenc", "h264_mf")
        one = self.profiler(pc(CARD), driver)
        self.assertEqual(one.encoders(self.ffmpeg)[0][0], "h264_nvenc")
        one.distrust("h264_nvenc")
        one.distrust("h264_nvenc")
        self.assertEqual(one.encoders(self.ffmpeg)[0][0], "h264_mf")
        one.distrust("h264_nvenc")  # Late news. The one in use now did nothing wrong.
        self.assertEqual(one.encoders(self.ffmpeg)[0][0], "h264_mf")
        self.assertEqual(len(self.told("encoder-distrusted")), 1)
        self.assertEqual(self.best(pc(CARD), driver)[0], "h264_mf")  # Also after a restart.
        self.assertEqual(self.best(pc(dict(CARD, driver="newer")), driver)[0], "h264_nvenc")

    def test_a_restart_that_counts_the_memory_differently_brings_no_broken_encoder_back(self):
        driver = Driver("h264_nvenc", "h264_mf")
        one = self.profiler(pc(CARD), driver)
        one.encoders(self.ffmpeg)
        one.distrust("h264_nvenc")
        self.assertEqual(self.best(dict(pc(CARD), ram_mb=15999), driver)[0], "h264_mf")
        self.assertEqual(self.best(dict(pc(CARD), windows=26200), driver)[0], "h264_nvenc")  # A new Windows may have mended it.

    def test_x264_is_never_given_up(self):
        driver = Driver()
        one = self.profiler(pc(), driver)
        one.encoders(self.ffmpeg)
        one.distrust("libx264")
        self.assertEqual(self.told("encoder-distrusted"), [])
        self.assertEqual([name for name, _ in one.encoders(self.ffmpeg)], ["libx264"])
        self.assertEqual(len(driver.asked), 4)  # The four of a card, once.

    def test_the_pc_is_looked_at_once(self):
        looks = []
        one = hardware.HardwareProfiler(self.file, read=lambda log: looks.append(1) or pc(CARD), run=Driver("h264_nvenc"))
        one.look()
        one.encoders(self.ffmpeg)
        one.encoders(self.ffmpeg)
        self.assertEqual(looks, [1])

    def test_a_broken_note_counts_for_nothing(self):
        self.file.write_text("{half a", encoding="utf-8")
        self.assertEqual(self.best(pc(CARD), Driver("h264_nvenc"))[0], "h264_nvenc")
        self.assertEqual(json.loads(self.file.read_text("utf-8"))["encoder"], "h264_nvenc")

    def test_two_cores_stay_free_for_live(self):
        for cores, cap in ((1, 1), (2, 1), (4, 2), (8, 6), (16, 14)):
            with patch.object(hardware, "cores", return_value=(cores, 2 * cores)):
                self.assertEqual(hardware.thread_cap(), cap)

    def test_health_never_waits_for_the_look_at_the_pc(self):
        one = self.profiler(pc(CARD), Driver("h264_nvenc"))
        self.assertIsNone(one.view())
        one.look()
        self.assertEqual((one.view()["tier"], one.view()["encoder"]), (1, ""))
        one.encoders(self.ffmpeg)
        self.assertEqual(one.view()["encoder"], "h264_nvenc")

    def test_this_pc_can_be_read(self):
        parts = hardware.inspect(lambda event, **more: self.events.append((event, more)))
        self.assertGreaterEqual(parts["threads"], parts["cores"])
        self.assertGreater(parts["cores"], 0)
        if os.name == "nt":
            self.assertEqual(self.told("hardware-unknown"), [])
            self.assertTrue(parts["cpu"])
        if sys.platform != "darwin":
            self.assertGreater(parts["ram_mb"], 500)

    @unittest.skipUnless(get_ffmpeg_exe, "needs imageio-ffmpeg")
    def test_the_real_ffmpeg_makes_the_picture(self):
        one = hardware.HardwareProfiler(self.file, read=lambda log: pc())
        tried = {}
        name, settings = hardware.ENCODERS[-1]
        self.assertTrue(one._works(get_ffmpeg_exe(), name, settings, tried), tried)
        self.assertFalse(one._works(get_ffmpeg_exe(), "h264_of_nobody", settings, tried))
        self.assertFalse(one._works(self.ffmpeg.with_name("no-ffmpeg"), name, settings, tried))
        self.assertEqual(set(tried), {"h264_of_nobody", name})

    @unittest.skipUnless(os.name == "nt", "only Windows has job objects")
    def test_background_work_stays_below_live_and_ends_with_third_hand(self):
        """The worker, and what the worker starts itself, like FFmpeg and Deno."""
        import ctypes

        kernel = ctypes.windll.kernel32
        kernel.OpenProcess.restype = ctypes.c_void_p
        say = "import ctypes, os, time; k = ctypes.windll.kernel32; k.GetCurrentProcess.restype = ctypes.c_void_p; " \
              "print(os.getpid(), k.GetPriorityClass(ctypes.c_void_p(k.GetCurrentProcess())), flush=True); "
        worker = say + "import subprocess, sys; input(); subprocess.run([sys.executable, '-c', sys.argv[1]])"
        proc = subprocess.Popen([sys.executable, "-c", worker, say + "time.sleep(60)"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, creationflags=studio.FLAGS)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.stdin.close)
        self.addCleanup(proc.kill)
        group = studio._group(proc)
        self.assertTrue(group)
        self.assertEqual(int(proc.stdout.readline().split()[1]), 0x4000)  # BELOW_NORMAL_PRIORITY_CLASS
        proc.stdin.write(b"\n")
        proc.stdin.flush()
        number, priority = map(int, proc.stdout.readline().split())
        self.assertEqual(priority, 0x4000)
        second = ctypes.c_void_p(kernel.OpenProcess(0x100000, False, number))  # SYNCHRONIZE
        self.assertTrue(second)
        self.addCleanup(kernel.CloseHandle, second)
        studio._close(group)  # As if Third Hand had crashed.
        proc.wait(10)
        self.assertEqual(kernel.WaitForSingleObject(second, 10_000), 0, "What the worker started goes on without it.")


if __name__ == "__main__":
    unittest.main()
