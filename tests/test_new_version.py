"""Bringing Third Hand up to date. GitHub is played by a server on this PC, Setup by a stand-in, and the clock is virtual."""

import hashlib
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import new_version
import self_update
import server
from new_version import ALONE, BUSY, CALM, CLOSED, DAY, HOUR, IDLE, PAGE, NewVersion, newest, order
from self_update import SETUP

sys.path.insert(1, str(Path(__file__).resolve().parent))
import test_pages  # noqa: E402

BETA, FINAL = "2.0.0 beta 4", "2.0.0"
NEW = {"on": True, "asked": 1_800_000_000.0, "latest": None, "tried": None}


def release(tag, prerelease=None, draft=False, setup=b"setup", **file):
    file = dict({"name": SETUP, "state": "uploaded", "size": len(setup),
                 "digest": "sha256:" + hashlib.sha256(setup).hexdigest()}, **file)
    return {"tag_name": tag, "prerelease": "-beta." in tag if prerelease is None else prerelease, "draft": draft,
            "assets": [{"name": "ThirdHand.exe"}, file]}


def tag(releases, own):
    found = newest(releases, own)
    return found and found["tag"]


def make(path, own=BETA, rest=lambda: ALONE, **more):
    return NewVersion(path, own, rest, **more)


class OrderTests(unittest.TestCase):
    def test_betas_come_before_their_final_and_numbers_count_as_numbers(self):
        tags = ["v1.0.0", "v2.0.0-beta.1", "v2.0.0-beta.9", "v2.0.0-beta.10", "v2.0.0", "v2.0.1-beta.1", "v2.0.1",
                "v2.0.10", "v2.1.0-beta.0", "v2.1.0", "v10.0.0"]
        self.assertEqual(sorted(reversed(tags), key=order), tags)

    def test_anything_else_is_no_version(self):
        for tag in (None, 2, ["v3.0.0"], "", "3.0.0", "v3", "v3.0", "v3.0.0.1", "v3.0.0-rc.1", "v3.0.0-beta", "v03.0.0",
                    "v3.0.0-beta.05", "v3.0.0\n", " v3.0.0", "v3.0.0/../../../evil", "v3.0.0?x", "v٣.0.0", "v99999.0.0"):
            self.assertEqual(order(tag), (), tag)

    def test_this_release_is_named_in_a_way_that_can_be_compared(self):
        """A release named in another way would hear about every version, older ones too."""
        self.assertTrue(order(self_update.tag_of(server.RELEASE)))
        self.assertIn(server.RELEASE, (server.VERSION, f"{server.VERSION} beta {server.RELEASE.split()[-1]}"))

    def test_a_final_version_hears_only_about_final_versions(self):
        out = [release("v2.1.0-beta.1"), release("v2.0.1"), release("v2.0.0"), release("v1.0.0")]
        self.assertEqual(tag(out, "v2.0.0"), "v2.0.1")
        self.assertEqual(tag(out[:1], "v2.0.0"), None)

    def test_a_beta_hears_about_betas_until_a_final_version_is_out(self):
        betas = [release("v2.0.0-beta.10"), release("v2.0.0-beta.9"), release("v2.0.0-beta.4"), release("v1.0.0")]
        self.assertEqual(tag(betas, "v2.0.0-beta.4"), "v2.0.0-beta.10")
        self.assertEqual(tag([release("v2.1.0-beta.1"), release("v2.0.0"), *betas], "v2.0.0-beta.4"), "v2.0.0")
        self.assertEqual(tag(betas, "v2.0.0-beta.10"), None)

    def test_a_draft_or_an_unmarked_state_is_not_out(self):
        for odd in (release("v3.0.0", draft=True), release("v3.0.0", prerelease=True), release("v3.0.0", draft=None),
                    {"tag_name": "v3.0.0"}, "v3.0.0", None, []):
            self.assertEqual(tag([odd], "v2.0.0-beta.4"), None, odd)

    def test_a_setup_counts_only_with_its_size_and_hash(self):
        sha = hashlib.sha256(b"setup").hexdigest()
        self.assertEqual(newest([release("v3.0.0")], "v2.0.0"), {"tag": "v3.0.0", "size": 5, "sha": sha})
        for odd in ({"name": "stagerig-setup.exe"}, {"state": "starter"}, {"size": 0}, {"size": "5"}, {"size": True},
                    {"size": new_version.MOST + 1}, {"digest": None}, {"digest": sha}, {"digest": "sha256:" + sha[1:]},
                    {"digest": "md5:" + sha}, {"digest": "sha256:" + sha.upper()}):
            self.assertEqual(newest([release("v3.0.0", **odd)], "v2.0.0"), {"tag": "v3.0.0", "size": 0, "sha": ""}, odd)
        for assets in (None, "x", [None, 5]):
            self.assertEqual(newest([dict(release("v3.0.0"), assets=assets)], "v2.0.0")["sha"], "")


class GitHub(http.server.BaseHTTPRequestHandler):
    status, body, headers_out, seen = 200, b"[]", (), []

    def do_GET(self):
        self.seen.append((self.path, dict(self.headers)))
        self.send_response(self.status)
        for name, value in self.headers_out:
            self.send_header(name, value)
        self.end_headers()
        try:
            self.wfile.write(self.body)
        except OSError:
            pass  # The other side had enough.

    def log_message(self, *args):
        pass


class NetCase(unittest.TestCase):
    def setUp(self):
        self.handler = type("Answer", (GitHub,), {"seen": []})
        http_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self.handler)
        threading.Thread(target=http_server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(http_server.server_close)
        self.addCleanup(http_server.shutdown)
        self.base = f"http://127.0.0.1:{http_server.server_port}/"
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name, "new-version.json")
        for target in (patch.object(new_version, "API", self.base), patch.dict(os.environ, no_proxy="*"),
                       patch.object(new_version, "RELEASES", self.base + "releases?per_page=30"),
                       patch.object(self_update, "FILES", self.base + "download/"),
                       patch.object(self_update, "STORE", self.base + "store/")):
            target.start()
            self.addCleanup(target.stop)


class AskTests(NetCase):
    def found(self):
        """What the window says after one look."""
        self.path.write_text(json.dumps(dict(NEW, asked=0)))
        versions = make(self.path)
        with patch.object(new_version.threading, "Thread") as thread:
            versions.tick()
        thread.call_args[1]["target"]()
        self.assertEqual(versions.work, "")
        return versions.page()["release"]

    def test_the_request_names_only_the_app(self):
        self.handler.body = json.dumps([release("v2.0.0-beta.5")]).encode()
        self.assertEqual(self.found(), "2.0.0 beta 5")
        (path, headers), = self.handler.seen
        self.assertEqual(path, "/releases?per_page=30")
        self.assertEqual(headers, {"Host": self.base.split("/")[2], "User-Agent": "ThirdHand", "Connection": "close",
                                   "Accept": "application/vnd.github+json", "Accept-Encoding": "identity"})

    def test_a_bad_answer_says_nothing(self):
        good = json.dumps([release("v3.0.0")])
        for status, body in ((403, good), (429, good), (404, good), (500, good), (204, ""), (200, ""), (200, "<html>"),
                             (200, good[:-3]), (200, "\xff"), (200, "null"), (200, '{"message": "no"}'), (200, "[1, null]"),
                             (200, "[NaN]"), (200, "[" * 100_000), (200, "9" * 10_000)):
            self.handler.status, self.handler.body = status, body.encode("latin-1")
            self.assertEqual(self.found(), "", (status, body[:20]))

    def test_a_huge_answer_is_given_up(self):
        good = json.dumps([release("v3.0.0")]).encode()
        self.handler.body = good + b" " * (new_version.LIMIT - len(good))
        self.assertEqual(self.found(), "3.0.0")
        self.handler.body += b" "
        self.assertEqual(self.found(), "")

    def test_a_trickle_is_given_up(self):
        self.handler.body = json.dumps([release("v3.0.0")]).encode()
        times = iter([0, new_version.PATIENCE + 1])
        with self.assertRaises(ValueError):
            new_version.look(clock=lambda: next(times))

    def test_a_redirect_leads_only_to_the_same_place(self):
        self.handler.body = json.dumps([release("v3.0.0")]).encode()
        for target, followed in ((self.base + "repositories/1/releases", True),
                                 (self.base.replace("127.0.0.1", "localhost"), False), ("ftp://127.0.0.1/", False)):
            self.handler.seen.clear()
            self.handler.status, self.handler.headers_out = 302, (("Location", target),)
            self.assertEqual(self.found(), "")
            # This server always answers with a redirect, which urllib gives up after a few.
            self.assertEqual(len(self.handler.seen) > 1, followed, target)

    def test_no_network_and_a_timeout_say_nothing(self):
        for error in (OSError("no route"), TimeoutError()):
            with patch("socket.create_connection", side_effect=error):
                self.assertEqual(self.found(), "")

    def test_the_link_is_built_from_the_numbers(self):
        steer = dict(release("v2.0.0-beta.5"), html_url="https://evil.test/", url="https://evil.test/", name="<b>Pay</b>")
        self.handler.body = json.dumps([steer, release("v9.0.0/../../evil"), release("v9.0.0#")]).encode()
        self.assertEqual(self.found(), "2.0.0 beta 5")
        self.assertEqual(make(self.path).page(), {"on": True, "release": "2.0.0 beta 5", "file": "", "state": "manual",
                                                  "page": PAGE + "v2.0.0-beta.5"})
        self.assertNotIn("evil", self.path.read_text())


class DownloadTests(NetCase):
    """What is fetched for one release, and everything that can be wrong with it."""

    def setUp(self):
        super().setUp()
        self.setup = b"MZ" + bytes(200_000)
        self.release = newest([release("v2.1.0", setup=self.setup)], "v2.0.0")
        self.file = self.path.parent / SETUP
        self.handler.body = self.setup
        self.slept = []

    def get(self, go=lambda: True, **more):
        self_update.download(self.release, self.file, go, sleep=self.slept.append, **more)

    def test_it_asks_for_the_setup_of_that_release_and_takes_its_time(self):
        self.handler.headers_out = (("Content-Length", str(len(self.setup))),)
        self.get()
        self.assertEqual(self.file.read_bytes(), self.setup)
        (path, headers), = self.handler.seen
        self.assertEqual((path, headers["User-Agent"]), ("/download/v2.1.0/ThirdHand-Setup.exe", "ThirdHand"))
        self.assertAlmostEqual(sum(self.slept), len(self.setup) / self_update.PACE)

    def test_another_size_is_refused_before_a_byte_is_read(self):
        for length in (len(self.setup) + 1, len(self.setup) - 1, 10 ** 12, None):
            self.handler.headers_out = (("Content-Length", str(length)),) if length else ()
            with self.assertRaises(self_update.Refused):
                self.get()
            self.assertFalse(self.file.exists())

    def test_a_dropped_connection_something_playing_and_a_trickle_stop_it(self):
        self.handler.headers_out = (("Content-Length", str(len(self.setup))),)
        times = iter([0, 1, self_update.LONGEST + 1])
        with self.assertRaises(self_update.Stopped):
            self.get(lambda: False)
        with self.assertRaises(OSError):
            self.get(clock=lambda: next(times))
        self.handler.body = self.setup[:-1]
        with self.assertRaises(OSError):
            self.get()

    def test_only_githubs_own_places_are_followed(self):
        self.handler.status = 302
        for target, followed in ((self.base + "store/x", True), (self.base + "elsewhere", False),
                                 (self.base.replace("127.0.0.1", "localhost") + "store/x", False)):
            self.handler.seen.clear()
            self.handler.headers_out = (("Location", target),)
            with self.assertRaises(OSError):
                self.get()
            self.assertEqual(len(self.handler.seen) > 1, followed, target)

    def test_the_real_addresses_are_githubs_and_encrypted(self):
        text = Path(self_update.__file__).read_text(encoding="utf-8")
        self.assertIn('FILES = "https://github.com/brahimxallal/Third-Hand/releases/download/"', text)
        self.assertIn('STORE = "https://release-assets.githubusercontent.com/"', text)

    def test_only_the_very_file_that_github_lists_is_trusted(self):
        self.file.write_bytes(self.setup)
        with patch.object(self_update, "release_in", return_value="2.1.0") as inside:
            self.assertTrue(self_update.trusted(self.file, self.release))
            for wrong in ({"size": 5}, {"sha": "0" * 64}, {"tag": "v2.1.1"}, {"tag": "v2.1.0-beta.1"}):
                self.assertFalse(self_update.trusted(self.file, dict(self.release, **wrong)), wrong)
            self.file.write_bytes(self.setup[:-1] + b"x")
            self.assertFalse(self_update.trusted(self.file, self.release))
            self.file.unlink()
            self.assertFalse(self_update.trusted(self.file, self.release))
            self.file.write_bytes(self.setup)
            for name in ("", "2.0.0", "2.1.0 beta 3"):
                inside.return_value = name
                self.assertFalse(self_update.trusted(self.file, self.release), name)

    @unittest.skipIf(sys.platform == "win32", "The Windows build runs a real Setup.")
    def test_no_other_system_trusts_or_runs_anything(self):
        self.file.write_bytes(self.setup)
        self.assertFalse(self_update.trusted(self.file, self.release))

    def test_setup_runs_silently_and_not_as_a_part_of_this_stagerig(self):
        with patch.object(self_update.subprocess, "Popen") as popen:
            self_update.run("C:/x/ThirdHand-Setup.exe", "reopen", "C:/x/update.log")
        (command,), options = popen.call_args
        self.assertEqual(command, ["C:/x/ThirdHand-Setup.exe", "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                                   "/UPDATE=reopen", "/LOG=C:/x/update.log"])
        self.assertEqual(options["env"]["PYINSTALLER_RESET_ENVIRONMENT"], "1")


class Case(unittest.TestCase):
    """An installed copy whose files, Setup and threads are stand-ins. Threads run when a test says so."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name, "new-version.json")
        self.now, self.asked, self.out = NEW["asked"], 0, [release("v2.0.0-beta.5")]
        self.rest, self.threads, self.sent, self.runs, self.code = ALONE, [], b"setup", [], 1
        self.downloads, self.file, self.good, self.during = 0, SETUP, True, lambda: None
        for name, stand_in in (("download", self.download), ("trusted", self.trusted), ("run", self.run_setup),
                               ("download_name", lambda: self.file), ("stop", Mock())):
            patcher = patch.object(new_version, name, stand_in)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(new_version.threading, "Thread",
                               lambda target, **kw: Mock(start=lambda: self.threads.append(target)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def answer(self):
        self.asked += 1
        if isinstance(self.out, Exception):
            raise self.out
        return self.out

    def download(self, release, path, go):
        self.downloads += 1
        self.during()
        if isinstance(self.sent, Exception):
            raise self.sent
        if not go():
            raise self_update.Stopped
        path.write_bytes(self.sent)

    def trusted(self, path, release):
        return self.good and path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == release["sha"]

    def run_setup(self, setup, after, log):
        self.runs.append((setup.name, after, json.loads(self.path.read_text())["tried"]["times"]))
        self.during()
        if isinstance(self.code, OSError):
            raise self.code
        return Mock(wait=Mock(side_effect=self.code) if isinstance(self.code, Exception) else Mock(return_value=self.code))

    def start(self, own=BETA, **saved):
        if saved:
            self.path.write_text(json.dumps(dict(NEW, **saved)))
        return make(self.path, own, lambda: self.rest, look=self.answer, clock=lambda: self.now)

    def ticks(self, versions, seconds=1):
        """The heartbeat for a while, with everything it starts."""
        for _ in range(seconds):
            self.now += 1
            versions.tick()
            while self.threads:
                self.threads.pop()()
        return versions.page()["state"]

    def later(self, versions, seconds):
        """A PC that ran all the time, without the thousands of ticks."""
        self.now += seconds
        versions.seen = self.now
        return self.ticks(versions)

    def ready(self, **more):
        versions = self.start(asked=0, **more)
        self.assertEqual(self.ticks(versions, 2), "ready")
        return versions


class LookTests(Case):
    def setUp(self):
        super().setUp()
        self.file = "ThirdHand.exe"

    def test_the_first_day_only_says_what_will_happen(self):
        versions = self.start()
        for _ in range(10):  # Without its window nobody was told, so nothing starts.
            self.now += DAY
            versions.tick()
        self.assertEqual((self.threads, versions.page()["on"]), ([], True))
        self.later(versions, DAY - 10)
        self.assertEqual(self.asked, 0)
        versions = self.start()
        self.later(versions, 10)
        self.assertEqual((versions.page()["release"], self.asked), ("2.0.0 beta 5", 1))

    def test_starting_stagerig_asks_nothing(self):
        self.start(asked=0)
        self.assertEqual((self.threads, self.asked), ([], 0))

    def test_once_a_day_and_an_hour_later_without_an_answer(self):
        for self.out, pause in ([], DAY), (OSError("offline"), HOUR), (ValueError("broken"), HOUR):
            versions, before = self.start(asked=0), self.asked
            self.ticks(versions, 3)
            self.later(versions, pause - 10)
            self.assertEqual(self.asked, before + 1, self.out)
            self.later(self.start(), 10)
            self.assertEqual(self.asked, before + 2, self.out)

    def test_not_while_something_plays(self):
        versions = self.start(asked=0)
        self.rest = BUSY
        self.ticks(versions, 5)
        self.assertEqual(self.asked, 0)
        self.rest = IDLE
        self.ticks(versions)
        self.assertEqual(self.asked, 1)

    def test_one_piece_of_work_at_a_time(self):
        versions = self.start(asked=0)
        for _ in range(3):
            versions.tick()
            self.now += DAY
        self.assertEqual(len(self.threads), 1)

    def test_a_wrong_clock_does_not_silence_it(self):
        versions = self.start(asked=self.now + 1000 * DAY)
        self.ticks(versions)
        self.assertEqual(self.asked, 1)

    def test_known_news_shows_offline_and_goes_after_the_update(self):
        self.ticks(self.start(asked=0))
        self.assertEqual(self.start().page()["release"], "2.0.0 beta 5")
        for own in ("2.0.0 beta 5", FINAL):
            self.assertEqual(self.start(own).page()["release"], "")

    def test_a_release_that_was_withdrawn_is_forgotten(self):
        versions = self.start(asked=0)
        self.ticks(versions)
        self.out = []
        self.later(versions, DAY)
        self.assertEqual(versions.page()["release"], "")

    def test_a_portable_copy_only_tells(self):
        for self.file in ("ThirdHand.exe", ""):
            versions = self.start(asked=0)
            self.assertEqual(self.ticks(versions, CALM + 5), "manual")
            self.assertFalse(versions.now()["ok"])
            versions.leave()
        self.assertEqual((self.downloads, self.runs), (0, []))


class ChoiceTests(Case):
    def test_off_stays_off_and_on_looks_now(self):
        versions = self.ready()
        self.assertEqual(versions.turn(False), {"ok": True})
        self.assertEqual(versions.page(), {"on": False, "release": "", "page": "", "file": SETUP, "state": ""})
        self.later(versions, 100 * DAY)
        self.ticks(versions, CALM + 5)
        versions.leave()
        self.assertFalse(versions.now()["ok"])
        versions = self.start()
        self.ticks(versions, 5)
        self.assertEqual((self.asked, self.runs), (1, []))
        versions.turn(True)
        self.assertEqual((self.ticks(versions, 2), self.asked), ("ready", 2))

    def test_turning_it_off_stops_a_download_and_holds_setup_back(self):
        versions = self.start(asked=0)
        self.during = lambda: versions.turn(False)
        self.ticks(versions, 2)
        self.assertEqual((versions.ready, versions.setup.exists()), ("", False))
        self.during = lambda: None
        versions = self.ready()
        self.during = lambda: (versions.turn(False), self.assertFalse(versions.may_replace()))
        self.ticks(versions, CALM + 1)
        self.assertEqual(len(self.runs), 1)

    def test_damaged_notes_count_as_off(self):
        good = {"tag": "v2.0.0-beta.5", "size": 5, "sha": "a", "times": 1, "at": 1, "refused": False}
        for damage in ("", "{", "[]", "{}", '{"on": true, "asked": 1' + "0" * 400 + ', "latest": null, "tried": null}', " " * 20_000,
                       *(json.dumps(dict(NEW, **odd)) for odd in (
                           {"asked": "x"}, {"asked": None}, {"latest": "v3.0.0"}, {"latest": 5}, {"tried": [1]},
                           {"latest": dict(good, tag="v3.0.0/../evil")}, {"latest": dict(good, size="many")},
                           {"tried": dict(good, tag="")}, {"tried": dict(good, at="never")}, {"tried": {"tag": "v3.0.0"}}))):
            self.path.write_text(damage)
            versions = self.start()
            self.ticks(versions, 3)
            self.assertEqual((versions.page()["on"], versions.page()["page"], self.asked), (False, "", 0), damage[:80])

    def test_the_notes_of_the_version_that_only_told_keep_the_players_choice(self):
        for on in (True, False):
            self.path.write_text(json.dumps({"on": on, "asked": self.now, "latest": "v2.0.0-beta.5"}))
            versions = self.start()
            self.assertEqual((versions.page()["on"], versions.page()["page"]), (on, ""))
            self.assertEqual(self.later(versions, DAY), "waiting" if on else "")

    def test_a_folder_that_cannot_be_written_means_nothing_is_asked_or_installed(self):
        versions = self.ready()
        with patch.object(new_version, "atomic_write_json", side_effect=PermissionError()):
            self.ticks(versions, 2 * CALM)
            versions.asked = 0
            self.later(versions, 0)
            self.assertEqual((self.asked, self.runs), (1, []))
            self.assertIn("lasts until Third Hand closes", versions.turn(False)["error"])
            self.assertFalse(versions.page()["on"])

    def test_the_file_to_download_fits_how_stagerig_was_installed(self):
        patch.stopall()
        exe = self.path.parent / "ThirdHand.exe"
        self.assertEqual(new_version.download_name(), "")
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "executable", str(exe)):
            self.assertEqual(new_version.download_name(), "ThirdHand.exe")
            (self.path.parent / "unins000.exe").touch()
            self.assertEqual(new_version.download_name(), SETUP)


class DownloadPaceTests(Case):
    """When the Setup is fetched, and what follows when it isn't what it should be."""

    def test_also_beside_live_but_never_while_it_plays(self):
        versions = self.start(asked=0)
        self.rest = IDLE
        self.ticks(versions)
        self.rest = BUSY
        self.assertEqual((self.ticks(versions, 5), self.downloads), ("waiting", 0))
        self.rest = IDLE
        self.assertEqual((self.ticks(versions), self.downloads), ("ready", 1))
        self.assertEqual((self.ticks(versions, 5), self.downloads), ("ready", 1))

    def test_a_song_that_starts_stops_it_for_some_minutes(self):
        versions = self.start(asked=0)

        def play():
            self.rest = BUSY
            versions.tick()

        self.during = play
        self.assertEqual((self.ticks(versions, 2), versions.setup.exists()), ("waiting", False))
        self.rest, self.during = ALONE, lambda: None
        self.later(versions, CALM - 10)
        self.assertEqual(self.downloads, 1)
        self.assertEqual((self.later(versions, 10), self.downloads), ("ready", 2))

    def test_no_network_and_a_full_disk_are_silent_and_no_failed_try(self):
        for trouble in ("network", "disk"):
            versions = self.start(asked=0)
            self.sent = OSError("dropped") if trouble == "network" else b"setup"
            free = Mock(free=new_version.SPACE - (trouble == "disk"))
            with patch.object(new_version.shutil, "disk_usage", return_value=free):
                self.assertEqual(self.ticks(versions, 5), "waiting")
            self.assertIsNone(versions.tried)
            self.assertEqual(self.downloads, 1)
        self.later(versions, HOUR - 10)
        self.assertEqual(self.downloads, 1)
        self.assertEqual((self.later(versions, 10), self.downloads), ("ready", 2))

    def test_a_changed_download_is_thrown_away_and_gets_one_more_try_on_another_day(self):
        for self.sent, state in ((b"virus", "refused"), (self_update.Refused("size"), "refused")):
            self.downloads = 0
            versions = self.start(asked=0)
            self.assertEqual(self.ticks(versions, CALM + 5), state)
            self.assertEqual((self.downloads, self.runs, versions.setup.exists()), (1, [], False))
            versions = self.start()  # A restart changes nothing.
            self.assertEqual((self.ticks(versions, CALM), self.downloads), (state, 1))
            self.later(versions, DAY)
            self.ticks(versions, 5)
            self.assertEqual(self.downloads, 2)
            for _ in range(5):
                self.later(versions, DAY)
                self.assertEqual((self.ticks(versions, 5), self.downloads), (state, 2))
        # Another file for the same release is another matter.
        self.out, self.sent, self.rest = [release("v2.0.0-beta.5", setup=b"right")], b"right", IDLE
        self.later(versions, DAY)
        self.assertEqual(self.ticks(versions, 3), "ready")

    def test_a_download_that_a_virus_scanner_takes_away_is_a_failure(self):
        versions = self.start(asked=0)
        with patch.object(new_version, "trusted", side_effect=lambda path, release: path.unlink(missing_ok=True)):
            self.assertEqual(self.ticks(versions, 5), "failed")
        self.assertEqual(self.downloads, 1)

    def test_a_checked_download_is_not_fetched_again_after_a_restart(self):
        self.ready()
        self.assertEqual((self.ticks(self.start(), 2), self.downloads), ("ready", 1))

    def test_a_newer_release_replaces_the_one_that_waits(self):
        versions = self.ready()
        self.rest = IDLE
        self.out, self.sent = [release("v2.0.0", setup=b"final")], b"final"
        self.later(versions, DAY)
        self.assertEqual(self.ticks(versions, 2), "ready")
        self.assertEqual((versions.page()["release"], versions.setup.read_bytes()), ("2.0.0", b"final"))


class InstallTests(Case):
    def test_only_after_five_minutes_with_nobody_here(self):
        for other in (BUSY, IDLE, CLOSED):
            self.runs.clear()
            versions = self.ready(tried=None)
            self.rest = other
            self.ticks(versions, 2 * CALM)
            self.assertEqual(self.runs, [], other)
            self.rest = ALONE
            self.ticks(versions, CALM - 1)
            self.rest = other  # Somebody came back for a second.
            self.ticks(versions)
            self.rest = ALONE
            self.ticks(versions, CALM - 1)
            self.assertEqual(self.runs, [], other)
            self.ticks(versions, 2)
            self.assertEqual(self.runs, [(SETUP, "reopen", 1)], other)  # The try was noted before Setup ran.

    def test_sleep_is_no_quiet_time(self):
        versions = self.ready()
        self.now += DAY / 2
        self.ticks(versions, CALM - 1)
        self.assertEqual(self.runs, [])

    def test_a_setup_that_fails_is_run_twice_on_two_days_and_never_again(self):
        for self.code in (7, OSError("blocked"), subprocess.TimeoutExpired("setup", 1)):
            self.runs.clear()
            versions = self.ready(tried=None)
            self.assertEqual(self.ticks(versions, CALM + 5), "failed")
            self.assertEqual(self.ticks(self.start(), 2 * CALM), "failed")
            self.assertEqual(len(self.runs), 1)
            versions = self.start()
            for _ in range(5):
                self.later(versions, DAY)
                self.assertEqual(self.ticks(versions, CALM + 5), "failed")
            self.assertEqual([run[2] for run in self.runs], [1, 2], self.code)
        new_version.stop.assert_called()  # The one that hung was ended.

    def test_the_file_is_checked_again_right_before_it_runs(self):
        versions = self.ready()
        versions.setup.write_bytes(b"changed on the disk")
        self.assertEqual((self.ticks(versions, CALM + 5), self.runs), ("refused", []))
        self.assertEqual(self.ticks(versions), "refused")

    def test_setup_is_sent_back_when_somebody_returned(self):
        versions = self.ready()

        def back():
            for self.rest in (BUSY, IDLE, CLOSED):
                self.assertFalse(versions.may_replace())

        self.during = back
        self.assertEqual(self.ticks(versions, CALM + 1), "ready")
        self.assertIsNone(json.loads(self.path.read_text())["tried"])  # That was no failure.
        self.rest, self.during = ALONE, lambda: self.assertTrue(versions.may_replace())
        self.ticks(versions, CALM + 1)
        self.assertEqual(len(self.runs), 2)

    def test_a_setup_from_before_a_restart_is_sent_back_too(self):
        versions = self.ready()
        versions.leave()
        versions = self.start()
        self.assertFalse(versions.may_replace())
        self.assertIsNone(self.start().tried)

    def test_quit_hands_over_and_does_not_wait(self):
        versions = self.ready()
        self.code = AssertionError("It waited for Setup.")
        versions.leave()
        self.assertEqual(self.runs, [(SETUP, "quit", 1)])
        self.assertEqual(self.start().page()["state"], "failed")  # The old version is back, so it didn't work.
        self.start().leave()
        self.assertEqual(len(self.runs), 1)

    def test_quit_without_a_checked_download_starts_nothing(self):
        versions = self.start(asked=0)
        self.ticks(versions)
        versions.leave()
        self.assertEqual((self.runs, self.downloads), ([], 0))

    def test_the_players_own_choice_needs_live_closed_but_no_quiet(self):
        versions = self.start(asked=0)
        self.ticks(versions)
        self.assertIn("isn’t ready", versions.now()["error"])
        self.ticks(versions)
        for self.rest, words in ((BUSY, "busy"), (IDLE, "Close Ableton Live")):
            self.assertIn(words, versions.now()["error"])
        self.rest = CLOSED
        self.during = lambda: self.assertTrue(versions.may_replace())
        self.assertEqual((versions.now(), versions.page()["state"]), ({"ok": True}, "installing"))
        self.assertFalse(versions.now()["ok"])  # A second tap.
        self.ticks(versions)
        self.assertEqual(self.runs, [(SETUP, "reopen", 1)])

    def test_the_new_version_says_so_once_and_cleans_up(self):
        versions = self.ready()
        versions.leave()
        new = self.start("2.0.0 beta 5")
        self.assertEqual(new.page(), {"on": True, "release": "2.0.0 beta 5", "file": SETUP, "state": "updated",
                                      "page": PAGE + "v2.0.0-beta.5"})
        self.assertFalse(versions.setup.parent.exists())
        self.assertEqual(self.start("2.0.0 beta 5").page()["state"], "")


class ServerTests(test_pages.PageCase):
    def due(self, look):
        """The rig of a real Third Hand, a day after its window was first open."""
        path = Path(self.folder, "new-version.json")
        path.write_text(json.dumps(dict(NEW, asked=0)))
        self.rig.versions = make(path, look=look)

    def test_the_demo_never_looks_and_never_makes_room(self):
        self.assertIsNone(self.rig.versions)
        with patch.object(new_version, "look") as look, patch.object(server, "cached_endpoints", return_value=[]), \
                patch.object(server.threading, "Timer") as timer:
            self.rig._heartbeat(1)
            self.assertIsNone(self.answer("GET", "/api/network", who="pc")[1]["versions"])
            self.assertFalse(self.answer("POST", "/api/local/shutdown", {"update": True}, who="pc")[1]["ok"])
        look.assert_not_called()
        timer.assert_not_called()

    def test_nothing_waits_for_a_slow_answer(self):
        asked, go_on = threading.Event(), threading.Event()
        self.addCleanup(go_on.set)

        def slow():
            asked.set()
            go_on.wait(10)
            return []

        self.due(slow)
        with patch.object(server, "cached_endpoints", return_value=[]):
            self.rig._heartbeat(1)
            self.assertTrue(asked.wait(5))
            # The answer isn't there yet. A tap, the window, the choice and Quit work all the same.
            self.assertFalse(self.rig.versions.lock.locked())
            self.assertEqual(self.answer("GET", "/api/network", who="pc")[1]["versions"]["release"], "")
            self.assertEqual(self.answer("POST", "/api/perform", {"type": "configure", "ui": {}})[0], 200)
            with patch.object(server, "DEMO", False):
                self.assertEqual(self.answer("POST", "/api/local/versions-off", {}, who="pc"), (200, {"ok": True}))
            left = threading.Event()
            with patch.object(server.os, "_exit", lambda code: left.set()):
                self.assertEqual(self.answer("POST", "/api/local/shutdown", {"window": True}, who="pc"), (200, {"ok": True}))
                self.assertTrue(left.wait(5))
        self.assertEqual(self.rig.versions.work, "look")
        go_on.set()
        for thread in threading.enumerate():
            if thread.name == "new-version":
                thread.join(5)  # It still writes to the folder that is removed next.

    def test_how_much_stagerig_may_do_by_itself(self):
        rig = self.rig
        rig.songs = songs = Mock(thread=None, ask=None, run=None)
        songs.carrier.work = None
        songs.live.busy.return_value = False
        rig.connected, rig.is_playing, rig.performance.take, rig.touched = False, False, "idle", -60.0
        rig.sse_clients.clear()
        with patch.object(server.time, "monotonic", return_value=5.0), \
                patch.object(server.ableton_setup, "live_running", return_value=False) as live:
            self.assertEqual(rig.rest(), ALONE)
            rig.sse_clients.add(Mock(band=False))
            self.assertEqual(rig.rest(), CLOSED)
            rig.sse_clients.clear()
            live.return_value = True
            self.assertEqual(rig.rest(), IDLE)
            rig.connected, live.return_value = True, False
            self.assertEqual(rig.rest(), IDLE)
            for thing, name, value, idle in (
                    (rig, "is_playing", True, False), (rig.performance, "recording", True, False),
                    (rig.performance, "take", "review", "idle"), (rig.performance, "take", "countIn", "idle"),
                    (rig, "touched", -54.0, -60.0), (songs, "thread", Mock(), None), (songs, "ask", Mock(work="load"), None),
                    (songs, "run", Mock(ended=None), Mock(ended=5)), (songs.carrier, "work", {"state": "running"}, None),
                    (songs.live, "busy", Mock(return_value=True), Mock(return_value=False)), (rig, "songs", None, songs)):
                setattr(thing, name, value)
                self.assertEqual(rig.rest(), BUSY, (name, value))
                setattr(thing, name, idle)
                self.assertEqual(rig.rest(), IDLE, (name, idle))
            # Live went away in the middle of a song. Nothing sounds any more.
            rig.connected, rig.is_playing, rig.performance.take = False, True, "review"
            self.assertEqual(rig.rest(), ALONE)
            with patch.object(server, "HTTP_PORT", 9000):
                self.assertEqual(rig.rest(), IDLE)  # Setup wouldn't find it.

    def test_a_tap_counts_as_somebody_here(self):
        for method, path in (("POST", "/api/perform"), ("GET", "/api/state")):
            self.rig.touched = -60.0
            self.request(method, path, {"type": "configure", "ui": {}} if method == "POST" else None)
            self.assertGreater(self.rig.touched, 0, path)

    def test_who_may_end_stagerig_and_what_quit_starts(self):
        for body, may, live, ends, hands_over in (
                ({}, False, False, True, False), ({"update": True}, False, False, False, False),
                ({"update": True}, True, False, True, False), ({"window": True}, False, False, True, True),
                ({"window": True}, False, True, True, False)):
            self.rig.versions = versions = Mock(may_replace=Mock(return_value=may))
            order, timer, due = [], Mock(), threading.Event()
            timer.side_effect = lambda *args: Mock(start=due.set)  # The answer may arrive before Third Hand sets it.
            versions.leave.side_effect = lambda: order.append("update") or [][0]  # Nothing may keep Quit from ending.
            with patch.object(server.threading, "Timer", timer), \
                    patch.object(server.ableton_setup, "live_running", return_value=live), \
                    patch.object(self.rig, "tell_songs", order.append), \
                    patch.object(server.os, "_exit", lambda code: order.append("exit")):
                answer = self.answer("POST", "/api/local/shutdown", body, who="pc")
                self.assertEqual((answer[1]["ok"], due.wait(5 if ends else 0.05)), (ends, ends), body)
                if ends:
                    timer.call_args[0][1](*timer.call_args[0][2])
                    self.assertEqual(order, ["close", *["update"] * hands_over, "exit"], body)

    def test_only_the_pc_decides(self):
        self.due(Mock(return_value=[]))
        with patch.object(server, "DEMO", False):
            for who in ("control", "band"):
                for path in ("versions-off", "versions-now", "shutdown"):
                    self.assertEqual(self.request("POST", "/api/local/" + path, {}, who=who).status, 403)
            self.assertIn("isn’t ready", self.answer("POST", "/api/local/versions-now", {}, who="pc")[1]["error"])
        self.assertEqual(self.request("GET", "/api/network").status, 403)
        self.assertTrue(self.rig.versions.on)


if __name__ == "__main__":
    unittest.main()
