import ast
import contextlib
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import zipfile

import osc_bundle
import setup
import stagerig_app as app
import studio


class LauncherTests(unittest.TestCase):
    @patch.object(app, "unused", lambda port: False)
    @patch("stagerig_app.http.client.HTTPConnection")
    def test_reuse_only_same_app_version_and_mode(self, connection):
        response = connection.return_value.getresponse.return_value
        response.status = 200
        health = {"app": "StageRig", "version": app.server.VERSION, "release": app.server.RELEASE, "demo": False}
        response.read.return_value = json.dumps(health).encode()
        self.assertTrue(app.matching_server(8765, False))
        with self.assertRaisesRegex(RuntimeError, "mode"):
            app.matching_server(8765, True)
        for other in (dict(health, release="2.0.0 beta 2"), {}, None):
            response.read.return_value = json.dumps(other).encode()
            with self.assertRaises(RuntimeError):
                app.matching_server(8765, False)

        old = {"osc_install": {}, "osc_connected": False, "frozen_exe": True, "sse_clients": 0}
        response.read.return_value = json.dumps(old).encode()
        with self.assertRaisesRegex(RuntimeError, "Quit server"):
            app.matching_server(8765, False)
        connection.return_value.connect.side_effect = ConnectionRefusedError()
        self.assertFalse(app.matching_server(8765, False))

    def start(self, *options, health=None, **server):
        """What somebody sees who opens Third Hand while something is in the way: sentences and windows, in this order."""
        shown = []
        with (patch("sys.argv", ["ThirdHand.exe", *options]), patch("stagerig_app.http.client.HTTPConnection") as connection,
              patch.object(app, "say", lambda text: shown.append(text)), patch.object(app, "open_desktop_window", shown.append),
              patch.object(app.server, "DEMO", False), patch.object(app, "preload"), patch.object(app, "unused", lambda port: False),
              patch.object(app.threading, "Thread"), patch.object(app.time, "sleep"), patch.object(app.server, "run_server", **server),
              self.assertRaises(SystemExit) as end):
            if server:
                connection.return_value.connect.side_effect = ConnectionRefusedError()
            response = connection.return_value.getresponse.return_value
            response.status, response.read.return_value = 200, json.dumps(health).encode()
            app.main()
        self.assertTrue(end.exception.code)
        return shown

    def test_another_third_hand_in_the_way_shows_the_button_that_ends_it(self):
        old = {"osc_install": {}, "osc_connected": False, "frozen_exe": True, "sse_clients": 0}
        for health, button in ((old, "Quit server"), ({"app": "StageRig", "release": "2.0.0 beta 2", "demo": False}, "Quit Third Hand")):
            told, window = self.start(health=health)
            self.assertIn(button, told)
            self.assertNotRegex(told, r"\d{4}")
            self.assertEqual(window, "http://127.0.0.1:8765/connect")

    def test_a_stranger_in_the_way_is_a_sentence_without_a_number(self):
        told, = self.start(health={"name": "something else"})
        self.assertEqual(told, app.server.TAKEN)
        self.assertNotRegex(told, r"\d|(?i:port)")

    def test_a_start_that_fails_is_said_on_the_screen(self):
        self.assertEqual(self.start(side_effect=SystemExit("Something is in the way.")), ["Something is in the way."])

    def test_a_start_that_nobody_expected_to_fail_is_no_wall_of_code(self):
        with patch.object(app.server, "obs") as obs:
            with patch.object(app.server, "IS_FROZEN", True):
                told, = self.start(side_effect=FileNotFoundError("ui.html"))
            self.assertRegex(told, "could not start.*Your saved rig stays")
            self.assertNotIn("ui.html", told)
            self.assertEqual(obs.mock_calls[-2][:2], ("record_error", ("start", obs.record_error.call_args[0][1])))
            self.assertEqual(obs.mock_calls[-1][0], "flush")
            with self.assertRaises(FileNotFoundError):  # Who works on Third Hand wants to see where.
                self.start(side_effect=FileNotFoundError("ui.html"))

    def test_a_port_that_nobody_uses_is_known_without_a_connection(self):
        """Windows may try a refused connection again and again before it says so, at every start."""
        with contextlib.closing(socket.socket()) as other, patch("stagerig_app.http.client.HTTPConnection") as connection:
            other.bind(("127.0.0.1", 0))
            other.listen()
            port = other.getsockname()[1]
            connection.return_value.connect.side_effect = ConnectionRefusedError()
            self.assertFalse(app.matching_server(port, False))
            connection.assert_called_once()
            other.close()
            self.assertFalse(app.matching_server(port, False))
            connection.assert_called_once()

    def test_the_window_comes_before_every_question(self):
        order = []
        with (patch("sys.argv", ["ThirdHand.exe"]), patch.object(app, "matching_server", return_value=False), patch.object(app.server, "DEMO", False),
              patch.object(app, "preload"), patch.object(app, "open_desktop_window", order.append), patch.object(app.server, "http_srv", None),
              patch.object(app.server, "ensure_firewall", side_effect=lambda *a, **k: order.append("question")),
              patch.object(app.server, "run_server", side_effect=lambda port: setattr(app.server, "http_srv", Mock()))):
            app.main()
            for _ in range(500):
                if order:
                    break
                time.sleep(.01)
        self.assertEqual(order, ["http://127.0.0.1:8765/connect"])

    def test_a_second_click_on_the_icon_is_no_stranger(self):
        """Both look before either listens. The first one opens the window, and the second one goes without a word."""
        with (patch("sys.argv", ["ThirdHand.exe"]), patch.object(app.server, "DEMO", False), patch.object(app, "preload"), patch.object(app.threading, "Thread"),
              patch.object(app, "matching_server", side_effect=[False, False, False, True]), patch.object(app.time, "sleep") as wait,
              patch.object(app, "say") as say, patch.object(app, "open_desktop_window") as window,
              patch.object(app.server, "run_server", side_effect=SystemExit(app.server.TAKEN))):
            app.main()
            say.assert_not_called()
            window.assert_not_called()
            self.assertEqual(wait.call_count, 2)

    def test_nothing_shows_when_nobody_is_there(self):
        self.assertEqual(self.start("--background", health={"name": "something else"}), [])
        self.assertEqual(self.start("--background", side_effect=SystemExit("Something is in the way.")), [])

    def test_demo_skips_firewall_and_uses_separate_port(self):
        with (
            patch("sys.argv", ["ThirdHand.exe", "--demo", "--background"]),
            patch.object(app, "matching_server", return_value=False),
            patch.object(app.server, "DEMO", False),
            patch.object(app.server, "run_server") as run,
            patch.object(app.server, "check_firewall_ok") as firewall,
        ):
            app.main()
            self.assertTrue(app.server.DEMO)
            run.assert_called_once_with(8766)
            firewall.assert_not_called()


    def test_what_setup_asks_of_a_new_version_starts_no_server_and_shows_nothing(self):
        for option, work in (("--self-test", "page_key"), ("--install-bridge", "ensure_ableton_osc_installed")):
            with (
                patch("sys.argv", ["ThirdHand.exe", option]),
                patch.object(app, "matching_server", side_effect=AssertionError("It looked for a server.")),
                patch.object(app.server, work) as done,
            ):
                app.main()
                done.assert_called_once_with()
                done.side_effect = OSError("damaged")
                with self.assertRaises(SystemExit) as end:
                    app.main()
                self.assertEqual(end.exception.code, 1)


class QuitTests(unittest.TestCase):
    def test_every_way_out_ends_the_studio_worker_first(self):
        order = []
        songs = Mock()
        songs.close.side_effect = lambda: order.append("close")
        rig = Mock(songs=songs)

        def quit_button(port):
            os._exit(0)  # what the Quit button and Setup lead to

        def interrupted(port):
            raise KeyboardInterrupt

        with patch.object(app.server, "rig", rig), patch.object(os, "_exit", lambda code: order.append("exit")):
            with patch.object(app.server, "run_server", quit_button):
                app.serve(1)
            self.assertEqual(order[:2], ["close", "exit"])
            order.clear()
            with patch.object(app.server, "run_server", interrupted), self.assertRaises(KeyboardInterrupt):
                app.serve(1)
            self.assertEqual(order, ["close"])

    def test_quit_works_without_songs_and_when_closing_fails(self):
        for rig in (None, Mock(spec=[]), Mock(songs=Mock(close=Mock(side_effect=RuntimeError("x"))))):
            with patch.object(app.server, "rig", rig), patch.object(app.server.obs, "record_error"):
                app.close_songs()

    def test_every_module_in_the_exe_is_read_at_the_start(self):
        fake = Mock()
        fake.pyz_archive.toc = {"wave": None, "no_such_module": None, "zipfile": None}
        with patch.dict(sys.modules, {"pyimod02_importers": fake}), patch("importlib.import_module") as load:
            load.side_effect = [None, ImportError(), None]
            app.preload()
        self.assertEqual([c.args[0] for c in load.call_args_list], ["wave", "no_such_module", "zipfile"])


class DoctorTests(unittest.TestCase):
    """What setup.py says about a PC."""

    def told(self, firewall="open", listening=False, health=None):
        wall, out = Mock(), io.StringIO()
        wall.return_value.state.return_value = firewall
        with (patch.object(setup, "_probe_http_health", return_value=health), patch.object(setup, "_is_tcp_listening", return_value=listening),
              patch.object(setup, "_is_udp_in_use", return_value=False), patch.object(setup, "find_remote_scripts_dirs", return_value=[]),
              patch.object(setup, "Firewall", wall), patch("studio_device.doctor", return_value=["Studio: not installed"]),
              contextlib.redirect_stdout(out)):
            setup.run_doctor()
        wall.return_value.look.assert_called_once_with()
        wall.return_value.state.assert_called_once_with(8765)
        return out.getvalue()

    def test_it_says_what_is_wrong_and_gives_nobody_a_chore(self):
        for more, words in (({}, "STOPPED"), ({"listening": True}, "ANOTHER PROGRAM"), ({"firewall": "closed"}, "CLOSED"),
                            ({"firewall": "partly"}, "SOME NETWORKS"), ({"firewall": "unknown"}, "NOT KNOWN"),
                            ({"health": {"status": "healthy", "osc_connected": True}}, "RUNNING")):
            with self.subTest(more):
                text = self.told(**more)
                self.assertIn(words, text)
                self.assertIn("Studio: not installed", text)
                self.assertNotRegex(text, r"(?i)run[ :]|python \w+\.py|\.ps1|start with")

    def test_it_asks_third_hand_itself_and_no_proxy(self):
        """Some PCs send everything through a proxy. What comes from one is never taken for this PC, so it would hear nothing."""
        class Answers(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"app": "StageRig"}')

            def log_message(self, *_):
                pass

        with (http.server.HTTPServer(("127.0.0.1", 0), Answers) as web,
              patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:9", "no_proxy": ""})):
            web.timeout = 5
            threading.Thread(target=web.handle_request, daemon=True).start()
            self.assertEqual(setup._probe_http_health(web.server_port), {"app": "StageRig"})


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(1, str(ROOT / "tests"))


def imported(path, lazy=True):
    """Module names a file imports. With lazy=False only those it needs to be imported at all."""
    todo = [ast.parse(path.read_text(encoding="utf-8"))]
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Import):
            yield from (a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            yield from [node.module.split(".")[0]] if node.module else (a.name for a in node.names)
        elif lazy or not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            todo.extend(ast.iter_child_nodes(node))


def local_modules(starts, lazy=True):
    """The project's own files that the starts need, following their imports."""
    found, todo = set(), list(starts)
    while todo:
        path = todo.pop()
        if path in found:
            continue
        found.add(path)
        for name in imported(path, lazy or path.parent.name == "scripts"):
            todo.extend(p for p in (ROOT / f"{name}.py", ROOT / "scripts" / f"{name}.py") if p.is_file())
    return found


class PackagedFilesTests(unittest.TestCase):
    """A file the build forgets must fail here, not on a customer's PC."""

    def setUp(self):
        script = (ROOT / "scripts" / "build-exe.ps1").read_text(encoding="utf-8")
        self.packed = set()
        for source, target in re.findall(r'"\$root\\([^";]+);([^"]+)"', script):
            source = source.replace("\\", "/")
            folder = "" if target == "." else target + "/"
            self.packed.update(folder + p.name for p in ROOT.glob(source))
            self.assertTrue(list(ROOT.glob(source)), f"build-exe.ps1 packs {source}, which is not there.")
        self.host = local_modules([ROOT / "stagerig_app.py"])

    def test_the_app_finds_its_modules(self):
        # PyInstaller follows imports from stagerig_app.py with only the project folder on the path.
        self.assertIn(ROOT / "server.py", self.host)
        self.assertEqual([p.name for p in self.host if p.parent != ROOT], [])

    def test_every_page_and_file_the_app_reads_is_packed(self):
        read = {name for path in self.host for name in re.findall(r"""["']([\w-]+\.(?:html|js|css))["']""", path.read_text(encoding="utf-8"))}
        read = {name for name in read if (ROOT / name).is_file()}
        self.assertTrue({"ui.html", "band.html", "song.js", "song.css"} <= read)
        self.assertEqual(sorted(read - self.packed), [])
        self.assertTrue({"fonts/fonts.css", "THIRD-PARTY-NOTICES.txt", "LICENSE"} <= self.packed)

    def test_the_worker_scripts_and_their_imports_are_packed(self):
        # The add-on's own Python runs these as loose files. It cannot see into the EXE.
        scripts = list((ROOT / "scripts").glob("*.py"))
        scripts.remove(ROOT / "scripts" / "mark_exe.py")  # used by the build only
        scripts.remove(ROOT / "scripts" / "signs_font.py")  # draws the fonts, which are packed themselves
        needed = {p.relative_to(ROOT).as_posix() for p in local_modules(scripts, lazy=False)}
        self.assertEqual(sorted(needed - self.packed), [])

    def test_every_file_the_script_inside_live_needs_is_copied_there(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr(f"AbletonOSC-{osc_bundle.COMMIT}/__init__.py", "def create_instance(c_instance):\n    return Manager(c_instance)\n")
            for name, text in (("abletonosc/osc_server.py", "('0.0.0.0', OSC_LISTEN_PORT)"), ("manager.py", 'self.log_level = "info"')):
                archive.writestr(f"AbletonOSC-{osc_bundle.COMMIT}/{name}", text)
        sha = hashlib.sha256(data.getvalue()).hexdigest()
        with tempfile.TemporaryDirectory() as tmp, patch.object(osc_bundle, "ARCHIVE_SHA256", sha), patch(
            "osc_bundle.urllib.request.urlopen", return_value=io.BytesIO(data.getvalue())
        ):
            dest = Path(tmp) / "AbletonOSC"
            osc_bundle.prepare_bundle(dest)
            needed = {p.name for p in local_modules([ROOT / "stagerig_bridge.py"])}
            self.assertEqual(sorted(n for n in needed if not (dest / n).is_file()), [])


class PortableFixtureTests(unittest.TestCase):
    @unittest.skipUnless((ROOT / "setlist_folder.py").is_file(), "songs are not joined yet")
    def test_the_usb_test_writes_a_setlist_that_stagerig_accepts(self):
        import portability_check
        import setlist_folder

        with tempfile.TemporaryDirectory() as tmp:
            version, wav = portability_check.write_setlist(Path(tmp))
            self.assertEqual(setlist_folder.read_manifest(tmp)["songs"][0]["version"]["id"], version)
            self.assertTrue(wav.is_file())


class NoticeTests(unittest.TestCase):
    def test_every_download_is_named_with_its_version(self):
        notices = (ROOT / "THIRD-PARTY-NOTICES.txt").read_text(encoding="utf-8").lower()
        for item in [studio.CHORD, studio.PEDALS, *studio.PACK] + ([studio.STEM] if studio.STEM else []):
            name = item[0].rsplit("/", 1)[-1]
            if name.endswith(".whl"):
                wanted = name.split("-")[1]
            elif name.endswith(".onnx"):
                wanted = name
            else:  # the Python and Deno archives carry their version in the address
                wanted = re.search(r"\d+\.\d+\.\d+", item[0]).group()
            self.assertIn(wanted.lower(), notices, f"THIRD-PARTY-NOTICES.txt leaves out {name}")


class BundleTests(unittest.TestCase):
    @patch("osc_bundle.urllib.request.urlopen")
    def test_rejects_corrupt_download_before_writing(self, fetch):
        fetch.return_value = io.BytesIO(b"corrupt archive")
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "AbletonOSC"
            with self.assertRaisesRegex(ValueError, "verification"):
                osc_bundle.prepare_bundle(dest)
            self.assertFalse(dest.exists())

    @patch("osc_bundle.urllib.request.urlopen")
    def test_bridge_and_upstream_license_are_packaged(self, fetch):
        data = io.BytesIO()
        prefix = f"AbletonOSC-{osc_bundle.COMMIT}/"
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr(prefix + "__init__.py", "def create_instance(c_instance):\n    return Manager(c_instance)\n")
            for name, text in (("abletonosc/osc_server.py", "('0.0.0.0', OSC_LISTEN_PORT)"), ("manager.py", 'self.log_level = "info"')):
                archive.writestr(f"AbletonOSC-{osc_bundle.COMMIT}/{name}", text)
            archive.writestr(prefix + "LICENSE.md", "test license")
        fetch.return_value = io.BytesIO(data.getvalue())
        sha = hashlib.sha256(data.getvalue()).hexdigest()
        with tempfile.TemporaryDirectory() as tmp, patch.object(osc_bundle, "ARCHIVE_SHA256", sha):
            dest = Path(tmp) / "AbletonOSC"
            osc_bundle.prepare_bundle(dest)
            self.assertIn("attach(manager)", (dest / "__init__.py").read_text())
            for part in osc_bundle.PARTS:
                self.assertTrue((dest / part).is_file(), part)
            self.assertTrue((dest / "LICENSE.md").is_file())
