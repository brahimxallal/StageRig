"""What programs can rely on: one shape for every refusal, an answer for every request, and commands that are carried out once.
A real server on a free port, invented songs, no user data."""

import ast
import contextlib
import errno
import functools
import hashlib
import http.client
import http.server
import inspect
import json
import os
import queue
import re
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import textwrap
import threading
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import api
import library
import server
import song
import test_pages
from connectivity import WHY
from jobs import JobStore
from performance import Performance
from test_connectivity import certificate, until, wifi, x509
from test_pages import monitor

FOLDER = r"C:\Users\Someone\AppData\Local\StageRig\runtime"
BOOK = json.loads(Path(server.__file__).with_name("openapi.json").read_text("utf-8"))
KINDS = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int, "number": (int, float), "null": type(None)}


def look_up(part):
    """A part of openapi.json, or the one that it points to."""
    return functools.reduce(lambda there, name: there[name], part["$ref"].split("/")[1:], BOOK) if "$ref" in part else part


def misfits(value, schema, where="answer"):
    """What openapi.json says differently. It knows as much of JSON Schema as that file uses."""
    schema = look_up(schema)
    kinds = schema.get("type", list(KINDS))
    fits = any(isinstance(value, KINDS[kind]) and (kind == "boolean") == isinstance(value, bool)  # For Python a bool is a number too.
               for kind in ([kinds] if isinstance(kinds, str) else kinds))
    if not fits or value not in schema.get("enum", [value]):
        yield f"{where} is {value!r:.80}"
    elif isinstance(value, dict):
        yield from (f"{where} has no {name}" for name in schema.get("required", ()) if name not in value)
        for name in set(value) & set(schema.get("properties", ())):
            yield from misfits(value[name], schema["properties"][name], f"{where}.{name}")
    elif isinstance(value, list):
        for one in value:
            yield from misfits(one, schema.get("items", {}), f"{where}[]")


class Case(test_pages.PageCase):
    def answer(self, method, path, *more, **how):
        """Whatever a test asks for, the answer has to be as openapi.json says."""
        status, body = super().answer(method, path, *more, **how)
        about = next((told[method.lower()] for route, told in BOOK["paths"].items() if method.lower() in told and
                      re.fullmatch(re.sub(r"\{\w+\}", "[^/]+", route), path.partition("?")[0])), {"responses": {}})["responses"]
        said = look_up(about.get(str(status)) or BOOK["components"]["responses"]["refused"])
        self.assertEqual(list(misfits(body, said["content"]["application/json"]["schema"])), [], (method, path, status))
        return status, body

    def refused(self, answer, status, code):
        """Check the shape and give back the sentence."""
        got, body = answer
        self.assertEqual((got, body["ok"]), (status, False), body)
        error = body["error"]
        self.assertEqual(set(error), {"code", "message", "details", "requestId"})
        self.assertEqual(error["code"], code)
        self.assertRegex(error["requestId"], "^[0-9a-f]{12}$")
        self.assertIsInstance(error["details"], dict)
        self.assertTrue(error["message"])
        return error["message"]

    def over_one_connection(self, *commands):
        """What the PC says to one command after the other, each as (body, headers), when a browser keeps its connection."""
        send = {"Host": "stage.test", "Cookie": "stagerig=" + self.http.pairing["control"], "Content-Type": "application/json"}
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=5)) as phone:
            said = []
            for body, more in commands:
                phone.request("POST", "/api/perform", body, {**send, **more})
                said.append(json.loads(phone.getresponse().read()))
            return said

    def bytes_for(self, text, port=None):
        """What comes back for bytes that no browser sends, until the server ends the connection."""
        with contextlib.closing(socket.create_connection(("127.0.0.1", port or self.http.server_port), timeout=5)) as phone:
            phone.sendall(text.encode("latin-1"))
            return b"".join(iter(lambda: phone.recv(4096), b""))

    def raw(self, text, port=None):
        head, _, body = self.bytes_for(text, port).partition(b"\r\n\r\n")
        return int(head.split()[1]), json.loads(body) if body else None

    def camera(self, camera):
        """The camera's server without its certificate. Who may do what there doesn't depend on that."""
        web = server.PlainServer(("127.0.0.1", 0), server.CameraHandler)
        web.camera, web.daemon_threads = camera, False
        threading.Thread(target=web.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)

        def ask(method, path, body=None, **headers):
            connection = http.client.HTTPConnection("127.0.0.1", web.server_port, timeout=5)
            self.addCleanup(connection.close)
            send = {"Host": "stage.test", "Origin": "https://stage.test", "Content-Type": "application/json",
                    "Cookie": "stagerig_camera=" + camera.code, **headers}
            connection.request(method, path, None if body is None else json.dumps(body), send)
            response = connection.getresponse()
            return response.status, json.loads(response.read())

        return ask


class RefusalTests(Case):
    def test_every_refusal_has_one_shape_and_an_honest_status(self):
        for method, path, body, who, status, code in (
                ("GET", "/api/state", None, "stranger", 401, "not_paired"),
                ("GET", "/api/events", None, "stranger", 401, "not_paired"),
                ("GET", "/api/levels", None, "stranger", 401, "not_paired"),
                ("GET", "/api/levels", None, "band", 403, "forbidden"),
                ("GET", "/api/band", None, "stranger", 401, "not_paired"),
                ("GET", "/api/state", None, "band", 403, "forbidden"),
                ("POST", "/api/perform", {"type": "panic"}, "stranger", 401, "not_paired"),
                ("POST", "/api/perform", {"type": "panic"}, "band", 403, "forbidden"),
                ("GET", "/api/network", None, "control", 403, "forbidden"),
                ("GET", "/api/qr.svg", None, "pc", 400, "bad_request"),
                ("GET", "/api/songs/pc", None, "control", 403, "forbidden"),
                ("POST", "/api/local/firewall", {}, "control", 403, "forbidden"),
                ("GET", "/api/nothing", None, "control", 404, "not_found"),
                ("POST", "/api/nothing", {}, "control", 404, "not_found"),
                ("GET", "/fonts/none.woff2", None, "stranger", 404, "not_found"),
                ("GET", "/api/songs/chart?r=r_000000000000", None, "control", 404, "not_found"),
                ("GET", "/api/cover/k1/video", None, "control", 404, "not_found"),
                ("GET", "/api/studio", None, "control", 410, "gone"),
                ("POST", "/api/studio", {}, "control", 410, "gone"),
                ("POST", "/api/perform", [1], "control", 400, "bad_request"),
                ("POST", "/api/camera", {"do": "forget"}, "control", 400, "bad_request"),
                ("POST", "/api/local/shutdown", {"update": True}, "pc", 409, "in_use"),
                ("POST", "/api/local/camera-on", {}, "pc", 409, "refused")):
            with self.subTest(method=method, path=path, who=who):
                self.refused(self.answer(method, path, body, who=who), status, code)

    def test_a_phone_without_a_pairing_is_told_to_load_the_page_again(self):
        for who in ("stranger", "band"):
            self.assertIs(self.answer("GET", "/api/state", who=who)[1]["pair"], True)

    def test_another_device_is_never_the_pc(self):
        """Whatever it writes as Host. Only the test's own connection comes from the PC, so the server is told of another one."""
        begin = self.http.finish_request
        with patch.object(self.http, "finish_request", lambda request, _: begin(request, ("192.168.1.30", 50000))):
            self.refused(self.answer("POST", "/api/local/forget", {}, who="pc"), 401, "not_paired")
            self.refused(self.answer("GET", "/api/network", who="pc"), 403, "forbidden")

    def test_who_comes_through_a_proxy_is_never_the_pc(self):
        """A proxy on the PC asks from there, and may hand on any Host that a visitor wrote. But it says so, and no visitor can prevent that."""
        for name in ("X-Forwarded-For", "x-forwarded-host", "X-Forwarded-Proto", "Forwarded", "Via", "X-Real-IP"):
            visitor = {name: "203.0.113.7"}
            phone = {**visitor, "Cookie": "stagerig=" + self.http.pairing["control"]}
            with self.subTest(name):
                self.refused(self.answer("POST", "/api/local/forget", {}, who="pc", headers=visitor), 401, "not_paired")
                self.refused(self.answer("GET", "/api/network", who="pc", headers=visitor), 403, "forbidden")
                self.refused(self.answer("GET", "/api/health", who="pc", headers=visitor), 401, "not_paired")
                # A phone that is paired is still the phone of the player, and no more than that.
                self.assertEqual(self.answer("GET", "/api/state", who="pc", headers=phone)[0], 200)
                self.refused(self.answer("POST", "/api/local/forget", {}, who="pc", headers=phone), 403, "forbidden")

    def test_no_line_of_a_visitor_hides_the_name_of_a_proxy(self):
        """Python stops reading at a line that is no header, or at a bare return, and a proxy writes its name behind those of the visitor."""
        for line in ("no colon", "a name: x", "\xfc: x", "\x00: x", "X: a\rb", "X: a\r\rb"):
            with self.subTest(line):
                self.refused(self.raw(f"GET /api/network HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n{line}\r\nVia: 1.1 proxy\r\n\r\n"),
                             400, "bad_request")

    def test_a_connection_that_breaks_before_it_asks_keeps_its_reason(self):
        """There is no address yet that the log could name."""
        broken, begin = OSError(errno.EBADF, "Bad file descriptor"), server.Handler.setup

        def setup(handler):
            begin(handler)
            handler.rfile = Mock(readline=Mock(side_effect=broken))

        with patch.object(server.Handler, "setup", setup):
            self.assertEqual(self.bytes_for(""), b"")
        self.assertEqual([call.args for call in server.obs.record_error.call_args_list], [("http", broken)])

    def test_nothing_hides_behind_a_request(self):
        """A proxy puts its name on a request, but not on what is in its body. Read as a request of its own, that would come from the PC."""
        hidden = "GET /api/network HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
        for start, length in (("GET /icon.svg", f"Content-Length: {len(hidden)}"), ("GET /icon.svg", "Transfer-Encoding: chunked"),
                              ("POST /api/perform", "Transfer-Encoding: chunked"), ("POST /api/perform", "Content-Length: -1"),
                              ("POST /api/perform", f"Content-Length: 0\r\nContent-Length: {len(hidden)}")):
            with self.subTest(start, length=length):
                said = self.bytes_for(f"{start} HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Forwarded-For: 203.0.113.7\r\n"
                                      f"Content-Type: application/json\r\nCookie: stagerig={self.http.pairing['control']}\r\n"
                                      f"{length}\r\n\r\n{hidden}")
                self.assertNotIn(b"endpoints", said)
                self.assertEqual(said.count(b"HTTP/1.1 "), 1)

    def test_a_connection_is_used_again(self):
        """Otherwise every question of a phone would begin with a new one, and that takes longest where the network is slow."""
        ask = "HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
        said = self.bytes_for(f"GET /icon.svg {ask}\r\nGET /icon.svg {ask}Content-Length: 0\r\n\r\n"
                              f"POST /api/perform {ask}Content-Length: 2\r\n\r\n{{}}GET /icon.svg {ask}Connection: close\r\n\r\n")
        self.assertEqual(said.count(b"HTTP/1.1 "), 4)

    def test_another_website_is_refused_whoever_asks(self):
        for who in ("control", "stranger"):
            for headers in ({"Origin": "http://elsewhere.test"}, {"Content-Type": "text/plain"}):
                with self.subTest(who=who, headers=headers), \
                        patch.object(self.rig, "perform") as perform:
                    connection = http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=5)
                    self.addCleanup(connection.close)
                    connection.request("POST", "/api/perform", '{"type": "panic"}', {
                        "Host": "stage.test", "Cookie": "stagerig=" + self.http.pairing.get(who, "none"),
                        "Content-Type": "application/json", **headers})
                    answer = connection.getresponse()
                    self.refused((answer.status, json.loads(answer.read())), 403, "forbidden")
                    perform.assert_not_called()

    def test_what_is_not_json_is_a_bad_request_without_the_words_of_python(self):
        cookie = "Cookie: stagerig=" + self.http.pairing["control"]
        for body in ("{", '{"type": ', "\xff\xfe", "[" * 5000):
            said = self.refused(self.raw(f"POST /api/perform HTTP/1.1\r\nHost: stage.test\r\n{cookie}\r\nConnection: close\r\n"
                                         f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n{body}"),
                                400, "bad_request")
            self.assertEqual(said, api.UNREADABLE)
        for length, code in (("abc", "bad_request"), (str(2 << 20), "bad_request")):
            self.refused(self.raw(f"POST /api/perform HTTP/1.1\r\nHost: stage.test\r\n{cookie}\r\nContent-Type: application/json\r\n"
                                  f"Content-Length: {length}\r\n\r\n"), 400, code)

    def test_what_the_library_refuses_by_itself_has_the_same_shape(self):
        self.refused(self.raw("PUT /api/state HTTP/1.1\r\nHost: stage.test\r\nContent-Length: 2\r\n\r\n{}"), 501, "unsupported")
        self.refused(self.raw("GET /api/state HTTP/x.y\r\n\r\n"), 400, "bad_request")
        self.refused(self.raw("GET /" + "a" * 70000 + " HTTP/1.1\r\n\r\n"), 414, "refused")
        self.assertEqual(self.raw("HEAD / HTTP/1.1\r\nHost: stage.test\r\n\r\n"), (501, None))

    def test_a_request_from_before_there_were_headers_is_refused_on_every_python(self):
        """Something that searches the network sends one like that. It is no fault of this program."""
        for line in ("GET /", "GET /api/state", "POST /api/perform", "GET", "GET /api/state HTTP/0.9"):
            self.refused(self.raw(line + "\r\n\r\n"), 400, "bad_request")
        server.obs.record_error.assert_not_called()

    def test_a_sentence_for_the_player_arrives_and_the_words_of_python_do_not(self):
        for error, status, code, said in (
                (ValueError("Stop playback first."), 400, "refused", "Stop playback first."),
                (ValueError("Invalid snapshot"), 400, "refused", "Invalid snapshot"),
                (ValueError("été is damaged on this PC. Tap Get on that song."), 400, "refused", None),
                (api.Refused("The Live set just changed. Try again.", "stale"), 409, "stale", "The Live set just changed. Try again."),
                (ValueError("Waiting for Ableton Live"), 503, "waiting_for_live", "Waiting for Ableton Live."),
                (ValueError("invalid literal for int() with base 10: 'x'"), 400, "bad_request", api.FAILED),
                (ValueError(f"Could not read {FOLDER}."), 400, "bad_request", api.FAILED),
                (ValueError("Could not read C:/Users/Someone/x."), 400, "bad_request", api.FAILED),
                (ValueError("Could not read /home/someone/x."), 400, "bad_request", api.FAILED),
                (library.Bad("Old chart: KeyError."), 400, "bad_request", api.FAILED),
                (KeyError("track"), 400, "bad_request", api.FAILED), (TypeError("int() argument"), 400, "bad_request", api.FAILED),
                (OSError(13, "Permission denied", FOLDER), 500, "failed", api.FAILED),
                (RuntimeError(FOLDER), 500, "failed", api.FAILED), (AttributeError("x"), 500, "failed", api.FAILED)):
            with self.subTest(error=repr(error)), patch.object(self.rig, "perform", side_effect=error):
                got = self.refused(self.answer("POST", "/api/perform", {"type": "panic"}), status, code)
                self.assertEqual(got, said or str(error))
            with self.subTest(songs=repr(error)):
                self.songs.fail = error
                if status != 503:
                    self.assertEqual(self.refused(self.answer("POST", "/api/songs", {"do": "load"}), status, code), said or str(error))

    def test_an_exception_in_any_handler_gets_an_answer_and_a_line_in_the_log(self):
        error = OSError(2, "No such file", FOLDER)
        camera = Mock(code="c" * 24)
        camera.finished.side_effect = camera.talk.side_effect = error
        ask, flows = self.camera(camera), []
        server.obs.record_error.side_effect = lambda *_, **more: flows.append(api.flow.id)
        with patch.object(self.songs, "home", side_effect=error), patch.object(self.rig, "health", side_effect=error):
            for call in (lambda: self.answer("GET", "/api/songs"), lambda: self.answer("GET", "/api/health", who="pc"),
                         lambda: ask("GET", "/api/video/k1/v1"), lambda: ask("POST", "/api/camera", {"page": "a"})):
                server.obs.record_error.reset_mock()
                status, body = call()
                self.assertEqual(self.refused((status, body), 500, "failed"), api.FAILED)
                server.obs.record_error.assert_called_once()
                self.assertIs(server.obs.record_error.call_args.args[1], error)
                self.assertEqual(flows[-1], body["error"]["requestId"])

    def test_an_exception_that_comes_after_the_answer_began_ends_the_connection(self):
        def half(handler, *_):
            handler.send_response(200)
            handler.send_header("Content-Length", "100")
            handler.end_headers()
            handler.wfile.write(b"half")
            raise KeyError("x")

        with patch.object(server.Handler, "_send_song_file", half):
            response = self.request("GET", "/api/songs/file?r=r_aaaaaaaaaaaa&as=wav")
            with self.assertRaises(http.client.IncompleteRead) as caught:
                response.read()
        self.assertEqual(caught.exception.partial, b"half")  # And not a second answer in the middle of the first.
        server.obs.record_error.assert_called_once()

    def test_a_connection_that_rests_is_given_back(self):
        self.assertTrue(server.Handler.timeout)
        with patch.object(server.Handler, "timeout", .1):
            for begin in (b"", b"GET /api/state HTTP/1.1\r\nHost: sta", b"GET /icon.svg HTTP/1.1\r\nHost: stage.test\r\n\r\n"):
                with contextlib.closing(socket.create_connection(("127.0.0.1", self.http.server_port), timeout=5)) as phone:
                    phone.sendall(begin)
                    answer = b"".join(iter(lambda: phone.recv(4096), b""))  # Ends when the other side has closed.
                    self.assertEqual(answer[:12], b"HTTP/1.1 200" if b"icon" in begin else b"")
        server.obs.record_error.assert_not_called()

    def test_a_phone_that_hangs_up_is_no_failure(self):
        for error in (ConnectionResetError(), BrokenPipeError(), TimeoutError(), OSError(errno.EHOSTUNREACH, "No route to host")):
            with patch.object(server.Handler, "end_headers", side_effect=error):
                with self.assertRaises((http.client.HTTPException, OSError)):
                    self.answer("GET", "/api/state")
        server.obs.record_error.assert_not_called()

    def test_a_lost_connection_of_our_own_is_a_failure(self):
        """The same errors, but from the work behind the answer. The phone is still there and has to hear about it."""
        for error in (ConnectionResetError(), TimeoutError(), OSError(errno.EHOSTUNREACH, "No route to host")):
            server.obs.record_error.reset_mock()
            self.songs.fail = error
            self.refused(self.answer("POST", "/api/songs", {"do": "load"}), 500, "failed")
            server.obs.record_error.assert_called_once()

    def test_a_refused_command_is_a_decision_in_the_log_and_no_error(self):
        with patch.object(self.rig, "perform", side_effect=ValueError("Stop playback first.")):
            self.answer("POST", "/api/perform", {"type": "recordTake"})
        server.obs.record_error.assert_not_called()
        server.obs.log.assert_called_with("refused", reason="Stop playback first.", code="refused", status=400, route="/api/perform",
                                          do="recordTake")

    def test_a_code_in_the_address_or_as_a_command_never_reaches_the_log(self):
        code = self.http.pairing["control"]
        with patch.object(self.rig, "perform", side_effect=RuntimeError("x")), patch.object(server.Handler, "_pair", side_effect=RuntimeError("x")):
            self.answer("POST", "/api/perform", {"type": code})
            self.answer("GET", "/pair/" + code)
        self.assertEqual(server.obs.record_error.call_count, 2)
        self.assertNotIn(code, str(server.obs.mock_calls))

    def test_what_was_refused_with_200_is_refused_honestly(self):
        """Every one of these places answered 200 with an error in it."""
        self.rig.versions = Mock(turn=Mock(return_value={"ok": False, "error": "No."}), now=Mock(return_value={"ok": False, "error": "No."}))
        broken = {"ok": False, "error": "The camera could not start."}
        with patch.object(server, "DEMO", False), patch.object(server, "camera_on", return_value=broken), \
                patch.object(server, "ensure_ableton_osc_installed", return_value={"ok": False, "status": "blocked", "error": "No."}), \
                patch.object(server.ableton_setup, "live_program", return_value=None):
            for path, body, who, status, code in (
                    ("/api/camera", {"do": "on"}, "control", 500, "failed"), ("/api/camera", {"do": "test"}, "control", 409, "refused"),
                    ("/api/local/camera-on", {}, "pc", 500, "failed"), ("/api/local/camera-test", {}, "pc", 409, "refused"),
                    ("/api/local/install-osc", {}, "pc", 409, "refused"), ("/api/local/versions-on", {}, "pc", 409, "refused"),
                    ("/api/local/versions-now", {}, "pc", 409, "refused"), ("/api/local/open-live", {}, "pc", 409, "refused")):
                with self.subTest(path=path, body=body):
                    self.refused(self.answer("POST", path, body, who=who), status, code)
            # Whether AbletonOSC is right is a question. The answer is part of /api/health.
            self.assertEqual(self.answer("POST", "/api/local/detect", {}, who="pc"), (200, {"ok": True, "status": "blocked", "backup": False}))

    def test_a_repair_that_waits_for_live_is_accepted(self):
        with patch.object(server, "DEMO", False), patch.object(server.ableton_setup, "live_program", return_value=None), \
                patch.object(server, "ensure_ableton_osc_installed", return_value={"ok": False, "status": "live_running", "error": "Close Live."}):
            self.assertEqual(self.answer("POST", "/api/local/install-osc", {}, who="pc"), (202, {"ok": True, "status": "live_running", "backup": False}))

    def test_a_recording_in_the_way_says_what_goes_on(self):
        self.rig.camera, self.rig.performance.take, self.rig.is_playing = Mock(test=None), "recording", True
        with patch.object(server, "DEMO", False):
            status, body = self.answer("POST", "/api/camera", {"do": "test"})
        self.refused((status, body), 409, "recording")
        self.assertEqual(body["currentState"], {"take": "recording", "recording": True, "playing": True})

    def test_without_live_a_command_can_be_sent_again_later(self):
        self.rig.connected = False
        response = self.request("POST", "/api/perform", {"type": "setTempo", "bpm": 100})
        self.refused((response.status, json.loads(response.read())), 503, "waiting_for_live")
        self.assertEqual(response.headers["Retry-After"], "2")

    @unittest.skipUnless(shutil.which("node"), "needs Node.js")
    def test_the_pages_read_a_refusal_of_this_pc_and_of_an_older_one(self):
        asked = [{"error": {"code": "refused", "message": "Stop playback first."}}, {"error": "Stop playback first."}, {"ok": False}, None, {"error": {}}]
        for name in ("connect.html", "pair.html"):
            source = (test_pages.ROOT / name).read_text(encoding="utf-8")
            found = re.search(r"^function errorText\(.*?^\}$", source, re.M | re.S).group(0)
            code = found + "\nconsole.log(JSON.stringify(%s.map(function(d) { return errorText(d, 'Try again.'); })));" % json.dumps(asked)
            done = subprocess.run(["node", "-e", code], capture_output=True, text=True, encoding="utf-8", check=True)
            self.assertEqual(json.loads(done.stdout), ["Stop playback first."] * 2 + ["Try again."] * 3, name)
            self.assertNotIn("result.error", source, name)  # Nothing reads the field past it.

    def test_what_nobody_could_read_has_no_name_in_the_log(self):
        """And not the one of the command that came before it over the same connection."""
        self.assertEqual([said["ok"] for said in self.over_one_connection(('{"type":"panic"}', {}), ("[", {}))], [True, False])
        self.assertEqual((server.obs.log.call_args.args, server.obs.log.call_args.kwargs["do"]), (("refused",), ""))


def key():
    return {"Idempotency-Key": str(uuid.uuid4())}


class OnceTests(Case):
    """A command that arrives twice, because an answer got lost or a finger was quick, is carried out once."""

    def setUp(self):
        super().setUp()
        self.did, self.ready = [], threading.Event()
        self.ready.set()
        for target in (patch.object(server, "once", api.Once()), patch.object(self.rig, "perform", side_effect=self.perform)):
            target.start()
            self.addCleanup(target.stop)

    def perform(self, body):
        self.did.append(body)
        self.assertTrue(self.ready.wait(5))

    def test_the_second_one_gets_the_answer_of_the_first(self):
        for path, body in (("/api/perform", {"type": "transpose", "step": 1}), ("/api/songs", {"do": "load", "text": "a"})):
            self.did, self.songs.did, once = [], [], key()
            first = self.answer("POST", path, body, headers=once)
            self.assertEqual(first[0], 200)
            self.rig.version += 1
            self.assertEqual(self.answer("POST", path, body, headers=once), first)
            self.assertEqual(len(self.did + self.songs.did), 1, path)
            self.answer("POST", path, body, headers=key())
            self.answer("POST", path, body)  # Without a key every tap counts, as before.
            self.assertEqual(len(self.did + self.songs.did), 3, path)

    def test_a_refusal_that_is_final_comes_again_too(self):
        once = key()
        with patch.object(self.rig, "perform", side_effect=[ValueError("There is no take to redo."), None]):
            first = self.answer("POST", "/api/perform", {"type": "retake"}, headers=once)
            self.assertEqual(self.answer("POST", "/api/perform", {"type": "retake"}, headers=once), first)

    def test_nobody_knows_how_far_a_failure_got_so_it_is_not_tried_again(self):
        once = key()
        with patch.object(self.rig, "perform", side_effect=[RuntimeError("x"), None]):
            for _ in range(2):
                self.refused(self.answer("POST", "/api/perform", {"type": "panic"}, headers=once), 500, "failed")

    def test_what_was_not_carried_out_may_be_tried_with_the_same_key(self):
        for error, status in ((api.Refused("Finish the take first.", "recording"), 409), (ValueError("Waiting for Ableton Live"), 503)):
            once = key()
            with patch.object(self.rig, "perform", side_effect=[error, None]):
                self.assertEqual([self.answer("POST", "/api/perform", {"type": "play"}, headers=once)[0] for _ in range(2)], [status, 200])

    def test_a_key_belongs_to_one_command(self):
        once = key()
        self.answer("POST", "/api/perform", {"type": "transpose", "step": 1}, headers=once)
        for path, body in (("/api/perform", {"type": "transpose", "step": -1}), ("/api/songs", {"type": "transpose", "step": 1})):
            self.refused(self.answer("POST", path, body, headers=once), 422, "key_reused")
        self.assertEqual((len(self.did), self.songs.did), (1, []))

    def test_a_command_without_a_body_is_not_mixed_up_with_the_one_before_it(self):
        """What a browser repeats often goes over another connection."""
        once = key()
        first = self.over_one_connection(('{"type":"panic"}', key()), (None, once))[1]
        self.assertEqual(self.over_one_connection((None, once)), [first])
        self.assertEqual((first["ok"], len(self.did)), (True, 2))

    def test_only_a_uuid_is_a_key(self):
        for bad in ("1", "x" * 36, str(uuid.uuid4()) + "0"):
            self.refused(self.answer("POST", "/api/perform", {"type": "panic"}, headers={"Idempotency-Key": bad}), 400, "bad_request")
        self.assertEqual(self.did, [])

    def test_five_requests_at_once_carry_out_a_command_once(self):
        self.ready.clear()
        once, answers = key(), queue.Queue()

        def send():
            response = self.request("POST", "/api/perform", {"type": "octave", "step": 1}, headers=once)
            answers.put((response.status, response.headers["Retry-After"], json.loads(response.read())))

        threads = [threading.Thread(target=send) for _ in range(5)]
        for thread in threads:
            thread.start()
        early = [answers.get(timeout=5) for _ in range(4)]
        self.ready.set()
        last = answers.get(timeout=5)
        for thread in threads:
            thread.join(5)
        for status, retry, body in early:
            self.refused((status, body), 409, "busy")
            self.assertEqual(retry, "1")
        self.assertEqual((last[0], len(self.did)), (200, 1))
        self.assertEqual(self.answer("POST", "/api/perform", {"type": "octave", "step": 1}, headers=once), (200, last[2]))
        self.assertEqual(len(self.did), 1)

    def test_an_answer_that_got_lost_on_the_way_is_kept(self):
        once, lost = key(), ConnectionResetError()
        with patch.object(server.Handler, "end_headers", side_effect=lost), self.assertRaises((http.client.HTTPException, OSError)):
            self.answer("POST", "/api/perform", {"type": "transpose", "step": 1}, headers=once)
        self.assertEqual(self.answer("POST", "/api/perform", {"type": "transpose", "step": 1}, headers=once)[0], 200)
        self.assertEqual(len(self.did), 1)

    def test_the_whole_state_is_not_kept_and_comes_as_it_is_then(self):
        once = key()
        self.assertEqual(self.answer("POST", "/api/perform", {"type": "panic", "full": True}, headers=once)[1]["tempo"], 108)
        self.assertEqual([said for _, _, said in server.once.known.values()], [(200, None)])
        self.rig.tempo = 90
        self.assertEqual(self.answer("POST", "/api/perform", {"type": "panic", "full": True}, headers=once)[1]["tempo"], 90)
        self.assertEqual(len(self.did), 1)

    def test_a_phone_that_was_unpaired_does_not_get_the_answer_of_before(self):
        once = key()
        self.answer("POST", "/api/perform", {"type": "panic"}, headers=once)
        with patch.dict(self.http.pairing, control="0" * 24):
            for who in ("stranger", "band"):
                self.assertIn(self.answer("POST", "/api/perform", {"type": "panic"}, headers=once, who=who)[0], (401, 403))

    def test_a_key_is_new_again_after_ten_minutes_and_the_memory_stays_small(self):
        now = [0.0]
        once = api.Once(lambda: now[0])
        self.assertIsNone(once.begin("a", 1))
        once.end("a", (200, b"yes"))
        now[0] = 600
        self.assertEqual(once.begin("a", 1), (200, b"yes"))
        now[0] = 600.1
        self.assertIsNone(once.begin("a", 1))
        once.end("a", (200, b"yes"))
        self.assertIsNone(once.begin("runs", 1))
        for number in range(2000):
            self.assertIsNone(once.begin(number, 1))
            once.end(number, (200, b""))
        self.assertLessEqual(len(once.known), once.MOST + 1)
        with self.assertRaises(api.Refused):  # It still runs. Without it a second one would run beside it.
            once.begin("runs", 1)
        self.assertEqual(once.begin(1999, 1), (200, b""))
        for number in range(20):
            once.begin("big%d" % number, 1)
            once.end("big%d" % number, (200, b" " * 1_000_000))
        self.assertLessEqual(sum(len(said[1]) for _, _, said in once.known.values() if said), once.ROOM + 1_000_000)


class Bridge:
    """stagerig_bridge.py as far as a command waits for it. It answers each numbered request as the test says."""

    def __init__(self, rig):
        self.sent, self.inbox = [], queue.Queue()
        self.says = lambda number: (1, number)
        rig.send_sock, rig.recv_sock = SimpleNamespace(sendto=self.hear), SimpleNamespace(recvfrom=self.next)

    def hear(self, packet, _):
        address, args = server.osc_decode(packet)
        if address in api.NUMBERED:
            self.sent.append((address, *args))
            said = self.says(args[0])
            if said:
                self.answer(address, *said)

    def answer(self, address, *args):
        self.inbox.put(server.osc_encode(address, *args))

    def next(self, _):
        try:
            return self.inbox.get(timeout=.05), None
        except queue.Empty:
            raise socket.timeout from None


class StrictTests(Case):
    """The commands with names of their own. They say what Live said, and not only that a packet went out."""

    def setUp(self):
        super().setUp()
        for target in (patch.object(server, "DEMO", False), patch.object(server, "once", api.Once()),
                       patch.object(server, "live_says", api.LiveAnswers()),
                       patch.object(server, "LIVE_WAIT", 5)):  # Longer than ever needed, or a busy PC would fail here by chance.
            target.start()
            self.addCleanup(target.stop)
        self.live = Bridge(self.rig)
        self.take = self.rig.performance = Performance(self.rig)
        self.take.receive("/stagerig/status", [1, 1, 1, 0, 0, 0])
        self.stat("idle", 0)
        listens = threading.Thread(target=self.rig._recv_loop, daemon=True)
        listens.start()
        self.addCleanup(listens.join, 5)
        self.addCleanup(setattr, self.rig, "_running", False)

    def stat(self, state, number):
        self.take.receive("/stagerig/stat_take", [1, number, state, 0.0, 128.0, 0.0, ""])

    def review(self):
        """A take is over and waits for Keep or Redo."""
        self.assertEqual(self.post("/api/record/start")[0], 200)
        self.stat("recording", self.live.sent[-1][1])
        self.stat("review", self.live.sent[-1][1])
        self.live.sent.clear()

    def post(self, path, headers=None, **body):
        return self.answer("POST", path, body, headers=headers or key())

    def test_they_need_a_key_and_the_older_commands_do_not(self):
        with patch.object(self.rig, "perform") as perform:
            for path in server.STRICT:
                self.refused(self.answer("POST", path, {}), 400, "key_required")
            perform.assert_not_called()
            self.assertEqual(self.answer("POST", "/api/perform", {"type": "stopTake"})[0], 200)
        self.assertEqual(self.songs.did, [])

    def test_each_is_another_name_of_the_one_way_there_is(self):
        with patch.object(self.rig, "perform") as perform:
            for path, kind in (("/api/take/stop", "stopTake"), ("/api/track/delete", "deleteTrack")):
                self.assertEqual(self.post(path, track=3, identity="1/7", name="Organ", type="panic"), (200, {"ok": True, "version": 0}))
                perform.assert_called_with({"track": 3, "identity": "1/7", "name": "Organ", "type": kind})
        self.assertEqual(self.post("/api/record/start", bars=1)[0], 200)
        self.assertEqual(self.live.sent[-1][2], "record")
        self.stat("review", self.live.sent[-1][1])
        self.assertEqual(self.post("/api/take/redo", bars=1)[0], 200)
        self.assertEqual(self.live.sent[-1][2:], ("redo", 1))
        self.assertEqual(self.post("/api/take/stop")[0], 200)
        self.assertEqual(self.live.sent[-1][2], "stop")

    def test_a_no_from_live_is_a_refusal_with_its_reason(self):
        for reason, code in (("Stop playback first.", "refused"), ("Stop the recording first.", "recording"),
                             (server.live_picture.GONE, "stale")):
            self.live.says = lambda number: (0, number, reason)
            status, body = self.post("/api/record/start")
            self.assertEqual(self.refused((status, body), 409, code), reason)
            self.assertEqual("currentState" in body, code == "recording")
            self.assertIn(("live-refused",), [call.args for call in server.obs.log.call_args_list])

    def test_live_that_says_nothing_is_no_success_and_its_late_answer_still_counts(self):
        self.live.says = lambda number: None
        once = key()
        with patch.object(server, "LIVE_WAIT", .05):
            for _ in range(2):  # The second one looks again. It doesn't start a second recording.
                response = self.request("POST", "/api/record/start", {}, headers=once)
                self.refused((response.status, json.loads(response.read())), 503, "waiting_for_live")
                self.assertEqual(response.headers["Retry-After"], "2")
        self.live.answer("/stagerig/take", 1, self.live.sent[0][1])
        self.assertEqual(self.post("/api/record/start", once), (200, {"ok": True, "version": self.rig.version}))
        self.assertEqual(self.post("/api/record/start", once)[0], 200)
        self.assertEqual(len(self.live.sent), 1)

    def test_only_one_of_two_tries_waits_for_the_late_answer(self):
        """Both would answer for the same key, and the second of them would find that it is gone."""
        self.live.says, once, found = lambda number: None, key(), queue.Queue()
        with patch.object(server, "LIVE_WAIT", .05):
            self.refused(self.post("/api/record/start", once), 503, "waiting_for_live")
        tries = [threading.Thread(target=lambda: found.put(self.post("/api/record/start", once))) for _ in range(2)]
        for one in tries:
            one.start()
        self.refused(found.get(timeout=4), 409, "busy")
        self.live.answer("/stagerig/take", 0, self.live.sent[0][1], "Stop playback first.")
        self.assertEqual(self.refused(found.get(timeout=4), 409, "refused"), "Stop playback first.")
        for one in tries:
            one.join(5)
        self.assertEqual(len(self.live.sent), 1)

    def test_live_may_answer_before_the_packet_has_left(self):
        read = threading.Event()
        self.rig.send_sock = SimpleNamespace(sendto=lambda packet, to: (self.live.hear(packet, to), read.wait(5)))
        with patch.object(self.rig, "_receive", side_effect=lambda *_: read.set()):
            self.assertEqual(self.post("/api/record/start")[0], 200)

    def test_requests_that_live_never_answers_do_not_pile_up(self):
        says = api.LiveAnswers()
        for number in range(1000):
            says.sent("/stagerig/take", (number, "record"))
        for number, reason in ((0, ""), (999, "No.")):  # The oldest is forgotten, the newest is not.
            with says.heard("/stagerig/take", (0, number, "No.")) as refused:
                self.assertEqual(refused, reason)

    def test_one_packet_of_live_can_carry_an_answer_and_other_news(self):
        says, api.flow.id = api.LiveAnswers(), "a1"
        self.addCleanup(setattr, api.flow, "id", "")
        says.sent("/stagerig/take", (7, "record"))
        for address, args, number in (("/stagerig/take", (1, 7), "a1"), ("/live/test", ("ok",), "")):
            with says.heard(address, args):
                self.assertEqual(api.flow.id, number)

    def test_nobody_else_waits_while_a_command_waits_for_live(self):
        self.live.says, answers = lambda number: None, queue.Queue()
        waits = threading.Thread(target=lambda: answers.put(self.post("/api/record/start")))
        waits.start()
        until(lambda: self.live.sent)
        for lock in (self.rig.lock, self.rig.sse_lock):
            self.assertTrue(lock.acquire(timeout=2))
            lock.release()
        self.assertEqual(self.answer("GET", "/api/state")[0], 200)
        self.assertTrue(answers.empty())
        self.live.answer("/stagerig/take", 1, self.live.sent[0][1])
        waits.join(5)
        self.assertEqual(answers.get_nowait()[0], 200)

    def test_a_recording_that_runs_is_in_the_way(self):
        self.assertEqual(self.post("/api/record/start")[0], 200)
        for state in ("countIn", "recording"):
            self.stat(state, self.live.sent[0][1])
            for path in ("/api/record/start", "/api/take/redo", "/api/track/delete", "/api/song/delete"):
                status, body = self.post(path)
                self.refused((status, body), 409, "recording")
                self.assertEqual(body["currentState"], {"take": state, "recording": True, "playing": False})
        self.assertEqual((len(self.live.sent), self.songs.did), (1, []))

    def test_a_double_tap_records_once(self):
        """Two taps are two keys. Two phones at the same moment are the same."""
        found = queue.Queue()
        taps = [threading.Thread(target=lambda: found.put(self.post("/api/record/start", step=self.take.take_step)[0])) for _ in range(2)]
        for tap in taps:
            tap.start()
        for tap in taps:
            tap.join(5)
        self.assertEqual(sorted((found.get(), found.get())), [200, 409])
        self.assertEqual(len(self.live.sent), 1)

    def test_a_tap_on_an_older_picture_says_so(self):
        self.review()
        for path in ("/api/record/start", "/api/take/redo"):
            self.refused(self.post(path, step=self.take.take_step - 1), 409, "stale")
        self.assertEqual(self.live.sent, [])

    def test_stop_is_done_when_nothing_runs(self):
        self.assertEqual(self.post("/api/take/stop")[0], 200)
        self.assertEqual(self.live.sent, [])

    def test_a_take_that_waits_for_the_camera_is_on_its_way(self):
        self.rig.camera = Mock(trouble=Mock(return_value=""), roll=Mock(return_value="film1"))
        self.assertEqual(self.post("/api/record/start", film=True)[0], 200)
        self.assertEqual(self.live.sent, [])
        self.assertEqual(server.obs.log.call_args.kwargs["reason"], "the camera goes first")
        status, body = self.post("/api/record/start", film=True)
        self.refused((status, body), 409, "recording")
        self.assertEqual(body["currentState"]["take"], "countIn")

    def test_without_live_nothing_is_started(self):
        self.rig.connected = False
        for path in ("/api/record/start", "/api/take/redo", "/api/take/stop", "/api/track/delete"):
            response = self.request("POST", path, {}, headers=key())
            self.refused((response.status, json.loads(response.read())), 503, "waiting_for_live")
            self.assertEqual(response.headers["Retry-After"], "2")
        self.assertEqual(self.live.sent, [])

    def test_a_song_that_has_to_be_fetched_is_accepted_and_its_job_has_an_address(self):
        for asked in ({"text": "Northbound"}, {"source": "yt:abcdefghijk"}, {"item": "i_1"}):
            with patch.object(self.songs, "do", return_value={"ok": True, "item": "i_1", "job": "j_7", "home": {}}) as do:
                self.assertEqual(self.post("/api/song/load", **asked), (202, {"ok": True, "jobId": "j_7", "statusUrl": "/api/jobs/j_7"}))
                do.assert_called_once_with({**asked, "do": "grab"}, local=False)
        with patch.object(self.songs, "do", return_value={"ok": True, "item": "i_1", "home": {}}):
            self.assertEqual(self.post("/api/song/load", item="i_1"), (200, {"ok": True, "item": "i_1"}))

    def test_a_song_is_deleted_by_its_number(self):
        self.assertEqual(self.post("/api/song/delete", rendition="r_aaaaaaaaaaaa")[0], 200)
        self.assertEqual(self.songs.did, [({"rendition": "r_aaaaaaaaaaaa", "do": "delete"}, False)])

    def test_songs_that_are_not_there_yet_can_be_asked_again(self):
        self.rig.songs = None
        for path in ("/api/song/load", "/api/song/delete"):
            self.refused(self.post(path), 503, "not_ready")

    def log(self):
        """The real log instead of the stand-in, to see which lines belong together."""
        log = server.Observability()
        patcher = patch.object(server, "obs", log)
        patcher.start()
        self.addCleanup(patcher.stop)
        return log

    def test_one_number_leads_from_the_answer_to_everything_that_was_done(self):
        log = self.log()
        self.live.says = lambda number: (0, number, "Stop playback first.")
        with patch.object(self.rig, "_receive", side_effect=lambda *_: log.log("noticed")):
            number = self.post("/api/record/start")[1]["error"]["requestId"]
            self.assertEqual([line["event"] for line in log.recent if line.get("flowId") == number], ["noticed", "live-refused", "refused"])
            seen = len(log.recent)
            self.live.answer("/live/test")
            self.live.answer("/stagerig/take", 0, 99, "Nobody asked for this.")
            end = time.monotonic() + 5
            while len(log.recent) < seen + 2 and time.monotonic() < end:
                time.sleep(.005)
        self.assertEqual([(line["event"], line.get("flowId")) for line in log.recent[seen:]], [("noticed", None)] * 2)

    def test_a_failure_over_an_answer_of_live_has_the_number_of_the_request(self):
        log = self.log()
        with patch.object(self.rig, "_receive", side_effect=KeyError("take")):
            self.assertEqual(self.post("/api/record/start")[0], 200)  # Live has taken it all the same.
            self.live.inbox.put(b"no message")  # And what comes next is nobody's request.
            end = time.monotonic() + 5
            while len(log.recent) < 3 and time.monotonic() < end:
                time.sleep(.005)
        lines = {(line.get("type"), line["event"]): line.get("flowId") for line in log.recent}
        self.assertEqual(lines["KeyError", "error"], lines[None, "command-done"])
        self.assertEqual([number for (kind, event), number in lines.items() if event == "error" and kind != "KeyError"], [None])

    def test_what_was_done_has_a_line_too(self):
        log, seen = self.log(), []
        with patch.object(self.rig, "_receive", side_effect=lambda *_: seen.append(api.flow.id)):
            self.assertEqual(self.post("/api/record/start")[0], 200)
        line = log.recent[-1]
        self.assertEqual((line["event"], line["do"], [line["flowId"]]), ("command-done", "recordTake", seen))
        with patch.object(self.songs, "do", return_value={"ok": True, "job": "j_0123456789ab"}):
            self.assertEqual(self.post("/api/song/load", text="Harbour Lights")[0], 202)
        line = log.recent[-1]
        self.assertEqual((line["event"], line["do"], line["job"]), ("command-done", "grab", "j_0123456789ab"))
        self.assertNotEqual(line["flowId"], seen[0])

    def test_the_numbered_requests_are_those_of_the_script_in_live(self):
        """The script lists what it answers with the number, also when it refuses."""
        source = (test_pages.ROOT / "stagerig_bridge.py").read_text(encoding="utf-8")
        listed = re.findall(r'"(/stagerig/\w+)"', re.search(r"numbered = address in \((.*?)\)", source, re.S).group(1))
        self.assertIn("/stagerig/take", listed)
        # The sound of a take is asked for again and again until it is there.
        self.assertLessEqual(set(listed) - {"/stagerig/sound"}, set(api.NUMBERED))


class ListTests(Case):
    def pages(self, path, between=lambda: None):
        """Everything that a phone gets that reads page after page."""
        items, cursor = [], ""
        for _ in range(20):
            status, page = self.answer("GET", path + cursor)
            self.assertEqual((status, set(page)), (200, {"items", "nextCursor"}))
            items += page["items"]
            if page["nextCursor"] is None:
                return items
            self.assertRegex(page["nextCursor"], "^[A-Za-z0-9_-]+$")  # It goes into an address as it is.
            cursor = "&cursor=" + page["nextCursor"]
            between()
        self.fail("The list never ends.")

    @staticmethod
    def take(number, **more):
        # Four of them within the same second.
        return {"id": number, "name": "Take %d" % number, "at": 9000 + number // 4, "song": "", "gone": False, "start": 0.0, "end": 8.0,
                "on": True, **more}

    def test_all_takes_come_once_while_the_list_moves(self):
        performance, camera = self.rig.performance, self.rig.camera
        performance.book = [self.take(n) for n in range(140, 0, -1)]
        newest = iter(range(141, 200))

        def between():
            self.rig.performance.book = [self.take(next(newest))] + [
                dict(take, gone=take["gone"] or take["id"] == 20, on=False) for take in self.rig.performance.book]

        shown = self.pages("/api/takes?limit=50", between)
        self.assertEqual([take["id"] for take in shown], [n for n in range(140, 0, -1) if n != 20])
        self.rig.camera = Mock(has_video=lambda number: number == 140)
        first = self.answer("GET", "/api/takes?limit=5")[1]["items"]
        self.assertEqual([take["video"] for take in first if take["id"] in (140, 141)], [False, True])
        self.rig.camera = camera

    def test_a_list_of_takes_that_live_has_not_told_yet_is_not_empty(self):
        self.rig.performance.book = None
        self.refused(self.answer("GET", "/api/takes"), 503, "waiting_for_live")
        self.rig.performance.book = []
        self.assertEqual(self.answer("GET", "/api/takes"), (200, {"items": [], "nextCursor": None}))

    def test_a_page_has_fifty_rows_and_never_more_than_a_hundred(self):
        self.rig.performance.book = [self.take(n) for n in range(150)]
        for asked, many in (("", 50), ("?limit=1", 1), ("?limit=100", 100), ("?limit=5000", 100)):
            self.assertEqual(len(self.answer("GET", "/api/takes" + asked)[1]["items"]), many)

    def test_a_full_last_page_is_the_last_one(self):
        self.rig.performance.book = [self.take(n) for n in range(10)]
        first = self.answer("GET", "/api/takes?limit=5")[1]
        last = self.answer("GET", "/api/takes?limit=5&cursor=" + first["nextCursor"])[1]
        self.assertEqual((len(last["items"]), last["nextCursor"]), (5, None))

    def test_a_cursor_that_is_not_ours_is_a_bad_request(self):
        self.rig.performance.book = [self.take(n) for n in range(9)]
        for asked in ("limit=x", "limit=0", "limit=-1", "cursor=%%%", "cursor=AAAA", "cursor=WzEsImEiXQ", "cursor=NQ", "cursor=eyJhIjogMX0",
                      "cursor=" + "Wy" * 3000):
            self.refused(self.answer("GET", "/api/takes?" + asked), 400, "bad_request")

    def test_all_songs_come_once_whatever_is_played_meanwhile(self):
        shelf = library.Library(Path(self.folder, "library"), Path(self.folder, "Music"))
        songs = song.Songs(self.rig, shelf, Mock(output=shelf.output, base=Path(self.folder, "app", "studio")))
        self.addCleanup(songs.close)
        self.rig.use_songs(songs)
        self.rig.connected = False

        def name(kind, number):
            return kind + hashlib.sha256(b"%d" % number).hexdigest()[:12]

        def add(number):
            shelf.data["recordings"][name("s_", number)] = {
                "source": "file:" + "0" * 12, "title": "Song %d" % number, "artist": "", "upload": "", "seconds": 60, "frames": 2646000,
                "print": [], "added": 1000 + number // 3}
            shelf.data["versions"][name("r_", number)] = {
                "recording": name("s_", number), "wants": [],
                "made": {"offset": 0.0, "downbeat": 0.0, "meter": [4, 4], "factor": 1.0, "bpm": 120.0, "lock": True, "pitch": 0, "mute": [],
                         "renderer": 2},
                "wav": {"name": "x.wav", "size": 1, "frames": 2646000, "sha256": "", "mtime_ns": 0, "checked": 0},
                "charts": {"fast": "", "pro": ""}, "key": "C", "used": 0, "damaged": False, "review": 0}

        with patch.object(server, "DEMO", False):
            self.assertEqual(self.pages("/api/library/songs?limit=7"), [])  # And the library is open now.
            for number in range(40):
                add(number)
            more = iter(range(40, 60))

            def between():
                add(next(more))
                shelf.data["versions"].pop(name("r_", 0), None)
                for version in shelf.data["versions"].values():
                    version["used"] += 1

            rows = self.pages("/api/library/songs?limit=7", between)
            page = api.page
            with patch.object(api, "page", side_effect=lambda *asked: (page(*asked), shelf.data["versions"].pop(name("r_", 39)))[0]):
                late = self.answer("GET", "/api/library/songs?limit=100")[1]["items"]  # Deleted while the page is put together.
        self.assertNotIn("", {row["title"] for row in late})
        self.assertEqual({row["title"] for row in rows}, {"Song %d" % n for n in range(1, 40)})
        self.assertEqual(len(rows), 39)
        self.assertEqual(rows[0]["rendition"], rows[0]["id"])

    def test_the_demo_and_a_pc_without_songs(self):
        shown = [{"id": "r_%d" % n, "title": "Song %d" % n, "artist": "", "state": "offline"} for n in range(9)]
        with patch.object(self.songs, "pc", return_value={"songs": shown}):
            self.assertEqual(sorted(row["id"] for row in self.pages("/api/library/songs?limit=4")), [row["id"] for row in shown])
        self.rig.songs = None
        self.refused(self.answer("GET", "/api/library/songs"), 503, "not_ready")

    def test_a_job_can_be_asked_for_by_its_number_until_it_is_forgotten(self):
        store = JobStore()
        fetch, chords, video = (store.want(kind, "i_1", "Northbound") for kind in ("download", "chords", "render"))
        store.step(chords["id"], state="running", stage="chords", percent=40)
        store.end(video["id"], "done")
        with patch.object(server, "jobs", store):
            status, seen = self.answer("GET", "/api/jobs")
            self.assertEqual((status, [job["id"] for job in seen["items"]]), (200, [fetch["id"], chords["id"]]))
            status, seen = self.answer("GET", "/api/jobs/" + chords["id"])
            self.assertEqual(set(seen), {"id", "kind", "item", "title", "state", "stage", "percent", "code", "text", "asked", "changed"})
            self.assertEqual((status, seen["state"], seen["stage"], seen["percent"]), (200, "running", "chords", 40))
            self.assertEqual(self.answer("GET", "/api/jobs/" + video["id"])[1]["state"], "done")
            for unknown in ("j_000000000000", "", "x/y"):
                self.refused(self.answer("GET", "/api/jobs/" + unknown), 404, "not_found")

    def test_the_lists_are_for_the_player_only(self):
        for path in ("/api/jobs", "/api/jobs/j_000000000000", "/api/takes", "/api/library/songs"):
            self.refused(self.answer("GET", path, who="band"), 403, "forbidden")
            self.refused(self.answer("GET", path, who="stranger"), 401, "not_paired")

    def test_the_jobs_are_read_at_the_start_and_saved_at_the_end(self):
        """The demo keeps its own in memory. The file belongs to the Third Hand that may run beside it."""
        for demo in (False, True):
            store, net = Mock(), Mock()
            with patch.object(server, "jobs", store), patch.object(server, "network", net), \
                    patch.object(server, "DEMO", demo), patch.object(server, "HTTP_PORT", 0), \
                    patch.object(server, "http_srv"), patch.object(server, "RigController"), patch.object(server, "hardware"), \
                    patch.object(server, "StageHTTPServer") as web, patch.object(server.Camera, "was_on", return_value=False), \
                    patch.object(server.threading, "excepthook"), \
                    patch.object(server.threading, "Thread", lambda target, **_: Mock(start=target)):
                web.return_value.serve_forever.side_effect = KeyboardInterrupt
                with self.assertRaises(KeyboardInterrupt):
                    server.run_server(0)
                self.assertIs(threading.excepthook, server.thread_failed)
            self.assertEqual([call[0] for call in store.mock_calls], ["close"] if demo else ["open", "close"])
            net.start.assert_called_once_with(internet=not demo)  # Nobody asks YouTube in the demo.
            net.close.assert_called_once_with()


def frame(data=b"", kind=1, last=True, size=None):
    """One frame as a browser sends it, always masked. size: what it says about itself, if that isn't true."""
    size, mask = len(data) if size is None else size, b"\x11\x22\x33\x44"
    first = last << 7 | kind
    head = struct.pack(">BB", first, 128 | size) if size < 126 else struct.pack(">BBH", first, 254, size) if size < 65536 \
        else struct.pack(">BBQ", first, 255, size)
    return head + mask + bytes(byte ^ mask[i % 4] for i, byte in enumerate(data))


class Phone:
    """The phone's end of a WebSocket."""

    def __init__(self, sock, path, **headers):
        sock.settimeout(5)
        self.sock, self.file = sock, sock.makefile("rb")
        send = {"Host": "stage.test", "Origin": "http://stage.test", "Connection": "keep-alive, Upgrade", "Upgrade": "websocket",
                "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==", **headers}
        lines = [f"GET {path} HTTP/1.1", *(f"{name}: {value}" for name, value in send.items() if value), "", ""]
        sock.sendall("\r\n".join(lines).encode())
        self.status = int(self.file.readline().split()[1])
        self.headers = http.client.parse_headers(self.file)

    def say(self, said):
        self.sock.sendall(frame(json.dumps(said).encode()))

    def hear(self):
        """What kind of frame it is and what it says. The end of the connection is (None, b"")."""
        head = self.file.read(2)
        if len(head) < 2:
            return None, b""
        size = head[1]
        if size > 125:
            size = int.from_bytes(self.file.read(2 if size == 126 else 8), "big")
        data = self.file.read(size)
        return head[0], json.loads(data) if head[0] == 129 else data


class Jealous:
    """A connection that notices when two threads use it at once, and when one waits for the phone while it keeps the other one out."""

    def __init__(self, sock):
        self.sock, self.inside, self.wrong, self.rounds = sock, threading.Lock(), [], 0
        self.fileno, self.settimeout = sock.fileno, sock.settimeout

    def alone(self, do, *args):
        free = self.inside.acquire(blocking=False)
        if not free:
            self.wrong.append("two at once")
        try:
            time.sleep(.0002)  # So that the other one has the time to come in.
            return do(*args)
        finally:
            if free:
                self.inside.release()

    def recv(self, size):
        if self.sock.gettimeout() != 0:
            self.wrong.append("it waits")
        self.rounds += 1
        if self.rounds % 3 == 0:
            raise ssl.SSLWantReadError()  # Only half of a TLS record has arrived.
        return self.alone(self.sock.recv, 5)

    def sendall(self, data):
        return self.alone(self.sock.sendall, data)


class CameraPage(server.CameraHandler):
    """CameraHandler.do_GET needs the three lines about /api/ws."""

    def do_GET(self):
        path = self.path.partition("?")[0]
        if path == "/api/ws" and self._role():
            self._websocket(lambda gone: api.numbers(self.server.camera, lambda: gone() or not self._role()),
                            lambda said: {"clock": said["clock"], "pc": time.perf_counter()} if "clock" in said else None, "https://")
        else:
            super().do_GET()


class SocketTests(Case):
    """What a phone hears over /api/ws, on both servers."""
    BYE = 0x88  # The kind of the last frame. A number in it says why.

    def setUp(self):
        super().setUp()
        self.addCleanup(self.nobody_is_left)

    def nobody_is_left(self):
        until(lambda: not any(thread.name == "ws-read" for thread in threading.enumerate()))

    def phone(self, path="/api/ws", port=None, wrap=lambda sock: sock, **headers):
        headers = {"Cookie": "stagerig=" + self.http.pairing["control"], **{name.replace("_", "-"): value for name, value in headers.items()}}
        phone = Phone(wrap(socket.create_connection(("127.0.0.1", port or self.http.server_port))), path, **headers)
        self.addCleanup(phone.sock.close)
        self.addCleanup(phone.file.close)
        return phone

    def camera_phone(self, wrap=lambda sock: sock, secure=None):
        self.eye = SimpleNamespace(code="a" * 22, number=7, cond=threading.Condition())
        web = server.PlainServer(("127.0.0.1", 0), CameraPage)
        if secure:
            web.socket = secure.wrap_socket(web.socket, server_side=True)
        web.camera, web.daemon_threads = self.eye, False
        threading.Thread(target=web.serve_forever, args=(.02,), daemon=True).start()
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        self.addCleanup(self.news, code="gone", number=0)
        return self.phone(port=web.server_port, wrap=wrap, Origin="https://stage.test", Cookie="stagerig_camera=" + self.eye.code)

    def news(self, **more):
        with self.eye.cond:
            self.eye.__dict__.update({"number": self.eye.number + 1, **more})
            self.eye.cond.notify_all()

    def stir(self):
        """Nobody has to wait for the next thing that happens on the Stage."""
        with self.rig.sse_lock:
            for q in self.rig.sse_clients:
                q.put_nowait(server.Message(""))

    def test_a_phone_hears_what_the_stream_says(self):
        self.play(0.0)
        for asked, first in (("", ["state"]), ("?songs=1", ["state", "song", "library"])):
            stream, phone = self.stream("/api/events" + asked), self.phone("/api/ws" + asked)
            self.assertEqual((phone.status, phone.headers["Upgrade"], phone.headers["Connection"], phone.headers["Content-Length"]),
                             (101, "websocket", "Upgrade", None))
            self.assertEqual(phone.headers["Sec-WebSocket-Accept"], "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")  # The example of the standard.
            for expected in (*first, "patch", "clock"):
                if expected == "patch":
                    self.rig.tempo += 1
                    self.rig._broadcast_now()
                elif expected == "clock":
                    self.play(self.rig.performance.song_time + 4.0)
                (name, data), (kind, said) = self.event(stream), phone.hear()
                for one in (data, said["data"]) if name == "clock" else ():  # Each phone hears when its own message was written.
                    self.assertTrue(one.pop("sent") > 0 <= one.pop("age"))
                self.assertEqual((name, kind, said), (expected, 129, {"event": name, "data": data}))

    def test_a_quiet_stage_says_that_it_is_still_there(self):
        with patch.object(queue.Queue, "get", side_effect=[queue.Empty, server.Message("")]):
            self.assertEqual(self.phone().hear(), (129, {"event": "ping", "data": 1}))

    def test_nobody_else_gets_one(self):
        """A browser lets every website open one, and sends the cookie of the phone with it."""
        for status, code, headers in ((401, "not_paired", {"Cookie": ""}), (403, "forbidden", {"Cookie": "stagerig=" + self.http.pairing["band"]}),
                                      (403, "forbidden", {"Origin": "http://other.test"}), (403, "forbidden", {"Origin": "https://stage.test"}),
                                      (403, "forbidden", {"Origin": ""}), (400, "bad_request", {"Upgrade": ""}),
                                      (400, "bad_request", {"Sec_WebSocket_Version": "8"}), (400, "bad_request", {"Sec_WebSocket_Key": ""})):
            with self.subTest(headers):
                phone = self.phone(**headers)
                self.refused((phone.status, json.loads(phone.file.read(int(phone.headers["Content-Length"])))), status, code)
        self.assertFalse(self.rig.sse_clients)

    def test_a_goodbye_gets_one_back_and_frees_the_place(self):
        phone = self.phone()
        phone.hear()
        self.assertEqual(len(self.rig.sse_clients), 1)
        phone.sock.sendall(frame(struct.pack(">H", 1000), 8))
        self.assertEqual(phone.hear(), (self.BYE, struct.pack(">H", 1000)))
        self.stir()
        self.assertEqual(phone.hear(), (None, b""))
        self.assertFalse(self.rig.sse_clients)

    def test_a_phone_that_hangs_up_without_a_word_frees_the_place_too(self):
        phone = self.phone()
        phone.hear()
        phone.file.close()
        phone.sock.close()
        self.nobody_is_left()
        self.stir()
        until(lambda: not self.rig.sse_clients)

    def test_an_unpaired_phone_hears_why_it_ends(self):
        phone = self.phone()
        phone.hear()
        self.end_streams()
        self.assertEqual(phone.hear(), (self.BYE, struct.pack(">H", 4403)))
        phone.say({"clock": 1})  # It was on its way already.
        phone.sock.sendall(frame(struct.pack(">H", 4403), 8))
        self.assertEqual(phone.hear(), (None, b""))

    def test_a_phone_that_never_answers_a_goodbye_is_not_waited_for(self):
        with patch.object(api.Wire, "GOODBYE", .05):
            phone = self.phone()
            phone.hear()
            self.end_streams()
            self.assertEqual([phone.hear()[0], phone.hear()[0]], [self.BYE, None])

    def test_whoever_breaks_the_rules_is_let_go_with_the_reason(self):
        """Of what is too long only the head is sent: a connection that closes with unread bytes takes the reason along on Windows."""
        for why, sent, code in (("not masked", b"\x81\x02{}", 1002), ("a picture", frame(b"{}", 2), 1002), ("an unknown kind", frame(b"{}", 3), 1002),
                                ("a long ping", frame(b"x" * 126, 9), 1002), ("too long", frame(size=65537), 1009),
                                ("it says it is endless", frame(size=1 << 62), 1009),
                                ("too long in pieces", frame(b"1" * 40000, last=False) + frame(kind=0, size=40000), 1009),
                                ("no JSON", frame(b"{"), 1007), ("no text", frame(b'"\xff"'), 1007), ("too deep", frame(b"[" * 60000), 1007)):
            with self.subTest(why):
                phone = self.camera_phone()
                self.assertEqual(phone.hear(), (129, {"news": 7}))
                phone.sock.sendall(sent)
                self.assertEqual(phone.hear(), (self.BYE, struct.pack(">H", code)))
                self.news()

    def test_the_camera_asks_for_the_time_and_hears_of_news(self):
        phone = self.camera_phone()
        self.assertEqual(phone.hear(), (129, {"news": 7}))
        before = time.perf_counter()
        self.news()
        self.assertEqual(phone.hear(), (129, {"news": 8}))
        self.assertLess(time.perf_counter() - before, 1)  # Now, and not after the quiet while.
        before = time.perf_counter()
        phone.say({"clock": 5})
        kind, said = phone.hear()
        self.assertEqual((kind, said["clock"]), (129, 5))
        self.assertTrue(before <= said["pc"] <= time.perf_counter())
        phone.say(["clock"])  # A newer page may say more than this server understands.
        phone.say({"hello": 1})
        phone.sock.sendall(frame(b"are you there", 9))
        self.assertEqual(phone.hear(), (0x8A, b"are you there"))
        phone.sock.sendall(frame(b'{"clo', last=False) + frame(b"", 9) + frame(b"", 10) + frame(b'ck": "x"}', 0))
        self.assertEqual(phone.hear(), (0x8A, b""))
        self.assertEqual(phone.hear()[1]["clock"], "x")
        self.news(code="b" * 22)
        self.assertEqual(phone.hear(), (self.BYE, struct.pack(">H", 4403)))

    def test_a_quiet_pc_is_no_dead_link_for_the_camera(self):
        """The same number comes again after a while."""
        eye, gone = SimpleNamespace(number=7, cond=threading.Condition()), iter([False, False, True])
        self.assertEqual(list(api.numbers(eye, lambda: next(gone), .01)), [b'{"news":7}', b'{"news":7}'])

    def test_one_thread_at_a_time_uses_the_connection_and_none_waits_inside(self):
        """Over TLS on Windows the thread that reads would otherwise never hear anything again. Linux doesn't mind, so a stand-in watches."""
        ours, theirs = socket.socketpair()
        self.addCleanup(theirs.close)
        self.addCleanup(ours.close)

        def phone():
            for n in range(100):
                theirs.sendall(frame(b'{"n": %d}' % n))
            theirs.sendall(frame(b"", 8))
            while theirs.recv(65536):
                pass

        def news(gone):
            while not gone():
                yield b"7"

        threading.Thread(target=phone, daemon=True).start()
        line, heard = Jealous(ours), []
        api.Wire(line).run(news, lambda said: heard.append(said["n"]) or said)
        self.assertEqual((heard, line.wrong), (list(range(100)), []))

    def test_nothing_follows_a_message_that_got_stuck(self):
        for error in (TimeoutError("timed out"), ConnectionResetError()):
            ours, theirs = socket.socketpair()
            with contextlib.closing(ours), contextlib.closing(theirs):
                line = Mock(fileno=ours.fileno, recv=ours.recv, settimeout=ours.settimeout, sendall=Mock(side_effect=[None, error]))
                api.Wire(line).run(lambda gone: [b"1", b"2", b"3"])
                self.assertEqual(line.sendall.call_count, 2)

    def test_a_phone_that_takes_nothing_any_more_is_given_up(self):
        ours, theirs = socket.socketpair()
        self.addCleanup(theirs.close)
        self.addCleanup(ours.close)
        heard = threading.Event()

        def news(gone):
            heard.wait(5)
            while not gone():
                yield b"1" * 65536

        with patch.object(api.Wire, "PATIENCE", .05):
            theirs.sendall(frame(b"{}"))
            one = threading.Thread(target=api.Wire(ours).run, args=(news, lambda said: heard.set()), daemon=True)
            one.start()
            one.join(5)
        self.assertFalse(one.is_alive())

    def test_a_failure_of_our_own_leaves_no_thread(self):
        ours, theirs = socket.socketpair()
        with contextlib.closing(ours), contextlib.closing(theirs), self.assertRaises(ZeroDivisionError):
            api.Wire(ours).run(lambda gone: (1 // 0 for _ in "x"))
        self.assertFalse([thread for thread in threading.enumerate() if thread.name == "ws-read"])

    @unittest.skipUnless(x509, "needs cryptography")
    def test_both_talk_at_the_same_time_over_https(self):
        here, there = certificate(self.folder)
        phone = self.camera_phone(lambda sock: there.wrap_socket(sock, server_hostname="127.0.0.1"), here)
        threading.Thread(target=lambda: [self.news() for _ in range(300)], daemon=True).start()
        for n in range(300):
            phone.say({"clock": n})
        clock, news = [], []
        while len(clock) < 300 or news[-1:] != [307]:
            said = phone.hear()[1]
            if "clock" in said:
                clock.append(said["clock"])
            else:
                news.append(said["news"])
        self.assertEqual((clock, news), (list(range(300)), sorted(news)))


def routes(handler) -> set:
    """(method, route) for everything that a handler looks for in its own code. A route that ends with a star takes names there."""
    parts = {part.name: part for part in ast.parse(textwrap.dedent(inspect.getsource(handler))).body[0].body if isinstance(part, ast.FunctionDef)}
    found = set()

    def names(node):
        """The right side of a comparison."""
        if isinstance(node, ast.BinOp):  # "/pair/" and then the code.
            return [node.left.value + "*"]
        if isinstance(node, (ast.Name, ast.Attribute)):
            return getattr(server, node.id) if isinstance(node, ast.Name) else getattr(handler, node.attr)
        value = ast.literal_eval(node)
        return [value] if isinstance(value, str) else value

    def read(part, method):
        for node in ast.walk(parts[part]):
            if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name) and node.left.id in ("path", "action"):
                folder = "/api/local/" if node.left.id == "action" else ""
                found.update((method, folder + name) for name in names(node.comparators[0]))
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "startswith" and getattr(node.func.value, "id", "") == "path":
                    found.add((method, node.args[0].value + "*"))
                elif node.func.attr in parts and any(getattr(given, "id", "") == "path" for given in node.args):
                    read(node.func.attr, method)

    for part in parts:
        if part.startswith("do_"):
            read(part, part[3:])
    # Where other routes begin the same way, the code only sorts them there.
    return {(method, route) for method, route in found
            if not route.endswith("*") or not any(kind == method and other != route and other.startswith(route[:-1]) for kind, other in found)}


class DescriptionTests(Case):
    """openapi.json against the program."""

    def operations(self, scheme):
        for path, told in BOOK["paths"].items():
            for method, about in told.items():
                if any(one["url"].startswith(scheme + ":") for one in about.get("servers", BOOK["servers"])):
                    yield method.upper(), path, about

    def test_every_route_of_the_code_is_described_and_no_other(self):
        for handler, scheme in ((server.Handler, "http"), (server.CameraHandler, "https")):
            with self.subTest(scheme):
                self.assertEqual({(method, re.sub(r"\{.*", "*", path)) for method, path, _ in self.operations(scheme)}, routes(handler))

    def test_a_part_behind_the_end_of_a_film_is_the_one_refusal_without_words(self):
        """The player of films in a browser reads it, and nobody else."""
        film = Path(self.folder, "test.mp4")
        film.write_bytes(b"0123456789")
        self.rig.camera = SimpleNamespace(test=SimpleNamespace(path=film))
        response = self.request("GET", "/api/local/camera-test.mp4", who="pc", headers={"Range": "bytes=20-"})
        self.assertEqual((response.status, response.headers["Content-Range"], response.read()), (416, "bytes */10", b""))
        for scheme in ("http", "https"):
            for _, path, about in self.operations(scheme):
                self.assertEqual("206" in about["responses"], "416" in about["responses"], path)
        self.assertNotIn("content", BOOK["components"]["responses"]["beyond"])

    def test_only_those_who_are_named_get_an_answer(self):
        with patch.object(server, "DEMO", False):
            for method, path, about in self.operations("http"):
                may = {name for way in about.get("security", ()) for name in way}
                for who in ("stranger", "band", "control"):
                    with self.subTest(method=method, path=path, who=who):
                        status = self.request(method, re.sub(r"\{\w+\}", "none", path), {} if method == "POST" else None, who=who,
                                              headers={"Origin": "http://stage.test"}).status
                        if about.get("x-pc-only") or may and {"control": "player"}.get(who, who) not in may:
                            self.assertIn(status, (401, 403) if who == "stranger" else (403,))
                        elif may or "403" not in about["responses"]:  # A wrong code or PIN is one, whoever tries it.
                            self.assertNotIn(status, (401, 403))

    def test_the_description_is_whole(self):
        for method, path, about in (*self.operations("http"), *self.operations("https")):
            with self.subTest(method=method, path=path):
                self.assertTrue(about["summary"])
                fields = [look_up(one) for one in about.get("parameters", ())]
                self.assertEqual({one["name"] for one in fields if one["in"] == "path"}, set(re.findall(r"\{(\w+)\}", path)))
                self.assertLessEqual({name for way in about.get("security", ()) for name in way}, set(BOOK["components"]["securitySchemes"]))
                self.assertEqual(path in server.STRICT, any(one["name"] == "Idempotency-Key" and one.get("required") for one in fields))
        text = json.dumps(BOOK)
        for way in set(re.findall(r'"#/([^"]+)"', text)):
            self.assertTrue(look_up({"$ref": "#/" + way}))
        self.assertEqual(set(BOOK["components"]["schemas"]["Refusal"]["properties"]["error"]["properties"]["code"]["enum"]), set(api.CODES))


class HealthTests(Case):
    def setUp(self):
        super().setUp()
        self.obs = server.Observability()
        self.net = monitor(wifi("192.168.1.20"))
        self.net.ways()
        self.jobs = JobStore()
        self.jobs.want("download", "yt:aaaaaaaaaaa", "Harbour Lights")
        chip = {"cores": 4, "avx2": True, "ram_gb": 8, "tier": "cpu"}
        for name, stand_in in (("obs", self.obs), ("network", self.net), ("jobs", self.jobs), ("http_srv", self.http),
                               ("hardware", SimpleNamespace(view=lambda: chip)), ("DEMO", False),
                               ("EVENTS_LOG_PATH", str(Path(self.folder, "events.jsonl"))),
                               ("LAST_ERROR_PATH", str(Path(self.folder, "last-error.json")))):
            patcher = patch.object(server, name, stand_in)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.rig.osc_install = {"ok": True, "status": "updated", "path": FOLDER, "live": "Live 12.3"}
        self.rig._broadcast_now()

    def test_health_has_every_field_that_a_program_may_count_on(self):
        status, told = self.answer("GET", "/api/health", who="pc")
        self.assertEqual(status, 200)
        self.assertLessEqual({"status", "app", "version", "release", "hardware_profile", "ableton_osc", "camera_link", "internet_probe",
                              "phone_link", "active_jobs", "last_error_ts", "live_script"}, set(told))
        # What was there before. The window on the PC, Setup, the tests of the installer and an older Third Hand read it.
        self.assertLessEqual({"demo", "live_version", "live_program", "bridge", "songs", "host", "platform", "frozen_exe", "http_port",
                              "firewall_ok", "osc_install", "rig_notice", "osc_connected", "last_osc_rx_ms", "live_follow", "buses",
                              "tracks", "sse_clients", "metrics", "last_error", "last_live_error", "recent_events"}, set(told))
        self.assertEqual((told["app"], told["release"], told["demo"]), ("StageRig", server.RELEASE, False))
        self.assertEqual((told["buses"], told["tracks"]), (2, 8))
        self.assertEqual(told["hardware_profile"]["cores"], 4)
        self.assertEqual(told["osc_install"]["path"], FOLDER)  # This is the PC itself.
        job, = told["active_jobs"]
        self.assertEqual((job["kind"], job["state"]), ("download", "queued"))
        self.assertEqual(self.jobs.get(job["id"])["title"], "Harbour Lights")

    def test_a_failed_download_asks_for_the_internet_again(self):
        songs = SimpleNamespace()
        self.rig.use_songs(songs)
        self.assertEqual(songs.internet(), "")
        self.net.status = "login"
        self.net._again.clear()
        self.assertIn("login first", songs.internet())
        self.assertTrue(self.net._again.is_set())

    def test_health_only_reads_and_waits_for_nobody(self):
        caught, told, asking, held, done = [], [], [], threading.Event(), threading.Event()

        def audit(event, args):
            if asking == [threading.get_ident()] and event in (
                    "open", "subprocess.Popen", "os.listdir", "os.scandir", "os.rename", "os.remove", "os.mkdir", "sqlite3.connect",
                    "socket.connect", "socket.getaddrinfo", "socket.sendto", "_thread.start_new_thread"):
                caught.append((event, args[0]))

        def hold():
            with self.rig.lock, self.rig.sse_lock:
                held.set()
                done.wait(10)

        def ask():
            asking.append(threading.get_ident())
            told.append(self.rig.health())
            asking.clear()

        def everything():
            return [{name: repr(value) for name, value in vars(part).items()}
                    for part in (self.rig, self.rig.performance, self.obs, self.net, self.net.firewall, self.jobs)]

        self.rig.songs_told = self.rig._songs_health()
        self.net._looked -= 60
        sys.addaudithook(audit)
        holder, asker = threading.Thread(target=hold), threading.Thread(target=ask)
        holder.start()
        self.addCleanup(holder.join)
        self.addCleanup(done.set)
        self.assertTrue(held.wait(5))
        before = everything()
        asker.start()
        asker.join(5)
        self.assertTrue(told, "It waits for somebody who holds a lock.")
        self.assertEqual(everything(), before)
        self.assertEqual(caught, [])

    def test_the_status_is_honest(self):
        def told():
            health = self.rig.health()
            return health["status"], health["why"]

        self.assertEqual(told(), ("healthy", []))
        self.rig.connected = False
        self.assertEqual(told(), ("degraded", ["no_live"]))
        self.rig.connected, self.rig.storage_error = True, "Your saved rig is in use by another app."
        self.assertEqual(told(), ("degraded", ["storage"]))
        self.rig.storage_error = ""
        self.obs.record_error("songs", OSError("disk full"))
        self.assertEqual(told(), ("degraded", ["error"]))
        self.obs.failed -= server.Observability.FRESH
        self.assertEqual(told(), ("healthy", []))
        self.rig.beat = time.monotonic() - 5
        self.assertEqual(told(), ("healthy", []))
        self.rig.beat -= server.STUCK  # Its thread is dead, or waits for a lock that nobody gives back.
        self.assertEqual(told(), ("down", ["stuck"]))

    def test_the_heartbeat_leaves_what_health_reads(self):
        class Stop(Exception):
            pass

        self.assertEqual((self.rig.beat, self.rig.songs_told), (0.0, None))
        with patch.object(server.time, "sleep", side_effect=Stop), self.assertRaises(Stop):
            self.rig._heartbeat_loop()
        self.assertGreater(self.rig.beat, 0)
        self.assertEqual(self.rig.songs_told, {"addon": "ready", "processor": "", "library": "ok"})
        self.songs.now = Mock(side_effect=AssertionError("health asks the songs itself"))
        self.assertEqual(self.rig.health()["songs"]["addon"], "ready")

    def test_a_phone_sees_what_it_needs_and_nothing_about_the_pc(self):
        self.obs.record_error("songs", OSError(f"can't open {FOLDER}"))
        self.obs.record_live_error("secret of the set")
        self.rig.performance.script_health = lambda: {"script": "2.1.1", "major": 12, "version": "12.3.1", "state": "ok", "faults": 1,
                                                      "last_fault": FOLDER}
        status, told = self.answer("GET", "/api/health")
        self.assertEqual((status, told["status"], told["why"]), (200, "degraded", ["error"]))
        self.assertTrue(told["last_error_ts"])
        self.assertEqual((told["live_script"], told["ableton_osc"]["faults"]), ("2.1.1", 1))
        text = json.dumps(told)
        for private in ("StageRig\\\\", "192.168.1.20", "secret of the set", "disk", "Someone", socket.gethostname()):
            self.assertNotIn(private, text)
        self.assertEqual(self.answer("GET", "/api/health", who="band")[0], 403)
        self.assertEqual(self.answer("GET", "/api/health", who="nobody")[0], 401)

    def test_the_script_in_live_is_named_or_its_age_is(self):
        def told():
            health = self.rig.health()
            return health["live_script"], health["ableton_osc"]["state"], health["ableton_osc"]["heard_ms"]

        self.rig.performance.script_health = None  # performance.py says nothing about the script, only that there is one.
        self.rig.performance._bridge_until, self.rig.performance.can_shift = time.monotonic() + 9, True
        self.assertEqual(told(), ("", "ok", None))
        self.rig.performance.can_shift = False
        self.rig.last_rx_mono = time.monotonic() - 2
        script, state, heard = told()
        self.assertEqual((script, state), ("", "old"))
        self.assertAlmostEqual(heard, 2000, delta=500)
        self.rig.connected = False
        self.assertEqual(told()[:2], (None, "silent"))
        self.rig.performance.script_health = lambda: {"script": "2.1.1", "state": "restart_live"}
        self.assertEqual(told()[:2], ("2.1.1", "restart_live"))

    def test_the_camera_and_the_way_to_the_phones_have_an_answer_each(self):
        def told():
            health = self.rig.health()
            return health["camera_link"]["status"], health["phone_link"]["status"], health["firewall_ok"]

        self.assertEqual(told(), ("off", "ready", True))
        here, camera = Mock(return_value=False), Mock(spec=["here"])
        camera.here = here
        self.rig.camera, self.rig.sent = camera, dict(self.rig.sent, camera={"ready": False, "text": "Open the camera page."})
        self.assertEqual(told()[0], "waiting")
        here.return_value = True
        self.assertEqual(told()[0], "trouble")
        self.assertEqual(self.rig.health()["camera_link"]["text"], "Open the camera page.")
        self.rig.sent = dict(self.rig.sent, camera={"ready": True, "text": "Ready"})
        self.assertEqual(told()[0], "ready")
        self.net.firewall._on = True  # Windows has no rule that lets anybody in.
        self.assertEqual(told()[1:], ("blocked", False))
        self.net._ways = []
        self.assertEqual(told()[1:], ("no_network", True))
        self.net._ways, self.net.firewall._on = None, None
        self.net.ways()
        for listening in (None, Mock(for_phones=False)):
            with patch.object(server, "http_srv", listening):
                self.assertEqual(told()[1], "down")

    def test_the_way_to_new_songs_has_an_answer_of_its_own(self):
        self.assertEqual(self.rig.health()["internet_probe"], {"status": "unknown", "text": "", "checked_ts": None})
        self.net.status, self.net.asked = "login", 1_700_000_000.0
        told = self.rig.health()
        self.assertEqual((told["internet_probe"]["status"], told["internet_probe"]["text"]), ("login", WHY["login"]))
        self.assertRegex(told["internet_probe"]["checked_ts"], r"^2023-11-1[45]T\d\d:13:20$")
        self.assertEqual((told["phone_link"]["status"], told["status"]), ("ready", "healthy"))  # A stage without internet is a good stage.


class LogTests(Case):
    """events.jsonl and last-error.json as they lie on the disk."""

    def setUp(self):
        super().setUp()
        self.obs = server.Observability()
        self.events, self.last = Path(self.folder, "events.jsonl"), Path(self.folder, "last-error.json")
        for name, stand_in in (("obs", self.obs), ("http_srv", self.http), ("EVENTS_LOG_PATH", str(self.events)),
                               ("LAST_ERROR_PATH", str(self.last)), ("once", api.Once())):
            patcher = patch.object(server, name, stand_in)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_start_that_fails_ends_with_a_sentence_and_leaves_its_cause_on_the_disk(self):
        def start(port):
            with patch.object(server, "HTTP_PORT", port), patch.object(server, "network"), patch.object(threading, "excepthook"), \
                    self.assertRaises(SystemExit) as end:
                server.run_server(port)
            self.assertNotRegex(end.exception.code, r"\d|(?i:port)")
            return end.exception.code, json.loads(self.last.read_text(encoding="utf-8"))["phase"]

        with contextlib.closing(socket.socket()) as other, patch.object(server, "RigController"):
            other.bind(("0.0.0.0", 0))
            other.listen()
            said, phase = start(other.getsockname()[1])
            self.assertEqual((said, phase), (server.TAKEN, "http-bind"))
        with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as other, patch.object(server, "DEMO", False):
            other.bind(("127.0.0.1", 0))
            with patch.object(server, "OSC_RECV_PORT", other.getsockname()[1]):
                said, phase = start(0)
            self.assertEqual(phase, "osc-bind")
            self.assertIn("AbletonOSC", said)
        self.assertIn('"osc-bind"', self.events.read_text(encoding="utf-8"))  # Without another word to the log.
        with patch.object(server, "RigController", side_effect=FileNotFoundError("ui.html")), patch.object(server, "HTTP_PORT", 0), \
                patch.object(threading, "excepthook"), self.assertRaises(FileNotFoundError):  # That is nobody else's program.
            server.run_server(0)

    def lines(self):
        self.obs.flush()
        return [json.loads(line) for line in self.events.read_text(encoding="utf-8").splitlines()] if self.events.exists() else []

    def test_nothing_that_lets_a_phone_in_is_ever_written_down(self):
        self.rig.camera = SimpleNamespace(code="CameraCode_0123456789abc", here=lambda: False, has_video=lambda take: False)
        self.http.show_pins()
        codes = server.known_codes()
        self.assertEqual(len(codes), 6)
        for code in codes:
            link = "http://192.168.1.20:8765/pair/" + code
            for who in ("control", "band", "nobody", "pc"):
                for path in ("/pair/", "/api/", "/api/songs/chart?r=", "/api/jobs/", "/api/cover/", "/fonts/"):
                    self.request("GET", path + code, who=who).read()
                for path, body in (("/api/pair", {"pin": code}), ("/api/perform", {"type": code}), ("/api/perform", {code: link}),
                                   ("/api/songs", {"do": "grab", "text": link}), ("/api/" + code, {}), ("/api/local/" + code, {}),
                                   ("/api/song/load", {"text": code})):
                    self.songs.fail = ValueError(f"Nothing was found for {link}.")
                    self.request("POST", path, body, who=who, headers={**key(), "X-Other": code}).read()
            for error in (OSError(f"no way to {link}?key={code}"), KeyError(code), ValueError(f"Set-Cookie: stagerig={code}"), Exception({"code": [code]})):
                with patch.object(self.songs, "home", side_effect=error):
                    self.assertIn(self.request("GET", "/api/songs").status, (400, 500))
                self.obs.record_error("songs", error, tried=[code], **{"a" + code[:3]: {"deep": (link,)}})
                self.obs.record_live_error(str(error))
            self.raw(f"{code} / HTTP/1.1\r\nCookie: stagerig={code}\r\n\r\n")
        self.assertGreater(len(self.lines()), 50)
        told = [self.events.read_text(encoding="utf-8"), self.last.read_text(encoding="utf-8"),
                json.dumps(self.rig.health()), json.dumps(self.answer("GET", "/api/health")[1])]
        for code in codes:
            for text in told:
                self.assertNotIn(code, text)

    def test_a_log_can_be_shown_to_somebody_else(self):
        signed = "https://r4---sn-4g5e.googlevideo.com/videoplayback?expire=1&ip=203.0.113.7&sig=AOq0QJ8wRgIh"
        hidden = server.for_log(f"HTTP Error 403: {signed} (caused by it)")
        self.assertEqual(hidden, "HTTP Error 403: https://r4---sn-4g5e.googlevideo.com/videoplayback*** (caused by it)")
        self.assertEqual(server.for_log("See https://github.com/x/y/releases"), "See https://github.com/x/y/releases")
        home = r"C:\Users\Someone"
        with patch.object(server, "HOMES", [home, home.replace("\\", "\\\\")]):
            self.assertEqual(server.for_log(str(OSError(13, "Permission denied", home + r"\Music\a.wav"))),
                             r"[Errno 13] Permission denied: '~\\Music\\a.wav'")
        self.assertNotIn(os.path.expanduser("~"), server.HOMES if os.path.expanduser("~") == "/" else [])

    def test_a_book_that_somebody_sends_does_not_fill_the_log(self):
        self.answer("POST", "/api/perform", {"type": "x" * 100_000})
        self.songs.fail = ValueError("No song is called " + "y" * 100_000 + ".")
        self.answer("POST", "/api/songs", {"do": "grab"})
        self.obs.log("long", names=list(range(5000)), more={str(n): n for n in range(5000)}, half="\ud800", what=Path("a"))
        self.obs.record_error("deep", ValueError("z" * 100_000), text="z" * 100_000)
        lines = self.lines()
        self.assertEqual(len(lines), 4)
        self.assertLess(self.events.stat().st_size, 5000)
        self.assertEqual((lines[2]["names"], len(lines[2]["more"]), lines[2]["half"], lines[2]["what"]), (list(range(30)), 30, "?", "a"))
        self.assertLess(self.last.stat().st_size, 6000)

    def test_a_failure_stands_in_both_files_and_in_health(self):
        broken = OSError(28, "No space left on device")
        with patch.object(self.songs, "home", side_effect=broken):
            message = self.refused(self.answer("GET", "/api/songs"), 500, "failed")
        self.assertNotIn("space", message)
        line, = [line for line in self.lines() if line["event"] == "error"]
        self.assertEqual((line["phase"], line["type"], line["err"], line["route"]), ("http", "OSError", str(broken), "/api/songs"))
        self.assertRegex(line["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
        saved = json.loads(self.last.read_text(encoding="utf-8"))
        self.assertEqual((saved["phase"], saved["message"], saved["flowId"]), ("http", str(broken), line["flowId"]))
        self.assertIn("in _get_songs", saved["trace"])  # Where it happened, and not only where the request began.
        self.assertEqual([one.name for one in Path(self.folder).glob("*.tmp")], [])
        told = self.answer("GET", "/api/health", who="pc")[1]
        self.assertEqual((told["status"], told["why"], told["last_error_ts"]), ("degraded", ["error"], saved["ts"]))
        self.assertEqual(told["last_error"], saved)
        self.assertEqual(told["recent_events"][-1]["event"], "error")

    def test_who_tells_the_log_something_never_waits_for_the_disk(self):
        with self.obs.writing, patch("builtins.open", side_effect=AssertionError("a file")), \
                patch.object(server, "atomic_write_json", side_effect=AssertionError("a file")):  # The disk hangs.
            for n in range(5000):
                self.obs.log("tick", n=n)
            self.obs.record_error("songs", OSError("disk"))
            self.obs.record_live_error("no")
            begun = time.monotonic()
            self.obs.flush(seconds=.05)  # Quit doesn't wait for it either.
            self.assertLess(time.monotonic() - begun, 2)
        lines = self.lines()
        self.assertEqual((len(lines), lines[-1]["event"], lines[0]["n"]), (2000, "ableton-osc-error", 3002))

    def test_a_thread_of_its_own_writes_and_the_end_of_the_program_writes_the_rest(self):
        self.obs.start()
        self.obs.log("first")
        end = time.monotonic() + 5
        while not self.events.exists() and time.monotonic() < end:
            time.sleep(.005)
        with self.obs.writing:  # The thread is still at it when the player taps Quit.
            pass
        self.assertEqual([line["event"] for line in self.lines()], ["first"])
        with patch.object(self.obs, "news"), patch.object(server.os, "_exit") as leave:
            leave.side_effect = lambda code: self.assertIn("last", self.events.read_text(encoding="utf-8"))
            self.obs.log("last")
            server.quit_now()
        leave.assert_called_once_with(0)

    def test_a_disk_that_takes_nothing_is_told_by_health_and_tried_again(self):
        self.obs.log("before")
        with patch.object(server, "EVENTS_LOG_PATH", str(Path(self.folder, "nowhere", "events.jsonl"))):
            self.obs.flush()
        self.assertEqual((self.obs.last_error["phase"], self.rig.health()["why"]), ("log", ["error"]))
        self.obs.log("after")
        self.assertEqual([line["event"] for line in self.lines()], ["before", "after"])

    def test_the_log_begins_anew_at_its_size_and_keeps_the_one_before(self):
        self.obs.ROOM = 1000
        for n in range(3):
            self.obs.log("full", text="x" * 290, n=n)
            self.obs.log("full", text="x" * 290, n=n)
            self.obs.flush()
        old = self.events.with_name("events.jsonl.1").read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(line)["n"] for line in old], [0, 0, 1, 1])
        self.assertEqual([line["n"] for line in self.lines()], [2, 2])

    def test_a_loop_that_fails_every_second_is_one_line(self):
        for _ in range(100):
            self.obs.record_error("heartbeat", OSError("the same"))
            self.obs.record_error("heartbeat", ValueError("another"))
        self.assertEqual([line["err"] for line in self.lines()], ["the same", "another"])
        self.assertEqual(self.obs.metrics["errors"], 200)
        with patch.object(server.Observability, "FRESH", 0):  # Five minutes later it is news again.
            self.obs.record_error("heartbeat", OSError("the same"))
        self.assertEqual(len(self.lines()), 3)

    def test_a_thread_that_dies_is_written_down(self):
        def die():
            raise RuntimeError("nobody caught this")

        with patch.object(threading, "excepthook", server.thread_failed):
            for work in (die, sys.exit):
                one = threading.Thread(target=work, name="worker")
                one.start()
                one.join(5)
        line, = self.lines()
        self.assertEqual((line["phase"], line["err"], line["thread"]), ("thread", "nobody caught this", "worker"))
        with patch.object(self.http, "process_request", side_effect=RuntimeError("no thread left")):
            with contextlib.suppress(OSError, http.client.HTTPException):
                self.request("GET", "/api/health").read()
        self.assertEqual(self.lines()[-1]["phase"], "http-connection")

    def test_who_came_in_and_who_guessed_is_written_down(self):
        pins, code = self.http.show_pins(), self.http.pairing["band"]
        self.assertEqual(self.request("GET", "/pair/" + code, who="nobody").status, 303)
        self.assertEqual(self.request("GET", "/pair/" + code[::-1], who="nobody").status, 403)
        self.assertEqual(self.answer("POST", "/api/pair", {"pin": pins["control"]}, who="nobody")[0], 200)
        for _ in range(self.http.PIN_TRIES):
            self.assertEqual(self.answer("POST", "/api/pair", {"pin": "nope"}, who="nobody")[0], 403)
        self.assertEqual([(line["event"], line["reason"], line.get("role")) for line in self.lines()],
                         [("phone-paired", "code", "band"), ("phone-paired", "PIN", "control"), ("pins-paused", "too many wrong ones", None)])


if __name__ == "__main__":
    unittest.main()
