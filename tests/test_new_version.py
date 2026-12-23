"""Finding out about a newer StageRig. GitHub is played by a server on this PC, and the clock is virtual."""

import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import new_version
import server
from new_version import DAY, PAGE, NewVersion, newest, order

sys.path.insert(1, str(Path(__file__).resolve().parent))
import test_pages  # noqa: E402

BETA, FINAL = "2.0.0 beta 4", "2.0.0"


def release(tag, prerelease=None, draft=False):
    return {"tag_name": tag, "prerelease": "-beta." in tag if prerelease is None else prerelease, "draft": draft}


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
        self.assertTrue(order(NewVersion("no such file", server.RELEASE).own))
        self.assertIn(server.RELEASE, (server.VERSION, f"{server.VERSION} beta {server.RELEASE.split()[-1]}"))

    def test_a_final_version_hears_only_about_final_versions(self):
        out = [release("v2.1.0-beta.1"), release("v2.0.1"), release("v2.0.0"), release("v1.0.0")]
        self.assertEqual(newest(out, "v2.0.0"), "v2.0.1")
        self.assertEqual(newest(out[:1], "v2.0.0"), "")

    def test_a_beta_hears_about_betas_until_a_final_version_is_out(self):
        betas = [release("v2.0.0-beta.10"), release("v2.0.0-beta.9"), release("v2.0.0-beta.4"), release("v1.0.0")]
        self.assertEqual(newest(betas, "v2.0.0-beta.4"), "v2.0.0-beta.10")
        self.assertEqual(newest([release("v2.1.0-beta.1"), release("v2.0.0"), *betas], "v2.0.0-beta.4"), "v2.0.0")
        self.assertEqual(newest(betas, "v2.0.0-beta.10"), "")

    def test_a_draft_or_an_unmarked_state_is_not_out(self):
        for odd in (release("v3.0.0", draft=True), release("v3.0.0", prerelease=True), release("v3.0.0", draft=None),
                    {"tag_name": "v3.0.0"}, "v3.0.0", None, []):
            self.assertEqual(newest([odd], "v2.0.0-beta.4"), "", odd)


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


class AskTests(unittest.TestCase):
    def setUp(self):
        self.handler = type("Answer", (GitHub,), {"seen": []})
        http_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self.handler)
        threading.Thread(target=http_server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(http_server.server_close)
        self.addCleanup(http_server.shutdown)
        self.base = f"http://127.0.0.1:{http_server.server_port}/"
        for target in (patch.object(new_version, "API", self.base), patch.dict(os.environ, no_proxy="*"),
                       patch.object(new_version, "RELEASES", self.base + "releases?per_page=30")):
            target.start()
            self.addCleanup(target.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name, "new-version.json")

    def found(self):
        """What the window says after one look."""
        self.path.write_text(json.dumps({"on": True, "asked": 0, "latest": ""}))
        versions = NewVersion(self.path, BETA)
        versions._look()
        self.assertFalse(versions.looking)
        return versions.page(True)["release"]

    def test_the_request_names_only_stagerig(self):
        self.handler.body = json.dumps([release("v2.0.0-beta.5")]).encode()
        self.assertEqual(self.found(), "2.0.0 beta 5")
        (path, headers), = self.handler.seen
        self.assertEqual(path, "/releases?per_page=30")
        self.assertEqual(headers, {"Host": self.base.split("/")[2], "User-Agent": "StageRig", "Connection": "close",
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
            new_version.ask(clock=lambda: next(times))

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
        self.path.write_text(json.dumps({"on": True, "asked": 0, "latest": ""}))
        versions = NewVersion(self.path, BETA)
        versions._look()
        self.assertEqual(versions.page(True), {"on": True, "release": "2.0.0 beta 5", "file": "",
                                               "page": PAGE + "v2.0.0-beta.5"})
        self.assertNotIn("evil", self.path.read_text())


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name, "new-version.json")
        self.now, self.asked, self.out = 1_800_000_000.0, 0, [release("v2.0.0-beta.5")]
        patcher = patch.object(new_version.threading, "Thread",
                               lambda target, **kw: Mock(start=lambda: self.looks.append(target)))
        self.looks = []
        patcher.start()
        self.addCleanup(patcher.stop)

    def answer(self):
        self.asked += 1
        if isinstance(self.out, Exception):
            raise self.out
        return self.out

    def start(self, own=BETA):
        return NewVersion(self.path, own, self.answer, lambda: self.now)

    def window(self, versions, busy=False):
        """One refresh of the window, the look it may start, and the next refresh."""
        versions.page(busy)
        while self.looks:
            self.looks.pop()()
        return versions.page(True)["release"]


class PaceTests(Case):
    def test_the_first_day_only_says_what_will_happen(self):
        versions = self.start()
        self.assertEqual(versions.page(False)["on"], True)
        self.now += DAY - 1
        self.assertEqual((self.window(versions), self.window(self.start()), self.asked), ("", "", 0))
        self.now += 1
        self.assertEqual((self.window(self.start()), self.asked), ("2.0.0 beta 5", 1))

    def test_starting_stagerig_asks_nothing(self):
        self.window(self.start())
        self.now += 10 * DAY
        self.start()
        self.assertEqual((self.looks, self.asked), ([], 0))

    def test_once_a_day_whatever_came_back(self):
        self.window(self.start())
        for self.out in (OSError("offline"), ValueError("broken"), []):
            self.now += DAY
            before = self.asked
            for _ in range(5):
                self.window(self.start())
            self.assertEqual(self.asked, before + 1)

    def test_not_while_something_plays(self):
        versions = self.start()
        self.window(versions)
        self.now += DAY
        self.assertEqual((self.window(versions, busy=True), self.asked), ("", 0))
        self.assertEqual((self.window(versions), self.asked), ("2.0.0 beta 5", 1))

    def test_one_look_at_a_time(self):
        versions = self.start()
        versions.page(False)
        for _ in range(3):
            self.now += DAY
            versions.page(False)
        self.assertEqual(len(self.looks), 1)

    def test_a_wrong_clock_does_not_silence_it(self):
        self.window(self.start())
        self.now -= 1000 * DAY
        self.assertEqual(self.window(self.start()), "2.0.0 beta 5")

    def test_known_news_shows_offline_and_goes_after_the_update(self):
        self.window(self.start())
        self.now += DAY
        self.window(self.start())
        self.out = OSError("offline")
        self.now += DAY
        self.assertEqual(self.window(self.start()), "2.0.0 beta 5")
        for own in ("2.0.0 beta 5", FINAL):
            self.assertEqual(self.window(self.start(own)), "")

    def test_a_release_that_was_withdrawn_is_forgotten(self):
        self.window(self.start())
        self.now += DAY
        self.window(self.start())
        self.now, self.out = self.now + DAY, []
        self.assertEqual(self.window(self.start()), "")

    def test_a_saved_beta_is_not_shown_to_a_final_version(self):
        self.path.write_text(json.dumps({"on": True, "asked": self.now, "latest": "v2.1.0-beta.1"}))
        self.assertEqual(self.start(FINAL).page(True)["release"], "")
        self.assertEqual(self.start().page(True)["release"], "2.1.0 beta 1")


class ChoiceTests(Case):
    def test_off_stays_off_and_on_looks_now(self):
        versions = self.start()
        self.window(versions)
        self.now += DAY
        self.window(versions)
        self.assertEqual(versions.turn(False), {"ok": True})
        self.assertEqual(versions.page(False), {"on": False, "release": "", "page": "", "file": ""})
        self.now += 100 * DAY
        versions = self.start()
        self.assertEqual((self.window(versions), self.asked), ("", 1))
        versions.turn(True)
        self.assertEqual((self.window(versions), self.asked), ("2.0.0 beta 5", 2))

    def test_a_damaged_choice_counts_as_off(self):
        for damage in ("", "{", "[]", "{}", '{"on": true, "asked": "x", "latest": ""}', '{"on": true, "asked": null, "latest": ""}',
                       '{"on": true, "asked": 1' + "0" * 400 + ', "latest": ""}', " " * 20_000):
            self.path.write_text(damage)
            self.assertEqual((self.window(self.start()), self.start().on, self.asked), ("", False, 0), damage[:50])

    def test_a_damaged_note_of_the_newest_version_is_not_shown(self):
        for latest in (5, None, ["v3.0.0"], "https://evil.test/", "v3.0.0/../evil"):
            self.path.write_text(json.dumps({"on": True, "asked": self.now, "latest": latest}))
            self.assertEqual(self.start().page(True)["page"], "")

    def test_a_folder_that_cannot_be_written_means_no_request(self):
        with patch.object(new_version, "atomic_write_json", side_effect=PermissionError()):
            versions = self.start()
            self.window(versions)
            self.now += DAY
            self.window(versions)
            self.assertEqual(self.asked, 0)
            self.assertIn("lasts until StageRig closes", versions.turn(False)["error"])
            self.assertFalse(versions.page(False)["on"])

    def test_the_file_to_download_fits_how_stagerig_was_installed(self):
        exe = self.path.parent / "StageRig.exe"
        self.assertEqual(new_version.download_name(), "")
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "executable", str(exe)):
            self.assertEqual(new_version.download_name(), "StageRig.exe")
            (self.path.parent / "unins000.exe").touch()
            self.assertEqual(new_version.download_name(), "StageRig-Setup.exe")


class ServerTests(test_pages.PageCase):
    def due(self, ask):
        """The rig of a real StageRig, a day after its window was first open."""
        path = Path(self.folder, "new-version.json")
        path.write_text(json.dumps({"on": True, "asked": 0, "latest": ""}))
        self.rig.versions = NewVersion(path, BETA, ask)

    def test_the_demo_never_looks(self):
        self.assertIsNone(self.rig.versions)
        with patch.object(new_version, "ask") as ask, patch.object(server, "cached_endpoints", return_value=[]):
            self.assertIsNone(self.answer("GET", "/api/network", who="pc")[1]["versions"])
        ask.assert_not_called()

    def test_nothing_waits_for_a_slow_answer(self):
        asked, go_on = threading.Event(), threading.Event()
        self.addCleanup(go_on.set)

        def slow():
            asked.set()
            go_on.wait(10)
            return []

        self.due(slow)
        with patch.object(server, "cached_endpoints", return_value=[]):
            self.assertEqual(self.answer("GET", "/api/network", who="pc")[1]["versions"]["release"], "")
            self.assertTrue(asked.wait(5))
            # The answer isn't there yet. A tap, the window, the choice and Quit work all the same.
            self.assertFalse(self.rig.versions.lock.locked())
            self.assertEqual(self.answer("POST", "/api/perform", {"type": "configure", "ui": {}})[0], 200)
            self.assertEqual(self.answer("GET", "/api/network", who="pc")[0], 200)
            with patch.object(server, "DEMO", False):
                self.assertEqual(self.answer("POST", "/api/local/versions-off", {}, who="pc"), (200, {"ok": True}))
            left = threading.Event()
            with patch.object(server.os, "_exit", lambda code: left.set()):
                self.assertEqual(self.answer("POST", "/api/local/shutdown", {}, who="pc"), (200, {"ok": True}))
                self.assertTrue(left.wait(5))
        self.assertTrue(self.rig.versions.looking)

    def test_playing_and_an_open_take_count_as_busy(self):
        self.rig.versions = Mock(page=Mock(return_value={}))
        with patch.object(server, "cached_endpoints", return_value=[]):
            for playing, take, busy in ((False, "idle", False), (True, "idle", True), (False, "countIn", True)):
                self.rig.is_playing, self.rig.performance.take = playing, take
                self.answer("GET", "/api/network", who="pc")
                self.rig.versions.page.assert_called_with(busy)

    def test_only_the_pc_decides(self):
        self.due(Mock(return_value=[]))
        with patch.object(server, "DEMO", False):
            for who in ("control", "band"):
                self.assertEqual(self.request("POST", "/api/local/versions-off", {}, who=who).status, 403)
        self.assertEqual(self.request("GET", "/api/network").status, 403)
        self.assertTrue(self.rig.versions.on)


if __name__ == "__main__":
    unittest.main()
