"""The add-on's process and the choice of the processor, with a stand-in that speaks the same protocol."""

from contextlib import suppress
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

import studio
from studio import Gone, Held, Stopped, Studio
import studio_device
from studio_device import Trouble, device, need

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
    for name in (*studio.FILES, studio.name_of(studio.CHORD)):
        (value.tools / name).write_bytes(b"x")
    (value.tools / "installed").write_text(json.dumps(dict(stagerig_pack=1, pack=studio.PACK_ID)), encoding="utf-8")
    value.plan = root / "plan.json"
    behave(value, **plan)
    value.command = lambda tools: [sys.executable, FAKE, value.plan]
    return value


def behave(value, **plan):
    part = value.plan.with_suffix(".new")
    part.write_text(json.dumps(plan), encoding="utf-8")
    studio._replace(part, value.plan)  # The stand-in may read it right now, and Windows refuses for that moment.


def log(value):
    """What the stand-in has done. Only its newest line may be unfinished: it can still be on its way to the disk."""
    file = Path(str(value.plan) + ".log")
    lines = file.read_text(encoding="utf-8").splitlines() if file.exists() else []
    try:
        return [json.loads(line) for line in lines]
    except ValueError:
        return [json.loads(line) for line in lines[:-1]]


class Clock:
    """Time that passes only when a test says so. So no limit depends on how fast this machine is."""

    def __init__(self):
        self.now, self.left, self.step = 1000.0, 0, 1

    def __call__(self):
        if self.left > 0:
            self.left -= self.step
            self.now += self.step
        return self.now

    def run(self, seconds, step=1):
        """Let so many seconds pass, a few with every look at the clock."""
        self.left, self.step = seconds, step


# Answers hello. Then it hears nothing more, or it ends when the next question begins.
READS_ONE_LINE = """
import json, os, sys, time
print(json.dumps({"id": json.loads(sys.stdin.readline())["id"], "ok": {"protocol": 3}}), flush=True)
"""
HANGS = READS_ONE_LINE + "time.sleep(60)"
ENDS = READS_ONE_LINE + "sys.stdin.read(1); os.close(1); time.sleep(.1); os._exit(71)"


@patch.object(studio, "WINDOWS", True)
class WorkerTests(unittest.TestCase):
    def setUp(self):
        folder = WorkerFolder()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "Bühne 音楽"

    def studio(self, **plan):
        value = ready_studio(self.root, **plan)
        self.clock = Clock()
        for worker in (value.worker, value.ears):
            worker.clock, worker.quiet_since = self.clock, self.clock.now
        self.addCleanup(value.close)
        late = threading.Timer(60, value.close)  # So a wait without end is a failure and not a test that never ends.
        late.daemon = True
        late.start()
        self.addCleanup(late.cancel)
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
        self.assertEqual(list(dict.fromkeys(p for p, n in seen)), ["finding", "downloading", "beat", "bars", "chords"])
        self.assertEqual([p for p, n in seen if n == 100], ["downloading", "beat", "chords"])
        self.assertEqual(value.worker.starts, 1)

    def test_each_process_is_told_its_part_and_leaves_two_cores_to_live(self):
        value = self.studio()
        for cap, threads in ((1, 1), (2, 2), (14, 4)):
            with patch.object(studio, "thread_cap", return_value=cap):
                value.ears.ask("search", text="one")
            self.assertEqual(log(value)[-2], ["hello", "cpu", "hear", threads])
            value.ears.kill()
        value.worker.ask("search", text="one")
        self.assertEqual(log(value)[-2][2], "get")

    def test_what_an_earlier_process_left_is_gone_and_the_other_one_keeps_its_files(self):
        value = self.studio()
        left, others = value.base / "scratch-hear" / "left.wav", value.base / "scratch" / "loading.webm"
        for file in (left, others):
            file.parent.mkdir(parents=True)
            file.write_bytes(b"x")
        value.ears.ask("search", text="one")
        self.assertEqual((left.exists(), others.exists()), (False, True))

    def test_only_the_first_start_may_take_so_long(self):
        """Windows looks through new files when they are started for the first time."""
        value = self.studio(start=1)
        self.clock.run(40, 10)
        self.assertTrue(value.worker.ask("search", text="one"))
        value.worker.kill()
        behave(value, start=60)
        began = self.clock.now
        self.clock.run(1000, 10)
        with self.assertRaises(Gone):
            value.worker.ask("search", text="two")
        self.assertLessEqual(self.clock.now - began, 40)

    def test_nonsense_from_the_process_does_no_harm(self):
        value, seen = self.studio(steps=1, nonsense=[
            "Warning: something that a library prints", "[1, 2]", "null", "{}", '{"id": 0, "ok": "of another question"}',
            '{"id": ID, "phase": ["beat"]}', '{"id": ID, "phase": "dancing", "percent": 50}',
            '{"id": ID, "phase": "beat", "percent": "half"}', '{"id": ID, "phase": "beat", "percent": NaN}',
            '{"id": ID, "phase": "beat", "percent": -1}', '{"id": ID, "phase": "beat", "percent": 101}']), []
        self.assertTrue(self.prepare(value, progress=lambda phase, percent: seen.append((phase, percent)))["chart"])
        self.assertEqual(seen, [("beat", None)] * 4 + [
            ("finding", None), ("finding", None), ("downloading", None), ("downloading", 100), ("beat", None), ("beat", 100),
            ("bars", None), ("bars", None), ("chords", None), ("chords", 100)])

    def test_cancel_ends_within_two_seconds_whatever_the_process_does(self):
        for deaf in (False, True):
            value, stop = self.studio(stay=["*", "beat"], deaf=deaf), threading.Event()  # It never ends by itself.

            def progress(phase, percent):
                if not stop.is_set():
                    stop.set()
                    self.clock.run(1000 if deaf else 0, .25)

            with self.assertRaises(Stopped):
                self.prepare(value, stop=stop, progress=progress)
            self.assertLess(self.clock.now - 1000, 3)
            self.assertEqual(value.worker.alive(), not deaf)
            value.close()

    def test_an_answer_that_comes_after_stop_counts_no_more(self):
        value, stop = self.studio(steps=1, deaf=True), threading.Event()
        with self.assertRaises(Stopped):
            self.prepare(value, stop=stop, progress=lambda phase, percent: percent == 100 and phase == "chords" and stop.set())
        self.assertTrue(value.worker.alive())

    def test_a_crash_and_silence_are_noticed_and_the_next_question_gets_a_new_process(self):
        for trouble in (dict(die=[SOURCE, "beat"]), dict(hang="beat")):
            value = self.studio(**trouble)

            def progress(phase, percent):
                if phase == "beat" and "hang" in trouble:
                    self.clock.run(1000)

            with self.subTest(trouble), self.assertRaises(Gone):
                self.prepare(value, progress=progress)
            self.assertFalse(value.worker.alive())
            self.clock.run(0)
            behave(value)
            self.assertTrue(self.prepare(value)["chart"])
            self.assertEqual(value.worker.starts, 2)
            value.close()

    def test_a_card_hangs_sooner_than_the_processor(self):
        """The processor may work for minutes on one piece of a song, a card that says nothing for a minute never answers."""
        waited = {}
        for provider in ("cpu", "dml"):
            value = self.studio(hang="separating")
            with patch.object(value.worker, "_processor", return_value=provider), self.assertRaises(Gone):
                self.prepare(value, want=dict(WANT, mute=["bass"]),
                             progress=lambda phase, percent: phase == "separating" and not self.clock.left and self.clock.run(1000, 5))
            waited[provider] = self.clock.now - 1000
            value.close()
        self.assertTrue(60 < waited["dml"] <= 75 and 180 < waited["cpu"] <= 195, waited)

    def test_a_process_that_hung_while_nobody_asked_is_replaced(self):
        value = self.studio()
        value.worker.ask("search", text="one")
        behave(value, hang="ping")
        self.clock.now += 61
        self.clock.run(10)  # Enough for the ping, and the new process still has its time.
        self.assertTrue(value.worker.ask("search", text="two"))
        self.assertEqual(value.worker.starts, 2)

    def test_an_add_on_with_another_protocol_is_too_old(self):
        value = self.studio(protocol=1)
        stand_in = value.command
        for command in (stand_in, lambda tools: [sys.executable, "-c", HANGS.replace('{"protocol": 3}', "True")]):
            value.command = command
            with self.assertRaises(Trouble) as caught:
                value.worker.ask("search", text="one")
            self.assertEqual(caught.exception.code, "old")
            self.assertFalse(value.worker.alive())

    def test_a_process_that_works_is_neither_asked_whether_it_lives_nor_started_again(self):
        value = self.studio(hang="ping")
        self.clock.now += 100
        value.worker.start()
        for _ in range(2):
            value.worker.ask("search", text="one")
            self.clock.run(10)  # A ping without an answer would end it.
        value.worker.start()
        self.assertEqual(value.worker.starts, 1)

    def test_full_memory_ends_the_work_whatever_it_is(self):
        value = self.studio()
        for phase, mute in (("beat", []), ("separating", ["bass"])):
            with self.subTest(phase), self.assertRaises(Trouble) as caught:
                self.prepare(value, want=dict(WANT, mute=mute), progress=lambda now, percent: now == phase and value.worker.unload())
            self.assertEqual((caught.exception.code, value.worker.alive()), ("memory", False))
        value.worker.unload()  # Nothing is in work, so nothing ends, and the next question neither.
        self.assertTrue(self.prepare(value)["chart"])

    def test_a_separation_stands_still_while_live_plays_and_goes_on_afterwards(self):
        """As long as Live needs it. Such a rest is no sign of a process that hangs."""
        value, told = self.studio(step=.02, steps=5), []

        def progress(phase, percent):
            if phase == "separating" and not told:
                value.worker.pace("gentle")

        def held(now):
            told.append(now)
            if now:
                self.clock.run(3600, 600)
                threading.Thread(target=play_on).start()

        def play_on():
            while self.clock.left > 0 and value.worker.alive():
                time.sleep(.01)
            value.worker.pace("full")

        self.assertTrue(self.prepare(value, want=dict(WANT, mute=["bass"]), progress=progress, held=held))
        self.assertEqual(told, [True, False])
        self.assertEqual([row for row in log(value) if row[0] == "pace"], [["pace", "gentle"], ["pace", "full"]])

    def test_while_live_plays_everything_but_the_separation_goes_on(self):
        value, told, seen = self.studio(step=.02), [], []

        def progress(phase, percent):
            if not seen:
                value.worker.pace("gentle")
            elif len(seen) == 3:
                self.clock.now += 10  # Longer than a process has for making room.
            seen.append(phase)

        self.assertTrue(self.prepare(value, progress=progress, held=told.append)["chart"])
        self.assertEqual(told, [])

    def test_a_search_is_answered_while_live_records(self):
        value = self.studio(search=1)
        value.worker.pace("hold")
        value.worker.start()
        self.clock.run(10)
        self.assertTrue(value.worker.ask("search", text="one"))

    def test_a_process_that_does_not_make_room_in_time_is_ended(self):
        value = self.studio(step=.05, steps=100, deaf=True)

        def progress(phase, percent):
            value.worker.pace("hold")
            self.clock.run(1000, .25)

        with self.assertRaises(Held):
            self.prepare(value, progress=progress)
        self.assertFalse(value.worker.alive())
        self.assertLess(self.clock.now - 1000, 4)

    def test_a_process_that_reads_nothing_can_be_stopped_too(self):
        """The pipe to it holds a few thousand bytes. The chart of a long song has more."""
        value, stop = self.studio(), threading.Event()
        value.command = lambda tools: [sys.executable, "-c", HANGS]
        value.worker.start()
        stop.set()
        self.clock.run(1000, .125)
        with self.assertRaises(Stopped):
            value.worker.ask("refine", stop=stop, chart="x" * 1_000_000)
        self.assertLess(self.clock.now - 1000, 3)

    def test_both_processes_hear_of_the_pace_and_end_with_third_hand(self):
        value = self.studio()
        value.pace("gentle")
        for worker in (value.worker, value.ears):
            worker.ask("search", text="one")
        self.assertEqual([row for row in log(value) if row[0] == "pace"], [["pace", "gentle"]] * 2)
        value.close()
        self.assertFalse(value.worker.alive() or value.ears.alive())

    def test_after_the_end_of_stagerig_nothing_starts_again(self):
        value = self.studio(step=.05, steps=100)
        with self.assertRaises(Stopped):
            self.prepare(value, progress=lambda phase, percent: threading.Thread(target=value.close).start())
        with self.assertRaises(Stopped):
            value.worker.ask("search", text="one")
        self.assertEqual(value.worker.starts, 1)

    def test_a_process_that_was_just_starting_ends_with_third_hand_too(self):
        value, started, real = self.studio(), [], subprocess.Popen

        def start(*args, **more):
            started.append(real(*args, **more))
            value.close()  # From another thread, at the worst moment.
            return started[0]

        with patch.object(studio.subprocess, "Popen", start), self.assertRaises(Stopped):
            value.worker.ask("search", text="one")
        self.assertIsNotNone(started[0].poll())

    def test_the_log_says_which_process_was_lost_and_why(self):
        """The player only reads that something stopped."""
        value, told = self.studio(die=[SOURCE, "beat"]), []
        value.hardware = SimpleNamespace(look=dict, log=lambda event, **more: told.append((event, more)))
        with self.assertRaises(Gone):
            self.prepare(value)
        behave(value, hang="bars")
        with self.assertRaises(Gone):
            self.prepare(value, progress=lambda phase, percent: phase == "bars" and self.clock.run(1000, 10))
        value.command = lambda tools: [str(self.root / "missing.exe")]
        with self.assertRaises(Gone):
            value.ears.ask("search", text="one")
        self.assertEqual([(event, more["level"], more["role"], more["phase"]) for event, more in told],
                         [("song-process-lost", "warn", "get", "beat"), ("song-process-lost", "warn", "get", "bars"),
                          ("song-process-lost", "warn", "hear", "start")])
        self.assertEqual((told[0][1]["reason"], told[0][1]["code"], told[1][1]["reason"]), ("ended", 71, "silent"))
        self.assertIn("missing.exe" if os.name != "nt" else "WinError 2", told[2][1]["reason"])

    def test_what_the_process_says_about_a_failure_gets_into_the_log(self):
        """The code alone would only say that something failed. Not more than a line of it, whatever the process says."""
        value, told = self.studio(nonsense=[
            '{"id": ID, "note": ["odd"]}', '{"id": ID, "note": "in_parts: HTTPError 403, request.py line 639%s"}' % (" " * 200),
            '{"id": ID, "error": "failed", "why": "KeyError, song_chords.py line 5%s"}' % (" " * 200)]), []
        value.hardware = SimpleNamespace(look=dict, log=lambda event, **more: told.append((event, more)))
        with self.assertRaises(Trouble) as caught:
            value.worker.ask("search", text="one")
        self.assertEqual(caught.exception.code, "failed")
        self.assertEqual(told, [
            ("song-process-note", dict(role="get", op="search", note="in_parts: HTTPError 403, request.py line 639".ljust(200))),
            ("song-question-failed", dict(level="warn", role="get", op="search", phase="search", code="failed",
                                          reason="KeyError, song_chords.py line 5".ljust(200)))])

    def test_a_question_that_nobody_cancelled_has_failed_whatever_the_process_calls_it(self):
        value = self.studio(nonsense=['{"id": ID, "error": "cancelled"}'])
        with self.assertRaises(Trouble):
            value.worker.ask("search", text="one")

    def test_an_end_that_somebody_wanted_leaves_no_line_in_the_log(self):
        value, stop, told = self.studio(step=.05, steps=100), threading.Event(), []
        value.hardware = SimpleNamespace(look=dict, log=lambda event, **more: told.append((event, more)))
        with self.assertRaises(Stopped):
            self.prepare(value, stop=stop, progress=lambda phase, percent: stop.set())
        with self.assertRaises(Stopped):
            self.prepare(value, progress=lambda phase, percent: threading.Thread(target=value.close).start())
        self.assertEqual(told, [])

    def test_an_ended_process_is_gone_when_kill_returns(self):
        value = self.studio()
        value.worker.start()
        proc = value.worker.proc
        value.worker.kill()
        self.assertIsNotNone(proc.returncode)

    def test_an_ended_process_leaves_neither_a_thread_nor_an_open_line(self):
        """Third Hand may run for days, and one that heard a song ends after each quiet time."""
        value = self.studio()
        before = set(threading.enumerate())
        value.worker.start()
        proc, threads = value.worker.proc, set(threading.enumerate()) - before
        value.worker.kill()
        for thread in threads:
            thread.join(10)
        self.assertEqual(([thread.is_alive() for thread in threads], proc.stdin.closed, proc.stdout.closed),
                         ([False, False], True, True))

    def test_a_process_that_ends_in_the_middle_of_a_question_leaves_only_its_code(self):
        """The rest of the question goes into a broken pipe, and the pipe breaks a moment before the code is known."""
        value, told, odd = self.studio(), [], []
        value.hardware = SimpleNamespace(look=dict, log=lambda event, **more: told.append(more["code"]))
        value.command = lambda tools: [sys.executable, "-c", ENDS]
        before = set(threading.enumerate())
        value.worker.start()
        proc, threads = value.worker.proc, set(threading.enumerate()) - before
        with patch.object(threading, "excepthook", odd.append):
            with self.assertRaises(Gone):
                value.worker.ask("refine", chart="x" * 1_000_000)
            for thread in threads:
                thread.join(10)
        self.assertEqual((told, odd, proc.stdin.closed), ([71], [], True))

    def test_a_process_that_is_still_ending_does_not_silence_the_next_one(self):
        """An install ends the one that hears songs from another thread. A song may be asked for at that very moment."""
        value = self.studio()
        worker = value.worker
        worker.start()
        wait = worker.proc.wait

        def meanwhile(seconds):
            worker.start()
            return wait(seconds)

        worker.proc.wait = meanwhile
        worker.kill()
        self.assertTrue(worker.ask("ping"))
        self.assertEqual(worker.starts, 2)


class CheckTests(unittest.TestCase):
    """The programs of a new add-on are tried before anything is replaced. Here Python stands in for them."""

    def setUp(self):
        folder = WorkerFolder()
        self.addCleanup(folder.cleanup)
        self.studio, self.stop, self.told = Studio(folder.name, folder.name), threading.Event(), []
        self.studio.hardware = SimpleNamespace(look=dict, log=lambda event, **more: self.told.append((event, more)))
        self.started, real = [], subprocess.Popen

        def start(*args, **more):
            self.started.append(real(*args, **more))
            return self.started[-1]

        patcher = patch.object(studio.subprocess, "Popen", start)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_(self, *args):
        self.studio._run([Path(sys.executable), *args], self.stop)

    def test_a_program_that_works_says_nothing(self):
        self.run_("-c", "pass")
        self.assertEqual(self.told, [])

    def test_a_program_that_fails_or_that_windows_refuses_ends_the_install_and_stands_in_the_log(self):
        with self.assertRaises(Trouble) as caught:
            self.run_("-c", "import a_package_that_is_missing")
        self.assertEqual(caught.exception.code, "start")
        with self.assertRaises(Trouble) as caught:
            self.studio._run([Path(sys.executable).with_name("missing.exe"), "-version"], self.stop)
        self.assertEqual(caught.exception.code, "start")
        self.assertEqual([(event, more["level"], more["what"]) for event, more in self.told], [
            ("studio-check-failed", "warn", Path(sys.executable).name + " -c import a_package_that_is_missing"),
            ("studio-check-failed", "warn", "missing.exe -version")])
        self.assertEqual(self.told[0][1]["reason"], "It ended with 1")

    def test_stop_ends_a_program_that_is_tried(self):
        threading.Timer(.2, self.stop.set).start()
        with self.assertRaises(Stopped):
            self.run_("-c", "import time; time.sleep(60)")
        self.assertIsNotNone(self.started[0].returncode)
        self.assertEqual(self.told, [])

    def test_a_program_that_hangs_is_ended_after_90_seconds(self):
        real = time.monotonic
        with patch.object(studio.time, "monotonic", lambda: 200 * real()), self.assertRaises(Trouble):
            self.run_("-c", "import time; time.sleep(60)")
        self.assertIsNotNone(self.started[0].returncode)
        self.assertEqual(self.told[0][1]["reason"], "It gave no answer in 90 seconds")

    def test_a_process_that_its_driver_never_lets_go_holds_up_nobody(self):
        """Windows can't end a process while a driver of the graphics card hangs in it."""
        class Stuck:
            pid, returncode, _handle = 1, None, 0
            poll = kill = lambda self: None

            def wait(self, timeout=None):
                if timeout is None:
                    raise AssertionError("This would wait for ever.")
                raise subprocess.TimeoutExpired("python.exe", timeout)

        self.stop.set()
        with patch.object(studio.subprocess, "Popen", lambda *args, **more: Stuck()), patch.object(studio, "_group", lambda proc: None), \
                self.assertRaises(Stopped):
            self.run_("-c", "pass")

    @unittest.skipUnless(sys.platform == "win32", "only Windows has job objects")
    def test_what_hangs_ends_when_third_hand_is_killed(self):
        """Neither a program that is tried nor what it has started hears that nobody is there any more. Each holds a line to
        this test, which breaks when the process is gone."""
        line = "import socket, subprocess, sys, time\nline = socket.create_connection(('127.0.0.1', int(sys.argv[1])))\n"
        first = line + "line.recv(1)\nsubprocess.Popen([sys.executable, '-c', sys.argv[2], sys.argv[1]])\ntime.sleep(600)\n"
        host = ("import sys, threading\nfrom pathlib import Path\nimport studio\ngroup = studio._group\n"
                "studio._group = lambda proc: (group(proc), print('grouped', flush=True))[0]\n"
                "studio.Studio(sys.argv[1], sys.argv[1])._run([Path(sys.executable), '-c', *sys.argv[2:]], threading.Event())\n")
        with socket.create_server(("127.0.0.1", 0)) as server:
            server.settimeout(60)
            proc = subprocess.Popen([sys.executable, "-c", host, self.studio.base.parent, first, str(server.getsockname()[1]),
                                     line + "time.sleep(600)\n"], stdout=subprocess.PIPE,
                                    env=dict(os.environ, PYTHONPATH=str(FAKE.parents[1])))
            self.addCleanup(proc.wait, 5)
            self.addCleanup(proc.kill)
            with proc.stdout:
                self.assertEqual(proc.stdout.readline().strip(), b"grouped")
            lines = [server.accept()[0]]
            lines[0].sendall(b"x")
            lines.append(server.accept()[0])
            proc.kill()
            for line in lines:
                with line, suppress(ConnectionResetError):
                    line.settimeout(20)
                    self.assertEqual(line.recv(1), b"")


# Stands in for scripts/studio_audio.py: `plan.json` says what each card does.
CARD = """
import json, os, pathlib, sys, time
words = sys.argv[1:]
plan = json.loads(pathlib.Path(__file__).with_name("plan.json").read_text())
with open(pathlib.Path(__file__).with_name("log.txt"), "a") as log:
    log.write(" ".join(words[:2]) + "\\n")
what = plan.get(words[1] if words[0] == "probe" else "cards")
if what == "crash":
    os._exit(71)
if what == "hang":
    time.sleep(60)
print("EP Error: something that ONNX Runtime says")
print("RESULT " + json.dumps({"cards": what or []} if words[0] == "cards" else what if type(what) is dict else {"seconds": what}))
"""
NVIDIA, INTEL = "nvtensorrtrtxexecutionprovider", "openvinoexecutionprovider"


class ProcessorTests(unittest.TestCase):
    """What separates instruments, on PCs of all kinds."""

    def setUp(self):
        folder = WorkerFolder()
        self.addCleanup(folder.cleanup)
        self.scripts = Path(folder.name) / "scripts"
        self.scripts.mkdir()
        (self.scripts / "studio_audio.py").write_text(CARD, encoding="utf-8")
        self.studio = ready_studio(Path(folder.name) / "Bühne 音楽")
        self.addCleanup(self.studio.close)
        self.tools, self.stop, self.told = self.studio.tools, threading.Event(), []
        self.pc = {"windows": 26200, "gpus": [{"name": "GeForce RTX 3060", "driver": "32.0.15.6000"}]}
        self.studio.hardware = SimpleNamespace(look=lambda: self.pc, log=lambda event, **more: self.told.append((event, more)))
        run = Studio._run

        def start(studio, args, stop, out):
            return run(studio, [Path(sys.executable), *args[1:]], stop, out)

        for patcher in (patch.dict(os.environ), patch.object(studio, "SCRIPTS", self.scripts), patch.object(Studio, "_run", start)):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("STAGERIG_FORCE_CPU", None)

    def pack(self, value):
        (self.tools / "installed").write_text(json.dumps(dict(pack=value)), encoding="utf-8")

    def try_card(self, again=False, **plan):
        """(what was chosen, what was asked for it)"""
        (self.scripts / "plan.json").write_text(json.dumps(dict({"cpu": 100.0}, **plan)), encoding="utf-8")
        log = self.scripts / "log.txt"
        log.unlink(missing_ok=True)
        now = self.studio.try_card(self.stop, again)
        self.assertFalse((self.studio.base / "scratch-test").exists())
        return now["provider"], log.read_text(encoding="utf-8").split("\n")[:-1] if log.exists() else []

    def test_the_first_card_that_is_right_and_faster_wins(self):
        self.assertEqual(self.try_card(cards=[INTEL, NVIDIA], dml=9.0, **{NVIDIA: 5.0, INTEL: 7.0}),
                         (NVIDIA, ["probe cpu", "cards", "probe " + NVIDIA]))
        self.assertEqual(self.told[-1][0], "ml-ep-selected")
        self.assertEqual(self.try_card(cards=[INTEL]), (NVIDIA, []))  # The verdict stays.
        # What the maker of the card wrote fails, so DirectML gets its turn.
        self.assertEqual(self.try_card(True, cards=[NVIDIA], dml=9.0, **{NVIDIA: {"error": "RuntimeError: no driver"}}),
                         ("dml", ["probe cpu", "cards", "probe " + NVIDIA, "probe dml"]))
        self.assertEqual(self.told[-1][1]["refused"], {NVIDIA: "RuntimeError: no driver"})
        # Before Windows 11 24H2 there is only DirectML, and before Windows 10 2004 nothing that ONNX Runtime can use.
        self.pc = dict(self.pc, windows=19045)
        self.assertEqual(self.try_card(cards=[NVIDIA], dml=9.0, **{NVIDIA: 5.0}), ("dml", ["probe cpu", "probe dml"]))
        self.pc = dict(self.pc, windows=18363)
        self.assertEqual(self.try_card(dml=9.0), ("cpu", ["probe cpu"]))

    def test_a_crash_wrong_sound_a_slow_card_and_a_hanging_driver_mean_the_processor(self):
        self.pc["windows"] = 19045
        for what, words in (("crash", "failed"), ({"error": "ArithmeticError: The sound is wrong"}, "failed"), (130.0, "faster")):
            with self.subTest(what):
                self.assertEqual(self.try_card(True, dml=what), ("cpu", ["probe cpu", "probe dml"]))
                self.assertIn(words, self.studio.processor()["reason"])
                self.assertEqual((self.told[-1][0], self.told[-1][1]["provider"]), ("ml-ep-fallback", "cpu"))
                self.assertEqual(self.try_card(dml=1.0), ("cpu", []))  # The result stays.
        real = time.monotonic
        with patch.object(studio.time, "monotonic", lambda: 60 * real()):  # So its 90 seconds pass in a moment.
            self.assertEqual(self.try_card(True, dml="hang")[0], "cpu")

    def test_a_pc_without_a_card_starts_nothing(self):
        self.pc["gpus"] = []
        self.assertEqual(self.try_card(dml=1.0), ("cpu", []))
        self.assertTrue(self.studio.processor()["tested"])
        self.assertEqual(self.told, [("ml-ep-fallback", {"provider": "cpu", "reason": "This PC has no graphics card for it"})])

    def test_little_free_memory_decides_nothing(self):
        self.assertEqual(self.try_card(cpu={"error": "memory"}, dml=1.0), ("cpu", ["probe cpu"]))
        self.assertFalse(self.studio.processor()["tested"])
        self.pc["windows"] = 19045
        self.assertEqual(self.try_card(dml=1.0)[0], "dml")

    def test_a_card_is_tested_again_when_something_changed(self):
        self.pc["windows"] = 19045
        self.assertEqual(self.try_card(dml=9.0)[0], "dml")
        self.studio.distrust("It stopped during a separation")
        self.assertEqual((self.studio.processor()["provider"], self.told[-1][0]), ("cpu", "ml-ep-fallback"))
        self.assertEqual(self.try_card(dml=9.0), ("cpu", []))
        self.assertEqual(self.try_card(True, dml=9.0)[0], "dml")  # The player asked for it.
        for change in (lambda: self.pc.update(gpus=[dict(self.pc["gpus"][0], driver="32.0.16.0000")]),
                       lambda: self.pc.update(windows=19046), lambda: self.pack("b" * 12)):
            change()
            self.assertFalse(self.studio.processor()["tested"])
            self.assertEqual(self.try_card(dml=9.0), ("dml", ["probe cpu", "probe dml"]))

    def test_only_the_process_that_listens_starts_again_with_another_processor(self):
        for worker in (self.studio.worker, self.studio.ears):
            worker.ask("search", text="one")
        self.pc["windows"] = 19045
        self.try_card(dml=9.0)
        for worker in (self.studio.worker, self.studio.ears):
            worker.ask("search", text="two")
        self.assertEqual((self.studio.worker.starts, self.studio.ears.starts), (1, 2))
        self.assertEqual((self.studio.worker.provider, self.studio.ears.provider), ("cpu", "dml"))

    def test_the_forced_processor_writes_nothing_and_tests_nothing(self):
        os.environ["STAGERIG_FORCE_CPU"] = "1"
        self.assertEqual(self.try_card(True, dml=1.0), ("cpu", []))
        self.assertTrue(self.studio.processor()["forced"])
        self.assertFalse((self.tools / "device_cap.json").exists())

    def test_a_damaged_note_counts_as_not_tested(self):
        self.pack("a" * 12)
        for text in ("", "[]", '{"provider": "cuda", "pack": "aaaaaaaaaaaa"}', "\0" * 40):
            (self.tools / "device_cap.json").write_text(text, encoding="utf-8")
            self.assertFalse(device(self.tools)["tested"])

    def test_little_space_names_what_is_missing(self):
        with patch.object(studio_device, "free", return_value=210_000_000), self.assertRaises(Trouble) as caught:
            need(self.tools, 400_000_000)
        self.assertEqual((caught.exception.code, caught.exception.amount), ("space", 200))
        with patch.object(studio_device, "free", return_value=None):
            need(self.tools, 400_000_000)  # A drive that doesn't tell must not stop anybody.

    def test_a_folder_that_isnt_there_yet_has_the_room_of_its_drive(self):
        self.assertIsNotNone(studio_device.free(self.tools / "not" / "there"))
        with patch.object(studio_device.shutil, "disk_usage", side_effect=OSError(5, "Input/output error")):
            self.assertIsNone(studio_device.free(self.tools))

    def test_what_the_add_on_starts_keeps_to_its_own_folder_and_to_one_thread(self):
        scratch = self.tools / "scratch-hear"
        with patch.dict(os.environ, SETTING_OF_THIS_PC="kept"):
            env = studio_device.child_env(scratch)
        self.assertTrue(scratch.is_dir())
        self.assertEqual((env["TEMP"], env["TMP"], Path(env["DENO_DIR"]).parent), (str(scratch), str(scratch), scratch))
        self.assertEqual((env["YTDLP_NO_PLUGINS"], env["DENO_NO_UPDATE_CHECK"], env["DENO_NO_PROMPT"]), ("1", "1", "1"))
        self.assertEqual((env["OMP_NUM_THREADS"], env["OPENBLAS_NUM_THREADS"], env["SETTING_OF_THIS_PC"]), ("1", "1", "kept"))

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

    def test_what_live_leaves_free_decides_on_a_small_pc_too(self):
        """The process that hears a song takes 1,000 MB (measured with four minutes). With 4 GB in the PC that ends its work
        when Live has left 1,500, and below 1,000 it doesn't begin again."""
        for size, left, during, after in ((4096, 2000, False, False), (4096, 1500, True, False), (4096, 900, True, True),
                                          (16_000, 2600, False, False), (16_000, 2400, True, False)):
            tight = False
            for now, answer in ((left, False), (left - 1000, during), (left, after)):
                with self.subTest(size=size, left=left, now=now), \
                        patch.object(studio_device, "ram", return_value=(size, max(0, now))):
                    tight = studio_device.memory_tight(tight)
                    self.assertEqual(tight, answer)


if __name__ == "__main__":
    unittest.main()
