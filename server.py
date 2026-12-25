import argparse
import contextlib
import gzip
import hashlib
import http.server
import json
import math
import os
import queue
import re
import secrets
import shutil
import socket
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
import cover
import live_picture
from camera import PIECE, Camera, make_certificate
from demo_songs import DemoSongs
from library import atomic_write_json, own_folder
from new_version import ALONE, BUSY, CLOSED, IDLE, NewVersion
from performance import Performance
from qr_svg import qr_svg
from song import Songs

VERSION = "2.1.1"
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
EVENTS_LOG_PATH = os.path.join(RUNTIME_DIR, "events.jsonl")
LAST_ERROR_PATH = os.path.join(RUNTIME_DIR, "last-error.json")

os.makedirs(RUNTIME_DIR, exist_ok=True)

HOST = "0.0.0.0"
HTTP_PORT = int(os.environ.get("STAGERIG_PORT", "8765"))
OSC_HOST = os.environ.get("STAGERIG_OSC_HOST", "127.0.0.1")
OSC_SEND_PORT = int(os.environ.get("STAGERIG_OSC_SEND", "11000"))
OSC_RECV_PORT = int(os.environ.get("STAGERIG_OSC_RECV", "11001"))


class Observability:
    def __init__(self):
        self.lock = threading.Lock()
        self.recent = []
        self.last_error = None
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

    def inc(self, key: str, n: int = 1):
        with self.lock:
            self.metrics[key] = self.metrics.get(key, 0) + n

    def log(self, event: str, level: str = "info", **fields):
        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
            "ms": int((time.time() % 1) * 1000),
            "level": level,
            "event": event,
        }
        rec.update(fields)
        line = json.dumps(rec, ensure_ascii=False)
        with self.lock:
            self.recent.append(rec)
            if len(self.recent) > 35:
                self.recent = self.recent[-35:]
            try:
                if os.path.exists(EVENTS_LOG_PATH) and os.path.getsize(EVENTS_LOG_PATH) > 1_048_576:
                    os.replace(EVENTS_LOG_PATH, EVENTS_LOG_PATH + ".1")
                with open(EVENTS_LOG_PATH, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass

    def record_live_error(self, msg: str):
        self.inc("live_errors")
        payload = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()), "message": msg}
        with self.lock:
            self.last_live_error = payload
        self.log("ableton-osc-error", level="warn", message=msg)

    def record_error(self, phase: str, err: Exception, **ctx):
        self.inc("errors")
        payload = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
            "phase": phase,
            "type": type(err).__name__,
            "message": str(err),
            "trace": traceback.format_exc(limit=4),
            "context": ctx,
        }
        with self.lock:
            self.last_error = payload
        self.log("error", level="error", phase=phase, err=str(err), **ctx)
        try:
            atomic_write_json(LAST_ERROR_PATH, payload)
        except OSError:
            pass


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


_firewall_ok_until = {}


def check_firewall_ok(port: int) -> bool:
    if sys.platform != "win32":
        return True
    if _firewall_ok_until.get(port, 0) > time.monotonic():
        return True
    try:
        r = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule", f"name=StageRig-HTTP-{port}"],
            capture_output=True,
            timeout=2.5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if r.returncode == 0:
            # The pairing window asks every few seconds. Don't start netsh each time during a gig.
            _firewall_ok_until[port] = time.monotonic() + 60
        return r.returncode == 0
    except Exception:
        return False


def ensure_firewall_rule_elevated(port: int, wait: bool = False) -> bool:
    if sys.platform != "win32":
        return True
    if check_firewall_ok(port):
        return True
    try:
        rule = f"StageRig-HTTP-{port}"
        cmd_arg = f'/c netsh advfirewall firewall delete rule name="{rule}" >nul 2>&1 & netsh advfirewall firewall add rule name="{rule}" dir=in action=allow protocol=TCP localport={port} remoteip=localsubnet profile=any'
        ps = f"Start-Process -FilePath 'cmd.exe' -Verb RunAs {'-Wait ' if wait else ''}-WindowStyle Hidden -ArgumentList '{cmd_arg}'"
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            timeout=25 if wait else 5,
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return check_firewall_ok(port)
    except Exception as e:
        obs.record_error("firewall-elevate", e)
        return False


# --- Multi-Transport Interface Discovery (Bluetooth PAN = Priority #1 Default) ---
def _classify_iface(name: str, ip: str):
    low = (name or "").lower()
    if "bluetooth" in low or "bnep" in low or "pan" in low or ip.startswith("192.168.44."):
        return ("bluetooth", "Bluetooth PAN (Default)", 1)
    if ip == "192.168.137.1" or "local area connection*" in low or "connexion au réseau local*" in low or "hotspot" in low:
        return ("hotspot", "PC Mobile Hotspot", 2)
    if "rndis" in low or "usb" in low or "apple mobile" in low or ip.startswith("192.168.42.") or ip.startswith("172.20.10."):
        return ("usb", "USB / Phone Tethering", 3)
    if "wi-fi" in low or "wifi" in low or "wlan" in low or low == "en0":
        return ("wifi", "Wi-Fi LAN", 4)
    if "tailscale" in low or "zerotier" in low or "wireguard" in low or ip.startswith("100."):
        return ("vpn", "Mesh VPN", 6)
    if "vethernet" in low or "vmware" in low or "virtualbox" in low or "wsl" in low or "docker" in low:
        return ("virtual", "Virtual Adapter", 9)
    return ("ethernet", "Wired / Local LAN", 5)


_endpoint_cache = (0.0, 0, [])


def cached_endpoints(port: int) -> list:
    """Reuse a good answer for a few seconds. On Windows each lookup starts PowerShell."""
    global _endpoint_cache
    until, cached_port, found = _endpoint_cache
    if not found or cached_port != port or time.monotonic() >= until:
        found = discover_endpoints(port)
        _endpoint_cache = (time.monotonic() + 12, port, found)
    return found


def discover_endpoints(port: int) -> list:
    found = []
    seen_ips = set()

    if sys.platform == "win32":
        try:
            ps = (
                "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-NetIPAddress -AddressFamily IPv4 | "
                "Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' -and $_.AddressState -eq 'Preferred' } | "
                "Select-Object IPAddress,InterfaceAlias | ConvertTo-Json -Compress"
            )
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command", ps],
                stderr=subprocess.DEVNULL,
                timeout=3,
                text=True, encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).strip()
            if out:
                items = json.loads(out)
                if isinstance(items, dict):
                    items = [items]
                for it in items:
                    ip = str(it.get("IPAddress", "")).strip()
                    alias = str(it.get("InterfaceAlias", "")).strip()
                    if ip and ip not in seen_ips:
                        seen_ips.add(ip)
                        kind, label, prio = _classify_iface(alias, ip)
                        if kind != "virtual":
                            found.append({
                                "kind": kind,
                                "label": label,
                                "interface": alias,
                                "ip": ip,
                                "url": f"http://{ip}:{port}",
                                "priority": prio,
                            })
        except Exception:
            pass
    else:
        for cmd in (["ip", "-4", "-o", "addr", "show"], ["ifconfig"]):
            try:
                out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=2, text=True)
                if cmd[0] == "ip":
                    for line in out.splitlines():
                        m = re.match(r"^\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)/", line)
                        if m:
                            alias, ip = m.group(1), m.group(2)
                            if not ip.startswith(("127.", "169.254.")) and ip not in seen_ips:
                                seen_ips.add(ip)
                                kind, label, prio = _classify_iface(alias, ip)
                                if kind != "virtual":
                                    found.append({"kind": kind, "label": label, "interface": alias, "ip": ip, "url": f"http://{ip}:{port}", "priority": prio})
                else:
                    cur = "net"
                    for line in out.splitlines():
                        hm = re.match(r"^([a-zA-Z0-9_.-]+):", line)
                        if hm:
                            cur = hm.group(1)
                        im = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", line)
                        if im:
                            ip = im.group(1)
                            if not ip.startswith(("127.", "169.254.")) and ip not in seen_ips:
                                seen_ips.add(ip)
                                kind, label, prio = _classify_iface(cur, ip)
                                if kind != "virtual":
                                    found.append({"kind": kind, "label": label, "interface": cur, "ip": ip, "url": f"http://{ip}:{port}", "priority": prio})
                if found:
                    break
            except Exception:
                continue

    if not found:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            if ip and not ip.startswith("127."):
                found.append({"kind": "wifi", "label": "Local Network", "interface": "default", "ip": ip, "url": f"http://{ip}:{port}", "priority": 4})
        except Exception:
            pass

    found.sort(key=lambda x: (x["priority"], x["ip"]))
    return found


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
    except Exception:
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
    touched = -60.0  # When a phone last asked for something.

    def __init__(self):
        self.lock = threading.RLock()
        self.send_lock = threading.Lock()
        if not DEMO:
            self.send_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.recv_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                self.recv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 262144)
            except OSError:
                pass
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
        self.page = page_key()
        self.use_songs(DemoSongs(self) if DEMO else Songs(self, app=RELEASE))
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
        self.storage_error = ""
        try:
            self.data = self._read_rig(DATA_PATH)
        except FileNotFoundError:
            return
        except OSError as e:
            obs.record_error("load-data", e)
            self.storage_error = "Your saved rig is in use by another app. Changes can't be saved until it is free."
            return
        except ValueError as e:
            obs.record_error("load-data", e)
            self._recover_data()
            return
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
        try:
            data = self._read_rig(DATA_PATH + ".bak")
            atomic_write_json(DATA_PATH, data)
            self.data = data
            self.recovered = "Your saved rig was damaged. Third Hand restored the last good copy."
        except (OSError, ValueError) as e:
            obs.record_error("recover-data", e)
            self.recovered = "Your saved rig was damaged. The old file was kept next to Third Hand."

    def _retry_load(self) -> None:
        with self.lock:
            if self.storage_error:
                self._load_data()
                if not self.storage_error:
                    self._schedule_broadcast()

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
        self.send_osc("/live/song/start_listen/tempo")
        self.send_osc("/live/song/start_listen/is_playing")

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

    def film_started(self, film: str) -> None:
        with self.lock:
            self.performance.film_started(film)
        self._schedule_broadcast(immediate=True)

    def song_now(self, role="control") -> dict:
        with self.lock:
            return self.songs.now(role)

    def subscribe(self, songs=False, band=False) -> queue.Queue:
        """A new phone's queue of events. The full picture is first, and every later event builds on it."""
        q = queue.Queue(maxsize=PHONE_QUEUE)
        q.songs, q.band = songs, band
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

            try:
                self._receive(*osc_decode(data))
            except Exception as e:
                # One malformed packet must never end the only thread that listens to Live.
                obs.record_error("osc-receive", e)

    def _receive(self, addr, args) -> None:
        obs.inc("osc_rx")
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
            self.send_osc("/live/song/start_listen/tempo")
            self.send_osc("/live/song/start_listen/is_playing")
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
        if args[0] != 1 and addr != "/stagerig/put":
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
        if DEMO:
            return
        if self.osc_install.get("status") == "live_running" and not ableton_setup.live_running():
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
                identity = f"osc/{index}/{row['raw_name']}"
            channels.append(dict(index=index, identity=identity, role=role, name=row["raw_name"],
                                 color=row["color"], **{key: row[key] for key in keys},
                                 **({"arm": row["arm"]} if role == "audio" and picture and (index, "arm") in picture.controls else {})))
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
                "live_scenes": self.live_scenes,
                "ui": self.data["ui"],
                "trackMeta": self.data["trackMeta"],
                "busMeta": self.data["busMeta"],
                "combos": self.data["combos"],
                "songs": self.data["songs"],
            }

    def _channel(self, intent) -> dict:
        """The mixer channel a phone means. Never another track that took its place meanwhile."""
        channel = next((c for c in self._mix_tracks() if c["index"] == int(intent["track"])), None)
        if not channel or channel["identity"] != intent.get("identity"):
            raise ValueError("The mixer changed. Try again.")
        return channel

    def _sends(self) -> list:
        return [name for slot, name in enumerate(("send_a", "send_b")) if self.send_slots_ok.get(slot, True)]

    def _disarm(self, tracks) -> list:
        """Changes that disarm these tracks. Live skips what is off already, and may be a tap ahead of the picture."""
        return [(t["index"], "arm", False) for t in tracks if t["arm"] or self.follows]

    def _change(self, changes) -> None:
        """Carry out [(track, what, value), ...]. "what" is a mixer control, or (device, parameter)."""
        if self.picture:
            self.picture.put(changes)  # All of it or nothing. The phones see it once Live has done it.
            return
        for idx, what, value in changes:
            if isinstance(what, tuple):
                self.send_osc("/live/device/set/parameter/value", idx, *what, value)
                self.device_params[idx, what[0]]["values"][what[1]] = value
                continue
            if what in ("send_a", "send_b"):
                self.send_osc("/live/track/set/send", idx, int(what == "send_b"), value)
            else:
                self.send_osc("/live/track/set/" + what, idx, value)
            self.raw_tracks[idx][what] = value if isinstance(value, bool) else round(value, 4)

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
        if not self.connected and kind not in ("configure", "sync", "panic"):
            raise ValueError("Waiting for Ableton Live")
        with self.lock:
            if self.performance.perform(intent):
                self._schedule_broadcast(immediate=True)
                return self.get_snapshot()

        if kind == "selectPatch":
            idx = int(intent["track"])
            exclusive = bool(intent.get("exclusive", True))
            with self.lock:
                _, tracks = self._build_buses_and_tracks()
                target = next((t for t in tracks if t["index"] == idx), None)
                if not target:
                    raise ValueError(f"Track {idx} not found")
                if intent.get("expectedName", target["raw_name"]) != target["raw_name"]:
                    raise ValueError("The Live set changed. Choose the sound again.")
                bus = target["bus"]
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

        if kind == "setParam":
            idx = int(intent["track"])
            param = str(intent["param"])
            val = intent["value"]
            with self.lock:
                sends = self._sends()
                if "identity" in intent or idx < 0:
                    target = self._channel(intent)
                    sends = [key for key in target if key.startswith("send_")]
                    if param not in ("volume", "mute", "solo", *sends) or param not in target \
                            or not math.isfinite(float(val)):
                        raise ValueError("That control is unavailable.")
                elif idx not in self.raw_tracks:
                    raise ValueError(f"Track {idx} not found")
                if param == "volume" or param in sends:
                    self._change([(idx, param, max(0.0, min(1.0, float(val))))])
                elif param in ("arm", "mute", "solo"):
                    if param == "arm" and val:
                        self.performance.sync_shift(arming={idx}, again=True)
                    self._change([(idx, param, bool(val))])
            self._schedule_broadcast(immediate=False)
            return {"ok": True}

        if kind == "fetchMacros":
            if not self.follows:
                self.request_device_params(int(intent["track"]), int(intent.get("device", 0)))
            return {"ok": True}

        if kind == "setDeviceParam":
            t_idx = int(intent["track"])
            d_idx = int(intent["device"])
            p_idx = int(intent["param"])
            fv = float(intent["value"])
            with self.lock:
                if "identity" in intent:
                    self._channel(intent)
                dp = self.device_params.get((t_idx, d_idx))
                if (not dp or not math.isfinite(fv) or p_idx < 0
                        or any(p_idx >= len(dp[k]) for k in ("values", "mins", "maxs"))):
                    raise ValueError("Refresh device parameters.")
                self._change([(t_idx, (d_idx, p_idx), max(dp["mins"][p_idx], min(dp["maxs"][p_idx], fv)))])
            self._schedule_broadcast(immediate=False)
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
            armed_indices = set(int(x) for x in intent.get("armedIndices", []))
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
                if not armed_names and armed_indices:
                    valid = {t["index"] for t in tracks}
                    target_set = {i for i in armed_indices if i in valid}

                if not target_set or (not armed_names and target_set != armed_indices):
                    raise ValueError("No matching tracks in this Live set.")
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

                if not self.follows:
                    self._change(changes)  # Racks first. A new Pitch effect may move them one slot.
                    changes = []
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
                    self.send_osc("/live/song/set/tempo", b)
                    self.tempo = round(b, 1)

                obs.log("snapshot-recalled", label=intent.get("label", ""), armed=sorted(target_set), bpm=bpm, macros_skipped=skipped)

            self._schedule_broadcast(immediate=True)
            return self.get_snapshot()

        if kind == "configure":
            validate_config(intent)
            with self.lock:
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
        except Exception:
            return {}  # Health must answer whatever state the songs are in.

    def _songs_busy(self) -> bool:
        """Live is bringing a recording in, and says nothing while it does."""
        try:
            return bool(self.songs and self.songs.live.busy())
        except Exception:
            return False

    def _songs_at_work(self) -> bool:
        songs = self.songs
        try:
            return bool(songs.thread or songs.ask and songs.ask.work or songs.run and songs.run.ended is None
                        or (songs.carrier.work or {}).get("state") == "running" or songs.live.busy())
        except Exception:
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
        with self.lock:
            buses, tracks = self._build_buses_and_tracks()
            age_ms = int((time.monotonic() - self.last_rx_mono) * 1000) if self.last_rx_mono > 0 else None
        with self.sse_lock:
            sse_n = len(self.sse_clients)
        with obs.lock:
            metrics = dict(obs.metrics)
            last_err = obs.last_error
            last_live_err = obs.last_live_error
            recent = obs.recent[-8:]
        return {
            "app": "StageRig",
            "version": VERSION,
            "release": RELEASE,
            "demo": DEMO,
            "live_version": self.performance.snapshot().get("live_version"),
            "live_program": self.live_program.stem if self.live_program else "",
            "bridge": self.performance.bridge and self.performance.can_shift,
            "status": "healthy" if self.connected else "degraded",
            "songs": self._songs_health(),
            "host": socket.gethostname(),
            "platform": {"win32": "Windows", "darwin": "macOS"}.get(sys.platform, "Linux"),
            "frozen_exe": IS_FROZEN,
            "http_port": HTTP_PORT,
            "firewall_ok": DEMO or check_firewall_ok(HTTP_PORT),
            "osc_install": self.osc_install,
            "rig_notice": self.storage_error or self.recovered,
            "osc_connected": self.connected,
            "last_osc_rx_ms": age_ms,
            "live_follow": self.picture.stats if self.picture else None,
            "buses": len(buses),
            "tracks": len(tracks),
            "sse_clients": sse_n,
            "metrics": metrics,
            "last_error": last_err,
            "last_live_error": last_live_err,
            "recent_events": recent,
        }


rig = None
http_srv = None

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


class PinError(ValueError):
    """A message for the person typing the PIN."""


class StageHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64  # Several phones can reconnect at the same moment.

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
            except (OSError, ValueError, TypeError):
                pass
        self.rotate_pairing()

    PIN_TRIES = 10
    PIN_WINDOW = 300

    def new_pins(self):
        """Short codes for phones that can't scan. They change on every start and are never saved."""
        self.pin_lock = threading.Lock()
        self.pin_misses = 0
        self.pin_pause = 60
        self.pin_locked_until = 0.0
        self.pin_until = 0.0
        numbers = secrets.SystemRandom().sample(range(1_000_000), 2)
        self.pins = {role: f"{n:06d}" for role, n in zip(("control", "band"), numbers)}

    def show_pins(self):
        self.pin_until = time.monotonic() + self.PIN_WINDOW
        return self.pins

    def check_pin(self, pin):
        """Return the role for a PIN. Six digits are only safe with a limit on guesses."""
        with self.pin_lock:
            now = time.monotonic()
            if now > self.pin_until:
                raise PinError("Open the Third Hand window on the PC first, then enter the PIN it shows.")
            if now < self.pin_locked_until:
                minutes = math.ceil((self.pin_locked_until - now) / 60)
                raise PinError(f"Too many wrong PINs. Wait {minutes} min, or scan the QR code.")
            for role, expected in self.pins.items():
                if isinstance(pin, str) and secrets.compare_digest(pin.encode(), expected.encode()):
                    self.pin_misses, self.pin_pause = 0, 60
                    return role
            self.pin_misses += 1
            if self.pin_misses >= self.PIN_TRIES:
                self.pin_misses = 0
                self.pin_locked_until = now + self.pin_pause
                self.pin_pause = min(3600, self.pin_pause * 2)
            raise PinError("Wrong PIN. Check the number in the Third Hand window on the PC.")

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


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    body_wait = 10  # Seconds without a byte before a half-sent message is given up.
    disable_nagle_algorithm = True  # Headers and body are separate writes. Don't wait for an ACK between them.

    def handle(self):
        try:
            super().handle()
        except (ConnectionError, TimeoutError):
            pass  # Closing a mobile tab can interrupt a keep-alive read.

    def log_message(self, fmt, *args):
        pass

    def _is_local_pc(self) -> bool:
        return (self.client_address[0] in ("127.0.0.1", "::1")
                and self.headers.get("Host", "").split(":")[0].lower() in ("127.0.0.1", "localhost"))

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
            if code == expected:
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
        except ValueError as e:
            if unread:
                self._discard_body()
            self.close_connection = True
            self._send_json({"ok": False, "error": str(e) if isinstance(e, PinError) else "Enter all 6 digits."}, 403)
            return
        self._send_json({"ok": True, "next": "/" if role == "control" else "/band"}, pair=role)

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
        self.wfile.write(data)

    def _send_json(self, obj, code: int = 200, pair=None, cache: str = "no-store", headers=()):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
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
        deadline = time.monotonic() + (usual or 1)  # For all reads together, so a trickle can't hold it.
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
        n = int(self.headers.get("Content-Length", "0"))
        if n > 1024 * 1024:
            self.close_connection = True
            raise ValueError("Profile exceeds 1 MB")
        if n <= 0:
            return {}
        usual = self.connection.gettimeout()
        self.connection.settimeout(self.body_wait)
        try:
            body = self.rfile.read(n)
        except OSError:
            # A phone that went away halfway must not keep this thread waiting.
            self.close_connection = True
            raise ValueError("The message stopped halfway.")
        finally:
            self.connection.settimeout(usual)
        return json.loads(body.decode("utf-8"))

    def _refuse(self, error: str, code: int):
        self._send_json({"ok": False, "error": error}, code)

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

    def _test_camera(self, start: bool) -> dict:
        camera = rig.camera
        if not camera:
            return {"ok": False, "error": "Turn the camera on first."}
        running = camera.test and camera.test.key == camera.roll_key
        if start and not running:
            with rig.lock:
                error = "Finish the take first." if rig.performance.take in ("countIn", "recording") else \
                    "" if camera.expected() and not camera.trouble() else \
                    camera.trouble() if camera.expected() else "Scan the code with the camera phone first."
                if error:
                    return {"ok": False, "error": error}
                camera.roll(test=True)
        elif not start and running:
            camera.cut(camera.test.key)
        return {"ok": True}

    def _send_cover(self, asked: str, save: bool):
        """The last take for the player's phone: what to show, the camera's pictures with Live's sound, or the video."""
        key, _, kind = asked.partition("/")
        covers = rig.camera and rig.camera.covers
        shown = covers and key in covers.known and covers.known[key].shown
        if kind == "plan" and shown:
            self._send_json(shown)
            return
        file = covers and kind in ("video", "preview") and covers.file(key, kind)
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

    def _stream(self, songs=False, band=False):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        q = rig.subscribe(songs, band)
        allowed = ("control", "band") if band else ("control",)
        try:
            while self._role() in allowed:
                try:
                    message = q.get(timeout=3.0)
                except queue.Empty:
                    # A named event, so the phone can tell a quiet rig from a dead link.
                    message = Message("event: ping\ndata: 1\n\n")
                if self._role() not in allowed:
                    break
                self.wfile.write(stamp(message).encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            # So that a phone that was unpaired sees the end, and not a connection that says nothing.
            self.close_connection = True
            with rig.sse_lock:
                rig.sse_clients.discard(q)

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
            self._stream(songs=True, band=True)
            return True
        band_chart = path == "/api/band/chart" and role
        if not (band_chart or role == "control" and (path == "/api/songs" or path.startswith("/api/songs/"))):
            return False
        asked = urllib.parse.parse_qs(query)
        text, rendition, rev = (asked.get(key, [""])[0] for key in ("q", "r", "rev"))
        if path == "/api/songs/pc" and not self._is_local_pc():
            self._refuse("Open this on the Third Hand PC.", 403)
        elif not rig.songs:
            self._refuse("Songs are not ready yet.", 503)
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

    def _post_songs(self, path: str, body: dict) -> bool:
        """Everything about songs that the player asks for. False if the request is for something else."""
        if path == "/api/studio":  # A page from before the update.
            self._refuse("Reload this page. Covers are now under Song.", 400)
            return True
        if path not in ("/api/songs", "/api/songs/pc"):
            return False
        local = self._is_local_pc()
        if path == "/api/songs/pc" and not local:
            self._refuse("Open this on the Third Hand PC.", 403)
        elif not rig.songs:
            self._refuse("Songs are not ready yet.", 503)
        elif int(self.headers.get("Content-Length", "0")) > 64 * 1024:
            self._refuse("That is too much text at once.", 400)
        else:
            try:
                self._send_json(rig.songs.pc_do(body) if path == "/api/songs/pc" else rig.songs.do(body, local=local))
            except ValueError as e:
                self._refuse(str(e), 400)
            except Exception as e:
                # The text of anything unexpected can name folders of the PC.
                obs.record_error("songs", e, action=body.get("do"))
                self._refuse("That did not work. Try again.", 400)
        return True

    def do_GET(self):
        obs.inc("http_req")
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path.startswith("/pair/"):
            self._pair(path[6:])
            return
        role = self._role()
        if self._get_songs(path, parsed.query, role):
            return
        if path in ("/api/network", "/api/qr.svg", "/connect") and not self._is_local_pc():
            self._send_bytes(b"Open the pairing window on the Third Hand PC.", "text/plain", 403)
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
                self._send_json({"ok": False, "pair": True, "error": "Pair this phone again."}, 403)
            else:
                self._send_pair_page()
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
            eps = cached_endpoints(HTTP_PORT)
            self._send_json({
                "hostname": socket.gethostname(),
                "mdns_url": f"http://{socket.gethostname().lower()}.local:{HTTP_PORT}",
                "usb_adb_url": f"http://127.0.0.1:{HTTP_PORT}",
                "port": HTTP_PORT,
                "endpoints": eps,
                "pins": self.server.show_pins(),
                "versions": rig.versions and rig.versions.page(),
                "camera": None if DEMO else camera_window(),
            })
            return
        if path == "/api/qr.svg":
            qs = urllib.parse.parse_qs(parsed.query)
            base = qs.get("text", [""])[0]
            role = qs.get("role", ["control"])[0]
            if role == "camera" and rig.camera and base in home_addresses():
                self._send_bytes(qr_svg(f"https://{base}:{camera_port()}/pair/{rig.camera.code}").encode("utf-8"),
                                 "image/svg+xml; charset=utf-8")
                return
            if role not in self.server.pairing or not re.fullmatch(rf"http://(?:[0-9]{{1,3}}[.]){{3}}[0-9]{{1,3}}:{HTTP_PORT}", base):
                self._send_json({"error": "Invalid pairing address"}, 400)
                return
            text = f"{base}/pair/{self.server.pairing[role]}"
            self._send_bytes(qr_svg(text).encode("utf-8"), "image/svg+xml; charset=utf-8")
            return
        if path == "/api/camera":
            self._send_json({name: value for name, value in camera_window().items() if name != "folder"})
            return
        if path == "/api/camera/code.svg":
            # The address where this phone found the PC is the one that surely works in its Wi-Fi.
            addresses, asked = home_addresses(), self.headers.get("Host", "").rpartition(":")[0]
            if rig.camera and addresses:
                here = asked if asked in addresses else addresses[0]
                self._send_bytes(qr_svg(f"https://{here}:{camera_port()}/pair/{rig.camera.code}").encode("utf-8"),
                                 "image/svg+xml; charset=utf-8")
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
            self._send_json({"error": "font not found"}, 404)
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
            if self._is_local_pc():
                self._send_json(rig.health())
            else:
                snapshot = rig.get_snapshot()
                self._send_json({"status": "connected" if snapshot["connected"] else "offline",
                                 "buses": len(snapshot["buses"]), "tracks": len(snapshot["tracks"])})
            return
        if path == "/api/studio":
            self._send_json({"message": "Reload this page. Covers are now under Song."})
            return
        if path == "/api/state":
            rig.touched = time.monotonic()  # A phone without the live stream asks for this again and again.
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get("sync", ["0"])[0] == "1":
                rig.request_full_sync("api-state-sync", reset_sig=True)
                time.sleep(0.32)
            state = rig._broadcast_now()
            if qs.get("songs") == ["1"] and rig.songs:
                state = dict(state, song=rig.song_now())
            self._send_json(state)
            return
        if path == "/api/events":
            self._stream(songs=urllib.parse.parse_qs(parsed.query).get("songs") == ["1"])
            return

        self._send_json({"error": "not found"}, 404)

    def do_POST(self):
        obs.inc("http_req")
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/pair":
            self._pair_with_pin()
            return
        origin = self.headers.get("Origin")
        if (self._role() != "control" or (origin and origin != "http://" + self.headers.get("Host", ""))
                or self.headers.get_content_type() != "application/json"):
            self._discard_body()
            self.close_connection = True
            self._send_json({"ok": False, "pair": True, "error": "Pair this phone again."}, 403)
            return
        try:
            body = self._read_json()
            if not isinstance(body, dict):
                raise ValueError("Expected an object")
        except Exception as e:
            self._send_json({"ok": False, "error": f"invalid json: {e}"}, 400)
            return

        if not path.startswith("/api/local/"):
            rig.touched = time.monotonic()
        if self._post_songs(path, body):
            return

        if path == "/api/perform":
            try:
                full = body.pop("full", False)
                rig.perform(body)
                # A phone with the live stream gets the change from there.
                self._send_json(rig._broadcast_now() if full is True else {"ok": True, "version": rig.version})
            except Exception as e:
                obs.record_error("perform", e, action=body.get("type"))
                self._send_json({"ok": False, "error": str(e)}, 400)
            return

        if path == "/api/camera":
            do = body.get("do")
            if DEMO:
                self._refuse("The demo has no camera.", 400)
            elif do == "on":
                answer = camera_on()
                if answer["ok"]:  # Windows may ask on the PC, and the phone doesn't wait for that.
                    threading.Thread(target=ensure_firewall_rule_elevated, args=(camera_port(), True), name="firewall", daemon=True).start()
                self._send_json(answer)
            elif do == "off":
                camera_off()
                self._send_json({"ok": True})
            elif do in ("test", "stop"):
                self._send_json(self._test_camera(do == "test"))
            else:
                self._refuse("Unknown.", 400)
            return

        if path.startswith("/api/local/"):
            if not self._is_local_pc():
                self._send_json({"ok": False, "error": "local PC only"}, 403)
                return
            action = path[len("/api/local/"):]
            if DEMO and action != "shutdown":
                self._send_json({"ok": False, "error": "Unavailable in demo mode."}, 400)
                return
            if action == "open-live":
                if not rig.live_program or rig.live_program != ableton_setup.live_program():
                    self._send_json({"ok": False, "error": "Open Ableton Live manually."}, 400)
                    return
                try:
                    os.startfile(rig.live_program)
                    self._send_json({"ok": True})
                except OSError:
                    self._send_json({"ok": False, "error": "Open Ableton Live manually."}, 400)
                return
            if action == "bt-pan":
                if sys.platform == "win32":
                    subprocess.Popen(["control.exe", "printers"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self._send_json({"ok": True})
                return
            if action == "bt-settings":
                if sys.platform == "win32":
                    os.startfile("ms-settings:bluetooth")
                self._send_json({"ok": True})
                return
            if action == "hotspot-settings":
                if sys.platform == "win32":
                    os.startfile("ms-settings:network-mobilehotspot")
                self._send_json({"ok": True})
                return
            if action == "firewall":
                ok = ensure_firewall_rule_elevated(HTTP_PORT, wait=True)
                self._send_json({"ok": ok, "firewall_ok": ok})
                return
            if action in ("install-osc", "detect"):
                rig.live_program = ableton_setup.live_program()
                res = ensure_ableton_osc_installed(force=action == "install-osc")
                rig.osc_install = res
                self._send_json(res)
                return
            if action in ("versions-on", "versions-off"):
                self._send_json(rig.versions.turn(action == "versions-on"))
                return
            if action == "versions-now":
                self._send_json(rig.versions.now())
                return
            if action == "camera-on":
                answer = camera_on()
                if answer["ok"]:
                    ensure_firewall_rule_elevated(camera_port(), wait=True)
                self._send_json(answer)
                return
            if action == "camera-off":
                camera_off()
                self._send_json({"ok": True})
                return
            if action in ("camera-test", "camera-stop"):
                self._send_json(self._test_camera(action == "camera-test"))
                return
            if action == "forget":
                rig.tell_songs("forget")
                self.server.rotate_pairing()
                if rig.camera:
                    rig.camera.forget()
                self._send_json({"ok": True})
                return
            if action == "shutdown":
                # An update that Third Hand started itself has to ask. A Setup that the player opened doesn't.
                if body.get("update") is True and not (rig.versions and rig.versions.may_replace()):
                    self._send_json({"ok": False, "error": "Third Hand is in use."})
                    return
                self._send_json({"ok": True})
                threading.Timer(0.2, quit_now, (body.get("window") is True,)).start()
                return

        self._send_json({"error": "not found"}, 404)


# --- The camera phone ---
# Browsers hand out a camera only to a secure page. This second server speaks HTTPS and knows nothing but the camera:
# its own code, its own cookie, and no way to the mixer, the songs or the PC.

class CameraServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16
    MOST = 24  # Connections at once. One phone uses about four.

    def __init__(self, address, camera, certificate):
        self.camera = camera
        self.secure = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.secure.minimum_version = ssl.TLSVersion.TLSv1_2
        self.secure.load_cert_chain(certificate)
        self.free = threading.BoundedSemaphore(self.MOST)
        super().__init__(address, CameraHandler)

    def process_request(self, request, client_address):
        if not self.free.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.free.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            # In the thread of this one connection, so that a slow phone can't hold up the others.
            request.settimeout(10)
            try:
                request = self.secure.wrap_socket(request, server_side=True)
            except (OSError, ValueError):  # No HTTPS, or a browser that is still asking about the certificate.
                self.shutdown_request(request)
                return
            super().process_request_thread(request, client_address)
        finally:
            self.free.release()

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        if not isinstance(error, OSError):
            obs.record_error("camera-request", error)


class CameraHandler(Handler):
    timeout = 60  # Seconds without a word before a connection is closed.
    FILES = {"/camera.js": "text/javascript", "/awake.js": "text/javascript", "/mediabunny.mjs": "text/javascript"}
    # The page may talk to this PC only.
    PAGE_RULES = (("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; "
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
        if path == "/pair/" + self.server.camera.code:
            self.send_response(303)
            self.send_header("Set-Cookie", f"stagerig_camera={self.server.camera.code}; "
                                           "Secure; HttpOnly; SameSite=Lax; Max-Age=31536000; Path=/")
            self.send_header("Location", "/")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path == "/" or path.startswith("/pair/"):  # Without the code the page says what to do.
            self._send_bytes(Path(ASSET_DIR, "camera.html").read_bytes(), "text/html; charset=utf-8",
                             headers=self.PAGE_RULES)
        elif path in self.FILES:
            data = Path(ASSET_DIR, path[1:]).read_bytes()
            tag = f'"{hashlib.sha256(data).hexdigest()[:16]}"'
            if not self._unchanged(tag, "no-cache"):
                self._send_bytes(data, self.FILES[path] + "; charset=utf-8", cache="no-cache",
                                 headers=(("ETag", tag),))
        elif path == "/icon.svg":
            self._send_bytes(ICON_SVG, "image/svg+xml")
        elif path.startswith("/fonts/") and Path(FONTS_DIR, os.path.basename(path)).is_file():
            kind = "text/css; charset=utf-8" if path.endswith(".css") else "font/woff2"
            self._send_bytes(Path(FONTS_DIR, os.path.basename(path)).read_bytes(), kind, cache="public, max-age=86400")
        elif path == "/api/clock" and self._role():
            self._send_json({"pc": time.perf_counter()})
        elif path.startswith("/api/video/") and self._role():
            asked, camera = path.split("/")[3:], self.server.camera
            made = any(asked == [v["key"], v["version"]] for v in camera.finished()["videos"]) and camera.covers.done.get(asked[0])
            if made:
                self._send_video(made.out)
            else:
                self._refuse("This video is not here any more.", 404)
        else:
            self._refuse("not found", 404)

    def do_POST(self):
        path, _, query = self.path.partition("?")
        kind = "application/octet-stream" if path == "/api/piece" else "application/json"
        if (not self._role() or self.headers.get("Origin") != "https://" + self.headers.get("Host", "")
                or self.headers.get_content_type() != kind):
            self._discard_body()
            self.close_connection = True
            self._refuse("Scan the code in the Third Hand window on the PC.", 403)
            return
        camera = self.server.camera
        try:
            if path == "/api/piece":
                asked = urllib.parse.parse_qs(query)
                key, at, seconds, total = (asked.get(k, ["0"])[0] for k in ("key", "at", "seconds", "of"))
                answer = camera.piece(key, int(at), self._read_piece(), float(seconds), int(total))
            else:
                body = self._read_json()
                if not isinstance(body, dict):
                    raise ValueError("Expected an object")
                if path == "/api/camera":
                    self._send_json(camera.talk(body))
                    return
                answer = camera.done(body) if path == "/api/done" else None
        except (ValueError, TypeError) as e:
            obs.record_error("camera", e)
            self.close_connection = True
            self._refuse("Third Hand could not read this message.", 400)
            return
        if answer is None:
            self._refuse("gone", 410)
        else:
            self._send_json({"size": answer[0], "trouble": answer[1]}, 507 if answer[1] in ("full", "blocked") else 200)

    def _read_piece(self):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= PIECE:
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


def home_addresses() -> list:
    """Where a phone in the same network finds this PC. Bluetooth is too slow for video."""
    return [ep["ip"] for ep in cached_endpoints(HTTP_PORT) if ep["kind"] not in ("bluetooth", "vpn", "virtual")]


def camera_on() -> dict:
    with camera_lock:
        return _camera_on()


def _camera_on() -> dict:
    global camera_srv
    if camera_srv:
        return {"ok": True}
    camera = Camera(Path(RUNTIME_DIR, "camera"),
                    (own_folder(Path.home() / "Videos"), own_folder(Path.home(), "StageRig Videos", "Third Hand Videos")),
                    rig._schedule_broadcast, rig.film_started, obs.log, rig.studio_python, rig.is_recording)
    try:
        certificate = camera.open(home_addresses())
        camera_srv = CameraServer((HOST, camera_port()), camera, certificate)
    except ImportError:
        return {"ok": False, "error": "The camera needs one more package. Run: pip install cryptography"}
    except OSError as e:
        obs.record_error("camera-on", e)
        return {"ok": False, "error": f"The camera could not start. Another program may use port {camera_port()}."}
    threading.Thread(target=camera_srv.serve_forever, name="camera", daemon=True).start()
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
    """What the Third Hand window shows. A new address of this PC goes into the certificate here."""
    camera, web = rig.camera, camera_srv
    if not camera or not web:
        return {"on": False}
    addresses = home_addresses()
    try:
        if make_certificate(camera.certificate, addresses):
            web.secure.load_cert_chain(camera.certificate)  # Counts from the next connection.
    except OSError as e:
        obs.record_error("camera-certificate", e)
    return dict(camera.window(), port=camera_port(), addresses=addresses,
                firewall_ok=check_firewall_ok(camera_port()))


def quit_now(by_player: bool = False) -> None:
    """Songs end their work first, so that nothing half-finished stays on the disk."""
    rig.tell_songs("close")
    try:
        if by_player and rig.versions and not ableton_setup.live_running():
            rig.versions.leave()
    except Exception as exc:
        obs.record_error("update-at-quit", exc)
    os._exit(0)


def run_server(port: int = HTTP_PORT) -> None:
    global HTTP_PORT, rig, http_srv
    HTTP_PORT = port
    rig = RigController()
    try:
        http_srv = StageHTTPServer((HOST, HTTP_PORT), Handler)
    except OSError as e:
        obs.record_error("http-bind", e, port=HTTP_PORT)
        raise SystemExit(f"HTTP port {HTTP_PORT} is already in use: {e}")
    if not DEMO and Camera.was_on(Path(RUNTIME_DIR, "camera")):
        # By itself, because Windows takes seconds to tell this PC's addresses.
        threading.Thread(target=camera_on, name="camera-start", daemon=True).start()
    obs.log("server-started", host=HOST, port=HTTP_PORT, frozen=IS_FROZEN, osc_send=OSC_SEND_PORT, osc_recv=OSC_RECV_PORT)
    try:
        http_srv.serve_forever()
    finally:
        rig.tell_songs("close")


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
