import argparse
import collections
import contextlib
import errno
import gzip
import hashlib
import html
import http.server
import ipaddress
import json
import math
import os
import queue
import re
import secrets
import shutil
import socket
import socketserver
import ssl
import struct
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import zlib
from http.cookies import SimpleCookie
from pathlib import Path

import ableton_setup
import api
import cover
import live_picture
from api import Refused, flow
from camera import Camera
from camera_ingest import PIECE, Whip
from connectivity import ConnectivityMonitor, for_video, label
from demo_songs import DemoSongs
from demo_take import DemoCamera, DemoLive  # demo
from hardware import HardwareProfiler
from jobs import JobStore
from library import atomic_write_json, own_folder
from new_version import ALONE, BUSY, CLOSED, IDLE, NewVersion
from own_wifi import WHY as WIFI_WHY
from own_wifi import OwnWifi
from performance import Performance
from qr_svg import qr_svg
from song import Songs

VERSION = "3.0.0"
RELEASE = VERSION + " beta 1"
OWN_PITCH = "Third Hand Pitch", "StageRig Pitch"  # The same names as in stagerig_bridge.py, which runs inside Live.
DEMO = False

IS_FROZEN = bool(getattr(sys, "frozen", False))
ASSET_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))


def _resolve_data_dir() -> str:
    if IS_FROZEN:
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        try:
            probe = os.path.join(exe_dir, ".stagerig_write_test")
            with open(probe, "w", encoding="utf-8") as f:
                f.write("ok")
            os.remove(probe)
            return exe_dir
        except OSError:
            app_root = os.environ.get("APPDATA") or os.path.expanduser("~")
            d = os.path.join(app_root, "StageRig")
            os.makedirs(d, exist_ok=True)
            return d
    return os.path.dirname(os.path.abspath(__file__))


DATA_DIR = _resolve_data_dir()
RUNTIME_DIR = os.path.join(DATA_DIR, "runtime")
FONTS_DIR = os.path.join(ASSET_DIR, "fonts")
BUNDLED_OSC_DIR = os.path.join(ASSET_DIR, "bundled", "AbletonOSC")
UI_PATH = os.path.join(ASSET_DIR, "ui.html")
CONNECT_PATH = os.path.join(ASSET_DIR, "connect.html")
DATA_PATH = os.path.join(DATA_DIR, "rig_data.json")
KEYS_PATH = os.path.join(DATA_DIR, "song_keys.json")
EVENTS_LOG_PATH = os.path.join(RUNTIME_DIR, "events.jsonl")
LAST_ERROR_PATH = os.path.join(RUNTIME_DIR, "last-error.json")

os.makedirs(RUNTIME_DIR, exist_ok=True)

HOST = "0.0.0.0"
HTTP_PORT = int(os.environ.get("STAGERIG_PORT", "8765"))
OSC_HOST = os.environ.get("STAGERIG_OSC_HOST", "127.0.0.1")
OSC_SEND_PORT = int(os.environ.get("STAGERIG_OSC_SEND", "11000"))
OSC_RECV_PORT = int(os.environ.get("STAGERIG_OSC_RECV", "11001"))


STAMP = "%Y-%m-%dT%H:%M:%S"
HOME = os.path.expanduser("~")
# As it is, in quotes inside a message of Python, and as web pages write it.
HOMES = [name for name in {HOME, HOME.replace("\\", "\\\\"), HOME.replace("\\", "/")} if len(name) > 3]
# Addresses that can hold a key: the end of a long one, everything after "?", and the code of a pairing link.
KEYED = re.compile(r"(https?://[^\s?#'\"]{1,80})[^\s'\"]*|(/pair/)[^\s/?'\"]+")


def known_codes() -> list:
    """Everything that lets a phone in."""
    web, camera = http_srv, rig and rig.camera
    codes = [*web.pairing.values(), *web.pins.values()] if web else []
    return [code for code in (*codes, getattr(camera, "code", ""), own_wifi.password) if isinstance(code, str) and code]


def for_log(value, room=300):
    """What may stand in a log: nothing that lets somebody in, no name of the person at this PC, and no book that somebody sent."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, dict):
        return {for_log(str(name), 40): for_log(one, room) for name, one in list(value.items())[:30]}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [for_log(one, room) for one in list(value)[:30]]
    text = str(value).encode("utf-8", "replace").decode("utf-8")  # JSON can carry half characters, a file can't.
    for code in known_codes():
        text = text.replace(code, "***")
    text = KEYED.sub(lambda found: found[2] + "***" if found[2] else found[1] + "***" * (found[0] != found[1]), text)
    for home in HOMES:
        text = text.replace(home, "~")
    return text if len(text) <= room else text[:room] + "…"


class Observability:
    """What Third Hand decided and what went wrong, for events.jsonl, last-error.json and /api/health.

    Whoever tells it something may hold a lock. So nothing is written here but in flush(), which has a thread of its own."""
    FRESH = 300  # Seconds that an error counts in /api/health, and that the same one says nothing new.
    ROOM = 1_048_576  # Bytes of events.jsonl before a new one begins. The one before it stays as .1.

    def __init__(self):
        self.lock = threading.Lock()
        self.recent = []
        self.last_error = None
        self.failed = None  # When that was, on the clock of the program.
        self.last_live_error = None
        self.metrics = {
            "osc_tx": 0,
            "osc_rx": 0,
            "http_req": 0,
            "performs": 0,
            "errors": 0,
            "live_errors": 0,
            "resyncs": 0,
            "set_switches": 0,
        }
        self.same = {}  # Errors that were told a moment ago, and when.
        self.lines, self.unsaved = collections.deque(maxlen=2000), None  # What waits for the disk. A disk that hangs costs the oldest.
        self.news, self.writing = threading.Event(), threading.Lock()

    def inc(self, key: str, n: int = 1):
        with self.lock:
            self.metrics[key] = self.metrics.get(key, 0) + n

    def log(self, event: str, level: str = "info", **fields):
        """A decision and its reason. flowId is the number of the request that this thread works on."""
        now = time.time()
        rec = {"ts": time.strftime(STAMP, time.localtime(now)), "ms": int(now % 1 * 1000), "level": level, "event": event}
        if flow.id:
            rec["flowId"] = flow.id
        rec.update(for_log(fields))
        with self.lock:
            self.recent = [*self.recent[-34:], rec]
        self.lines.append(json.dumps(rec, ensure_ascii=False) + "\n")
        self.news.set()

    def fresh(self) -> bool:
        """Whether something failed a moment ago."""
        return self.failed is not None and time.monotonic() - self.failed < self.FRESH

    def record_live_error(self, msg: str):
        self.inc("live_errors")
        payload = {"ts": time.strftime(STAMP), "message": for_log(msg)}
        with self.lock:
            self.last_live_error = payload
        self.log("ableton-osc-error", level="warn", message=msg)

    def record_error(self, phase: str, err: BaseException, **ctx):
        self.inc("errors")
        now, kind, said = time.monotonic(), type(err).__name__, for_log(str(err))
        payload = {
            "ts": time.strftime(STAMP),
            "phase": phase,
            "type": kind,
            "message": said,
            "trace": for_log("".join(traceback.format_exception(type(err), err, err.__traceback__, limit=-6)), 4000),
            "flowId": flow.id,
            "context": for_log(ctx),
        }
        with self.lock:
            again = now - self.same.pop((phase, kind, said), -self.FRESH) < self.FRESH
            self.same[phase, kind, said] = now
            if len(self.same) > 50:
                del self.same[next(iter(self.same))]
            self.last_error, self.failed = payload, now
        if again:
            return  # A loop that fails every second would push everything else out of the log.
        self.unsaved = payload
        self.log("error", level="error", phase=phase, type=kind, err=said, **ctx)

    def start(self):
        threading.Thread(target=self._write_on, name="log", daemon=True).start()

    def _write_on(self):
        while True:
            self.news.wait()
            self.news.clear()
            self.flush()

    def flush(self, seconds=2):
        """Write what waits. The end of the program calls it too, and a drive that hangs must not hold that up."""
        if not self.writing.acquire(timeout=seconds):
            return
        lines, payload = [self.lines.popleft() for _ in range(len(self.lines))], self.unsaved
        try:
            if lines:
                with contextlib.suppress(OSError):  # There is none yet, or somebody reads the one before. Then it grows a little more.
                    if os.path.getsize(EVENTS_LOG_PATH) > self.ROOM:
                        os.replace(EVENTS_LOG_PATH, EVENTS_LOG_PATH + ".1")
                with open(EVENTS_LOG_PATH, "a", encoding="utf-8") as f:
                    f.write("".join(lines))
                lines = []
            if payload:
                atomic_write_json(LAST_ERROR_PATH, payload)
                if self.unsaved is payload:
                    self.unsaved = None
        except OSError as e:  # Both are tried again with the next line. Until then only health can tell.
            self.lines.extendleft(reversed(lines))
            with self.lock:
                self.last_error = {"ts": time.strftime(STAMP), "phase": "log", "type": type(e).__name__, "message": for_log(str(e))}
                self.failed = time.monotonic()
        finally:
            self.writing.release()


obs = Observability()


# --- Offline AbletonOSC Installer & Firewall Helpers (Zero External Dependencies) ---
_repair_waiting = False


def ensure_ableton_osc_installed(force: bool = False) -> dict:
    global _repair_waiting
    if DEMO:
        return {"ok": True, "status": "demo"}
    # A Repair the user confirmed while Live was open still counts after Live closes.
    force = force or _repair_waiting
    result = ableton_setup.install(BUNDLED_OSC_DIR, force)
    _repair_waiting = force and result["status"] in ("live_running", "blocked")
    if result.get("detail"):
        obs.log("ableton-osc-install", level="warn", status=result["status"], detail=result["detail"])
    return result


def check_firewall_ok(port: int) -> bool:
    """Whether Windows lets phones in here, as far as anybody knows."""
    return network.lets_in(port)


def ensure_firewall(program="", by_hand=False) -> bool:
    """Let phones in: to the Stage, to the camera's page, and to its video, which MediaMTX takes over UDP. program is the path of
    mediamtx.exe, and it may not start before this. Windows asks the user once for all of it, see Firewall.ask()."""
    ok = DEMO or network.firewall.ask(((HTTP_PORT, 6, ""), (camera_port(), 6, ""), (camera_port(), 17, program)), by_hand,
                                      rig.is_playing or rig.is_recording())
    open_to_phones()
    return ok


def cached_endpoints(port: int) -> list:
    """The ways from a phone to this PC, the best one first. See connectivity.py."""
    return network.endpoints(port)


def _osc_pad(data: bytes) -> bytes:
    rem = len(data) % 4
    return data + (b"\x00" * ((4 - rem) % 4))


def osc_encode(address: str, *args) -> bytes:
    out = [_osc_pad(address.encode("utf-8") + b"\x00")]
    tags = [","]
    payload = []
    for a in args:
        if isinstance(a, bool):
            tags.append("i")
            payload.append(struct.pack(">i", 1 if a else 0))
        elif isinstance(a, int):
            tags.append("i")
            payload.append(struct.pack(">i", a))
        elif isinstance(a, float):
            tags.append("f")
            payload.append(struct.pack(">f", a))
        elif isinstance(a, str):
            tags.append("s")
            payload.append(_osc_pad(a.encode("utf-8") + b"\x00"))
        else:
            tags.append("s")
            payload.append(_osc_pad(str(a).encode("utf-8") + b"\x00"))
    out.append(_osc_pad("".join(tags).encode("utf-8") + b"\x00"))
    out.extend(payload)
    return b"".join(out)


def _read_osc_str(buf: bytes, idx: int):
    end = buf.index(b"\x00", idx)
    s = buf[idx:end].decode("utf-8", errors="replace")
    nxt = end + 1
    rem = nxt % 4
    if rem:
        nxt += 4 - rem
    return s, nxt


def osc_decode(buf: bytes):
    addr, idx = _read_osc_str(buf, 0)
    if idx >= len(buf) or buf[idx:idx + 1] != b",":
        return addr, []
    tags, idx = _read_osc_str(buf, idx)
    args = []
    for t in tags[1:]:
        if t == "i":
            args.append(struct.unpack(">i", buf[idx:idx + 4])[0])
            idx += 4
        elif t == "f":
            args.append(struct.unpack(">f", buf[idx:idx + 4])[0])
            idx += 4
        elif t == "d":
            args.append(struct.unpack(">d", buf[idx:idx + 8])[0])
            idx += 8
        elif t == "s":
            s, idx = _read_osc_str(buf, idx)
            args.append(s)
        elif t == "b":
            sz = struct.unpack(">i", buf[idx:idx + 4])[0]
            idx += 4
            args.append(buf[idx:idx + sz])
            idx += sz + ((4 - (sz % 4)) % 4)
        elif t == "T":
            args.append(True)
        elif t == "F":
            args.append(False)
        elif t == "N":
            args.append(None)
    return addr, args


def int_to_hex_color(val) -> str:
    try:
        return f"#{int(val) & 0xFFFFFF:06x}"
    except (TypeError, ValueError, OverflowError):
        return "#F5B700"


def clean_generic_name(raw_name: str, devices: list, track_index: int, custom_label: str = "") -> str:
    if custom_label:
        return custom_label
    n = (raw_name or "").strip()
    n = re.sub(r"^\d+\s*[-_.]\s*", "", n).strip() or n
    n = re.sub(r"^Expanded Softsynth Plugin for\s+", "", n, flags=re.IGNORECASE).strip()
    if n.lower() in ("instrument rack", "midi", "midi track"):
        for d in devices:
            dl = d.lower()
            if dl != "instrument rack" and not any(
                k in dl for k in ("midi", "pitch", "scale", "velocity", "monitor", "chord", "arpeggiator")
            ):
                return d
        return f"Instrument Rack {track_index + 1}"
    return n or f"Track {track_index + 1}"


DEFAULT_DATA = {
    "ui": {"theme": "dark", "haptics": True, "wakeLock": True, "busOrder": []},
    "trackMeta": {},
    "busMeta": {},
    "combos": [],
    "songs": [],
}


def validate_snapshot(item):
    if not isinstance(item, dict):
        raise ValueError("Invalid snapshot")
    for key, typ in (("armedNames", str), ("armedIndices", int)):
        entries = item.get(key, [])
        if not isinstance(entries, list) or any(not isinstance(x, typ) for x in entries):
            raise ValueError("Invalid track list")
    levels = item.get("levels", {})
    if not isinstance(levels, dict):
        raise ValueError("Invalid levels")
    for level in levels.values():
        if not isinstance(level, dict) or not isinstance(level.get("macros", []), list):
            raise ValueError("Invalid level")
        for key in ("volume", "send_a", "send_b"):
            if key in level and not 0 <= float(level[key]) <= 1:
                raise ValueError("Invalid fader position")
        for m in level.get("macros", []):
            if (not isinstance(m, dict) or not isinstance(m.get("name"), str)
                    or not isinstance(m.get("param"), int) or not math.isfinite(float(m["value"]))):
                raise ValueError("Invalid macro")
    if item.get("bpm") is not None and not 20 <= float(item["bpm"]) <= 999:
        raise ValueError("Invalid tempo")


def validate_config(intent):
    ui = intent.get("ui", {})
    if not isinstance(ui, dict) or not isinstance(ui.get("notes", {}), dict):
        raise ValueError("Invalid settings")
    for name in ("busOrder", "locatorOrder"):
        if not isinstance(ui.get(name, []), list) or any(not isinstance(x, str) for x in ui.get(name, [])):
            raise ValueError("Invalid order")
    for name in ("busMeta", "trackMeta"):
        for meta in intent.get(name, {}).values():
            if meta is None:
                continue
            if not isinstance(meta, dict) or any(not isinstance(value, str) for value in meta.values()):
                raise ValueError("Invalid label")
            if "color" in meta and not re.fullmatch("#[0-9a-fA-F]{6}", meta["color"]):
                raise ValueError("Invalid track color")
    for name in ("songs", "combos"):
        entries = intent.get(name, [])
        if not isinstance(entries, list):
            raise ValueError("Invalid profile")
        for item in entries:
            validate_snapshot(item)
            if not isinstance(item.get("name"), str) or not isinstance(item.get("sections", []), list):
                raise ValueError("Invalid song or snapshot")
            for section in item.get("sections", []):
                validate_snapshot(section)


STUCK = 20  # Seconds without a heartbeat. The longest thing it does is to copy the script for Live.
# Versions start at 0 again after a restart, so a phone only compares them within one run.
RUN_ID = secrets.token_hex(4)
# Messages a phone may fall behind before it gets one full state instead. Together about as big as that state.
PHONE_QUEUE = 100


def sse_event(name: str, data) -> str:
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"


class Message(str):
    """Events on their way to one phone, and when the position in them was heard."""
    heard = 0.0


CLOCK = "event: clock\ndata: {"


def stamp(message: Message) -> str:
    """A clock says when it was written and how old its position was by then."""
    if CLOCK not in message:
        return message
    now = time.monotonic()
    return message.replace(CLOCK, f'{CLOCK}"sent":{int(now * 1000)},"age":{int((now - message.heard) * 1000)},')


def page_key() -> str:
    """Changes with the pages, so that an open one knows when to load itself again."""
    digest = hashlib.sha256()
    for name in ("ui.html", "song.js", "song.css", "band.html"):
        digest.update(Path(ASSET_DIR, name).read_bytes())
    return digest.hexdigest()[:8]


def download_name(chart, extension: str) -> str:
    """ "Artist - Title" without anything a file system or a header could trip over."""
    words = " - ".join(filter(None, ((chart or {}).get("artist"), (chart or {}).get("full"))))
    words = re.sub(r'[\x00-\x1f\x7f\\/:*?"<>|]+', " ", words)
    return (" ".join(words.split()).strip(" .")[:120] or "Third Hand") + extension


def state_patch(old: dict, new: dict):
    """The "set" and "tracks" of a patch from one state to the next. Both are empty if nothing changed."""
    # The position travels in clock events.
    changed = {k: v for k, v in new.items()
               if k not in ("tracks", "mix_tracks", "version", "song_time", "count_in") and (k not in old or old[k] != v)}
    tracks = {}
    # Instrument and mixer rows share Live indices but have different fields.
    # Never send the whole bank when only one fader moved.
    for key, prefix in (("tracks", ""), ("mix_tracks", "m")):
        before, after = old.get(key, []), new.get(key, [])
        if [(t["index"], t.keys()) for t in before] != [(t["index"], t.keys()) for t in after]:
            changed[key] = after
        else:
            for was, track in zip(before, after):
                fields = {k: v for k, v in track.items() if was[k] != v}
                if fields:
                    tracks[prefix + str(track["index"])] = fields
    return changed, tracks


def band_view(state: dict, rev: str) -> dict:
    """What the band page shows. The slow part is left out if the page has it already."""
    view = {key: state.get(key) for key in (
        "run", "tempo", "connected", "is_playing", "looping", "key", "song_time", "beats_per_bar", "demo", "page")}
    slow = {"locators": state.get("locators"), "notes": state["ui"].get("notes", {}),
            "order": state["ui"].get("locatorOrder", [])}
    # Made from the content, so it still fits after a restart of the PC.
    view["rev"] = format(zlib.crc32(json.dumps(slow, sort_keys=True).encode("utf-8")), "08x")
    if rev != view["rev"]:
        view.update(slow)
    return view


class RigController:
    # The set as stagerig_follow.py reports it. None with an older bridge or without one: then we ask Live
    # track by track, and send changes by track number.
    picture = None
    osc_install = {}
    songs = None  # Songs, or DemoSongs in the demo.
    page = ""
    heard = 0.0  # When the position that was last sent arrived.
    song_seq = library_rev = band_song = None  # What the phones have been told about songs.
    versions = None  # Brings Third Hand up to date. The demo never does.
    camera = None    # The camera phone, once somebody has turned it on.
    levels = None    # How loud every track is, see live_picture.Levels
    script = None    # What the log knows about the script in Live
    guards = None, 0  # The script that held Automation Arm off, and how often the log knows of
    touched = -60.0  # When a phone last asked for something.
    beat, songs_told = 0.0, None  # When the heartbeat last came around, and what it found out for health().
    data_lock = threading.Lock()  # One change of the saved rig at a time, so that `lock` stays free while the disk works.

    def __init__(self):
        self.lock = threading.RLock()
        self.send_lock = threading.Lock()
        if not DEMO:
            self.send_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.recv_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with contextlib.suppress(OSError):  # The usual room does too, until Live describes a big set.
                self.recv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 262144)
            try:
                self.recv_sock.bind((OSC_HOST, OSC_RECV_PORT))
            except OSError as e:
                obs.record_error("osc-bind", e, port=OSC_RECV_PORT)
                raise RuntimeError(f"UDP port {OSC_RECV_PORT} is already in use.") from e
            self.recv_sock.settimeout(0.5)

        self.connected = False
        self.last_rx_mono = 0.0
        self.tempo = 120.0
        self.is_playing = False
        self.num_tracks = 0
        self.send_slots_ok = {0: True, 1: True}
        self.last_track_sig = None
        self.levels = live_picture.Levels()
        self.raw_tracks = {}
        self.device_params = {}
        self.live_scenes = []
        self.listened_tracks = set()
        self.version = 0
        self.storage_error = self.recovered = ""
        self.data = json.loads(json.dumps(DEFAULT_DATA))
        if not DEMO:
            self._load_data()
            self.versions = NewVersion(Path(RUNTIME_DIR, "new-version.json"), RELEASE, self.rest, obs.log)
        self.performance = Performance(self, demo=DEMO)
        self.demo_live = DemoLive(self) if DEMO else None  # demo
        self.keys_read = False
        self._load_keys()
        self.page = page_key()
        self.use_songs(DemoSongs(self) if DEMO else Songs(self, app=RELEASE, jobs=jobs, hardware=hardware))
        self.songs.live.tuned, self.songs.live.on = self.performance.tuned, self.performance.song_is_on
        self.osc_install = ensure_ableton_osc_installed(force=False)
        self.live_program = None if DEMO else ableton_setup.live_program()

        self.sse_lock = threading.Lock()  # Guards the phones' queues and the state they were last sent.
        self.sse_clients = set()
        self.sent = None
        self._changed = threading.Event()
        self._running = True

        if DEMO:
            self._demo_rig()
        else:
            threading.Thread(target=self._recv_loop, name="osc-recv", daemon=True).start()
        threading.Thread(target=self._heartbeat_loop, name="osc-hb", daemon=True).start()
        threading.Thread(target=self._broadcast_loop, name="broadcast", daemon=True).start()
        self.request_full_sync("startup")
        self._changed.set()  # health() reads the state that was sent last, so there has to be one.

    def _demo_rig(self):
        self.connected = True
        self.tempo = 108
        names = ["Suitcase", "Grand Piano", "Dirty Clav", "Warm Pad",
                 "Finger Bass", "Mono Synth", "Upright", "Slap Bass"]
        colors = ["#ffc560", "#70d0f1", "#ee936c", "#b4a2ff",
                  "#86d8a7", "#f493b5", "#8cbaff", "#ded86e"]
        self.num_tracks = len(names)
        self.last_track_sig = tuple(names)
        for i, name in enumerate(names):
            self._ensure_track(i).update(
                raw_name=name, has_midi_input=True, color=colors[i], arm=i in (0, 4),
                input_type="Upper" if i < 4 else "Lower", input_channel="Ch. 1" if i < 4 else "Ch. 2",
                devices=["Instrument Rack"], devices_can_chain=[True],
                group="Keys" if i < 4 else "Bass", volume=0.85 - (i % 3) * 0.05,
            )
            self.device_params[(i, 0)] = dict(
                names=["Device On", "Tone", "Drive", "Space", "Motion"],
                values=[1, 72, 20, 38, 8], mins=[0] * 5, maxs=[1, 127, 127, 127, 127],
            )
        # One song from 0 to 128 for Record, on tracks the player never arms.
        self.performance.set_clips([[track, 0.0, 128.0, track, 0] for track in (100, 101)])
        self.data["combos"] = [
            dict(id="one", name="Verse", armedNames=[names[0], names[4]]),
            dict(id="two", name="Chorus", armedNames=[names[1], names[3], names[7]]),
        ]

    @staticmethod
    def _read_rig(path) -> dict:
        """Return a complete profile, or raise OSError (unreadable now) or ValueError (damaged)."""
        with open(path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if not isinstance(loaded, dict):
            raise ValueError("Expected a rig profile")
        data = json.loads(json.dumps(DEFAULT_DATA))
        ui = loaded.get("ui")
        if isinstance(ui, dict):
            if ui.get("theme") not in ("dark", "light"):
                ui["theme"] = "dark"
            data["ui"].update(ui)
        for k, typ in (("trackMeta", dict), ("busMeta", dict), ("combos", list), ("songs", list)):
            if isinstance(loaded.get(k), typ):
                data[k] = loaded[k]
        return data

    def _load_data(self) -> None:
        """Load the saved rig. Until that works, _save_data refuses to replace the file."""
        try:
            data = self._read_rig(DATA_PATH)
        except FileNotFoundError:
            self.storage_error = ""
            return
        except OSError as e:
            obs.record_error("load-data", e)
            self.storage_error = "Your saved rig is in use by another app. Changes can't be saved until it is free."
            return
        except ValueError as e:
            obs.record_error("load-data", e)
            self._recover_data()
            return
        with self.lock:
            self.data, self.storage_error = data, ""
        try:
            shutil.copyfile(DATA_PATH, DATA_PATH + ".bak")
        except OSError as e:
            obs.record_error("backup-data", e)

    def _recover_data(self) -> None:
        """Set a damaged file aside, then continue from the copy made at the last good start."""
        try:
            os.replace(DATA_PATH, f"{DATA_PATH}.damaged-{time.strftime('%Y%m%d-%H%M%S')}")
        except OSError as e:
            obs.record_error("recover-data", e)
            self.storage_error = "Your saved rig is damaged and can't be moved. Changes won't be saved."
            return
        self.storage_error = ""
        try:
            data = self._read_rig(DATA_PATH + ".bak")
            atomic_write_json(DATA_PATH, data)
            with self.lock:
                self.data = data
            self.recovered = "Your saved rig was damaged. Third Hand restored the last good copy."
        except (OSError, ValueError) as e:
            obs.record_error("recover-data", e)
            self.recovered = "Your saved rig was damaged. The old file was kept next to Third Hand."

    def _retry_load(self) -> None:
        with self.data_lock:
            if self.storage_error:
                self._load_data()
                if not self.storage_error:
                    self._schedule_broadcast()

    def _load_keys(self) -> None:
        """Key and octaves that the player chose for his songs. Without the file every song starts at 0."""
        if DEMO:
            return
        try:
            with open(KEYS_PATH, encoding="utf-8") as f:
                for song, (key, octaves) in json.load(f).items():
                    octaves = {bus: max(-4, min(4, int(n))) for bus, n in octaves.items()}
                    # If this comes late, what the player has changed since the start counts.
                    self.performance.keys.setdefault(song, [max(-11, min(11, int(key))), octaves])
        except FileNotFoundError:
            pass
        except OSError as e:
            obs.record_error("load-keys", e)
            return  # Another app holds it. _save_keys tries again, and doesn't replace the file before.
        except (ValueError, TypeError, AttributeError) as e:
            obs.record_error("load-keys", e)
        self.keys_read = True

    def _save_keys(self) -> None:
        """Once a second and at the end, because whoever changes a key holds the lock, and nobody may wait for the disk then."""
        if not self.keys_read:
            self._load_keys()
        with self.lock:
            if not (self.keys_read and self.performance.new_keys):  # The demo never reads them.
                return
            self.performance.new_keys = False
            keys = {song: value for song, value in self.performance.keys.items() if song}  # Without a song they are in the set.
        try:
            atomic_write_json(KEYS_PATH, keys)
        except OSError as e:
            self.performance.new_keys = True  # In a second again
            obs.record_error("save-keys", e)

    def _save_data(self, data: dict) -> None:
        if DEMO:
            return
        if self.storage_error:
            self._load_data()
            # The caller's change was made on an empty rig. It has to start from the real one.
            raise ValueError(self.storage_error or "Your saved rig is back. Make that change again.")
        try:
            atomic_write_json(DATA_PATH, data)
        except OSError as e:
            obs.record_error("save-data", e)
            raise ValueError("Couldn't save. Check that rig_data.json isn't open in another app.") from e

    def send_osc(self, address: str, *args) -> None:
        if DEMO:
            return
        pkt = osc_encode(address, *args)
        live_says.sent(address, args)
        with self.send_lock:
            try:
                self.send_sock.sendto(pkt, (OSC_HOST, OSC_SEND_PORT))
            except ConnectionError:
                # Windows reports a closed Live only now, for an earlier packet. This one was not sent yet.
                try:
                    self.send_sock.sendto(pkt, (OSC_HOST, OSC_SEND_PORT))
                except ConnectionError as e:
                    obs.record_error("osc-send", e, address=address)
        obs.inc("osc_tx")

    @property
    def follows(self) -> bool:
        return self.picture is not None

    def tell_songs(self, what: str) -> None:
        """poll, sync, reset, forget or close. Songs in trouble must not stop the mixer, the recorder or a Quit."""
        try:
            if not self.songs:
                return
            if what == "close":
                self._save_keys()
                return self.songs.close()  # It waits for its own thread, which may need the lock to finish.
            with self.lock:
                getattr(self.songs, what)()
        except Exception as exc:
            obs.record_error("songs-" + what, exc)

    def _sync_parts(self) -> None:
        with self.lock:
            self.performance.sync()
            self.tell_songs("sync")

    def request_full_sync(self, reason: str = "manual", reset_sig: bool = True) -> None:
        if DEMO:
            return
        self._sync_parts()
        obs.inc("resyncs")
        obs.log("sync-requested", reason=reason)
        with self.lock:
            if self.picture:
                self.picture.renew()
            elif reset_sig:
                self.last_track_sig = None
                self.listened_tracks.clear()
                self.send_slots_ok = {0: True, 1: True}
        self.send_osc("/live/test")
        self.send_osc("/live/song/get/tempo")
        self.send_osc("/live/song/get/is_playing")
        if not self.follows:
            self.send_osc("/live/song/get/track_names")
        self.send_osc("/live/song/get/scenes/name")

    def _query_all_tracks_burst(self, count: int) -> None:
        obs.log("track-burst-sync", count=count)
        with self.lock:
            for idx in list(self.raw_tracks.keys()):
                if idx >= count:
                    del self.raw_tracks[idx]
            self.listened_tracks = {i for i in self.listened_tracks if i < count}

        # A new Set replaces the Song object and its beat/record listeners.
        self._sync_parts()
        for i in range(count):
            self.send_osc("/live/track/get/can_be_armed", i)
            self.send_osc("/live/track/get/has_midi_input", i)
            self.send_osc("/live/track/get/name", i)
            self.send_osc("/live/track/get/mute", i)
            self.send_osc("/live/track/get/solo", i)
            self.send_osc("/live/track/get/volume", i)
            self.send_osc("/live/track/get/color", i)

    def _refresh_routings_and_devices(self) -> None:
        with self.lock:
            indices = [i for i, t in self.raw_tracks.items() if t["has_midi_input"] and t["can_be_armed"]]
        for i in indices:
            self.send_osc("/live/track/get/input_routing_type", i)
            self.send_osc("/live/track/get/input_routing_channel", i)
            self.send_osc("/live/track/get/devices/name", i)
            self.send_osc("/live/track/get/arm", i)

    def _subscribe_track_listeners(self, idx: int) -> None:
        with self.lock:
            if idx in self.listened_tracks:
                return
            self.listened_tracks.add(idx)
        for prop in ("arm", "mute", "solo", "volume", "name", "color"):
            self.send_osc(f"/live/track/start_listen/{prop}", idx)

    def request_device_params(self, track_idx: int, device_idx: int) -> None:
        self.send_osc("/live/device/get/parameters/name", track_idx, device_idx)
        self.send_osc("/live/device/get/parameters/value", track_idx, device_idx)
        self.send_osc("/live/device/get/parameters/min", track_idx, device_idx)
        self.send_osc("/live/device/get/parameters/max", track_idx, device_idx)

    def _ensure_track(self, idx: int) -> dict:
        t = self.raw_tracks.get(idx)
        if t is None:
            t = {
                "index": idx,
                "has_midi_input": None,
                "can_be_armed": True,
                "raw_name": f"Track {idx + 1}",
                "arm": False,
                "mute": False,
                "solo": False,
                "volume": 0.85,
                "pan": 0.0,  # demo: from Live it comes by itself.
                "send_a": 0.0,
                "send_b": 0.0,
                "color": "#F5B700",
                "input_type": "All Ins",
                "input_channel": "All Channels",
                "devices": [],
                "devices_can_chain": [],
                "device_types": [],
                "routing": set(),
            }
            self.raw_tracks[idx] = t
        return t

    def _ensure_dev_params(self, track_idx: int, dev_idx: int) -> dict:
        key = (track_idx, dev_idx)
        dp = self.device_params.get(key)
        if dp is None:
            dp = {"names": [], "values": [], "mins": [], "maxs": []}
            self.device_params[key] = dp
        return dp

    def _schedule_broadcast(self, immediate: bool = False) -> None:
        """Note that the state changed. It never waits, so callers may hold the lock.

        "immediate" makes no difference: the first change after a quiet moment always goes out at once.
        """
        self._changed.set()

    def _broadcast_loop(self) -> None:
        while self._running:
            self._changed.wait()
            self._changed.clear()
            try:
                self._broadcast_now()
            except Exception as e:
                obs.record_error("broadcast", e)
            time.sleep(0.035)  # Changes that follow closely are collected into one patch.

    def _broadcast_now(self) -> dict:
        """Send the phones what changed, and return the state they have now."""
        with self.sse_lock:
            return self._publish()

    def use_songs(self, songs) -> None:
        self.songs = songs
        # May be called with the lock held, so it only wakes the broadcasting thread.
        songs.changed = lambda what: self._changed.set()
        songs.log = lambda error, **more: obs.record_error("songs", error, **more)
        songs.internet = way_to_songs

    def film_started(self, film: str) -> None:
        with self.lock:
            self.performance.film_started(film)
        self._schedule_broadcast(immediate=True)

    def song_now(self, role="control") -> dict:
        with self.lock:
            return self.songs.now(role)

    def subscribe(self, songs=False, band=False, here="") -> queue.Queue:
        """A new phone's queue of events. The full picture is first, and every later event builds on it. here: the address of
        this PC that the phone came to."""
        q = queue.Queue(maxsize=PHONE_QUEUE)
        q.songs, q.band, q.here = songs, band, here
        with self.sse_lock:
            self._put(q, self._whole(q, self._publish()))
            self.sse_clients.add(q)
        return q

    def _put(self, q, text: str) -> None:
        message = Message(text)
        message.heard = self.heard
        q.put_nowait(message)

    def _whole(self, q, state: dict) -> str:
        """Everything a phone needs when it knows nothing, or has fallen behind."""
        out = sse_event("band", band_view(state, "")) if q.band else sse_event("state", state)
        if q.songs and self.songs:
            out += sse_event("song", self.song_now("band" if q.band else "control"))
            if not q.band:
                out += sse_event("library", {"rev": self.songs.rev})
        return out

    def _song_news(self):
        """The events about songs that are new, for a controller and for the band."""
        control = band = ""
        if self.songs.seq != self.song_seq:
            self.song_seq = self.songs.seq
            control = sse_event("song", self.songs.now())
            view = self.songs.now("band")
            # What happens to Next is no news for the band.
            if view["active"] != self.band_song:
                self.band_song = view["active"]
                band = sse_event("song", view)
        if self.songs.rev != self.library_rev:
            self.library_rev = self.songs.rev
            control += sse_event("library", {"rev": self.library_rev})
        return control, band

    def _publish(self) -> dict:
        """Needs sse_lock. Every state that leaves for a phone comes from here, so that patches fit it."""
        with self.lock:
            # A copy, because lists in the snapshot may change once the lock is free.
            text = json.dumps(self.get_snapshot(), ensure_ascii=False)
            song, band_song = self._song_news() if self.songs else ("", "")
        new = json.loads(text)
        old, self.sent = self.sent, new
        if old is None:
            return new
        message = clock = band = ""
        changed, tracks = state_patch(old, new)
        if changed or tracks:
            self.version += 1
            new["version"] = self.version
            message = sse_event("patch", {"run": new["run"], "base": old["version"], "version": self.version,
                                          "set": changed, "tracks": tracks})
        # Live going silent empties the position. A phone keeps the last one it got instead.
        silenced = not new["connected"] and not new["song_time"] and old["song_time"]
        if (old["song_time"], old["count_in"]) != (new["song_time"], new["count_in"]) and not silenced:
            self.heard = time.monotonic()
            clock = sse_event("clock", {k: new[k] for k in (
                "run", "song_time", "tempo", "is_playing", "count_in")})
        if any(q.band for q in self.sse_clients):
            before, view = band_view(old, ""), band_view(new, "")
            del before["song_time"], view["song_time"]
            if before != view:
                view = band_view(new, before["rev"])
                if silenced:
                    del view["song_time"]
                band = sse_event("band", view)
        for q in self.sse_clients:
            out = (band if q.band else message) + clock
            if q.songs:
                out += band_song if q.band else song
            if not out:
                continue
            try:
                self._put(q, out)
            except queue.Full:
                # This phone fell far behind. One full picture replaces all it has missed.
                try:
                    while True:
                        q.get_nowait()
                except queue.Empty:
                    self._put(q, self._whole(q, new))
        return new

    def _recv_loop(self) -> None:
        while self._running:
            try:
                data, _ = self.recv_sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError as e:
                if self._running:
                    obs.record_error("osc-recv-socket", e)
                time.sleep(0.1)
                continue

            flow.id = ""
            try:
                address, args = osc_decode(data)
                with live_says.heard(address, args) as refused:
                    self._receive(address, args)
                    if refused:
                        obs.log("live-refused", address=address, reason=refused)
            except Exception as e:
                # One malformed packet must never end the only thread that listens to Live.
                obs.record_error("osc-receive", e)

    def _receive(self, addr, args) -> None:
        obs.inc("osc_rx")
        with self.lock:
            inside = self.performance.unpack(addr, args)
        for message in (*inside, (addr, args)):
            self._hear(*message)

    def _hear(self, addr, args) -> None:
        now = time.monotonic()
        need_full_sync = None
        need_burst = None
        subscribe_idx = None
        fetch_dev_req = None
        changed = False

        with self.lock:
            was_conn = self.connected
            self.connected = True
            self.last_rx_mono = now
            if not was_conn:
                changed = True
                obs.log("osc-connected")
                if addr != "/live/song/get/track_names":
                    need_full_sync = "reconnected"

            if addr == "/stagerig/position":  # While a prepared song plays: beat, tempo, playing.
                if len(args) != 3 or not all(type(x) in (int, float) and math.isfinite(x) for x in args):
                    addr, args = "", []  # A broken packet still says that Live is there.
                else:
                    moving = (round(float(args[1]), 1), bool(args[2]))
                    if moving != (self.tempo, self.is_playing):
                        self.tempo, self.is_playing = moving
                        changed = True
            only_songs = self._songs_hear(addr, args)
            if self.performance.receive(addr, args):
                changed = True
            elif only_songs:
                pass  # Songs say themselves when they have something new.
            elif addr in live_picture.ADDRESSES:
                changed = self._read_picture(addr, args)
            elif self.follows and addr.startswith(("/live/track/get/", "/live/device/get/", "/live/song/get/track_names")):
                pass  # The picture has all of this, and it never means a neighbour.
            elif addr == "/live/error":
                msg = str(args[0]) if args else "Unknown AbletonOSC error"
                obs.record_live_error(msg)
                low = msg.lower()
                if not self.follows and ("send" in low or "index" in low):
                    if "1" in low and self.send_slots_ok.get(1):
                        self.send_slots_ok[1] = False
                    elif "0" in low and self.send_slots_ok.get(0):
                        self.send_slots_ok[0] = False
                changed = True
            elif addr == "/live/startup":
                need_full_sync = "live-startup"
            elif addr == "/live/test":
                pass
            elif addr == "/live/song/get/tempo" and args:
                v = round(float(args[0]), 1)
                if v != self.tempo:
                    self.tempo = v
                    changed = True
            elif addr == "/live/song/get/is_playing" and args:
                v = bool(args[0])
                if v != self.is_playing:
                    self.is_playing = v
                    changed = True
            elif addr == "/live/song/get/scenes/name":
                scenes = [{"index": i, "name": str(nm).strip()} for i, nm in enumerate(args) if str(nm).strip()]
                if scenes != self.live_scenes:
                    self.live_scenes = scenes
                    changed = True
            elif addr == "/live/song/get/track_names":
                sig = tuple(str(x) for x in args)
                if sig != self.last_track_sig:
                    is_switch = self.last_track_sig is not None
                    self.last_track_sig = sig
                    self.num_tracks = len(sig)
                    self.performance.reset()
                    self.raw_tracks.clear()
                    self.device_params.clear()
                    self.listened_tracks.clear()
                    self.send_slots_ok = {0: True, 1: True}
                    need_burst = len(sig)
                    changed = True
                    if is_switch:
                        obs.inc("set_switches")
                        obs.log("live-set-auto-remapped", track_count=len(sig), tracks=list(sig[:8]))
            elif addr.startswith("/live/track/get/") and args:
                idx = int(args[0])
                if not 0 <= idx < self.num_tracks:
                    return  # Late listener response from the previous Set.
                t = self._ensure_track(idx)
                prop = addr[len("/live/track/get/"):]
                if prop == "has_midi_input" and len(args) > 1:
                    v = bool(args[1])
                    if t["has_midi_input"] != v:
                        t["has_midi_input"] = v
                        changed = True
                    if v and t["can_be_armed"]:
                        subscribe_idx = idx
                        for attr in ("input_routing_type", "input_routing_channel", "devices/name"):
                            self.send_osc("/live/track/get/" + attr, idx)
                        for slot, available in self.send_slots_ok.items():
                            if available:
                                self.send_osc("/live/track/get/send", idx, slot)
                    elif t["can_be_armed"]:
                        # A vocalist may arm an audio track for a remote take.
                        self.send_osc("/live/track/start_listen/arm", idx)
                elif prop == "can_be_armed" and len(args) > 1:
                    v = bool(args[1])
                    if v:
                        self.send_osc("/live/track/get/arm", idx)
                    if t["can_be_armed"] != v:
                        t["can_be_armed"] = v
                        changed = True
                elif prop == "name" and len(args) > 1:
                    v = str(args[1])
                    if t["raw_name"] != v:
                        t["raw_name"] = v
                        if self.last_track_sig is not None and idx < len(self.last_track_sig):
                            sig_l = list(self.last_track_sig)
                            sig_l[idx] = v
                            self.last_track_sig = tuple(sig_l)
                        changed = True
                elif prop == "arm" and len(args) > 1:
                    v = bool(args[1])
                    if t["arm"] != v:
                        t["arm"] = v
                        changed = True
                        if v:
                            self.performance.sync_shift()  # Armed in Live, not from a phone.
                elif prop == "mute" and len(args) > 1:
                    v = bool(args[1])
                    if t["mute"] != v:
                        t["mute"] = v
                        changed = True
                elif prop == "solo" and len(args) > 1:
                    v = bool(args[1])
                    if t["solo"] != v:
                        t["solo"] = v
                        changed = True
                elif prop == "volume" and len(args) > 1:
                    v = round(float(args[1]), 4)
                    if t["volume"] != v:
                        t["volume"] = v
                        changed = True
                elif prop == "color" and len(args) > 1:
                    v = int_to_hex_color(args[1])
                    if t["color"] != v:
                        t["color"] = v
                        changed = True
                elif prop == "input_routing_type" and len(args) > 1:
                    t["routing"].add("type")
                    v = str(args[1])
                    if t["input_type"] != v:
                        t["input_type"] = v
                        changed = True
                elif prop == "input_routing_channel" and len(args) > 1:
                    t["routing"].add("channel")
                    v = str(args[1])
                    if t["input_channel"] != v:
                        t["input_channel"] = v
                        changed = True
                elif prop == "devices/name":
                    # The name of our own effect also shows its setting. That is no new device chain.
                    v = [OWN_PITCH[0] if str(x).startswith(OWN_PITCH) else str(x) for x in args[1:]]
                    if t["devices"] != v:
                        self.device_params = {k: dp for k, dp in self.device_params.items() if k[0] != idx}
                        t["devices_can_chain"] = []
                        t["device_types"] = []
                        t["devices"] = v
                        changed = True
                    # Include previously empty tracks and same-name rack replacements.
                    if v:
                        self.send_osc("/live/track/get/devices/type", idx)
                        self.send_osc("/live/track/get/devices/can_have_chains", idx)
                elif prop == "devices/type":
                    v = [int(x) for x in args[1:]]
                    if len(v) == len(t["devices"]) and t["device_types"] != v:
                        t["device_types"] = v
                        changed = True
                elif prop == "devices/can_have_chains":
                    v = [bool(x) for x in args[1:]]
                    if len(v) != len(t["devices"]):
                        return
                    if t["devices_can_chain"] != v:
                        t["devices_can_chain"] = v
                        changed = True
                    di = self._primary_device(t)
                    if di is not None and v[di]:
                        fetch_dev_req = (idx, di)
                elif prop == "send" and len(args) > 2:
                    sid = int(args[1])
                    val = round(float(args[2]), 4)
                    if sid == 0 and t["send_a"] != val:
                        t["send_a"] = val
                        changed = True
                    elif sid == 1 and t["send_b"] != val:
                        t["send_b"] = val
                        changed = True
            elif addr.startswith("/live/device/get/parameters/") and len(args) >= 2:
                t_idx = int(args[0])
                d_idx = int(args[1])
                if not 0 <= d_idx < len(self.raw_tracks.get(t_idx, {}).get("devices", [])):
                    return
                dp = self._ensure_dev_params(t_idx, d_idx)
                kind = addr[len("/live/device/get/parameters/"):]
                if kind in ("name", "value", "min", "max"):
                    key = kind + "s"
                    values = [str(x) if kind == "name" else float(x) for x in args[2:]]
                    if dp[key] != values:
                        dp[key] = values
                        changed = True

        if need_full_sync is not None:
            self.request_full_sync(need_full_sync, reset_sig=True)
        elif need_burst is not None:
            self._query_all_tracks_burst(need_burst)
            self.send_osc("/live/song/get/tempo")
            self.send_osc("/live/song/get/is_playing")
        if subscribe_idx is not None:
            self._subscribe_track_listeners(subscribe_idx)
        if fetch_dev_req is not None:
            self.request_device_params(*fetch_dev_req)
        if changed:
            self._schedule_broadcast(immediate=False)

    def _songs_hear(self, addr, args) -> bool:
        """Every packet from Live goes to the songs. True if it was only for them."""
        try:
            return bool(self.songs) and bool(self.songs.receive(addr, args))
        except (IndexError, KeyError, AttributeError, TypeError, ValueError, OverflowError) as exc:
            obs.record_error("songs-receive", exc)  # A cut or broken packet must not stop the others.
            return False

    def _read_picture(self, addr, args) -> bool:
        """Messages of stagerig_follow.py. From its first one on, nothing is asked or sent by track number."""
        if args[0] != 1 and addr not in live_picture.ANSWERS:
            return False  # Live couldn't answer. The question comes again.
        before = self.picture
        if addr == "/stagerig/stat_follow" and (before is None or args[1] not in {before.instance, *before.over}):
            over = before.over | {before.instance} if before else frozenset()
            self.picture = live_picture.LivePicture(self, args[1], args[2], over)
            obs.log("live-followed", instance=args[1])
            if before:
                # Another set, or the script was started again. Either way Live dropped our listeners.
                self.performance.reset()
                obs.inc("set_switches")
                self.request_full_sync("live-set")
        return self.follows and self.picture.receive(addr, args)

    def _heartbeat_loop(self) -> None:
        tick = 0
        while self._running:
            self.beat, self.songs_told = time.monotonic(), self._songs_health()
            time.sleep(1.0)
            tick += 1
            try:
                self._heartbeat(tick)
            except Exception as e:
                # No error may end the thread that notices when Live comes and goes.
                obs.record_error("heartbeat", e)

    def _heartbeat(self, tick: int) -> None:
        try:
            with self.lock:
                if self.connected and self.performance.poll():
                    self._schedule_broadcast()
        except Exception as exc:
            obs.record_error("transport-poll", exc)
        self.tell_songs("poll")
        for name, part in (("update", self.versions), ("camera", self.camera)):
            try:
                if part:
                    part.tick()
            except Exception as exc:
                obs.record_error(name, exc)  # The checks below matter more.
        self.ask_levels()
        if DEMO:
            return
        self._log_script()
        self._log_guard()
        self._save_keys()
        if ("live_running" in (self.osc_install.get("status"), *self.osc_install.get("others", ()))
                and not ableton_setup.live_running()):
            # At once: somebody who is asked to close and reopen Live may take only a few seconds for it.
            self.osc_install = ensure_ableton_osc_installed()
        if tick % 3:
            return
        self._retry_load()
        now = time.monotonic()
        silent = False
        with self.lock:
            age = (now - self.last_rx_mono) if self.last_rx_mono > 0 else 999.0
            if self.connected and age > (60.0 if self._songs_busy() else 10.0):
                self.connected = False
                self.picture = None
                self.performance.reset()
                self.tell_songs("reset")
                self.last_track_sig = None
                obs.log("osc-disconnected", level="warn", silence_s=round(age, 1))
                self._schedule_broadcast(immediate=True)
            elif self.picture and self.last_rx_mono - self.picture.seen > 5.0:
                # Live answers everything else. Better the old way than a picture that stands still.
                self.picture = None
                silent = True
        if silent:
            self.request_full_sync("picture-silent")
        if self.follows:
            return
        if not self.connected:
            self.send_osc("/stagerig/stat*")  # Before the track names, so that Live isn't asked for every track.
        self.send_osc("/live/song/get/track_names")
        if not self.connected and tick % 15 == 0:
            info = ableton_setup.discover()
            selected = os.path.join(info["directories"][0], "AbletonOSC")
            if (selected != self.osc_install.get("path") or not self.osc_install.get("ok")
                    or not os.path.isfile(os.path.join(selected, "__init__.py"))):
                self.osc_install = ensure_ableton_osc_installed()
        if tick % 9 == 0 and self.connected:
            self._refresh_routings_and_devices()

    def ask_levels(self) -> None:
        """Live tells how loud its tracks are for three seconds more, if a phone shows it."""
        if not self.levels or not self.levels.eyes:
            return
        if DEMO:  # demo
            self.demo_live.sound()
        elif self.follows and "levels" in self.performance.can:
            self.send_osc("/stagerig/meters")
        if time.monotonic() - self.levels.heard > 2.5:  # Live answers at once. No meter stands still without it.
            self.levels.put({})

    def _log_script(self) -> None:
        """Which script runs in Live, and the errors that it survived."""
        before, now = self.script or {}, self.performance.script
        if now is None:
            return
        self.script = now
        if any(now.get(key) != before.get(key) for key in ("script", "files", "live", "can")):
            obs.log("live-script", reason=self.performance.script_health()["state"], script=now["script"], live=now["live"],
                    can=now["can"])
        if now.get("faults") and now["faults"] != before.get("faults"):
            obs.record_live_error(f"The script in Live went on after an error ({now['faults']} so far): {now.get('fault')}")

    def _log_guard(self) -> None:
        """Live's Automation Arm was on, and a move or a take of ours had to be kept out of its automation."""
        picture = self.picture
        now = (picture.instance, picture.guards) if picture else self.guards
        if now[1] and now != self.guards:
            obs.log("live-capture-automation-guarded", reason="auto-write-off", times=now[1])
        self.guards = now

    @staticmethod
    def _primary_device(t):
        """The device whose controls a phone shows: the instrument, never a MIDI effect in front of it."""
        if 1 in t["device_types"]:
            return t["device_types"].index(1)
        if True in t["devices_can_chain"]:
            return t["devices_can_chain"].index(True)
        return next((i for i, name in enumerate(t["devices"]) if not name.startswith(OWN_PITCH)), None)

    def shift_tracks(self):
        """Playable tracks with their keyboard, or None while Live is still describing the set."""
        if self.picture and not self.picture.complete:
            return None
        tracks = list(self.raw_tracks.values())
        # Before the first answer there are no tracks at all. That says nothing about the key, which the set may hold.
        described = tracks and len(tracks) == self.num_tracks and all(
            t["has_midi_input"] is not None
            and (len(t["routing"]) == 2 or not (t["has_midi_input"] and t["can_be_armed"])) for t in tracks)
        if not described and not DEMO:
            return None
        return self._build_buses_and_tracks()[1]

    def _build_buses_and_tracks(self):
        midi_tracks = [
            self.raw_tracks[i]
            for i in sorted(self.raw_tracks.keys())
            if self.raw_tracks[i]["has_midi_input"] is True and self.raw_tracks[i]["can_be_armed"]
        ]

        channels_by_input = {}
        for t in midi_tracks:
            channels_by_input.setdefault(t["input_type"] or "All Ins", set()).add(t["input_channel"] or "All Channels")

        meta_map = self.data.get("trackMeta", {})
        bus_meta = self.data.get("busMeta", {})
        tracks_out = []
        buses_map = {}
        discovered_order = []

        for t in midi_tracks:
            idx = t["index"]
            meta = meta_map.get(t["raw_name"], {})
            inp = t["input_type"] or "All Ins"
            ch = t["input_channel"] or "All Channels"
            ch_set = channels_by_input.get(inp, set())
            has_split = len(ch_set) > 1 and ch.lower() != "all channels"
            auto_bus_id = f"{inp} ({ch})" if has_split else inp
            bus_id = meta.get("bus") or auto_bus_id

            if bus_id not in buses_map:
                discovered_order.append(bus_id)
                bm = bus_meta.get(bus_id, {})
                buses_map[bus_id] = {
                    "id": bus_id,
                    "label": bm.get("label") or bus_id,
                    "source": inp,
                    "channel": ch if has_split else "All",
                    "track_indices": [],
                }
            buses_map[bus_id]["track_indices"].append(idx)

            macros = []
            primary_dev_idx = self._primary_device(t)

            if primary_dev_idx is not None:
                dp = self.device_params.get((idx, primary_dev_idx))
                if dp and dp["names"] and all(len(dp[k]) >= len(dp["names"]) for k in ("values", "mins", "maxs")):
                    for pi, pname in enumerate(dp["names"]):
                        if pi == 0 and pname.lower() == "device on":
                            continue
                        val = dp["values"][pi] if pi < len(dp["values"]) else 0.0
                        mn = dp["mins"][pi] if pi < len(dp["mins"]) else 0.0
                        mx = dp["maxs"][pi] if pi < len(dp["maxs"]) else 1.0
                        if mx <= mn:
                            mx = mn + 1.0
                        macros.append({
                            "device": primary_dev_idx,
                            "param": pi,
                            "name": pname,
                            "value": round(val, 4),
                            "min": round(mn, 4),
                            "max": round(mx, 4),
                        })
                        if len(macros) >= 8:
                            break

            tracks_out.append({
                "index": idx,
                "identity": self._identity(idx, t),
                "raw_name": t["raw_name"],
                "group": t.get("group", ""),
                "name": clean_generic_name(t["raw_name"], t["devices"], idx, meta.get("label", "")),
                "bus": bus_id,
                "input_type": inp,
                "input_channel": ch,
                "arm": t["arm"],
                "mute": t["mute"],
                "solo": t["solo"],
                "volume": t["volume"],
                "send_a": t["send_a"],
                "send_b": t["send_b"],
                "color": meta.get("color") or t["color"],
                "devices": list(t["devices"]),
                "primary_device": primary_dev_idx,
                "macros": macros,
            })

        saved_order = self.data.get("ui", {}).get("busOrder", [])
        ordered_ids = [b for b in saved_order if b in buses_map] + [b for b in discovered_order if b not in saved_order]
        for bus in buses_map.values():
            bus["octave"] = self.performance.octaves.get(bus["id"], 0)
            bus["drums"] = self.performance.has_drums_only(bus["track_indices"])
        return [buses_map[b] for b in ordered_ids], tracks_out

    def _identity(self, index, row):
        """One name for a track in Live. It moves with the track and is never used again."""
        picture = self.picture
        if not picture:
            return f"osc/{index}/{row['raw_name']}"
        key = next((k for k in live_picture.MIXER.values() if k != "arm" and (index, k) in picture.controls), "arm")
        return f"{picture.instance}/{picture.controls.get((index, key))}"

    def _mix_tracks(self):
        """Mixer controls are independent of the armable instrument pads."""
        channels = []
        picture = self.picture
        for index, row in {**self.raw_tracks, **(picture.outputs if picture else {})}.items():
            role = row.get("role") or ("instrument" if row["has_midi_input"] else "audio")
            if role == "private" or row["has_midi_input"] is None:
                continue
            if picture:
                # Only what Live has: Main has no Mute, a track without sound no fader.
                keys = [key for key in live_picture.MIXER.values() if key != "arm" and (index, key) in picture.controls]
                if not keys:
                    continue  # Old bridge without audio controls.
                identity = f"{picture.instance}/{picture.controls[index, keys[0]]}"
            else:
                if not DEMO and (row.get("role") or not row["has_midi_input"]):
                    continue  # Legacy OSC cannot identify managed audio safely.
                keys = ["volume"] if role == "backing" else ["volume", "mute", "solo", *self._sends()]
                if DEMO and role != "backing":  # demo
                    keys.append("pan")
                identity = f"osc/{index}/{row['raw_name']}"
            channel = dict(index=index, identity=identity, role=role, name=row["raw_name"],
                           color=row["color"], **{key: row[key] for key in keys})
            if role == "audio" and picture and (index, "arm") in picture.controls:
                channel["arm"] = row["arm"]
            can = DemoLive.CAN if DEMO else self.performance.can  # demo
            if not row.get("role") and "remove" in can and len(self.raw_tracks) > 1:  # Live needs one track.
                channel["removable"] = True
            channels.append(channel)
        return sorted(channels, key=lambda c: {"backing": -1, "return": 1, "main": 2}.get(c["role"], 0))

    def get_snapshot(self) -> dict:
        with self.lock:
            buses, tracks = self._build_buses_and_tracks()
            return {
                **self.performance.snapshot(),
                "camera": self.camera and self.camera.view(),
                "demo": DEMO,
                "page": self.page,
                "storage_error": self.storage_error,
                "recovered": self.recovered,
                "connected": self.connected,
                "run": RUN_ID,
                "version": self.version,
                "tempo": self.tempo,
                "is_playing": self.is_playing,
                "send_slots": dict(self.send_slots_ok),
                "buses": buses,
                "tracks": tracks,
                "mix_tracks": self._mix_tracks(),
                "scale": self.picture.scale if self.picture else None,
                "automation": self.picture.automation if self.picture and "automation" in self.performance.can else None,
                **{name: getattr(self.picture, name) if self.picture and "undo" in self.performance.can else None
                   for name in ("undo", "redo")},
                "live_scenes": self.live_scenes,
                "ui": self.data["ui"],
                "trackMeta": self.data["trackMeta"],
                "busMeta": self.data["busMeta"],
                "combos": self.data["combos"],
                "songs": self.data["songs"],
                **(self.demo_live.state() if DEMO else {}),  # demo
            }

    @staticmethod
    def _meant(rows, intent) -> dict:
        """The track a phone means. Another one may have taken its place meanwhile, so its identity has to fit."""
        row = next((r for r in rows if r["index"] == intent.get("track")), None)
        given = intent.get("identity")
        # In the demo no track can move.
        if not row or given != row["identity"] and not (DEMO and given is None):
            raise Refused(live_picture.GONE, "stale")
        return row

    def _move(self, intent, idx, what, value):
        """A finger moves a fader or a knob. Needs the lock. What it returns is for _let_go(), without the lock."""
        touch = intent.get("touch")
        if touch not in (None, 0, 1):
            raise Refused("Reload this page, then try again.", "bad_request", 400)
        if self.picture:
            return self.picture, self.picture.move(idx, what, value, None if touch is None else int(touch))
        return self._change([(idx, what, value)])

    def _let_go(self, move) -> None:
        """Live gets the moves of all fingers together, 60 times a second at most. Every request waits until its own value is
        gone, so the last one never stays behind."""
        picture, turn = move or (None, 0)
        while picture:
            with self.lock:
                wait = picture.flush(turn) if picture is self.picture else 0  # Else another set was opened.
            if not wait:
                return
            time.sleep(wait)

    @staticmethod
    def _number(value) -> float:
        if type(value) not in (int, float, bool) or not math.isfinite(value):
            raise Refused("Reload this page, then try again.", "bad_request", 400)
        return float(value)

    def _sends(self) -> list:
        return [name for slot, name in enumerate(("send_a", "send_b")) if self.send_slots_ok.get(slot, True)]

    def _disarm(self, tracks) -> list:
        """Changes that disarm these tracks. Live skips what is off already, and may be a tap ahead of the picture."""
        return [(t["index"], "arm", False) for t in tracks]

    def _change(self, changes) -> None:
        """Carry out [(track, what, value), ...]. "what" is a mixer control, or (device, parameter)."""
        if self.picture:
            self.picture.put(changes)  # All of it or nothing. The phones see it once Live has done it.
            return
        for idx, what, value in changes:  # The demo, and Panic without a picture
            if not isinstance(what, tuple) and not isinstance(value, bool):
                value = round(value, 4)
            if DEMO:  # demo
                self.demo_live.changed(idx, what, value)
            if isinstance(what, tuple):
                self.device_params[idx, what[0]]["values"][what[1]] = value
            else:
                self.raw_tracks[idx][what] = value

    def perform(self, intent: dict) -> dict:
        obs.inc("performs")
        kind = str(intent.get("type", ""))

        if kind == "coverSound":
            step = intent.get("ms")
            if type(step) is int and abs(step) <= 100 and self.camera:
                self.camera.move_sound(step)
            return self.get_snapshot()
        if kind == "coverStyle":
            style, mix = intent.get("style"), intent.get("mix")
            if style in cover.STYLES and type(mix) is int and 0 <= mix < 1000 and self.camera:
                self.camera.choose_edit(style, mix)
            return self.get_snapshot()
        if kind == "coverAudio":
            if intent.get("sound") in cover.VOICES and self.camera:
                self.camera.choose_sound(intent["sound"])
            return self.get_snapshot()
        if kind == "coverSeen":
            if self.camera:
                self.camera.covers.was_seen(str(intent.get("key", "")))
            return self.get_snapshot()
        if not self.connected and kind not in ("configure", "sync", "panic"):
            raise Refused("Waiting for Ableton Live. Open it on the PC, then try again.", "waiting_for_live", 503, retry=2)
        if kind in ("selectPatch", "setParam", "setDeviceParam", "setLevels", "recallSnapshot") and not self.picture and not DEMO:
            # Then there are only places, and those may belong to other tracks by now.
            raise Refused("Third Hand can't change your tracks right now. If this stays, close Ableton Live and open it again.",
                          "waiting_for_live", 503, retry=2)
        with self.lock:
            if self.performance.perform(intent):
                self._schedule_broadcast(immediate=True)
                return self.get_snapshot()

        if kind == "selectPatch":
            exclusive = bool(intent.get("exclusive", True))
            with self.lock:
                _, tracks = self._build_buses_and_tracks()
                same = [t for t in tracks if t["raw_name"] == intent.get("expectedName")]
                if "identity" not in intent and len(same) == 1:
                    # A page of version 2.1 sends no identity. The name says as much if only one track has it.
                    intent = dict(intent, identity=same[0]["identity"])
                target = self._meant(tracks, intent)
                idx, bus = target["index"], target["bus"]
                new_arm = exclusive or not target["arm"]
                if new_arm:
                    self.performance.sync_shift(arming={idx}, again=True)  # In tune before it can sound.
                changes = [(idx, "arm", new_arm)]
                if new_arm and target["mute"]:
                    changes.append((idx, "mute", False))
                if exclusive:
                    changes += self._disarm(t for t in tracks if t["bus"] == bus and t["index"] != idx)
                self._change(changes)
                obs.log("patch-selected" if exclusive else "patch-toggled", mode="solo" if exclusive else "layer",
                        bus=bus, track=idx, arm=new_arm, disarmed=[c[0] for c in changes if c[1:] == ("arm", False)])
            self._schedule_broadcast(immediate=True)
            return self.get_snapshot()

        if kind == "setLevels":  # One finger moves the faders of several tracks.
            levels = intent.get("levels")
            if not isinstance(levels, list) or not 0 < len(levels) < 1000 or not all(isinstance(level, dict) for level in levels):
                raise Refused("Reload this page, then try again.", "bad_request", 400)
            with self.lock:
                rows = self._mix_tracks()
                wanted = [(self._meant(rows, level), self._number(level.get("value"))) for level in levels]
                if not all("volume" in row for row, _ in wanted):  # All of them move or none.
                    raise Refused(live_picture.GONE, "stale")
                for row, value in wanted:
                    move = self._move(intent, row["index"], "volume", value)
            self._let_go(move)
            self._schedule_broadcast(immediate=False)
            return {"ok": True}

        if kind in ("setParam", "setDeviceParam"):
            what, value = intent.get("param"), self._number(intent.get("value"))
            if kind == "setDeviceParam":
                what = intent.get("device"), what
            with self.lock:
                # What isn't there is refused by the picture, and the script in Live keeps every value in its range.
                idx = self._meant(self._mix_tracks(), intent)["index"]
                if what == "arm" and value:
                    self.performance.sync_shift(arming={idx}, again=True)
                move = (self._change([(idx, what, bool(value))]) if what in live_picture.SWITCHES
                        else self._move(intent, idx, what, value))
            self._let_go(move)
            self._schedule_broadcast(immediate=False)
            return {"ok": True}

        if kind == "fetchMacros":
            if not self.follows:
                self.request_device_params(int(intent["track"]), int(intent.get("device", 0)))
            return {"ok": True}

        if DEMO and not (kind in ("deleteTrack", "undoLive", "redoLive") and self.is_recording()):  # demo
            with self.lock:
                done = self.demo_live.perform(intent)
            if done:
                self._schedule_broadcast(immediate=True)
                return {"ok": True}

        if kind in ("autoWrite", "reenableAutomation"):
            with self.lock:
                self.performance.need("automation")
                if kind == "reenableAutomation":
                    self.picture.reenable()
                elif type(intent.get("on")) is bool:
                    self.picture.auto(intent["on"])
                else:
                    raise Refused("Reload this page, then try again.", "bad_request", 400)
                obs.log("automation-tapped", reason=kind, on=intent.get("on"))
            return {"ok": True}

        if kind in ("tapTempo", "setTempo", "deleteTrack", "undoLive", "redoLive") and self.is_recording():
            raise Refused("Stop the recording first.", "recording")

        if kind == "deleteTrack":
            with self.lock:
                self.performance.need("remove")
                row = self._meant(self._mix_tracks(), intent)
                if intent.get("name") != row["name"]:
                    raise Refused(live_picture.GONE, "stale")
                if not row.get("removable"):
                    raise ValueError("Live needs at least one track." if row["role"] in ("instrument", "audio")
                                     else "This track can't be deleted from the phone.")
                self.picture.remove(int(row["identity"].split("/")[1]), row["name"])
                obs.log("track-deleted", reason="tapped", role=row["role"])
            return {"ok": True}

        if kind in ("undoLive", "redoLive"):
            with self.lock:
                self.performance.need("undo")
                self.picture.step(kind == "redoLive", intent.get("id"))
                obs.log("live-undone" if kind == "undoLive" else "live-redone", reason="tapped")
            return {"ok": True}

        if kind == "tapTempo":
            self.send_osc("/live/song/tap_tempo")
            self.send_osc("/live/song/get/tempo")
            return {"ok": True}

        if kind == "setTempo":
            if "rendition" in intent:
                with self.lock:
                    active = self.songs and self.songs.now().get("active")
                    if (not active or active["rendition"] != intent["rendition"] or not active.get("follows")
                            or self.is_recording() or self.performance.take != "idle"):
                        raise ValueError("Choose the active song and enable Follow Live’s tempo first.")
            bpm = max(40.0, min(260.0, round(float(intent["bpm"]), 1)))
            self.send_osc("/live/song/set/tempo", bpm)
            with self.lock:
                self.tempo = bpm
            self._schedule_broadcast(immediate=True)
            return self.get_snapshot()

        if kind == "panic":
            with self.lock:
                self.performance.panic()
                self.send_osc("/live/song/stop_playing")
                self.is_playing = False
                for idx, t in self.raw_tracks.items():
                    if t["has_midi_input"]:
                        if not self.picture:  # All of them are meant, so a place can't be the wrong one.
                            self.send_osc("/live/track/set/arm", idx, False)
                        # One by one, so that a track that is just gone doesn't keep the others armed.
                        with contextlib.suppress(ValueError):
                            self._change([(idx, "arm", False)])
            obs.log("panic-triggered", level="warn")
            self._schedule_broadcast(immediate=True)
            return self.get_snapshot()

        if kind == "sync":
            self.request_full_sync("user-sync", reset_sig=True)
            return {"ok": True}

        if kind == "recallSnapshot":
            validate_snapshot(intent)
            armed_names = set(intent.get("armedNames", []))
            levels = intent.get("levels", {}) or {}
            bpm = intent.get("bpm")

            with self.lock:
                _, tracks = self._build_buses_and_tracks()
                by_name = {t["raw_name"]: t["index"] for t in tracks}
                target_set = {by_name[nm] for nm in armed_names if nm in by_name}
                matched = [t for t in tracks if t["raw_name"] in armed_names]
                if len(target_set) != len(armed_names):
                    raise ValueError("Some of these sounds are missing from this Live set.")
                if len(matched) != len(armed_names):
                    raise ValueError("Two tracks in Live have the same name. Rename one, then tap again.")
                if not target_set:  # Only places, as version 1 saved them. Other tracks may sit there now.
                    raise ValueError("This was saved by an older version. Turn the sounds on, then use Save these sounds again.")
                skipped, changes = 0, []
                for raw_nm, lv in levels.items():
                    idx = by_name.get(raw_nm)
                    if idx not in target_set:
                        continue
                    track = next(t for t in tracks if t["index"] == idx)
                    for saved in lv.get("macros", []):
                        # Find the rack by name. Its slot moves when transpose adds a Pitch device.
                        macro = next((m for m in track["macros"] if m["name"] == saved["name"]
                                      and m["param"] == saved["param"]), None)
                        if not macro or saved.get("rack") != track["devices"][macro["device"]]:
                            skipped += 1
                        else:
                            value = min(macro["max"], max(macro["min"], float(saved["value"])))
                            changes.append((idx, (macro["device"], macro["param"]), value))
                    changes += [(idx, name, max(0.0, min(1.0, float(lv[name]))))
                                for name in ("volume", *self._sends()) if name in lv
                                # A track that lost its instrument has no fader any more.
                                and (not self.follows or (idx, name) in self.picture.controls)]

                self.performance.sync_shift(arming=target_set, again=True)
                for idx in target_set:
                    changes.append((idx, "arm", True))
                    if self.raw_tracks[idx]["mute"]:
                        changes.append((idx, "mute", False))
                changes += self._disarm(t for t in tracks if t["index"] not in target_set)
                self._change(changes)

                self.performance.error = (
                    "Some rack controls changed in Live, so their saved positions were left alone." if skipped else "")

                if bpm is not None:
                    b = max(40.0, min(260.0, float(bpm)))
                    if not self.is_recording():
                        self.send_osc("/live/song/set/tempo", b)
                        self.tempo = round(b, 1)
                    elif abs(b - self.tempo) >= .05:
                        self.performance.error = "The tempo stays as it is while Live is recording."

                obs.log("snapshot-recalled", label=intent.get("label", ""), armed=sorted(target_set), bpm=bpm, macros_skipped=skipped)

            self._schedule_broadcast(immediate=True)
            return self.get_snapshot()

        if kind == "configure":
            validate_config(intent)
            with self.data_lock:
                # Edit a copy, so a failed save never leaves phones showing unsaved changes.
                data = {key: value.copy() for key, value in self.data.items()}
                if "ui" in intent and isinstance(intent["ui"], dict):
                    data["ui"].update(intent["ui"])
                for key in ("trackMeta", "busMeta"):
                    if key in intent and isinstance(intent[key], dict):
                        for k, v in intent[key].items():
                            if v is None:
                                data[key].pop(k, None)
                            else:
                                data[key][k] = v
                for key in ("combos", "songs"):
                    if key in intent and isinstance(intent[key], list):
                        data[key] = intent[key]
                try:
                    self._save_data(data)
                except ValueError:
                    self._schedule_broadcast()
                    raise
                with self.lock:
                    self.data = data
            obs.log("config-updated", keys=list(intent.keys()))
            self._schedule_broadcast(immediate=True)
            return self.get_snapshot()

        raise ValueError(f"Unknown intent type: {kind}")

    def _songs_health(self) -> dict:
        try:
            studio = self.song_now()["studio"]
            library = getattr(self.songs, "library", None)
            return {"addon": studio.get("state", ""), "processor": studio.get("provider", ""),
                    "library": getattr(library, "trouble", "") or "ok"}
        except Exception as exc:  # Health must answer whatever state the songs are in.
            obs.record_error("songs-health", exc)
            return {}

    def _songs_busy(self) -> bool:
        """Live is bringing a recording in, and says nothing while it does."""
        try:
            return bool(self.songs and self.songs.live.busy())
        except Exception as exc:  # The look for a lost Live must go on.
            obs.record_error("songs-busy", exc)
            return False

    def _songs_at_work(self) -> bool:
        try:
            return self.songs.at_work()
        except Exception as exc:
            obs.record_error("songs-at-work", exc)
            return True  # Nothing is known about them, so leave them alone.

    def studio_python(self):
        """How to start a script with the packages of Studio. None while Studio isn't there."""
        studio = getattr(self.songs, "studio", None)
        return [studio.tools / "python.exe", "-X", "utf8"] if studio and studio.state() == "ready" else None

    def is_recording(self) -> bool:
        return self.performance.recording or self.performance.take in ("countIn", "recording")

    def rest(self) -> int:
        """How much Third Hand may do by itself now, without anybody noticing. For new_version.py."""
        live = self.connected or ableton_setup.live_running()
        music = self.is_playing or self.performance.recording or self.performance.take != "idle"
        if (live and music or time.monotonic() - self.touched < 60 or self._songs_at_work()
                or self.camera and self.camera.busy()):
            return BUSY
        if live or HTTP_PORT != 8765:  # Setup finds Third Hand only on its usual port.
            return IDLE
        with self.sse_lock:
            return CLOSED if self.sse_clients or self.camera and self.camera.here() else ALONE

    def health(self) -> dict:
        """Third Hand at a glance. It reads what the threads have found out and waits for no lock of the rig or the songs, so it
        changes nothing, starts nothing, and also answers while something hangs."""
        now, state = time.monotonic(), self.sent or {}
        why = [name for name, wrong in (
            ("stuck", self.beat and now - self.beat > STUCK), ("no_live", not self.connected), ("storage", self.storage_error),
            ("error", obs.fresh())) if wrong]
        with obs.lock:
            metrics = dict(obs.metrics)
            last_err = obs.last_error
            last_live_err = obs.last_live_error
            recent = obs.recent[-8:]
        live, phones = self._live_health(now), len(self.sse_clients)
        way = phone_way()
        return {
            "app": "StageRig",
            "version": VERSION,
            "release": RELEASE,
            "demo": DEMO,
            "status": "down" if "stuck" in why else "degraded" if why else "healthy",
            "why": why,
            "live_version": self.performance.live_version,
            "live_program": self.live_program.stem if self.live_program else "",
            "live_script": live.get("script"),
            "ableton_osc": live,
            "bridge": self.performance.bridge and self.performance.can_shift,
            "songs": self._songs_health() if self.songs_told is None else self.songs_told,
            "camera_link": self._camera_health(state.get("camera") or {}),
            "phone_link": {"status": way, "port": HTTP_PORT, "phones": phones, "firewall": network.firewall.state(HTTP_PORT),
                           "ways": [{"kind": kind, "label": label(kind, a), "ip": a.ip} for kind, a in network.known()]},
            "internet_probe": {"status": network.status, "text": network.why(),
                               "checked_ts": time.strftime(STAMP, time.localtime(network.asked)) if network.asked else None},
            "active_jobs": [{name: job[name] for name in ("id", "kind", "state", "stage", "percent")} for job in jobs.active()],
            "last_error_ts": last_err and last_err["ts"],
            "host": socket.gethostname(),
            "platform": {"win32": "Windows", "darwin": "macOS"}.get(sys.platform, "Linux"),
            "frozen_exe": IS_FROZEN,
            "http_port": HTTP_PORT,
            "firewall_ok": way != "blocked",
            "hardware_profile": hardware.view(),
            "osc_install": self.osc_install,
            "rig_notice": self.storage_error or self.recovered,
            "osc_connected": self.connected,
            "last_osc_rx_ms": live["heard_ms"],
            "live_follow": self.picture.stats if self.picture else None,
            "buses": len(state.get("buses", ())),
            "tracks": len(state.get("tracks", ())),
            "sse_clients": phones,
            "metrics": metrics,
            "last_error": last_err,
            "last_live_error": last_live_err,
            "recent_events": recent,
        }

    def _live_health(self, now) -> dict:
        """Live and the script in it. What the script says about itself comes from performance.py."""
        tell = getattr(self.performance, "script_health", None)
        told = tell() if tell else {"state": "silent"} if not self.connected else \
            {"script": "", "state": "ok" if self.performance.bridge and self.performance.can_shift else "old"}
        return {**told, "connected": self.connected, "heard_ms": int((now - self.last_rx_mono) * 1000) if self.last_rx_mono > 0 else None,
                "installed": self.osc_install.get("status", "")}

    def _camera_health(self, told) -> dict:
        """told: what the phones know about it. To ask the camera itself would mean a look at the disk."""
        camera = self.camera
        status = "off" if not camera else "ready" if told.get("ready") else "trouble" if camera.here() else "waiting"
        return {"status": status, "text": told.get("text", ""), "port": camera_port()}


rig = None
http_srv = None
hardware = HardwareProfiler(Path(RUNTIME_DIR, "hardware.json"), obs.log)
jobs = JobStore(Path(RUNTIME_DIR, "jobs.db"), obs.log)


def phone_way() -> str:
    """How a phone gets to the Stage, see ConnectivityMonitor.link()."""
    way = network.link(HTTP_PORT, bool(http_srv and http_srv.for_phones))
    return "ready" if DEMO and way == "blocked" else way  # The demo leaves the rules of Windows alone.


def network_changed() -> None:
    """This PC got or lost an address, or Windows has other rules. The camera's certificate has to name an address before a phone comes
    that way."""
    open_to_phones()
    if camera_srv:
        camera_window()


def may_go_online():
    """Whether the player wants songs from the internet. None until that is known: then nobody goes there."""
    library = getattr(rig and rig.songs, "library", None)
    return library.setting("online") if library and library.opened else None


network = ConnectivityMonitor(obs.log, network_changed, may_go_online, note=Path(RUNTIME_DIR, "firewall-asked"))


def plays_in_own_wifi() -> bool:
    """Whether a phone plays or films, and is in the Wi-Fi that this PC opened."""
    if not rig:
        return False
    own = {a.ip for kind, a in network.known() if kind == "hotspot"}
    with rig.sse_lock:
        plays = any(q.here in own for q in rig.sse_clients)
    return plays or bool(rig.camera and rig.camera.here() and rig.camera.at in own)


own_wifi = OwnWifi(Path(RUNTIME_DIR, "own-wifi.json"), obs.log, lambda: network.likely(), lambda: plays_in_own_wifi())


def way_to_songs() -> str:
    """A download failed. YouTube is asked again at once, and this is what stood in the way when it was asked the last time."""
    network.ask_again()
    return network.why()


MANIFEST_JSON = json.dumps({
    "name": "Third Hand",
    "short_name": "Third Hand",
    "start_url": "/",
    "display": "fullscreen",
    "orientation": "any",
    "background_color": "#111214",
    "theme_color": "#111214",
    "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
}).encode("utf-8")

ICON_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 192 192">'
    b'<rect width="192" height="192" fill="#111214"/>'
    b'<rect x="16" y="16" width="160" height="160" fill="none" stroke="#2D3138" stroke-width="4"/>'
    b'<line x1="96" y1="16" x2="96" y2="176" stroke="#2D3138" stroke-width="4"/>'
    b'<line x1="16" y1="96" x2="176" y2="96" stroke="#2D3138" stroke-width="4"/>'
    b'<rect x="28" y="28" width="56" height="8" fill="#F5B700"/>'
    b'<rect x="108" y="108" width="56" height="8" fill="#C23E0A"/>'
    b'</svg>'
)


class PinError(Refused):
    """A message for the person typing the PIN."""

    def __init__(self, message, retry=0):
        super().__init__(message, "forbidden", retry=retry)


class PlainServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"  # On Windows it lets a second program take over the port, and nobody needs it there.
    request_queue_size = 64  # Several phones can reconnect at the same moment.

    def server_bind(self):
        """HTTPServer looks up the full name of this PC here. Offline that can take seconds, and nobody reads it."""
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        """What nobody caught in the thread of a connection. http.server would print it, and the window has no place for that."""
        error = sys.exc_info()[1]
        if not api.hung_up(error):
            obs.record_error("http-connection", error)


class PhoneDoor(PlainServer):
    """Listens for other devices beside the server that began for this PC alone, and hands it whoever comes in."""

    def process_request(self, request, client_address):
        http_srv.process_request(request, client_address)


opening = threading.Lock()


def open_to_phones() -> None:
    """Third Hand listens for this PC alone while Windows would ask a question of its own, see run_server() and Firewall.silent().
    Once there is a rule, it listens for phones too."""
    with opening:
        if not http_srv or http_srv.for_phones or network.firewall.silent(HTTP_PORT):
            return
        try:
            door = PhoneDoor((HOST, http_srv.server_port), None)
        except OSError as e:  # The window says so, and network_changed() tries again.
            obs.record_error("http-bind", e, port=HTTP_PORT)
            return
        threading.Thread(target=door.serve_forever, name="phones", daemon=True).start()
        http_srv.for_phones = True
        obs.log("open-to-phones", reason="Windows has a rule about it")


class StageHTTPServer(PlainServer):
    for_phones = True  # Whether other devices can come in, as far as it is up to Third Hand.

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.pairing_path = Path(RUNTIME_DIR, "pairing.json")
        self.new_pins()
        if not DEMO:
            try:
                codes = json.loads(self.pairing_path.read_text(encoding="ascii"))
                if set(codes) == {"control", "band"} and all(
                        re.fullmatch(r"[a-zA-Z0-9_-]{24}", v) for v in codes.values()):
                    self.pairing = codes
                    return
                obs.log("pairing-renewed", level="warn", reason="the saved codes are damaged")
            except FileNotFoundError:
                pass  # The first start.
            except (OSError, ValueError, TypeError) as e:
                obs.log("pairing-renewed", level="warn", reason=type(e).__name__)  # Its message could name a code.
        self.rotate_pairing()

    PIN_TRIES = 10
    PIN_WINDOW = 300

    def new_pins(self):
        """Short codes for phones that can't scan. They change on every start and are never saved."""
        self.pin_lock = threading.Lock()
        self.pin_misses = 0
        self.pin_pause = 60
        self.pin_locked_until = 0.0
        numbers = secrets.SystemRandom().sample(range(1_000_000), 3)
        self.pins = {role: f"{n:06d}" for role, n in zip(("control", "band", "camera"), numbers)}
        self.pin_until = dict.fromkeys(self.pins, 0.0)

    def show_pins(self, roles=("control", "band")):
        """Each one counts only while somebody can read it."""
        self.pin_until.update(dict.fromkeys(roles, time.monotonic() + self.PIN_WINDOW))
        return {role: self.pins[role] for role in roles}

    def check_pin(self, pin):
        """Return the role for a PIN. Six digits are only safe with a limit on guesses."""
        with self.pin_lock:
            now = time.monotonic()
            shown = [role for role, until in self.pin_until.items() if now <= until]
            if not shown:
                raise PinError("Open the Third Hand window on the PC, or the camera on the player's phone, then enter the PIN it shows.")
            if now < self.pin_locked_until:
                left = math.ceil(self.pin_locked_until - now)
                raise PinError(f"Too many wrong PINs. Wait {math.ceil(left / 60)} min, or scan the QR code.", left)
            for role in shown:
                if isinstance(pin, str) and secrets.compare_digest(pin.encode(), self.pins[role].encode()):
                    if role == "control":  # Whoever knows another one could go on guessing this one without a pause.
                        self.pin_misses, self.pin_pause = 0, 60
                    return role
            self.pin_misses += 1
            if self.pin_misses >= self.PIN_TRIES:
                self.pin_misses = 0
                obs.log("pins-paused", level="warn", reason="too many wrong ones", seconds=self.pin_pause)
                self.pin_locked_until = now + self.pin_pause
                self.pin_pause = min(3600, self.pin_pause * 2)
            raise PinError("Wrong PIN. Compare it with the one on the PC or on the player's phone.")

    def rotate_pairing(self):
        self.new_pins()
        self.pairing = {role: secrets.token_urlsafe(18) for role in ("control", "band")}
        if not DEMO:
            path = self.pairing_path
            try:
                tmp = path.with_suffix(".tmp")
                with open(tmp, "w", encoding="ascii", opener=lambda p, f: os.open(p, f, 0o600)) as out:
                    json.dump(self.pairing, out)
                os.replace(tmp, path)
            except OSError:
                obs.log("pairing-session-only", level="warn")


UNKNOWN = "Reload this page."  # It asks for something that this Third Hand does not have, so one of the two is older.
# The commands that need an Idempotency-Key, and the older name of each. There is one way to carry them out.
STRICT = {"/api/record/start": "recordTake", "/api/take/redo": "retake", "/api/take/stop": "stopTake",
          "/api/track/delete": "deleteTrack", "/api/song/load": "grab", "/api/song/delete": "delete"}
LIVE_WAIT = 2.0  # Seconds that these wait for Live's answer. Live answers within a tick of its script, about 0.1 s.
# Live says no in sentences only. These are the ones that a page can act on.
LIVE_SAID = {live_picture.GONE: "stale", "Stop the recording first.": "recording", "Third Hand is already recording.": "recording"}
once = api.Once()
live_says = api.LiveAnswers()
# How a proxy says that it asks for somebody else: the standard, the usual names, and the one in the example of nginx.
PROXY = re.compile("via|forwarded|x-forwarded-.+|x-real-ip", re.I)
OPENS = {"bt-pan": ["control.exe", "printers"], "bt-settings": "ms-settings:bluetooth", "hotspot-settings": "ms-settings:network-mobilehotspot",
         "wifi-settings": "ms-settings:network-wifi"}


# The rest of /api/health names folders of the PC, other devices, and what went wrong where.
FOR_PHONES = ("app", "version", "release", "demo", "status", "why", "live_version", "live_script", "ableton_osc", "bridge", "osc_connected",
              "songs", "camera_link", "phone_link", "internet_probe", "active_jobs", "hardware_profile", "last_error_ts", "buses", "tracks")


def health_for_phones(told: dict) -> dict:
    inside = {"phone_link": "ways", "ableton_osc": "last_fault"}
    return {name: {key: value for key, value in told[name].items() if key != inside[name]} if name in inside else told[name]
            for name in FOR_PHONES}


def job_view(job: dict) -> dict:
    return {name: value for name, value in job.items() if name != "tries"}


def saved_songs(asked: dict) -> dict:
    """A page of all songs on this PC, as rows of the Songs tab. The last one played would be a bad order: it changes while somebody looks."""
    songs = rig.songs
    if DEMO:
        return api.page(songs.pc()["songs"], lambda row: (0, row["id"]), asked)
    songs._open()
    with songs.library.lock:
        came = {one: recording["added"] for one, recording in songs.library.data["recordings"].items()}
        saved = [(came[version["recording"]], one) for one, version in songs.library.data["versions"].items()]
    page = api.page(saved, tuple, asked)
    # One of them may have been deleted meanwhile. Then nothing is left but its number.
    page["items"] = [row for row in songs._rows([one for _, one in page["items"]]) if row["title"]]
    return page


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 400  # Seconds without a word before a connection is closed. Otherwise each phone that vanishes would leave a thread.
    body_wait = 10  # Seconds without a byte before a half-sent message is given up.
    disable_nagle_algorithm = True  # Headers and body are separate writes. Don't wait for an ACK between them.
    request_id, command, path, asked, begun, key, digest = "", "", "", "", True, "", ""

    def setup(self):
        super().setup()
        with contextlib.suppress(OSError):  # It hung up already.
            network.used(self.connection.getsockname()[0], self.client_address[0])

    def handle(self):
        try:
            super().handle()
        except OSError as e:
            if not api.hung_up(e):  # Closing a mobile tab can interrupt a keep-alive read.
                raise

    def handle_one_request(self):
        """Every request gets an answer, on both servers. What nobody expected stands in the log under the number in the answer."""
        self.request_id = flow.id = secrets.token_hex(6)
        self.begun, flow.asked = True, None  # There is nothing to answer yet.
        try:
            super().handle_one_request()
        except Exception as e:
            if self.begun and api.hung_up(e):  # Before the answer begins only we ourselves can be the reason.
                raise
            self._fail(e)
        finally:
            self._keep(None)

    def parse_request(self):
        self.asked = self.digest = ""  # A connection carries one request after the other.
        self.begun = not super().parse_request()  # Now there is a request, and it has no answer yet.
        # Without its headers nobody knows who asks. HTTP/0.9 has none, and behind a line that is no header, Python reads no more of them.
        # What it left there could be the name of a proxy. No browser sends either.
        if not self.begun and (self.request_version == "HTTP/0.9" or self.headers.get_payload()):
            self.send_error(400)
        if not self.begun:
            # Only a POST that says how long it is gets read to its end. Behind any other the connection ends, or what is left would be
            # taken for the next request. A proxy has not put its name on that one, and _is_local_pc() would believe it.
            size = ",".join(self.headers.get_all("Content-Length", ["0"]))
            if "Transfer-Encoding" in self.headers or not size.isdecimal() or self.command != "POST" and int(size):
                self.close_connection = True
        return not self.begun

    def send_response(self, code, message=None):
        self.begun = True
        super().send_response(code, message)

    def send_error(self, code, message=None, explain=None):
        """What http.server refuses by itself has the same shape."""
        if code == 501:
            self._discard_body()
        self.close_connection = True
        self.request_version = ""  # On Python 3.9 a broken line counts as HTTP/0.9, and the answer to that has no status.
        self._refuse(api.UNREADABLE, int(code))

    def _fail(self, error):
        """The answer to an exception. A sentence of ours is meant for the player, everything else for the log only."""
        said = error if isinstance(error, Refused) else api.sentence(error) and Refused(api.sentence(error))
        if not said:
            obs.record_error("http", error, route=api.route(self.path), do=self.asked)
            # With a message these mean that a field in it is missing or wrong. Without one the mistake can only be ours.
            theirs = self.command == "POST" and isinstance(error, (KeyError, TypeError, ValueError, OverflowError))
            said = Refused(api.FAILED, "bad_request" if theirs else "failed")
        if self.begun:
            self.close_connection = True  # Half an answer is out. Its missing end says that it is broken.
        else:
            self._refuse(said)

    def _keep(self, said):
        """What a request with the same Idempotency-Key gets from now on. See api.Once.end."""
        key, self.key = self.key, ""
        if key:
            once.end(key, said)

    def _seen(self, key, path) -> bool:
        """True if this command was here before. Then it isn't carried out again, and its answer goes out once more."""
        if not api.KEY.fullmatch(key):
            raise Refused(api.UNREADABLE, "bad_request")
        said = once.begin(key, (path, self.digest))
        if said is None or isinstance(said, list):
            self.key = key  # This request owes the key an answer.
        if said is None:
            return False
        obs.log("command-repeated", reason="same key", route=path, do=self.asked)
        if isinstance(said, list):
            self._wait_for_live(said)
        elif said[1] is None:
            self._send_json(rig._broadcast_now())
        else:
            self._send_packed(said[1], said[0])
        return True

    def _refuse_role(self, role):
        """A phone that nobody paired, or a phone of the band on the player's side. The page loads itself again, and asks for the PIN."""
        self._refuse(Refused("Pair this phone again.", "forbidden" if role else "not_paired"), pair=True)

    def _refuse(self, error, status: int = 400, **more):
        """The only way a refusal leaves this PC. error: the sentence for the player, or the exception that carries it."""
        if not isinstance(error, Refused):
            error = Refused(str(error), api.NAMES.get(status, "refused"), status)
        if error.code == "recording":
            waits = rig.performance._film_wait  # The camera goes first, and the count-in follows.
            more["currentState"] = {"take": "countIn" if waits else rig.performance.take, "recording": True, "playing": rig.is_playing}
        if self.command == "POST" and error.status not in (401, 403):  # Those two come again and again, and explain themselves.
            obs.log("refused", reason=str(error), code=error.code, status=error.status, route=api.route(self.path), do=self.asked)
        self._send_json({**api.refusal(error, self.request_id), **more}, error.status,
                        headers=(("Retry-After", str(error.retry)),) if error.retry else ())

    def log_message(self, fmt, *args):
        pass

    def log_error(self, fmt, *args):
        if not self.begun:  # http.server takes every time limit for a silent phone. This one belongs to the work for the answer.
            raise args[-1]

    def _is_local_pc(self) -> bool:
        """The Third Hand window, which needs no pairing. A proxy on the PC asks from there too, for whoever asked the proxy."""
        return (self.client_address[0] in ("127.0.0.1", "::1")
                and self.headers.get("Host", "").split(":")[0].lower() in ("127.0.0.1", "localhost")
                and not self._by_proxy())

    def _by_proxy(self) -> bool:
        return any(PROXY.fullmatch(name) for name in self.headers)

    def _from_home(self) -> bool:
        return from_home(self.client_address[0]) and not self._by_proxy()

    def _role(self):
        if self._is_local_pc():
            return "control"
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get("stagerig")
            if cookie:
                for role, code in self.server.pairing.items():
                    if secrets.compare_digest(cookie.value, code):
                        return role
        except (http.cookies.CookieError, TypeError):
            pass
        return None

    def _pair(self, code):
        for role, expected in self.server.pairing.items():
            if secrets.compare_digest(code.encode(), expected.encode()):
                obs.log("phone-paired", reason="code", role=role)
                self.send_response(303)
                self._send_pairing_cookie(role)
                self.send_header("Location", "/" if role == "control" else "/band")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
        self._send_pair_page()

    def _send_pairing_cookie(self, role):
        self.send_header("Set-Cookie", f"stagerig={self.server.pairing[role]}; "
                                       "HttpOnly; SameSite=Lax; Max-Age=31536000; Path=/")

    def _send_pair_page(self):
        self._send_bytes(Path(ASSET_DIR, "pair.html").read_bytes(), "text/html; charset=utf-8", 403)

    def _pair_with_pin(self):
        """JSON and Origin checks keep other websites from guessing through a visitor's browser."""
        origin = self.headers.get("Origin")
        unread = True
        try:
            if (self.headers.get_content_type() != "application/json"
                    or (origin and origin != "http://" + self.headers.get("Host", ""))):
                raise PinError("Open Third Hand directly on this phone.")
            if not 0 < int(self.headers.get("Content-Length", "0")) <= 200:
                raise PinError("Enter all 6 digits.")
            unread = False
            body = self._read_json()
            role = self.server.check_pin(body.get("pin") if isinstance(body, dict) else None)
            web = camera_srv
            if role == "camera" and not web:
                raise PinError("The camera is off. Turn it on where you found the PIN, then enter it again.")
        except ValueError as e:
            if unread:
                self._discard_body()
            self.close_connection = True
            self._refuse(e if isinstance(e, PinError) else PinError("Enter all 6 digits."))
            return
        obs.log("phone-paired", reason="PIN", role=role)
        if role == "camera":  # Its page has a server and a cookie of its own. The steps come first, or Safari warns without a word.
            self._send_json({"ok": True, "next": "/camera-setup#" + web.camera.code})
        else:
            self._send_json({"ok": True, "next": "/" if role == "control" else "/band"}, pair=role)

    def _camera_host(self, known) -> str:
        """Where a phone finds the page of the camera. The address by which this phone came surely works in its network."""
        asked = self.headers.get("Host", "").rpartition(":")[0].lower()
        return asked if asked in known else next(iter(camera_addresses()), "")

    def _send_profile(self):
        """What makes an iPhone trust the camera's page. That phone isn't paired yet, so it only has to be in the network of this PC."""
        web = camera_srv
        if not self._from_home():
            self._refuse("This works only in the same network as the PC.", 403)
        elif not web:
            self._refuse("The camera is off. Turn it on first.", 404)
        else:
            if web.certificates.drop_unsigned():
                web.wake.set()
            self._send_bytes(web.certificates.profile(), "application/x-apple-aspen-config")

    def _send_setup(self):
        """How the phone that films gets to trust this PC. Everybody in the same network may read it, so it holds no secret."""
        web, ip, told = camera_srv, self.client_address[0], dict.fromkeys(("ways", "go", "root", "hint"), "")
        if not self._from_home():
            self._refuse("This works only in the same network as the PC.", 403)
            return
        if web:
            host = self._camera_host([*web.addresses, *web.names()])
            named = web.certificates.trusted_name() if ipaddress.ip_address(ip) in TAILNET else ""
            ways = [f"https://{way}:{camera_port()}" for way in dict.fromkeys([named or host, host])]
            told.update(ways=" ".join(ways), go=ways[-1], root=web.certificates.title, hint=web.hint(ip))
        told["state"] = "" if web else "off"
        page = Path(ASSET_DIR, "camera_setup.html").read_text(encoding="utf-8")
        page = re.sub(r"{{(\w+)}}", lambda word: html.escape(told[word[1]]), page)
        self._send_bytes(page.encode("utf-8"), "text/html; charset=utf-8", 200 if web else 503)

    def _send_bytes(self, data: bytes, content_type: str, code: int = 200, cache: str = "no-store", pair=None,
                    headers=()):
        self.send_response(code)
        if pair:
            self._send_pairing_cookie(pair)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _send_json(self, obj, code: int = 200, pair=None, cache: str = "no-store", headers=()):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        # Before it goes out, because it can get lost on the way. "Not now" isn't kept: nothing was carried out.
        self._keep(None if code in (409, 503) else (code, data))
        self._send_packed(data, code, pair, cache, headers)

    def _send_packed(self, data: bytes, code: int = 200, pair=None, cache: str = "no-store", headers=()):
        if len(data) > 1024 and "gzip" in self.headers.get("Accept-Encoding", ""):
            data = gzip.compress(data, 5)
            headers = (*headers, ("Content-Encoding", "gzip"), ("Vary", "Accept-Encoding"))
        self._send_bytes(data, "application/json; charset=utf-8", code, cache, pair, headers)

    def _unchanged(self, tag: str, cache: str) -> bool:
        """Answer 304 if the browser has this version already."""
        if self.headers.get("If-None-Match") != tag:
            return False
        self.send_response(304)
        self.send_header("ETag", tag)
        self.send_header("Cache-Control", cache)
        self.end_headers()
        return True

    def _discard_body(self):
        """Closing with unread data resets the connection, and the phone can lose the answer."""
        usual = self.connection.gettimeout()
        deadline = time.monotonic() + min(usual or 2, 2)  # For all reads together, so a trickle can't hold it.
        try:
            left = min(int(self.headers.get("Content-Length", "0")), 64 * 1024)
            while left > 0 and time.monotonic() < deadline:
                self.connection.settimeout(deadline - time.monotonic())
                chunk = self.rfile.read1(left)
                if not chunk:
                    break
                left -= len(chunk)
        except (ValueError, OSError):
            pass
        finally:
            self.connection.settimeout(usual)

    def _read_json(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.close_connection = True
            raise Refused(api.UNREADABLE, "bad_request") from None
        if n > 1024 * 1024:
            self.close_connection = True
            raise Refused("This is more than the 1 MB that Third Hand takes.", "bad_request")
        if n <= 0:
            return {}
        usual = self.connection.gettimeout()
        self.connection.settimeout(self.body_wait)
        try:
            body = self.rfile.read(n)
        except OSError:
            # A phone that went away halfway must not keep this thread waiting.
            self.close_connection = True
            raise Refused("The message stopped halfway. Try again.", "bad_request") from None
        finally:
            self.connection.settimeout(usual)
        self.digest = hashlib.sha256(body).hexdigest()
        try:
            return json.loads(body.decode("utf-8"))
        except (ValueError, RecursionError):
            raise Refused(api.UNREADABLE, "bad_request") from None

    def _send_chart(self, chart, asked: str):
        if not chart:
            self._refuse("This song is not on the PC any more.", 404)
            return
        tag = f'"{chart["rev"]}"'
        # Only an address that names the revision may be kept for good.
        cache = "private, max-age=31536000, immutable" if asked == chart["rev"] else "no-store"
        if not self._unchanged(tag, cache):
            self._send_json(chart, cache=cache, headers=(("ETag", tag),))

    def _send_song_file(self, rendition: str, kind: str):
        content = rig.songs.file(rendition, kind) if kind in ("wav", "text", "chordpro") else None
        stream = None
        if isinstance(content, Path):
            try:
                stream = content.open("rb")
            except OSError:
                content = None
        if content is None:
            self._refuse("This file is not on the PC.", 404)
            return
        name = download_name(rig.songs.chart(rendition), {"wav": ".wav", "text": ".txt", "chordpro": ".cho"}[kind])
        plain = name.encode("ascii", "replace").decode("ascii")
        disposition = f"attachment; filename=\"{plain}\"; filename*=UTF-8''{urllib.parse.quote(name)}"
        if not stream:
            self._send_bytes(content.encode("utf-8"), "text/plain; charset=utf-8",
                             headers=(("Content-Disposition", disposition),))
            return
        with stream:
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Disposition", disposition)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(os.fstat(stream.fileno()).st_size))
            self.end_headers()
            shutil.copyfileobj(stream, self.wfile)

    def _test_camera(self, start: bool):
        camera = rig.camera
        if not camera:
            raise Refused("Turn the camera on first.", status=409)
        running = camera.test and camera.test.key == camera.roll_key
        if start and not running:
            with rig.lock:
                if rig.is_recording():
                    raise Refused("Finish the take first.", "recording")
                trouble = camera.trouble() if camera.expected() else "Scan the code with the camera phone first."
                if trouble:
                    raise Refused(trouble, status=409)
                camera.roll(test=True)
        elif not start and running:
            camera.cut(camera.test.key)
        self._send_json({"ok": True})

    def _open(self, what, trouble: str):
        """Something of Windows on the screen of the PC."""
        try:
            if isinstance(what, list):
                subprocess.Popen(what, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            else:
                os.startfile(what)
        except (OSError, AttributeError) as e:  # Only Windows has startfile.
            raise Refused(trouble, status=409) from e
        self._send_json({"ok": True})

    def _done(self, result: dict, status: int = 409):
        """Pass on what another part says about its work. An error in it goes out as a refusal, never as a success."""
        if not result.get("ok"):
            raise Refused(result.get("error") or api.FAILED, api.NAMES[status], status)
        self._send_json(result)

    def _perform(self, command: dict):
        try:
            rig.perform(command)
        except ValueError as e:
            if isinstance(e, Refused) or not str(e).startswith("Waiting for Ableton Live"):
                raise
            raise Refused("Waiting for Ableton Live.", "waiting_for_live", retry=2) from None

    def _ask_live(self, kind: str, body: dict):
        """A strict command to Live. It says no where the older name of it does nothing without a word."""
        take = rig.performance
        with rig.lock:  # Two phones can't both find that nothing is recorded.
            if kind != "stopTake" and take._busy():
                raise Refused("Stop the recording first.", "recording")
            step, flow.asked = take.take_step, []
            self._perform({**body, "type": kind})
            asked, flow.asked = flow.asked, None
            if kind in ("recordTake", "retake") and take.take_step == step:
                raise Refused("The take just changed. Try again.", "stale")  # The phone tapped on an older picture.
        self._wait_for_live(asked)

    def _wait_for_live(self, asked: list):
        """Answer when Live has taken the command, not when it is on its way. No lock is held meanwhile."""
        said = live_says.wait(asked, LIVE_WAIT)
        if said is None:
            self._keep(asked)  # The packet is out. Who asks again gets Live's answer to it, and never sends a second one.
            obs.log("live-silent", level="warn", reason="no answer to a numbered request", seconds=LIVE_WAIT, do=self.asked)
            raise Refused(live_picture.NO_ANSWER, "waiting_for_live", retry=2)
        if said:
            raise Refused(said, LIVE_SAID.get(said, "refused"), 409)
        obs.log("command-done", do=self.asked, reason="Live has taken it" if asked else "the camera goes first" if rig.performance._film_wait
                else "there was nothing to do")
        self._send_json({"ok": True, "version": rig.version})

    def _ask_songs(self, kind: str, body: dict):
        if not rig.songs:
            raise Refused("Songs are not ready yet.", "not_ready", retry=2)
        if kind == "delete" and rig.performance._busy():
            raise Refused("Stop the recording first.", "recording")
        done = rig.songs.do({**body, "do": kind}, local=self._is_local_pc())
        obs.log("command-done", do=self.asked, job=done.get("job"), reason="it has to be fetched" if done.get("job") else "nothing to wait for")
        if done.get("job"):
            self._send_json({"ok": True, "jobId": done["job"], "statusUrl": "/api/jobs/%s" % done["job"]}, 202)
        else:
            self._send_json({"ok": True, "item": done.get("item")})

    def _send_cover(self, asked: str, save: bool):
        """The last take for the player's phone: what to show, the camera's pictures with one of its two sounds, or the video."""
        key, _, kind = asked.partition("/")
        covers = rig.camera and rig.camera.covers
        shown = covers and key in covers.known and covers.known[key].shown
        if kind == "plan" and shown:
            self._send_json(shown)
            return
        sound = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("sound", [""])[0]
        file = covers and kind in ("video", "preview") and covers.file(key, kind, sound)
        if file:
            self._send_video(file, file.name if save else "")
        else:
            self._refuse("This video is not here any more.", 404)

    def _send_video(self, path: Path, name: str = ""):
        """Browsers ask for a part of a video at a time, and Safari plays none without that."""
        with path.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            asked = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
            first = int(asked[1]) if asked else 0
            last = min(size - 1, int(asked[2] or size - 1)) if asked else size - 1
            if first > last:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(206 if asked else 200)
            if asked:
                self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Type", "video/mp4")
            if name:
                self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(name))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(last + 1 - first))
            self.end_headers()
            stream.seek(first)
            left = last + 1 - first
            while left > 0:
                data = stream.read(min(left, 256 * 1024))
                if not data:
                    break
                self.wfile.write(data)
                left -= len(data)

    def _stream(self, news):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True  # So that a phone that was unpaired sees the end, and not a connection that says nothing.
        with contextlib.suppress(OSError):
            for text in news:
                self.wfile.write(text.encode("utf-8"))
                self.wfile.flush()

    def _events(self, songs=False, band=False, gone=lambda: False):
        """What one phone hears, until it is unpaired or gone. The stream and the WebSocket say the same."""
        q = rig.subscribe(songs, band, self.connection.getsockname()[0])
        allowed = ("control", "band") if band else ("control",)
        try:
            while self._role() in allowed and not gone():
                try:
                    message = q.get(timeout=3.0)
                except queue.Empty:
                    # A named event, so the phone can tell a quiet rig from a dead link.
                    message = Message("event: ping\ndata: 1\n\n")
                if self._role() not in allowed:
                    break
                yield stamp(message)
        finally:
            with rig.sse_lock:
                rig.sse_clients.discard(q)

    def _websocket(self, news, hear=lambda said: None, scheme="http://"):
        """Turn this request into a WebSocket and stay until it ends, see api.Wire.run()."""
        # A browser lets every website open one, and sends the phone's cookie with it.
        if self.headers.get("Origin") != scheme + self.headers.get("Host", ""):
            raise Refused("Open Third Hand directly on this phone.", "forbidden")
        key = self.headers.get("Sec-WebSocket-Key")
        if self.headers.get("Upgrade", "").lower() != "websocket" or self.headers.get("Sec-WebSocket-Version") != "13" or not key:
            raise Refused(api.UNREADABLE, "bad_request")
        self.send_response(101)
        for name, value in (("Upgrade", "websocket"), ("Connection", "Upgrade"), ("Sec-WebSocket-Accept", api.accept(key))):
            self.send_header(name, value)
        self.end_headers()
        self.close_connection = True
        api.Wire(self.connection).run(news, hear)

    def _get_songs(self, path: str, query: str, role) -> bool:
        """Everything about songs that is only read. False if the request is for something else."""
        if path in ("/song.js", "/song.css"):
            data = Path(ASSET_DIR, path[1:]).read_bytes()
            tag = f'"{hashlib.sha256(data).hexdigest()[:16]}"'
            if not self._unchanged(tag, "no-cache"):
                kind = "text/css" if path.endswith(".css") else "text/javascript"
                self._send_bytes(data, kind + "; charset=utf-8", cache="no-cache", headers=(("ETag", tag),))
            return True
        if path == "/api/band/events" and role:
            self._stream(self._events(songs=True, band=True))
            return True
        band_chart = path == "/api/band/chart" and role
        if not (band_chart or role == "control" and (path == "/api/songs" or path.startswith("/api/songs/"))):
            return False
        asked = urllib.parse.parse_qs(query)
        text, rendition, rev = (asked.get(key, [""])[0] for key in ("q", "r", "rev"))
        if path == "/api/songs/pc" and not self._is_local_pc():
            self._refuse("Open this on the Third Hand PC.", 403)
        elif not rig.songs:
            self._refuse(Refused("Songs are not ready yet.", "not_ready", retry=2))
        elif band_chart:
            active = rig.song_now("band")["active"]
            if active and active["rendition"] == rendition:
                self._send_chart(rig.songs.chart(rendition, rev), rev)
            else:
                self._refuse("This song is no longer playing.", 404)
        elif path == "/api/songs":
            self._send_json(rig.songs.home(self._is_local_pc()))
        elif path == "/api/songs/find":
            self._send_json({"items": rig.songs.find(text)})
        elif path == "/api/songs/online":
            self._send_json({"items": rig.songs.online(text)})
        elif path == "/api/songs/chart":
            self._send_chart(rig.songs.chart(rendition, rev), rev)
        elif path == "/api/songs/peaks":
            self._send_json([] if DEMO else rig.songs.envelope(rendition))
        elif path == "/api/songs/file":
            self._send_song_file(rendition, asked.get("as", [""])[0])
        elif path == "/api/songs/places":
            self._send_json(rig.songs.places())
        elif path == "/api/songs/pc":
            self._send_json(rig.songs.pc())
        else:
            return False
        return True

    def _get_list(self, path: str, query: str) -> bool:
        """The lists that come in pages, and the jobs. False if the request is for something else."""
        asked = urllib.parse.parse_qs(query)
        if path == "/api/takes":
            book = rig.performance.book  # A new list takes its place, so nobody has to wait for the lock.
            if book is None:
                raise Refused("Waiting for Ableton Live.", "waiting_for_live", retry=2)
            page = api.page([take for take in book if not take["gone"]], lambda take: (take["at"], take["id"]), asked)
            page["items"] = [{**take, "video": bool(rig.camera and rig.camera.has_video(take["id"]))} for take in page["items"]]
            self._send_json(page)
        elif path == "/api/library/songs":
            if not rig.songs:
                raise Refused("Songs are not ready yet.", "not_ready", retry=2)
            self._send_json(saved_songs(asked))
        elif path == "/api/jobs":
            self._send_json({"items": [job_view(job) for job in jobs.active()]})
        elif path.startswith("/api/jobs/"):
            job = jobs.get(path[len("/api/jobs/"):])
            if not job:
                raise Refused("This job is not on the PC any more.", "not_found")
            self._send_json(job_view(job))
        else:
            return False
        return True

    def _post_songs(self, path: str, body: dict) -> bool:
        """Everything about songs that the player asks for. False if the request is for something else."""
        if path == "/api/studio":  # A page from before the update.
            self._refuse("Reload this page. Covers are now under Song.", 410)
            return True
        if path not in ("/api/songs", "/api/songs/pc"):
            return False
        local = self._is_local_pc()
        if path == "/api/songs/pc" and not local:
            self._refuse("Open this on the Third Hand PC.", 403)
        elif not rig.songs:
            self._refuse(Refused("Songs are not ready yet.", "not_ready", retry=2))
        elif int(self.headers.get("Content-Length", "0")) > 64 * 1024:
            self._refuse("That is too much text at once.", 400)
        else:
            self._send_json(rig.songs.pc_do(body) if path == "/api/songs/pc" else rig.songs.do(body, local=local))
        return True

    def do_GET(self):
        obs.inc("http_req")
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path.startswith("/pair/"):
            self._pair(path[6:])
            return
        if path == "/camera-setup":
            self._send_setup()
            return
        if path == "/third-hand.mobileconfig":
            self._send_profile()
            return
        role = self._role()
        if self._get_songs(path, parsed.query, role):
            return
        if path in ("/api/network", "/api/qr.svg", "/connect") and not self._is_local_pc():
            if path == "/connect":
                self._send_bytes(b"Open the pairing window on the Third Hand PC.", "text/plain", 403)
            else:
                self._refuse("Open the pairing window on the Third Hand PC.", 403)
            return
        if path in ("/band", "/api/band") and role:
            if path == "/band":
                self._send_bytes(Path(ASSET_DIR, "band.html").read_bytes(), "text/html; charset=utf-8")
            else:
                rev = urllib.parse.parse_qs(parsed.query).get("rev", [""])[0]
                view = band_view(rig.get_snapshot(), rev)
                if rig.songs:
                    view["song"] = rig.song_now("band")
                self._send_json(view)
            return
        if (path.startswith("/api/") or path in ("/", "/index.html", "/band")) and role != "control":
            if path.startswith("/api/"):
                self._refuse_role(role)
            else:
                self._send_pair_page()
            return
        if self._get_list(path, parsed.query):
            return
        if path in ("/", "/index.html"):
            with open(UI_PATH, "rb") as f:
                self._send_bytes(f.read(), "text/html; charset=utf-8")
            return
        if path == "/connect":
            with open(CONNECT_PATH, "rb") as f:
                self._send_bytes(f.read(), "text/html; charset=utf-8")
            return
        if path == "/api/network":
            eps, link, film = cached_endpoints(HTTP_PORT), phone_way(), None if DEMO else camera_window()
            shut = link == "blocked" or bool(film and film["on"] and not film["firewall_ok"])
            self._send_json({
                "hostname": socket.gethostname(),
                "mdns_url": f"http://{socket.gethostname().lower()}.local:{HTTP_PORT}",
                "usb_adb_url": f"http://127.0.0.1:{HTTP_PORT}",
                "port": HTTP_PORT,
                "endpoints": eps,
                "link": link,
                # Whether the window lets Windows ask by itself. That darkens the screen, so not while Live plays.
                "ask": shut and not rig.is_playing and not network.firewall.refused(),
                "pins": self.server.show_pins(),
                "versions": rig.versions and rig.versions.page(),
                "camera": film,
                "wifi": None if DEMO else own_wifi.page(),
            })
            return
        if path == "/api/qr.svg":
            qs = urllib.parse.parse_qs(parsed.query)
            base = qs.get("text", [""])[0]
            role = qs.get("role", ["control"])[0]
            if role == "wifi":
                if own_wifi.state == "on":
                    self._send_bytes(qr_svg(own_wifi.code()).encode("utf-8"), "image/svg+xml; charset=utf-8")
                else:
                    self._refuse("The Wi-Fi of this PC is off.", 404)
                return
            if role == "camera" and rig.camera and base in camera_addresses():
                self._send_bytes(qr_svg(f"https://{base}:{camera_port()}/pair/{rig.camera.code}").encode("utf-8"),
                                 "image/svg+xml; charset=utf-8")
                return
            if role not in self.server.pairing or not re.fullmatch(rf"http://(?:[0-9]{{1,3}}[.]){{3}}[0-9]{{1,3}}:{HTTP_PORT}", base):
                self._refuse("This is not an address of this PC.", 400)
                return
            text = f"{base}/pair/{self.server.pairing[role]}"
            self._send_bytes(qr_svg(text).encode("utf-8"), "image/svg+xml; charset=utf-8")
            return
        if path == "/api/camera":
            told, web = {name: value for name, value in camera_window().items() if name != "folder"}, camera_srv
            if told["on"]:
                here = self._camera_host(camera_addresses())
                told.update(url=here and f"https://{here}:{camera_port()}", setup=here and f"http://{here}:{HTTP_PORT}/camera-setup",
                            names=web.names() if web else [], pin=self.server.show_pins(["camera"])["camera"],
                            hint=web.hint(self.client_address[0]) if web else "")  # demo: no web
            self._send_json(told)
            return
        if path in ("/api/camera/code.svg", "/api/camera/setup.svg"):
            here = self._camera_host(camera_addresses())
            if rig.camera and here:  # A phone sends nothing that stands behind a #. The page there puts it into the way on.
                to = f"https://{here}:{camera_port()}/pair/"
                if path == "/api/camera/setup.svg":
                    to = f"http://{here}:{HTTP_PORT}/camera-setup#"
                self._send_bytes(qr_svg(to + rig.camera.code).encode("utf-8"), "image/svg+xml; charset=utf-8")
            else:
                self._refuse("The camera is off.", 404)
            return
        if path.startswith("/api/cover/"):
            self._send_cover(path[11:], "save" in parsed.query)
            return
        if path == "/api/local/camera-test.mp4":
            film = self._is_local_pc() and rig.camera and rig.camera.test
            if film and film.path:
                self._send_video(film.path)
            else:
                self._refuse("There is no test video.", 404)
            return
        if path.startswith("/fonts/"):
            fname = os.path.basename(path)
            fpath = os.path.join(FONTS_DIR, fname)
            if os.path.isfile(fpath):
                ct = "text/css; charset=utf-8" if fname.endswith(".css") else "font/woff2"
                with open(fpath, "rb") as f:
                    self._send_bytes(f.read(), ct, cache="public, max-age=86400")
                return
            self._refuse("This font is not here.", 404)
            return
        if path == "/awake.js":
            self._send_bytes(Path(ASSET_DIR, "awake.js").read_bytes(), "text/javascript; charset=utf-8")
            return
        if path == "/manifest.json":
            self._send_bytes(MANIFEST_JSON, "application/manifest+json")
            return
        if path == "/icon.svg":
            self._send_bytes(ICON_SVG, "image/svg+xml")
            return
        if path == "/api/health":
            told = rig.health()
            self._send_json(told if self._is_local_pc() else health_for_phones(told))
            return
        if path == "/api/studio":
            told = "Reload this page. Covers are now under Song."
            self._refuse(told, 410, message=told)
            return
        if path == "/api/state":
            rig.touched = time.monotonic()  # A phone without the live stream asks for this again and again.
            state = rig._broadcast_now()
            if urllib.parse.parse_qs(parsed.query).get("songs") == ["1"] and rig.songs:
                state = dict(state, song=rig.song_now())
            self._send_json(state)
            return
        if path == "/api/levels":
            self._stream(rig.levels.events(lambda: self._role() == "control", asked=rig.ask_levels))
            return
        if path in ("/api/events", "/api/ws"):
            songs = urllib.parse.parse_qs(parsed.query).get("songs") == ["1"]
            if path == "/api/events":
                self._stream(self._events(songs))
            else:
                self._websocket(lambda gone: api.messages(self._events(songs, gone=gone)))
            return

        self._refuse(UNKNOWN, 404)

    def do_POST(self):
        obs.inc("http_req")
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/pair":
            self._pair_with_pin()
            return
        origin, role = self.headers.get("Origin"), self._role()
        foreign = origin and origin != "http://" + self.headers.get("Host", "") or self.headers.get_content_type() != "application/json"
        if foreign or role != "control":
            self._discard_body()
            self.close_connection = True
            if foreign:  # Another website that uses the cookie of this browser.
                self._refuse("Open Third Hand directly on this phone.", 403)
            else:
                self._refuse_role(role)
            return
        body = self._read_json()
        if not isinstance(body, dict):
            raise Refused(api.UNREADABLE, "bad_request")
        self.asked = STRICT.get(path) or api.word(body.get("type") or body.get("do") or "")

        if not path.startswith("/api/local/"):
            rig.touched = time.monotonic()
        key = self.headers.get("Idempotency-Key", "")
        if not key and path in STRICT:
            raise Refused(UNKNOWN, "key_required")
        if not key or not self._seen(key, path):
            self._carry_out(path, body)

    def _carry_out(self, path: str, body: dict):
        if path in STRICT:
            (self._ask_songs if path.startswith("/api/song/") else self._ask_live)(STRICT[path], body)
            return
        if self._post_songs(path, body):
            return

        if path == "/api/perform":
            full = body.pop("full", False)
            self._perform(body)
            if full is True:
                self._keep((200, None))  # The whole state isn't kept. Who asks again gets the one of then.
                self._send_json(rig._broadcast_now())
            else:  # A phone with the live stream gets the change from there.
                self._send_json({"ok": True, "version": rig.version})
            return

        if path == "/api/camera":
            do = body.get("do")
            if DEMO and do in ("on", "off"):  # demo
                rig.camera = DemoCamera(rig) if do == "on" else None
                rig._schedule_broadcast()
                self._send_json({"ok": True})
            elif DEMO and do in ("test", "stop"):  # demo
                self._refuse("The demo can't do this.", 409)
            elif do == "on":
                answer = camera_on()
                if answer["ok"]:  # Windows may ask on the PC, and the phone doesn't wait for that.
                    threading.Thread(target=ensure_firewall, kwargs={"by_hand": True}, name="firewall", daemon=True).start()
                self._done(answer, 500)
            elif do == "off":
                state = rig.camera.view() if rig.camera else None  # What isn't on the PC yet would be lost.
                if state and state["state"] in ("asked", "filming", "sending"):
                    raise Refused("The video of the last take is still coming in." if state["state"] == "sending"
                                  else "It films now. Stop the take first.", "recording")
                camera_off()
                self._send_json({"ok": True})
            elif do in ("test", "stop"):
                self._test_camera(do == "test")
            else:
                self._refuse(UNKNOWN, 400)
            return

        if path.startswith("/api/local/"):
            if not self._is_local_pc():
                self._refuse("Open this on the Third Hand PC.", 403)
                return
            action = path[len("/api/local/"):]
            self.asked = api.word(action)
            if DEMO and action != "shutdown":
                self._refuse("The demo can't do this.", 409)
                return
            if action == "open-live":
                if not rig.live_program or rig.live_program != ableton_setup.live_program():
                    raise Refused("Open Ableton Live yourself.", status=409)
                self._open(rig.live_program, "Ableton Live did not open. Open it yourself.")
                return
            if action in OPENS:
                self._open(OPENS[action], "Windows did not open its settings. Open them from the Start menu.")
                return
            if action == "firewall":
                ok = ensure_firewall(by_hand=body.get("once") is not True)  # once: the window asks by itself.
                why = "" if ok else network.firewall.refused()
                if why not in ("", "no"):  # A no is an answer like a yes. This one isn't the user's.
                    raise Refused("This PC doesn't let Third Hand change that. Ask the person who looks after it.", status=409, reason=why)
                self._send_json({"ok": True, "firewall_ok": ok})
                return
            if action in ("install-osc", "detect"):
                rig.live_program = ableton_setup.live_program()
                rig.osc_install = res = ensure_ableton_osc_installed(force=action == "install-osc")
                waits = res["status"] == "live_running"  # Confirmed, and done as soon as Live is closed.
                if action == "install-osc" and not res["ok"] and not waits:
                    raise Refused(res.get("error") or "AbletonOSC could not be installed.", status=409, reason=res["status"])
                # What is wrong with it is part of /api/health. This only says that Third Hand has looked.
                self._send_json({"ok": True, "status": res["status"], "backup": bool(res.get("backup"))}, 202 if waits else 200)
                return
            if action in ("versions-on", "versions-off"):
                self._done(rig.versions.turn(action == "versions-on"))
                return
            if action == "versions-now":
                self._done(rig.versions.now())
                return
            if action == "wifi-on":
                ensure_firewall(by_hand=True)  # First, because the question of Windows darkens the screen, and then come the codes.
                why = own_wifi.open()
                if why:
                    raise Refused(WIFI_WHY[why], status=409, reason=why)
                self._send_json({"ok": True})
                return
            if action == "wifi-off":
                own_wifi.shut()
                self._send_json({"ok": True})
                return
            if action == "camera-on":
                ensure_firewall(by_hand=True)  # First, because Windows asks by itself when somebody listens without a rule.
                self._done(camera_on(), 500)
                return
            if action == "camera-off":
                camera_off()
                self._send_json({"ok": True})
                return
            if action in ("camera-test", "camera-stop"):
                self._test_camera(action == "camera-test")
                return
            if action == "forget":
                obs.log("phones-forgotten", reason="asked in the window")
                rig.tell_songs("forget")
                self.server.rotate_pairing()
                own_wifi.forget()
                if rig.camera:
                    rig.camera.forget()
                self._send_json({"ok": True})
                return
            if action == "shutdown":
                # An update that Third Hand started itself has to ask. A Setup that the player opened doesn't.
                if body.get("update") is True and not (rig.versions and rig.versions.may_replace()):
                    raise Refused("Third Hand is in use.", "in_use")
                self._send_json({"ok": True})
                threading.Timer(0.2, quit_now, (body.get("window") is True,)).start()
                return

        self._refuse(UNKNOWN, 404)


# --- The camera phone ---
# Browsers hand out a camera only to a secure page. This second server speaks HTTPS and knows nothing but the camera:
# its own code, its own cookie, and no way to the mixer, the songs or the PC.

TAILNET = ipaddress.ip_network("100.64.0.0/10")  # Tailscale's addresses, see RFC 6598.


def from_home(ip: str) -> bool:
    """Whether a device is in a network of this PC. Some of them, like that of a university, give public addresses to everybody."""
    there = ipaddress.ip_address(ip)
    return not there.is_global or any(there in ipaddress.ip_network(f"{a.ip}/{a.prefix}", False)
                                      for _, a in network.known() if 0 < a.prefix <= 32)  # Another number is no network.


class CameraServer(PlainServer):
    request_queue_size = 16
    MOST, EACH = 24, 12  # Connections at once, and of those from one device. A phone uses about four.
    LOOK, AGAIN = 3600, 60  # Seconds between two looks at the certificates, and after one that failed.

    def __init__(self, address, camera, certificates):
        self.camera, self.certificates = camera, certificates
        self.free, self.held, self.counting = threading.BoundedSemaphore(self.MOST), collections.Counter(), threading.Lock()
        self.wake, self.closed, self.strangers, self.looked = threading.Event(), False, False, 0.0
        self.fit_certificates()
        super().__init__(address, CameraHandler)

    def context(self):
        secure = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        secure.minimum_version = ssl.TLSVersion.TLSv1_2
        secure.sni_callback = self.choose
        return secure

    def choose(self, connection, name, _):
        """A phone that comes by a name says which one. By an address it says nothing."""
        if name:
            connection.context = self.others.get(name.lower(), self.secure)

    def names(self):
        """How else a phone can ask for this PC."""
        return [*self.certificates.names, *filter(None, [self.certificates.trusted_name()])]

    def hint(self, ip):
        """What Tailscale still needs to vouch for this PC, for a phone that comes that way."""
        if ipaddress.ip_address(ip) not in TAILNET:
            return ""
        if self.certificates.hint and time.monotonic() - self.looked > self.AGAIN:
            self.wake.set()  # Whoever reads it may have followed it just now.
        return self.certificates.hint

    def fit_certificates(self):
        """Make them right for the addresses and the name that this PC has now. A phone that is connected notices nothing."""
        self.addresses = [way["ip"] for way in cached_endpoints(HTTP_PORT)]
        self.certificates.update(self.addresses, [socket.gethostname().partition(".")[0].lower() + ".local"])
        secure = self.context()  # A new one, because other threads are safe only with a context that nobody changes.
        self.certificates.apply(secure)
        self.others, self.secure = self.certificates.others(self.context), secure

    def keep_certificates(self):
        """A thread that looks after them by itself, so that no phone and no window waits for the disk."""
        while not self.closed:
            wait, self.looked = self.LOOK, time.monotonic()
            try:
                self.fit_certificates()
                new = self.certificates.ask_tailscale()
                if new:
                    self.fit_certificates()
                elif new is None:
                    wait = self.AGAIN
            except Exception as e:
                obs.record_error("camera-certificate", e)
                wait = self.AGAIN
            self.wake.wait(wait)
            self.wake.clear()

    def server_close(self):
        super().server_close()
        self.closed = True
        self.wake.set()

    def verify_request(self, request, client_address):
        """Whoever is not in a network of this PC gets nothing, not even a greeting."""
        if from_home(client_address[0]):
            return True
        if not self.strangers:  # Whoever looks for open doors comes again and again.
            self.strangers = True
            obs.log("camera-stranger", level="warn", reason="the device is in none of the networks of this PC")
        return False

    def process_request(self, request, client_address):
        if not self.take(client_address[0]):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.give_back(client_address[0])
            raise

    def take(self, device):
        """Whether one more connection fits. A device that keeps many open may not keep the camera phone out."""
        with self.counting:
            if self.held[device] >= self.EACH or not self.free.acquire(blocking=False):
                return False
            self.held[device] += 1
            return True

    def give_back(self, device):
        with self.counting:
            self.held[device] -= 1
            if not self.held[device]:
                del self.held[device]
        self.free.release()

    def process_request_thread(self, request, client_address):
        try:
            # In the thread of this one connection, so that a slow phone can't hold up the others.
            request.settimeout(10)
            try:
                request = self.others.get(request.getsockname()[0], self.secure).wrap_socket(request, server_side=True)
            except (OSError, ValueError):  # No HTTPS, or a browser that is still asking about the certificate.
                self.shutdown_request(request)
                return
            super().process_request_thread(request, client_address)
        finally:
            self.give_back(client_address[0])


NO_CODE = "Scan the code in the Third Hand window on the PC."


class CameraHandler(Handler):
    timeout = 60  # Seconds without a word before a connection is closed.
    FILES = {"/camera.js": "text/javascript", "/awake.js": "text/javascript"}

    def _page_rules(self):
        """The page may talk to this PC only. Not every browser counts a WebSocket to the same address as 'self'."""
        host = self.headers.get("Host", "")
        socket = f" wss://{host}" if re.fullmatch(r"[\w.-]+(:\d+)?", host, re.ASCII) else ""
        return (("Content-Security-Policy", f"default-src 'self'; connect-src 'self'{socket}; style-src 'self' 'unsafe-inline'; "
                 "media-src 'self' data: blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"),)

    def _role(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get("stagerig_camera")
            if cookie and secrets.compare_digest(cookie.value.encode(), self.server.camera.code.encode()):
                return "camera"
        except http.cookies.CookieError:
            pass
        return None

    def do_GET(self):
        path, _, _ = self.path.partition("?")
        if path.startswith("/pair/") and secrets.compare_digest(path[6:].encode(), self.server.camera.code.encode()):
            self.send_response(303)
            self.send_header("Set-Cookie", f"stagerig_camera={self.server.camera.code}; "
                                           "Secure; HttpOnly; SameSite=Lax; Max-Age=31536000; Path=/")
            self.send_header("Location", "/")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path == "/" or path.startswith("/pair/"):  # Without the code the page says what to do.
            self._send_bytes(Path(ASSET_DIR, "camera.html").read_bytes(), "text/html; charset=utf-8",
                             headers=self._page_rules())
        elif path in self.FILES:
            data = Path(ASSET_DIR, path[1:]).read_bytes()
            tag = f'"{hashlib.sha256(data).hexdigest()[:16]}"'
            if not self._unchanged(tag, "no-cache"):
                self._send_bytes(data, self.FILES[path] + "; charset=utf-8", cache="no-cache",
                                 headers=(("ETag", tag),))
        elif path == "/icon.svg":
            self._send_bytes(ICON_SVG, "image/svg+xml")
        elif path.startswith("/fonts/") and os.path.isfile(os.path.join(FONTS_DIR, os.path.basename(path))):
            kind = "text/css; charset=utf-8" if path.endswith(".css") else "font/woff2"
            self._send_bytes(Path(FONTS_DIR, os.path.basename(path)).read_bytes(), kind, cache="public, max-age=86400")
        elif path == "/api/clock" and self._role():
            self._send_json({"pc": time.perf_counter()})
        elif path == "/api/ws" and self._role():
            self._websocket(lambda gone: api.numbers(self.server.camera, lambda: gone() or not self._role()),
                            lambda said: {"clock": said["clock"], "pc": time.perf_counter()} if "clock" in said else None, "https://")
        elif path.startswith("/api/video/") and self._role():
            asked, camera = path.split("/")[3:], self.server.camera
            made = any(asked == [v["key"], v["version"]] for v in camera.finished()["videos"]) and camera.covers.done.get(asked[0])
            if made:
                self._send_video(made.out)
            else:
                self._refuse("This video is not here any more.", 404)
        else:
            self._refuse(UNKNOWN, 404)

    def do_POST(self):
        path, _, query = self.path.partition("?")
        kind = {"/api/piece": "application/octet-stream", "/whip": "application/sdp"}.get(path, "application/json")
        if self._stranger() or self.headers.get_content_type() != kind:
            self._discard_body()
            self.close_connection = True
            self._refuse(NO_CODE, 403)
            return
        camera = self.server.camera
        try:
            if path == "/whip":
                self._whip(camera, urllib.parse.parse_qs(query).get("page", [""])[0], self._read_piece(32 * 1024))
                return
            if path == "/api/piece":
                asked, data = urllib.parse.parse_qs(query), self._read_piece()  # First the piece, so that the answer to wrong numbers arrives.
                key, at, seconds, total = (asked.get(k, ["0"])[0] for k in ("key", "at", "seconds", "of"))
                answer = camera.piece(key, int(at), data, float(seconds), int(total))
            else:
                body = self._read_json()
                if not isinstance(body, dict):
                    raise ValueError("Expected an object")
                if path == "/api/camera":
                    self._send_json(camera.talk(body, self.connection.getsockname()[0]))
                    return
                answer = camera.done(body) if path == "/api/done" else None
        except (ValueError, TypeError) as e:
            obs.record_error("camera", e)
            self.close_connection = True
            self._refuse("Third Hand could not read this message.", 400)
            return
        if answer is None:
            self._refuse("This video is not here any more.", 410)
        else:
            self._send_json({"size": answer[0], "trouble": answer[1]}, 507 if answer[1] in ("full", "blocked") else 200)

    def do_DELETE(self):
        path, _, _ = self.path.partition("?")
        if self._stranger():
            self._refuse(NO_CODE, 403)
        elif path.startswith("/whip/") and api.KEY.fullmatch(path[6:]) and self.server.camera.whip:
            self.server.camera.whip.leave(path[6:])
            self._send_json({"ok": True})  # Also when it had ended by itself.
        else:
            self._refuse(UNKNOWN, 404)

    def _stranger(self):
        return not self._role() or self.headers.get("Origin") != "https://" + self.headers.get("Host", "")

    def _whip(self, camera, page, offer):
        """The page that is the camera now sends its picture live from here on."""
        if page != camera.page:
            self._refuse("Another page is the camera now.", 409)
            return
        status, answer, word = camera.whip.post(offer) if camera.whip else (503, b"", "")
        if status == 201:
            self._send_bytes(answer, "application/sdp", 201, headers=(("Location", "/whip/" + word),))
        else:
            self._refuse("This PC takes the video in pieces now.", 503)

    def _read_piece(self, most=PIECE):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= most:
            self._discard_body()
            raise ValueError("A piece has the wrong size")
        self.connection.settimeout(self.body_wait)
        try:
            data = self.rfile.read(size)
        except OSError:
            data = b""
        finally:
            self.connection.settimeout(self.timeout)
        if len(data) < size:
            raise ValueError("A piece stopped halfway")
        return data


camera_srv = None
camera_lock = threading.Lock()  # For turning it on and off.


def camera_port() -> int:
    return HTTP_PORT + 2  # The next one belongs to the demo.


def camera_addresses() -> list:
    """Where the camera phone finds this PC."""
    return [way["ip"] for way in for_video(cached_endpoints(HTTP_PORT))]


def camera_on() -> dict:
    with camera_lock:
        return _camera_on()


def _camera_on() -> dict:
    global camera_srv
    if camera_srv:
        return {"ok": True}
    camera = Camera(Path(RUNTIME_DIR, "camera"),
                    (own_folder(Path.home() / "Videos"), own_folder(Path.home(), "StageRig Videos", "Third Hand Videos")),
                    rig._schedule_broadcast, rig.film_started, obs.log, rig.studio_python, rig.is_recording,
                    lambda: rig.connected and rig.is_playing, hardware)
    # The tracker of a video, and who fetches the package for its sound.
    camera.covers.jobs, camera.covers.tools = jobs, getattr(rig.songs, "studio", None)
    camera.whip = Whip(camera, Path(RUNTIME_DIR, "mediamtx"), lambda: camera.covers.tools, camera_addresses,
                       lambda program: ensure_firewall(program=program), camera_port())
    camera.stage = lambda: {"countIn": "count_in", "recording": "recording"}.get(
        "countIn" if rig.performance._film_wait else rig.performance.take, "")
    try:
        from certificates import Certificates  # Here, because it needs cryptography, and nothing else does.

        camera.open()
        camera_srv = CameraServer((HOST, camera_port()), camera, Certificates(camera.folder, obs.log))
    except ImportError as e:
        obs.record_error("camera-on", e)
        return {"ok": False, "error": "This copy of Third Hand can't film, because a part of it is missing. Install Third Hand again."}
    except OSError as e:
        obs.record_error("camera-on", e)
        for part in (camera.whip, camera.covers):
            part.close()  # They have begun to look after their work. That the player wants the camera on stays as it is saved.
        if e.errno in (errno.EADDRINUSE, errno.EACCES) and not e.filename:
            return {"ok": False, "error": "Another program is using the connection that the camera needs. Close other programs or restart "
                                          "the PC, then turn on the camera again."}
        return {"ok": False, "error": "This PC did not let Third Hand save what the camera needs. Make room on its disk, then turn on the "
                                      "camera again."}
    threading.Thread(target=camera_srv.serve_forever, name="camera", daemon=True).start()
    threading.Thread(target=camera_srv.keep_certificates, name="camera-certificates", daemon=True).start()
    rig.camera = camera
    rig._schedule_broadcast()
    obs.log("camera-on", port=camera_port())
    return {"ok": True}


def camera_off() -> None:
    global camera_srv
    with camera_lock:
        if camera_srv:
            rig.camera.close()
            camera_srv.shutdown()
            camera_srv.server_close()
            camera_srv = rig.camera = None
            rig._schedule_broadcast()


def camera_window() -> dict:
    """What the Third Hand window shows."""
    camera, web = rig.camera, camera_srv
    if isinstance(camera, DemoCamera):  # demo
        return dict(camera.window(), port=camera_port(), addresses=camera_addresses(), firewall_ok=True)
    if not camera or not web:
        return {"on": False}
    if {way["ip"] for way in cached_endpoints(HTTP_PORT)} != set(web.addresses):
        web.wake.set()  # The certificates have to know a new address before a phone comes that way.
    return dict(camera.window(), port=camera_port(), addresses=camera_addresses(), firewall_ok=check_firewall_ok(camera_port()))


def quit_now(by_player: bool = False) -> None:
    """Songs end their work first, so that nothing half-finished stays on the disk."""
    obs.log("quit", reason="the player" if by_player else "Setup")
    rig.tell_songs("close")
    jobs.close()
    own_wifi.close()
    try:
        if by_player and rig.versions and not ableton_setup.live_running():
            rig.versions.leave()
    except Exception as exc:
        obs.record_error("update-at-quit", exc)
    obs.flush()
    os._exit(0)


def thread_failed(args) -> None:
    """A thread that ends with an exception. Python would print it, and a program with a window has no place for that."""
    if args.exc_type is not SystemExit:
        obs.record_error("thread", args.exc_value or args.exc_type(), thread=args.thread.name if args.thread else "")


TAKEN = ("Another program is using the connection that Third Hand needs. Close other programs or restart the PC, then open Third Hand "
         "again.")


def run_server(port: int = HTTP_PORT) -> None:
    global HTTP_PORT, rig, http_srv
    HTTP_PORT = port
    threading.excepthook = thread_failed
    obs.start()
    try:
        rig = RigController()
    except RuntimeError as e:  # Where Live's answers come in. It has recorded that already.
        obs.flush()
        raise SystemExit("Another program is using AbletonOSC. Close it, then open Third Hand again.") from e
    network.firewall.look()  # Reads the rules out of the registry, which takes about 10 ms.
    here = "127.0.0.1" if not DEMO and network.firewall.silent(HTTP_PORT) else HOST
    try:
        web = StageHTTPServer((here, HTTP_PORT), Handler)
        web.for_phones = here == HOST
        http_srv = web
    except OSError as e:
        obs.record_error("http-bind", e, port=HTTP_PORT)
        obs.flush()
        raise SystemExit(TAKEN) from e
    network.start(internet=not DEMO)
    threading.Thread(target=hardware.look, name="hardware", daemon=True).start()
    if not DEMO:  # The file belongs to one Third Hand at a time. Another one can hold it for a second.
        threading.Thread(target=jobs.open, name="jobs-open", daemon=True).start()
        own_wifi.start()
    if not DEMO and Camera.was_on(Path(RUNTIME_DIR, "camera")):
        # By itself, because it reads the takes that are still on the disk.
        threading.Thread(target=camera_on, name="camera-start", daemon=True).start()
    obs.log("server-started", host=here, port=HTTP_PORT, frozen=IS_FROZEN, osc_send=OSC_SEND_PORT, osc_recv=OSC_RECV_PORT)
    try:
        http_srv.serve_forever()
    finally:
        rig.tell_songs("close")
        jobs.close()
        own_wifi.close()
        network.close()
        obs.flush()


def main():
    parser = argparse.ArgumentParser(description="Third Hand universal Ableton Live controller server")
    global DEMO
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    DEMO = args.demo
    run_server(args.port or (8766 if DEMO else HTTP_PORT))


if __name__ == "__main__":
    main()
