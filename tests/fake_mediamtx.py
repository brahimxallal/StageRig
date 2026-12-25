"""A stand-in for MediaMTX: python tests/fake_mediamtx.py <configuration>. It answers as the real one does and films made-up pictures.

It understands what camera_ingest.py asks, and nothing else. A test tells it what goes wrong with POST /test on the door of its API.
"""
import base64
import hashlib
import http.server
import json
import os
import re
import socketserver
import sys
import threading
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from film_file import head, part

conf = json.loads(Path(sys.argv[-1]).read_text("utf-8"))
if os.environ.get("NO_BUFFER") and conf["udpReadBufferSize"]:
    sys.exit("setting the read buffer failed")  # Windows may refuse it, and then the real one ends at once.
cam = conf["paths"]["cam"]
state = {"session": "", "size": [1920, 1080], "bytes": 0, "quiet": False, "blind": False, "ahead": 0.0, "late": 0.0, "jump": False, "over": 0.0}
lock = threading.Lock()


class Film:
    """What MediaMTX does while it records: the header first, then a stretch of pictures again and again."""

    def __init__(self):
        now = time.time()
        name = cam["recordPath"].replace("%path", "cam").replace("%s", str(int(now))).replace("%f", f"{int(now % 1 * 1e6):06d}")
        self.path, self.begun, self.done = Path(name + ".mp4"), now, 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.ntp = now + state["ahead"] - state["late"]
        self.path.write_bytes(head(*state["size"], ntp=self.ntp))

    def go_on(self, now):
        until = int((now - self.begun) * 30)
        if until > self.done:
            with open(self.path, "ab") as out:
                out.write(part([n / 30 for n in range(self.done, until)]))
            self.done = until

    def end(self):
        data = self.path.read_bytes()
        whole = head(*state["size"], ntp=self.ntp, length=max(1, round(self.done / .03)))
        self.path.write_bytes(whole + data[len(whole):])


def work():
    film = session = None
    while True:
        time.sleep(.02)
        with lock:
            if film and (not cam["record"] or state["session"] != session or state["jump"]):
                if not cam["record"] and not state["quiet"]:
                    film.go_on(state["over"])  # What came before the order is in the file, also when a slow computer gets here late.
                film.end()
                film, state["jump"] = None, False
            if state["session"] and not state["quiet"]:
                state["bytes"] += 100000
                if cam["record"] and not state["blind"]:
                    if not film:
                        film, session = Film(), state["session"]
                    film.go_on(time.time())


class Door(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def answer(self, status, body=b"", **headers):
        self.send_response(status)
        for name, value in {**headers, "Content-Length": len(body)}.items():
            self.send_header(name.replace("_", "-"), str(value))
        self.end_headers()
        self.wfile.write(body)

    def may(self, name):
        word = base64.b64decode(self.headers.get("Authorization", "").removeprefix("Basic ")).decode()
        user = next(one for one in conf["authInternalUsers"] if one["user"] == name)
        said = "sha256:" + base64.b64encode(hashlib.sha256(word.partition(":")[2].encode()).digest()).decode()
        return word.partition(":")[0] == name and said == user["pass"]

    def body(self):
        return self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()


class Api(Door):
    def do_GET(self):
        if not self.may("app"):
            self.answer(401)
        elif self.path == "/v3/info":
            self.answer(200, b'{"version": "v1.22.1"}')
        elif self.path == "/v3/paths/get/cam":
            with lock:
                on = bool(state["session"])
                seen = on and not state["blind"]
                tracks = [{"codec": "H264", "codecProps": dict(zip(("width", "height"), state["size"] if seen else (0, 0)), profile="High", level="5.1")}]
                self.answer(200, json.dumps({
                    "name": "cam", "available": on, "source": {"type": "webRTCSession", "id": state["session"]} if on else None,
                    "tracks2": tracks if on else [], "inboundBytes": state["bytes"], "inboundFramesInError": 0}).encode())
        else:
            self.answer(404)

    def do_PATCH(self):
        body = self.body()
        if not self.may("app"):
            self.answer(401)
        elif self.path == "/v3/config/paths/patch/cam":
            with lock:
                cam.update(json.loads(body))
                state["over"] = time.time()
            self.answer(200)
        else:
            self.answer(404)

    def do_POST(self):
        said = json.loads(self.body())
        if "exit" in said:
            os._exit(said["exit"])
        with lock:
            state.update(said)
        self.answer(200)


class Whip(Door):
    def do_POST(self):
        offer = self.body()
        for name in ("Origin", "Cookie", "Sec-Fetch-Site"):
            if self.headers.get(name):  # The real one turns these away, because its own page is on another address.
                return self.answer(400, b"cross origin")
        if self.path != "/cam/whip" or not self.may("cam"):
            return self.answer(401)
        size = re.search(r"(\d+)x(\d+)", offer)
        if not size:
            return self.answer(400, b"no offer")
        secret = str(uuid.uuid4())
        with lock:
            state.update(session=secret, size=[int(n) for n in size.groups()], bytes=0)
        self.answer(201, b"v=0 the answer", Content_Type="application/sdp", Location="/cam/whip/" + secret)

    def do_DELETE(self):
        with lock:
            known = self.path == "/cam/whip/" + state["session"] and self.may("cam")
            if known:
                state["session"] = ""
        self.answer(200 if known else 404)


class Door(http.server.ThreadingHTTPServer):
    def server_bind(self):  # HTTPServer looks up the full name of this computer here, and a Mac takes many seconds for that.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


for address, door in ((conf["webrtcAddress"], Whip), (conf["apiAddress"], Api)):  # Whoever hears from the API may send a picture at once.
    host, _, port = address.rpartition(":")
    threading.Thread(target=Door((host, int(port)), door).serve_forever, daemon=True).start()
work()
