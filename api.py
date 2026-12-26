"""What the answers of both servers have in common. The routes themselves are in server.py."""

import base64
import contextlib
import errno
import hashlib
import json
import re
import select
import socket
import ssl
import struct
import threading
import time

# What a program reads from a refusal, and the status that says the same to everybody who only knows HTTP.
CODES = {"refused": 400, "bad_request": 400, "key_required": 400, "not_paired": 401, "forbidden": 403, "not_found": 404,
         "busy": 409, "recording": 409, "stale": 409, "in_use": 409, "gone": 410, "key_reused": 422, "failed": 500, "unsupported": 501,
         "not_ready": 503, "waiting_for_live": 503, "full": 507}
NAMES = {**{status: code for code, status in CODES.items()}, 400: "bad_request", 409: "refused", 503: "not_ready"}
FAILED = "That did not work. Try again."
UNREADABLE = "Third Hand could not read this message."
KEY = re.compile("[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")  # A UUID
# The requests to stagerig_bridge.py that carry a number. Its answer says 1 or 0, the number, and after a 0 the reason.
NUMBERED = ("/stagerig/take", "/stagerig/locate", "/stagerig/play", "/stagerig/put", "/stagerig/song", "/stagerig/remove",
            "/stagerig/undo", "/stagerig/reenable", "/stagerig/auto")
# A Windows path, or a folder of any other system.
FOLDER = re.compile(r"\\|\b[A-Za-z]:/|(?<![\w/])/[\w.~-]+/")


class Refused(ValueError):
    """A refusal that a program can tell apart. Its text is still the sentence for the player.

    It may be raised anywhere below a request. A plain ValueError with a sentence is one too, with the code "refused"."""

    def __init__(self, message, code="refused", status=None, retry=0, **details):
        super().__init__(message)
        self.code, self.status, self.retry, self.details = code, status or CODES.get(code, 409), retry, details


def sentence(error) -> str:
    """The text of a ValueError that was written for the player, or "". Ours are sentences. Python's own, say of int("x"),
    begin small and end without a full stop. Whatever names a folder of this PC is never one."""
    said = str(error) if type(error) is ValueError else ""
    fits = said[:1].isupper() or said.endswith((".", "?"))
    return said[:300] if fits and not FOLDER.search(said) else ""


def refusal(error, request_id) -> dict:
    """The one shape of every refusal. "ok" is for pages from before there was an object."""
    return {"ok": False, "error": {"code": error.code, "message": str(error), "details": error.details, "requestId": request_id}}


def hung_up(error) -> bool:
    """The other side is gone, or the network in between. That is no failure of this program."""
    return (isinstance(error, (ConnectionError, TimeoutError, socket.timeout, ssl.SSLError))
            or getattr(error, "errno", None) in (errno.EHOSTUNREACH, errno.ENETUNREACH, errno.ENETDOWN, errno.ENETRESET))


def route(path: str) -> str:
    """An address as it may stand in the log. A pairing link holds a code, so whatever is long or has numbers is left out."""
    return "/".join("*" if len(part) > 16 or re.search(r"\d", part) else part for part in path.split("?")[0].split("/")[:6])


def word(name) -> str:
    """The name of a command as it may stand in the log. Anything could be sent as one, a code or a whole book too."""
    return name if isinstance(name, str) and re.fullmatch(r"[A-Za-z-]{1,20}", name) else "" if name == "" else "other"


def page(rows, key, asked) -> dict:
    """At most 100 rows, the newest first, and the cursor for the next ones. asked: the fields of the address, as parse_qs gives them.
    key: what a row is sorted by. It must never change and be there once, or a row is shown twice or not at all while the list moves."""
    try:
        limit, cursor = int(asked.get("limit", ["50"])[0]), asked.get("cursor", [""])[0]
        after = tuple(json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))) if cursor else None
        if limit < 1 or after and rows and [type(part) for part in after] != [type(part) for part in key(rows[0])]:
            raise ValueError  # It belongs to another list.
        rows = sorted((row for row in rows if after is None or key(row) < after), key=key, reverse=True)
    except (ValueError, TypeError, RecursionError):
        raise Refused("Reload this page.", "bad_request") from None
    limit = min(limit, 100)
    last = json.dumps(key(rows[limit - 1])).encode() if len(rows) > limit else None
    return {"items": rows[:limit], "nextCursor": last and base64.urlsafe_b64encode(last).decode().rstrip("=")}


class Once:
    """What came of the command behind each Idempotency-Key, so that one that arrives again isn't carried out again.
    A page sends a command once more when its answer got lost on the way."""
    KEEP, MOST, ROOM = 600, 512, 4_000_000  # Seconds, finished commands, and bytes of all their answers.

    def __init__(self, clock=time.monotonic):
        self.lock, self.clock = threading.Lock(), clock
        self.known = {}  # key: [when it came, what it asked for, what came of it or None while it runs], the oldest first

    def begin(self, key, asked):
        """None: the command is new, and end() has to follow. Otherwise what end() was told the first time."""
        with self.lock:
            self._make_room()
            entry = self.known.get(key)
            if entry is None:
                self.known[key] = [self.clock(), asked, None]
                return None
            if entry[1] != asked:
                raise Refused("Reload this page, then try again.", "key_reused")
            if entry[2] is None:
                raise Refused("Third Hand is still working on this.", "busy", retry=1)
            said = entry[2]
            if isinstance(said, list):
                entry[2] = None  # Live had not answered. This request waits for it now.
            return said

    def end(self, key, said):
        """said: the answer as (status, bytes), the requests that Live has yet to answer as a list, or None if nothing was
        carried out. Then the next try may work."""
        with self.lock:
            if said is None:
                del self.known[key]
            else:
                self.known[key][2] = said

    def _make_room(self):
        """The oldest go first. A command that still runs always stays, or its double would run beside it."""
        now, room, many = self.clock(), 0, 0
        for key, (came, _, said) in reversed(list(self.known.items())):
            many += 1
            room += len(said[1] or b"") if isinstance(said, tuple) else 0
            if said is not None and (now - came > self.KEEP or many >= self.MOST or room > self.ROOM):
                del self.known[key]


class Flow(threading.local):
    """The request that this thread works on: its number for the log, and what it has asked Live, if somebody waits for that."""
    id, asked = "", None


flow = Flow()


class Asked:
    """A numbered request to Live. said: None until Live answers, then "" or why it refused."""

    def __init__(self):
        self.flow, self.said = flow.id, None


class LiveAnswers:
    """Lets a command wait for what Live says to its numbered requests, without holding a lock of the rig."""
    MOST = 256  # Requests without an answer. The oldest of so many never gets one.

    def __init__(self):
        self.change, self.open = threading.Condition(), {}

    def sent(self, address, args):
        """Has to be told before the packet goes out, because Live can be quick."""
        if address in NUMBERED:
            asked = Asked()
            with self.change:
                self.open[address, args[0]] = asked
                if len(self.open) > self.MOST:
                    del self.open[next(iter(self.open))]
            if flow.asked is not None:
                flow.asked.append(asked)

    @contextlib.contextmanager
    def heard(self, address, args):
        """Around the work that a message from Live causes. If it answers a request, that work is still part of the request, and who
        waits goes on after it. Gives the reason if Live has refused. The number stays in flow.id, for whoever catches a failure."""
        with self.change:
            asked = self.open.pop((address, args[1]), None) if address in NUMBERED and len(args) > 1 else None
        said = "" if not asked or args[0] == 1 else str(args[2]) if len(args) > 2 else FAILED
        flow.id = asked.flow if asked else ""
        try:
            yield said
        finally:
            if asked:
                with self.change:
                    asked.said = said
                    self.change.notify_all()

    def wait(self, asked, seconds):
        """"" when Live has done all of it, the reason when it refused one, None when it says nothing for so long."""
        with self.change:
            self.change.wait_for(lambda: any(a.said for a in asked) or all(a.said is not None for a in asked), seconds)
            refused = [a.said for a in asked if a.said]
            return refused[0] if refused else "" if all(a.said is not None for a in asked) else None


def accept(key: str) -> str:
    """The answer to the Sec-WebSocket-Key of a browser. It proves that a WebSocket is understood here."""
    return base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()


def messages(events):
    """The events of a stream for a WebSocket, each as {"event", "data"}."""
    for text in events:
        for event in text.split("\n\n")[:-1]:
            name, data = event.split("\n", 1)
            yield f'{{"event":"{name[7:]}","data":{data[6:]}}}'.encode()


def numbers(camera, gone, pause=3):
    """For the camera's page: camera.number, whenever there is news for it. The same one comes again after a quiet while, so that the page
    can tell a quiet PC from a dead link."""
    number = None
    while True:
        with camera.cond:
            camera.cond.wait_for(lambda: camera.number != number, pause)
            number = camera.number
        if gone():
            return
        yield b'{"news":%d}' % number


class Wire:
    """The PC's end of a WebSocket (RFC 6455): JSON in both directions, on http and on https.

    A TLS connection that one thread reads while another one writes loses its reader on Windows, without any error. So both take turns,
    and nobody waits for the phone while it is his turn."""
    MOST = 64 * 1024  # Bytes in one message of a phone.
    PATIENCE, GOODBYE = 20, 2  # Seconds for one message on its way out, and for the phone's answer to our goodbye.

    def __init__(self, sock):
        self.sock, self.turn, self.left = sock, threading.Lock(), b""
        self.until = None  # Once the end has begun, how long we still listen. Nothing is sent after that.
        sock.settimeout(self.PATIENCE)

    def run(self, news, hear=lambda said: None):
        """Stay until one side ends it. news: called with a function that says whether the phone is gone, it gives the messages for the phone,
        and it ends when this phone is no longer paired. hear: gets what the phone says, and gives the answer or None."""
        reader = threading.Thread(target=lambda: self._close(self._listen(hear)), name="ws-read", daemon=True)
        reader.start()
        try:
            for message in news(lambda: self.until is not None):
                self._send(message)
            self._close(4403)
        finally:
            self.until = self.until or 0
            reader.join()

    def _send(self, data, kind=1):
        size = len(data)
        head = struct.pack(">BB", 128 | kind, size) if size < 126 else struct.pack(">BBH", 128 | kind, 126, size) if size < 65536 \
            else struct.pack(">BBQ", 128 | kind, 127, size)
        with self.turn:
            if self.until is not None:
                return
            if kind == 8:
                self.until = time.monotonic() + self.GOODBYE
            try:
                self.sock.sendall(head + data)
            except OSError:  # The phone is gone, and perhaps half of this is out. Nothing may follow it.
                self.until = 0

    def _close(self, code):
        self._send(struct.pack(">H", code), 8)

    def _listen(self, hear) -> int:
        """Everything the phone says, in a thread of its own. Gives the number that goes with our goodbye."""
        text = b""
        try:
            while True:
                first, second = self._take(2)
                kind, size = first & 15, second & 127
                if second < 128 or kind not in (0, 1, 8, 9, 10) or kind > 7 and size > 125:
                    return 1002  # No browser sends that.
                if size > 125:
                    size = int.from_bytes(self._take(2 if size == 126 else 8), "big")
                if size + len(text) > self.MOST:
                    return 1009
                mask, data = self._take(4), self._take(size)
                data = (int.from_bytes(data, "big") ^ int.from_bytes((mask * (size // 4 + 1))[:size], "big")).to_bytes(size, "big")
                if kind == 8:
                    return 1000
                if kind == 9:
                    self._send(data, 10)
                elif kind < 2:
                    text += data
                    if first > 127:  # The last piece of it.
                        said, text = json.loads(text.decode("utf-8")), b""
                        answer = hear(said) if isinstance(said, dict) else None
                        if answer is not None:
                            self._send(json.dumps(answer).encode())
        except (ValueError, RecursionError):
            return 1007  # No JSON, or no text at all.
        except OSError:
            return 1000  # It hung up. Nobody hears the goodbye, but it ends run().

    def _take(self, size):
        """The next bytes of the phone."""
        while len(self.left) < size:
            if self.until is not None and time.monotonic() > self.until:
                raise ConnectionError("The phone did not say goodbye.")
            data = None
            with self.turn:
                self.sock.settimeout(0)
                with contextlib.suppress(BlockingIOError, ssl.SSLWantReadError):  # Nothing is there, or only a part of it.
                    data = self.sock.recv(65536)
                self.sock.settimeout(self.PATIENCE)
            if data is None:
                select.select([self.sock], [], [], 1)
            elif data:
                self.left += data
            else:
                raise ConnectionError("The phone hung up.")
        taken, self.left = self.left[:size], self.left[size:]
        return taken
