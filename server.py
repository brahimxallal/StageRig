import argparse
import http.server
import json
import os
import platform
import queue
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse

IS_FROZEN = bool(getattr(sys, "frozen", False))
ASSET_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
if ASSET_DIR not in sys.path:
    sys.path.insert(0, ASSET_DIR)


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

from qr_svg import qr_svg

HOST = "0.0.0.0"
HTTP_PORT = int(os.environ.get("STAGERIG_PORT", "8765"))
OSC_HOST = os.environ.get("STAGERIG_OSC_HOST", "127.0.0.1")
OSC_SEND_PORT = int(os.environ.get("STAGERIG_OSC_SEND", "11000"))
OSC_RECV_PORT = int(os.environ.get("STAGERIG_OSC_RECV", "11001"))


def atomic_write_json(path: str, obj) -> None:
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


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
def find_ableton_remote_scripts_dirs() -> list:
    home = os.path.expanduser("~")
    sysname = platform.system().lower()
    candidates = []
    if sysname == "windows":
        candidates.append(os.path.join(home, "Documents", "Ableton", "User Library", "Remote Scripts"))
        onedrive = os.environ.get("OneDrive")
        if onedrive:
            candidates.append(os.path.join(onedrive, "Documents", "Ableton", "User Library", "Remote Scripts"))
        appdata = os.environ.get("APPDATA", "")
        ab_root = os.path.join(appdata, "Ableton")
        if os.path.isdir(ab_root):
            for root, _, files in os.walk(ab_root):
                if "Library.cfg" in files:
                    try:
                        txt = open(os.path.join(root, "Library.cfg"), "r", encoding="utf-8", errors="ignore").read()
                        m = re.search(r'<UserLibrary>.*?<Path Value="([^"]+)"', txt, re.S)
                        if m and os.path.isdir(m.group(1)):
                            candidates.append(os.path.join(m.group(1), "Remote Scripts"))
                    except OSError:
                        pass
    elif sysname == "darwin":
        candidates.append(os.path.join(home, "Music", "Ableton", "User Library", "Remote Scripts"))
    else:
        candidates.append(os.path.join(home, "Documents", "Ableton", "User Library", "Remote Scripts"))
    seen = []
    for c in candidates:
        nc = os.path.normpath(c)
        if nc not in seen:
            seen.append(nc)
    return seen


def ensure_ableton_osc_installed(force: bool = False) -> dict:
    dirs = find_ableton_remote_scripts_dirs()
    for d in dirs:
        dest = os.path.join(d, "AbletonOSC")
        if os.path.isfile(os.path.join(dest, "__init__.py")) and not force:
            return {"ok": True, "status": "already_installed", "path": dest}

    target_parent = next((d for d in dirs if os.path.isdir(os.path.dirname(d))), dirs[0])
    os.makedirs(target_parent, exist_ok=True)
    dest = os.path.join(target_parent, "AbletonOSC")

    if os.path.isfile(os.path.join(BUNDLED_OSC_DIR, "__init__.py")):
        if os.path.isdir(dest):
            shutil.rmtree(dest)
        shutil.copytree(BUNDLED_OSC_DIR, dest)
        obs.log("abletonosc-installed-offline", path=dest)
        return {"ok": True, "status": "installed_offline", "path": dest}

    return {"ok": False, "status": "bundle_missing", "path": dest}


def check_firewall_ok(port: int) -> bool:
    if platform.system().lower() != "windows":
        return True
    try:
        r = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule", f"name=StageRig-HTTP-{port}"],
            capture_output=True,
            timeout=2.5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return r.returncode == 0
    except Exception:
        return False


def ensure_firewall_rule_elevated(port: int, wait: bool = False) -> bool:
    if platform.system().lower() != "windows":
        return True
    if check_firewall_ok(port):
        return True
    try:
        rule = f"StageRig-HTTP-{port}"
        cmd_arg = f'/c netsh advfirewall firewall delete rule name="{rule}" >nul 2>&1 & netsh advfirewall firewall add rule name="{rule}" dir=in action=allow protocol=TCP localport={port} profile=any'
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


def get_bluetooth_pan_status(endpoints: list) -> dict:
    bt_ep = next((e for e in endpoints if e["kind"] == "bluetooth"), None)
    if bt_ep:
        return {"present": True, "connected": True, "adapter": bt_ep["interface"], "ip": bt_ep["ip"], "url": bt_ep["url"]}

    if platform.system().lower() == "windows":
        try:
            ps = (
                "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-NetAdapter -IncludeHidden -ErrorAction SilentlyContinue | "
                "Where-Object { $_.InterfaceDescription -match 'Bluetooth|Personal Area|PAN' -or $_.Name -match 'Bluetooth' } | "
                "Select-Object -First 1 Name,Status | ConvertTo-Json -Compress"
            )
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command", ps],
                stderr=subprocess.DEVNULL,
                timeout=3,
                text=True, encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).strip()
            if out:
                obj = json.loads(out)
                return {
                    "present": True,
                    "connected": str(obj.get("Status", "")).lower() == "up",
                    "adapter": str(obj.get("Name", "Bluetooth PAN")),
                    "ip": None,
                    "url": None,
                }
        except Exception:
            pass
    return {"present": False, "connected": False, "adapter": "Bluetooth PAN", "ip": None, "url": None}


def discover_endpoints(port: int) -> list:
    found = []
    seen_ips = set()
    sysname = platform.system().lower()

    if sysname == "windows":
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


class RigController:
    def __init__(self):
        self.lock = threading.RLock()
        self.send_lock = threading.Lock()
        self.send_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.recv_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.recv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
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
        self.data = self._load_data()
        self.osc_install = ensure_ableton_osc_installed(force=False)

        self.sse_lock = threading.Lock()
        self.sse_clients = set()
        self._broadcast_timer = None
        self._running = True

        threading.Thread(target=self._recv_loop, name="osc-recv", daemon=True).start()
        threading.Thread(target=self._heartbeat_loop, name="osc-hb", daemon=True).start()
        self.request_full_sync("startup")

    def _load_data(self) -> dict:
        data = json.loads(json.dumps(DEFAULT_DATA))
        if os.path.exists(DATA_PATH):
            try:
                with open(DATA_PATH, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    ui = loaded.get("ui", {})
                    if isinstance(ui, dict):
                        if ui.get("theme") not in ("dark", "light"):
                            ui["theme"] = "dark"
                        data["ui"].update(ui)
                    for k in ("trackMeta", "busMeta"):
                        if isinstance(loaded.get(k), dict):
                            data[k] = loaded[k]
                    for k in ("combos", "songs"):
                        if isinstance(loaded.get(k), list):
                            data[k] = loaded[k]
                    return data
            except Exception as e:
                obs.record_error("load-data", e)
        return data

    def _save_data(self) -> None:
        try:
            atomic_write_json(DATA_PATH, self.data)
        except Exception as e:
            obs.record_error("save-data", e)

    def send_osc(self, address: str, *args) -> None:
        pkt = osc_encode(address, *args)
        with self.send_lock:
            self.send_sock.sendto(pkt, (OSC_HOST, OSC_SEND_PORT))
        obs.inc("osc_tx")

    def request_full_sync(self, reason: str = "manual", reset_sig: bool = True) -> None:
        obs.inc("resyncs")
        obs.log("sync-requested", reason=reason)
        if reset_sig:
            with self.lock:
                self.last_track_sig = None
                self.listened_tracks.clear()
                self.send_slots_ok = {0: True, 1: True}
        self.send_osc("/live/test")
        self.send_osc("/live/song/get/tempo")
        self.send_osc("/live/song/get/is_playing")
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
            s0_ok = self.send_slots_ok.get(0, True)
            s1_ok = self.send_slots_ok.get(1, True)

        for i in range(count):
            self.send_osc("/live/track/get/has_midi_input", i)
            self.send_osc("/live/track/get/can_be_armed", i)
            self.send_osc("/live/track/get/name", i)
            self.send_osc("/live/track/get/arm", i)
            self.send_osc("/live/track/get/mute", i)
            self.send_osc("/live/track/get/solo", i)
            self.send_osc("/live/track/get/volume", i)
            self.send_osc("/live/track/get/color", i)
            self.send_osc("/live/track/get/input_routing_type", i)
            self.send_osc("/live/track/get/input_routing_channel", i)
            self.send_osc("/live/track/get/devices/name", i)
            self.send_osc("/live/track/get/devices/can_have_chains", i)
            if s0_ok:
                self.send_osc("/live/track/get/send", i, 0)
            if s1_ok:
                self.send_osc("/live/track/get/send", i, 1)

    def _refresh_routings_and_devices(self) -> None:
        with self.lock:
            indices = [i for i, t in self.raw_tracks.items() if t["has_midi_input"] is True]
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
        if immediate:
            with self.lock:
                if self._broadcast_timer is not None:
                    self._broadcast_timer.cancel()
                    self._broadcast_timer = None
            self._broadcast_now()
            return
        with self.lock:
            if self._broadcast_timer is not None:
                return
            self._broadcast_timer = threading.Timer(0.035, self._broadcast_now)
            self._broadcast_timer.daemon = True
            self._broadcast_timer.start()

    def _broadcast_now(self) -> None:
        with self.lock:
            self._broadcast_timer = None
            self.version += 1
        snap = self.get_snapshot()
        payload = f"event: state\ndata: {json.dumps(snap, ensure_ascii=False)}\n\n"
        with self.sse_lock:
            dead = []
            for q in list(self.sse_clients):
                try:
                    if q.full():
                        try:
                            q.get_nowait()
                        except queue.Empty:
                            pass
                    q.put_nowait(payload)
                except Exception:
                    dead.append(q)
            for q in dead:
                self.sse_clients.discard(q)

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
                addr, args = osc_decode(data)
            except Exception as e:
                obs.record_error("osc-decode", e)
                continue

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

                if addr == "/live/error":
                    msg = str(args[0]) if args else "Unknown AbletonOSC error"
                    obs.record_live_error(msg)
                    low = msg.lower()
                    if "send" in low or "index" in low:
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
                    t = self._ensure_track(idx)
                    prop = addr[len("/live/track/get/"):]
                    if prop == "has_midi_input" and len(args) > 1:
                        v = bool(args[1])
                        if t["has_midi_input"] != v:
                            t["has_midi_input"] = v
                            changed = True
                        if v:
                            subscribe_idx = idx
                    elif prop == "can_be_armed" and len(args) > 1:
                        v = bool(args[1])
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
                        v = str(args[1])
                        if t["input_type"] != v:
                            t["input_type"] = v
                            changed = True
                    elif prop == "input_routing_channel" and len(args) > 1:
                        v = str(args[1])
                        if t["input_channel"] != v:
                            t["input_channel"] = v
                            changed = True
                    elif prop == "devices/name":
                        v = [str(x) for x in args[1:]]
                        if t["devices"] != v:
                            t["devices"] = v
                            changed = True
                    elif prop == "devices/can_have_chains":
                        v = [bool(x) for x in args[1:]]
                        t["devices_can_chain"] = v
                        for di, can_c in enumerate(v):
                            if can_c:
                                fetch_dev_req = (idx, di)
                                break
                        changed = True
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
                    dp = self._ensure_dev_params(t_idx, d_idx)
                    kind = addr[len("/live/device/get/parameters/"):]
                    if kind == "name":
                        dp["names"] = [str(x) for x in args[2:]]
                        changed = True
                    elif kind == "value":
                        dp["values"] = [float(x) for x in args[2:]]
                        changed = True
                    elif kind == "min":
                        dp["mins"] = [float(x) for x in args[2:]]
                        changed = True
                    elif kind == "max":
                        dp["maxs"] = [float(x) for x in args[2:]]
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

    def _heartbeat_loop(self) -> None:
        tick = 0
        while self._running:
            time.sleep(3.0)
            tick += 1
            now = time.monotonic()
            with self.lock:
                age = (now - self.last_rx_mono) if self.last_rx_mono > 0 else 999.0
                if self.connected and age > 10.0:
                    self.connected = False
                    self.last_track_sig = None
                    obs.log("osc-disconnected", level="warn", silence_s=round(age, 1))
                    self._schedule_broadcast(immediate=True)
            try:
                self.send_osc("/live/song/get/track_names")
                if tick % 3 == 0 and self.connected:
                    self._refresh_routings_and_devices()
            except Exception as e:
                obs.record_error("heartbeat", e)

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
            primary_dev_idx = None
            for di, can_c in enumerate(t.get("devices_can_chain", [])):
                if can_c:
                    primary_dev_idx = di
                    break
            if primary_dev_idx is None and t["devices"]:
                primary_dev_idx = 0

            if primary_dev_idx is not None:
                dp = self.device_params.get((idx, primary_dev_idx))
                if dp and dp["names"]:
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
        return [buses_map[b] for b in ordered_ids], tracks_out

    def get_snapshot(self) -> dict:
        with self.lock:
            buses, tracks = self._build_buses_and_tracks()
            age_ms = int((time.monotonic() - self.last_rx_mono) * 1000) if self.last_rx_mono > 0 else None
            return {
                "connected": self.connected,
                "version": self.version,
                "tempo": self.tempo,
                "is_playing": self.is_playing,
                "last_rx_ms": age_ms,
                "send_slots": dict(self.send_slots_ok),
                "buses": buses,
                "tracks": tracks,
                "live_scenes": self.live_scenes,
                "ui": self.data["ui"],
                "combos": self.data["combos"],
                "songs": self.data["songs"],
            }

    def perform(self, intent: dict) -> dict:
        obs.inc("performs")
        kind = str(intent.get("type", ""))

        if kind == "selectPatch":
            idx = int(intent["track"])
            exclusive = bool(intent.get("exclusive", True))
            with self.lock:
                _, tracks = self._build_buses_and_tracks()
                target = next((t for t in tracks if t["index"] == idx), None)
                if not target:
                    raise ValueError(f"Track {idx} not found")
                bus = target["bus"]
                if exclusive:
                    self.send_osc("/live/track/set/arm", idx, 1)
                    self.raw_tracks[idx]["arm"] = True
                    if self.raw_tracks[idx]["mute"]:
                        self.send_osc("/live/track/set/mute", idx, 0)
                        self.raw_tracks[idx]["mute"] = False
                    disarmed = []
                    for sib in tracks:
                        if sib["bus"] == bus and sib["index"] != idx and sib["arm"]:
                            self.send_osc("/live/track/set/arm", sib["index"], 0)
                            self.raw_tracks[sib["index"]]["arm"] = False
                            disarmed.append(sib["index"])
                    obs.log("patch-selected", mode="solo", bus=bus, armed=idx, disarmed=disarmed)
                else:
                    new_arm = not self.raw_tracks[idx]["arm"]
                    self.send_osc("/live/track/set/arm", idx, 1 if new_arm else 0)
                    self.raw_tracks[idx]["arm"] = new_arm
                    if new_arm and self.raw_tracks[idx]["mute"]:
                        self.send_osc("/live/track/set/mute", idx, 0)
                        self.raw_tracks[idx]["mute"] = False
                    obs.log("patch-toggled", mode="layer", bus=bus, track=idx, arm=new_arm)
            self._schedule_broadcast(immediate=True)
            return self.get_snapshot()

        if kind == "setParam":
            idx = int(intent["track"])
            param = str(intent["param"])
            val = intent["value"]
            with self.lock:
                t = self.raw_tracks.get(idx)
                if not t:
                    raise ValueError(f"Track {idx} not found")
                if param == "volume":
                    fv = max(0.0, min(1.0, float(val)))
                    self.send_osc("/live/track/set/volume", idx, fv)
                    t["volume"] = round(fv, 4)
                elif param == "send_a" and self.send_slots_ok.get(0, True):
                    fv = max(0.0, min(1.0, float(val)))
                    self.send_osc("/live/track/set/send", idx, 0, fv)
                    t["send_a"] = round(fv, 4)
                elif param == "send_b" and self.send_slots_ok.get(1, True):
                    fv = max(0.0, min(1.0, float(val)))
                    self.send_osc("/live/track/set/send", idx, 1, fv)
                    t["send_b"] = round(fv, 4)
                elif param == "mute":
                    bv = bool(val)
                    self.send_osc("/live/track/set/mute", idx, 1 if bv else 0)
                    t["mute"] = bv
                elif param == "solo":
                    bv = bool(val)
                    self.send_osc("/live/track/set/solo", idx, 1 if bv else 0)
                    t["solo"] = bv
                elif param == "arm":
                    bv = bool(val)
                    self.send_osc("/live/track/set/arm", idx, 1 if bv else 0)
                    t["arm"] = bv
            self._schedule_broadcast(immediate=False)
            return {"ok": True}

        if kind == "fetchMacros":
            self.request_device_params(int(intent["track"]), int(intent.get("device", 0)))
            return {"ok": True}

        if kind == "setDeviceParam":
            t_idx = int(intent["track"])
            d_idx = int(intent["device"])
            p_idx = int(intent["param"])
            fv = float(intent["value"])
            self.send_osc("/live/device/set/parameter/value", t_idx, d_idx, p_idx, fv)
            with self.lock:
                dp = self.device_params.get((t_idx, d_idx))
                if dp and p_idx < len(dp["values"]):
                    dp["values"][p_idx] = fv
            self._schedule_broadcast(immediate=False)
            return {"ok": True}

        if kind == "tapTempo":
            self.send_osc("/live/song/tap_tempo")
            self.send_osc("/live/song/get/tempo")
            return {"ok": True}

        if kind == "setTempo":
            bpm = max(40.0, min(260.0, round(float(intent["bpm"]), 1)))
            self.send_osc("/live/song/set/tempo", bpm)
            with self.lock:
                self.tempo = bpm
            self._schedule_broadcast(immediate=True)
            return self.get_snapshot()

        if kind == "panic":
            with self.lock:
                self.send_osc("/live/song/stop_playing")
                self.is_playing = False
                for idx, t in self.raw_tracks.items():
                    if t["has_midi_input"]:
                        self.send_osc("/live/track/set/arm", idx, 0)
                        t["arm"] = False
            obs.log("panic-triggered", level="warn")
            self._schedule_broadcast(immediate=True)
            return self.get_snapshot()

        if kind == "sync":
            self.request_full_sync("user-sync", reset_sig=True)
            return {"ok": True}

        if kind == "recallSnapshot":
            armed_names = set(intent.get("armedNames", []))
            armed_indices = set(int(x) for x in intent.get("armedIndices", []))
            levels = intent.get("levels", {}) or {}
            bpm = intent.get("bpm")

            with self.lock:
                _, tracks = self._build_buses_and_tracks()
                by_name = {t["raw_name"]: t["index"] for t in tracks}
                target_set = {by_name[nm] for nm in armed_names if nm in by_name}
                if not target_set and armed_indices:
                    valid = {t["index"] for t in tracks}
                    target_set = {i for i in armed_indices if i in valid}

                for idx in target_set:
                    self.send_osc("/live/track/set/arm", idx, 1)
                    self.raw_tracks[idx]["arm"] = True
                    if self.raw_tracks[idx]["mute"]:
                        self.send_osc("/live/track/set/mute", idx, 0)
                        self.raw_tracks[idx]["mute"] = False
                for t in tracks:
                    if t["index"] not in target_set and t["arm"]:
                        self.send_osc("/live/track/set/arm", t["index"], 0)
                        self.raw_tracks[t["index"]]["arm"] = False

                for raw_nm, lv in levels.items():
                    idx = by_name.get(raw_nm)
                    if idx is None or not isinstance(lv, dict):
                        continue
                    if "volume" in lv:
                        v = max(0.0, min(1.0, float(lv["volume"])))
                        self.send_osc("/live/track/set/volume", idx, v)
                        self.raw_tracks[idx]["volume"] = round(v, 4)
                    if "send_a" in lv and self.send_slots_ok.get(0, True):
                        v = max(0.0, min(1.0, float(lv["send_a"])))
                        self.send_osc("/live/track/set/send", idx, 0, v)
                        self.raw_tracks[idx]["send_a"] = round(v, 4)
                    if "send_b" in lv and self.send_slots_ok.get(1, True):
                        v = max(0.0, min(1.0, float(lv["send_b"])))
                        self.send_osc("/live/track/set/send", idx, 1, v)
                        self.raw_tracks[idx]["send_b"] = round(v, 4)

                if bpm is not None:
                    b = max(40.0, min(260.0, float(bpm)))
                    self.send_osc("/live/song/set/tempo", b)
                    self.tempo = round(b, 1)

                obs.log("snapshot-recalled", label=intent.get("label", ""), armed=sorted(target_set), bpm=bpm)

            self._schedule_broadcast(immediate=True)
            return self.get_snapshot()

        if kind == "configure":
            with self.lock:
                if "ui" in intent and isinstance(intent["ui"], dict):
                    self.data["ui"].update(intent["ui"])
                for key in ("trackMeta", "busMeta"):
                    if key in intent and isinstance(intent[key], dict):
                        for k, v in intent[key].items():
                            if v is None:
                                self.data[key].pop(k, None)
                            else:
                                self.data[key][k] = v
                for key in ("combos", "songs"):
                    if key in intent and isinstance(intent[key], list):
                        self.data[key] = intent[key]
                self._save_data()
            obs.log("config-updated", keys=list(intent.keys()))
            self._schedule_broadcast(immediate=True)
            return self.get_snapshot()

        raise ValueError(f"Unknown intent type: {kind}")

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
            "status": "healthy" if self.connected else "degraded",
            "host": socket.gethostname(),
            "platform": platform.system(),
            "frozen_exe": IS_FROZEN,
            "http_port": HTTP_PORT,
            "firewall_ok": check_firewall_ok(HTTP_PORT),
            "osc_install": self.osc_install,
            "osc_connected": self.connected,
            "last_osc_rx_ms": age_ms,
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
    "name": "StageRig",
    "short_name": "StageRig",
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


class StageHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _is_local_pc(self) -> bool:
        return self.client_address[0] in ("127.0.0.1", "::1")

    def _send_bytes(self, data: bytes, content_type: str, code: int = 200, cache: str = "no-store"):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, obj, code: int = 200):
        self._send_bytes(json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", code)

    def _read_json(self):
        n = int(self.headers.get("Content-Length", "0"))
        if n <= 0:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def do_GET(self):
        obs.inc("http_req")
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            with open(UI_PATH, "rb") as f:
                self._send_bytes(f.read(), "text/html; charset=utf-8")
            return
        if path == "/connect":
            with open(CONNECT_PATH, "rb") as f:
                self._send_bytes(f.read(), "text/html; charset=utf-8")
            return
        if path == "/api/network":
            eps = discover_endpoints(HTTP_PORT)
            bt_pan = get_bluetooth_pan_status(eps)
            self._send_json({
                "hostname": socket.gethostname(),
                "mdns_url": f"http://{socket.gethostname().lower()}.local:{HTTP_PORT}",
                "usb_adb_url": f"http://127.0.0.1:{HTTP_PORT}",
                "port": HTTP_PORT,
                "bluetooth_pan": bt_pan,
                "endpoints": eps,
            })
            return
        if path == "/api/qr.svg":
            qs = urllib.parse.parse_qs(parsed.query)
            text = qs.get("text", [f"http://127.0.0.1:{HTTP_PORT}"])[0][:130]
            self._send_bytes(qr_svg(text).encode("utf-8"), "image/svg+xml; charset=utf-8")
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
        if path == "/manifest.json":
            self._send_bytes(MANIFEST_JSON, "application/manifest+json")
            return
        if path == "/icon.svg":
            self._send_bytes(ICON_SVG, "image/svg+xml")
            return
        if path == "/api/health":
            self._send_json(rig.health())
            return
        if path == "/api/state":
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get("sync", ["0"])[0] == "1":
                rig.request_full_sync("api-state-sync", reset_sig=True)
                time.sleep(0.32)
            self._send_json(rig.get_snapshot())
            return
        if path == "/api/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            q = queue.Queue(maxsize=24)
            with rig.sse_lock:
                rig.sse_clients.add(q)
            try:
                init_msg = f"event: state\ndata: {json.dumps(rig.get_snapshot(), ensure_ascii=False)}\n\n"
                self.wfile.write(init_msg.encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        msg = q.get(timeout=12.0)
                        self.wfile.write(msg.encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                with rig.sse_lock:
                    rig.sse_clients.discard(q)
            return

        self._send_json({"error": "not found"}, 404)

    def do_POST(self):
        obs.inc("http_req")
        path = urllib.parse.urlparse(self.path).path
        try:
            body = self._read_json()
        except Exception as e:
            self._send_json({"ok": False, "error": f"invalid json: {e}"}, 400)
            return

        if path == "/api/perform":
            try:
                self._send_json(rig.perform(body))
            except Exception as e:
                obs.record_error("perform", e, intent=body)
                self._send_json({"ok": False, "error": str(e)}, 400)
            return

        if path.startswith("/api/local/"):
            if not self._is_local_pc():
                self._send_json({"ok": False, "error": "local PC only"}, 403)
                return
            action = path[len("/api/local/"):]
            if action == "bt-pan":
                if platform.system().lower() == "windows":
                    subprocess.Popen(["control.exe", "printers"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self._send_json({"ok": True})
                return
            if action == "bt-settings":
                if platform.system().lower() == "windows":
                    os.startfile("ms-settings:bluetooth")
                self._send_json({"ok": True})
                return
            if action == "hotspot-settings":
                if platform.system().lower() == "windows":
                    os.startfile("ms-settings:network-mobilehotspot")
                self._send_json({"ok": True})
                return
            if action == "firewall":
                ok = ensure_firewall_rule_elevated(HTTP_PORT, wait=True)
                self._send_json({"ok": ok, "firewall_ok": ok})
                return
            if action == "install-osc":
                res = ensure_ableton_osc_installed(force=True)
                rig.osc_install = res
                self._send_json(res)
                return
            if action == "shutdown":
                self._send_json({"ok": True})
                threading.Timer(0.2, lambda: os._exit(0)).start()
                return

        self._send_json({"error": "not found"}, 404)


def run_server(port: int = HTTP_PORT) -> None:
    global HTTP_PORT, rig, http_srv
    HTTP_PORT = port
    rig = RigController()
    try:
        http_srv = StageHTTPServer((HOST, HTTP_PORT), Handler)
    except OSError as e:
        obs.record_error("http-bind", e, port=HTTP_PORT)
        raise SystemExit(f"HTTP port {HTTP_PORT} is already in use: {e}")
    obs.log("server-started", host=HOST, port=HTTP_PORT, frozen=IS_FROZEN, osc_send=OSC_SEND_PORT, osc_recv=OSC_RECV_PORT)
    http_srv.serve_forever()


def main():
    parser = argparse.ArgumentParser(description="StageRig universal Ableton Live controller server")
    parser.add_argument("--port", type=int, default=HTTP_PORT)
    args = parser.parse_args()
    run_server(args.port)


if __name__ == "__main__":
    main()