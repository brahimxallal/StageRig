"""The add-on's process and the choice of the processor, with a stand-in that speaks the same protocol."""

import json
import os
import signal
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import studio
from studio import Gone, Held, Stopped, Studio
import studio_device
from studio_device import Trouble, device, need, probe, save_device

FAKE = Path(__file__).parent / "fake_worker.py"
SOURCE = "yt:aaaaaaaaaaa"
WANT = dict(offset=0.0, downbeat=None, bpm=None, factor=1.0, lock=True, meter=None, pitch=0, mute=[])


class WorkerFolder(tempfile.TemporaryDirectory):
    def cleanup(self):
        # Windows may hold the exited worker's working directory briefly. Fail on persistent locks.
        for attempt in range(11):
            try:
                return super().cleanup()
            except PermissionError as error:
                if getattr(error, "winerror", None) != 32 or attempt == 10:
                    raise
                time.sleep(.1)


def ready_studio(root, **plan):
    """An installed add-on whose process is the stand-in."""
    root = Path(root)
    value = Studio(root, root / "Music")
    value.tools.mkdir(parents=True, exist_ok=True)
    for name in studio.FILES:
        (value.tools / name).write_bytes(b"x")
    (value.tools / "installed").write_text(json.dumps(dict(stagerig_pack=1, pack=studio.PACK_ID)), encoding="utf-8")
    value.plan = root / "plan.json"
    behave(value, **plan)
    value.command = lambda tools: [sys.executable, FAKE, value.plan]
    return value


def behave(value, **plan):
    part = value.plan.with_suffix(".new")
    part.write_text(json.dumps(plan), encoding="utf-8")
    os.replace(part, value.plan)


def log(value):
    """What the stand-in has done. Only its newest line may be unfinished: it can still be on its way to the disk."""
    file = Path(str(value.plan) + ".log")
    lines = file.read_text(encoding="utf-8").splitlines() if file.exists() else []
    try:
        return [json.loads(line) for line in lines]
    except ValueError:
        return [json.loads(line) for line in lines[:-1]]


class Fast:
    """A clock that runs faster than the real one, so that limits of 20 seconds pass in a moment."""

    def __init__(self, speed):
        self.speed = speed

    def __call__(self):
        return time.monotonic() * self.speed


@patch.object(studio, "WINDOWS", True)
class WorkerTests(unittest.TestCase):
    def setUp(self):
        folder = WorkerFolder()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "Bühne 音楽"

    def studio(self, speed=1, **plan):
        value = ready_studio(self.root, **plan)
        value.worker.clock = Fast(speed)
        value.worker.quiet_since = value.worker.clock()
        self.addCleanup(value.close)
        return value

    def prepare(self, value, **more):
        fields = dict(source=SOURCE, want=WANT, known=None, folder="", out=str(self.root / "song.part"))
        fields.update(more)
        return value.worker.ask("prepare", **fields)

    def test_one_process_answers_and_reports_its_steps(self):
        value, seen = self.studio(), []
        self.assertEqual(value.worker.starts, 0)  # Nothing runs before somebody asks.
        found = value.worker.ask("search", text="Déjà 音楽")
        self.assertEqual(found[0]["title"], "Déjà 音楽")
        answer = self.prepare(value, progress=lambda phase, percent: seen.append((phase, percent)))
        self.assertEqual(answer["wav"]["frames"], (30 + 1) * 2 * 44100)
        self.assertEqual(list(dict.fromkeys(p for p, n in seen)), ["finding", "downloading", "beat", "bars"])
        self.assertEqual([p for p, n in seen if n == 100], ["downloading", "beat"])
        self.assertEqual(value.worker.starts, 1)

    def test_cancel_ends_within_two_seconds_whatever_the_process_does(self):
        for deaf in (False, True):
            value, stop = self.studio(20 if deaf else 1, step=.05, steps=100, deaf=deaf), threading.Event()
            began = []

            def progress(phase, percent):
                if not began:
                    began.append(value.worker.clock())
                    stop.set()

            with self.assertRaises(Stopped):
                self.prepare(value, stop=stop, progress=progress)
            self.assertLess(value.worker.clock() - began[0], 5)
            self.assertEqual(value.worker.alive(), not deaf)
            value.worker.kill()

    def test_a_crash_and_silence_are_noticed_and_the_next_question_gets_a_new_process(self):
        for trouble in (dict(die=[SOURCE, "beat"]), dict(hang="beat")):
            value = self.studio(20, **trouble)
            with self.subTest(trouble), self.assertRaises(Gone):
                self.prepare(value)
            self.assertFalse(value.worker.alive())
            behave(value)
            # Only the deliberate hang needs a fast clock. Give the fresh process its real startup budget.
            value.worker.clock = time.monotonic
            self.assertTrue(self.prepare(value)["chart"])
            self.assertEqual(value.worker.starts, 2)
            value.worker.kill()

    def test_a_process_that_hung_while_nobody_asked_is_replaced(self):
        value = self.studio()
        value.worker.ask("search", text="one")
        # Stopped, not ended: it does not answer the ping. The number differs between Linux and macOS, and Windows
        # has no such signal: there any number ends the process, which is replaced as well.
        os.kill(value.worker.proc.pid, getattr(signal, "SIGSTOP", 19))
        now = value.worker.clock
        value.worker.clock = lambda: now() * 4  # Fast, and a new process still has 5 seconds on a busy PC.
        value.worker.quiet_since = -1000
        self.assertTrue(value.worker.ask("search", text="two"))
        self.assertEqual(value.worker.starts, 2)

    def test_an_add_on_with_another_protocol_is_too_old(self):
        value = self.studio(protocol=1)
        with self.assertRaises(Trouble) as caught:
            value.worker.ask("search", text="one")
        self.assertEqual(caught.exception.code, "old")
        self.assertFalse(value.worker.alive())

    def test_a_separation_stands_still_while_live_plays_and_goes_on_afterwards(self):
        value, told, done = self.studio(step=.02, steps=5), [], []
        muted = dict(WANT, mute=["bass"])

        def progress(phase, percent):
            if phase == "separating" and not told:
                value.worker.pace("gentle")

        def held(now):
            told.append(now)
            if now:
                threading.Timer(.1, lambda: (done.append(1), value.worker.pace("full"))).start()

        self.assertTrue(self.prepare(value, want=muted, progress=progress, held=held))
        self.assertEqual((told, done), ([True, False], [1]))
        self.assertEqual([row for row in log(value) if row[0] == "pace"], [["pace", "gentle"], ["pace", "full"]])

    def test_a_process_that_does_not_make_room_in_time_is_ended(self):
        value = self.studio(20, step=.05, steps=100, deaf=True)
        with self.assertRaises(Held):
            self.prepare(value, progress=lambda phase, percent: value.worker.pace("hold"))
        self.assertFalse(value.worker.alive())

    def test_after_the_end_of_stagerig_nothing_starts_again(self):
        value = self.studio(step=.05, steps=100)
        with self.assertRaises(Stopped):
            self.prepare(value, progress=lambda phase, percent: threading.Thread(target=value.close).start())
        with self.assertRaises(Stopped):
            value.worker.ask("search", text="one")
        self.assertEqual(value.worker.starts, 1)


class ProcessorTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tools = Path(folder.name) / "runtime" / "studio-2"
        self.tools.mkdir(parents=True)
        self.pack("a" * 12)
        patcher = patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("STAGERIG_FORCE_CPU", None)

    def pack(self, value):
        (self.tools / "installed").write_text(json.dumps(dict(pack=value)), encoding="utf-8")

    def test_a_crash_a_hanging_driver_and_a_missing_program_mean_the_processor(self):
        for result in (dict(return_value=subprocess.CompletedProcess([], 0xC0000005)),
                       dict(side_effect=subprocess.TimeoutExpired("probe", 5)), dict(side_effect=OSError)):
            with self.subTest(result), patch.object(studio_device.subprocess, "run", **result) as run:
                self.assertEqual(probe(self.tools, True)["provider"], "cpu")
                self.assertEqual(run.call_args[1]["timeout"], 5)
                run.reset_mock()
                self.assertEqual(probe(self.tools)["provider"], "cpu")  # The result stays.
                run.assert_not_called()

    def test_the_card_is_tested_again_after_an_update_and_on_request(self):
        good = subprocess.CompletedProcess([], 0)
        with patch.object(studio_device.subprocess, "run", return_value=good):
            self.assertEqual(probe(self.tools)["provider"], "dml")
        save_device(self.tools, "cpu", "The graphics card stopped")
        self.assertEqual(device(self.tools)["provider"], "cpu")
        with patch.object(studio_device.subprocess, "run", return_value=good) as run:
            probe(self.tools)
            run.assert_not_called()
            self.assertEqual(probe(self.tools, True)["provider"], "dml")
            self.pack("b" * 12)
            self.assertFalse(device(self.tools)["tested"])
            probe(self.tools)
            self.assertEqual(run.call_count, 2)

    def test_the_forced_processor_writes_nothing_and_tests_nothing(self):
        os.environ["STAGERIG_FORCE_CPU"] = "1"
        with patch.object(studio_device.subprocess, "run") as run:
            now = probe(self.tools, True)
        run.assert_not_called()
        self.assertEqual((now["provider"], now["forced"]), ("cpu", True))
        self.assertFalse((self.tools / "device_cap.json").exists())

    def test_a_damaged_note_counts_as_not_tested(self):
        for text in ("", "[]", '{"provider": "cuda", "pack": "aaaaaaaaaaaa"}', "\0" * 40):
            (self.tools / "device_cap.json").write_text(text, encoding="utf-8")
            self.assertFalse(device(self.tools)["tested"])

    def test_little_space_names_what_is_missing(self):
        with patch.object(studio_device, "free", return_value=210_000_000), self.assertRaises(Trouble) as caught:
            need(self.tools, 400_000_000)
        self.assertEqual((caught.exception.code, caught.exception.amount), ("space", 200))
        with patch.object(studio_device, "free", return_value=None):
            need(self.tools, 400_000_000)  # A drive that doesn't tell must not stop anybody.

    def test_memory_does_not_flicker(self):
        # A share alone says nothing: a PC with much memory has gigabytes free at 90 percent.
        for used, left, was, tight in ((91, 1400, False, True), (50, 600, False, True), (88, 900, False, False),
                                       (88, 1900, True, True), (80, 900, True, True), (80, 1100, True, False),
                                       (91, 9000, False, False), (95, 1600, False, False), (88, 9000, True, False)):
            with self.subTest(used=used, left=left, was=was), \
                    patch.object(studio_device, "memory", return_value=(used, left)):
                self.assertEqual(studio_device.memory_tight(was), tight)
        with patch.object(studio_device, "memory", return_value=None):
            self.assertFalse(studio_device.memory_tight(True))


if __name__ == "__main__":
    unittest.main()
