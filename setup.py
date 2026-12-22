import argparse
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

ABLETONOSC_ZIP = "https://github.com/ideoforms/AbletonOSC/archive/refs/heads/master.zip"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def find_remote_scripts_dirs() -> list:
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
        candidates.append(os.path.join(home, "Ableton", "User Library", "Remote Scripts"))

    seen = []
    for c in candidates:
        nc = os.path.normpath(c)
        if nc not in seen:
            seen.append(nc)
    return seen


def install_ableton_osc(force: bool = False) -> str:
    dirs = find_remote_scripts_dirs()
    target_parent = next((d for d in dirs if os.path.isdir(os.path.dirname(d))), dirs[0])
    os.makedirs(target_parent, exist_ok=True)
    dest = os.path.join(target_parent, "AbletonOSC")
    if os.path.isfile(os.path.join(dest, "__init__.py")) and not force:
        return f"Already installed: {dest}"

    with tempfile.TemporaryDirectory() as tmp:
        zpath = os.path.join(tmp, "AbletonOSC.zip")
        urllib.request.urlretrieve(ABLETONOSC_ZIP, zpath)
        with zipfile.ZipFile(zpath, "r") as zf:
            zf.extractall(tmp)
        inner = next(
            os.path.join(tmp, d) for d in os.listdir(tmp)
            if os.path.isdir(os.path.join(tmp, d)) and d.lower().startswith("abletonosc")
        )
        if os.path.isdir(dest):
            shutil.rmtree(dest)
        shutil.move(inner, dest)
    return f"Installed AbletonOSC -> {dest}"


def _probe_http_health(port: int):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1.5) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def _is_tcp_listening(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.4)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def _is_udp_in_use(port: int) -> bool:
    for bind_ip in ("0.0.0.0", "127.0.0.1"):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            s.bind((bind_ip, port))
        except OSError:
            return True
        finally:
            s.close()
    return False


def _windows_firewall_status(port: int) -> str:
    if platform.system().lower() != "windows":
        return "N/A (non-Windows)"
    try:
        r = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule", "name=StageRig-HTTP-8765"],
            capture_output=True,
            timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if r.returncode == 0:
            return f"OK (StageRig-HTTP-8765 allows inbound TCP {port} on Private/Domain/Public)"
        return "MISSING"
    except Exception as e:
        return f"CHECK_FAILED ({type(e).__name__})"


def run_doctor(port: int = 8765):
    print(f"OS        : {platform.system()} {platform.release()} | Python {sys.version.split()[0]}")
    print(f"Host      : {socket.gethostname()}")
    rs_dirs = find_remote_scripts_dirs()
    osc_found = [os.path.join(d, "AbletonOSC") for d in rs_dirs if os.path.isfile(os.path.join(d, "AbletonOSC", "__init__.py"))]
    print(f"OSC Script: {osc_found[0] if osc_found else 'NOT INSTALLED (run: python setup.py --install)'}")

    health = _probe_http_health(port)
    if health:
        print(f"TCP {port:<5} : RUNNING (StageRig {health.get('status')}, {health.get('buses')} buses, {health.get('tracks')} tracks, {health.get('sse_clients')} phone(s))")
    elif _is_tcp_listening(port):
        print(f"TCP {port:<5} : IN-USE BY ANOTHER APP (start with: python server.py --port 8766)")
    else:
        print(f"TCP {port:<5} : STOPPED (run: python server.py)")

    osc_live = bool(health and health.get("osc_connected"))
    udp_11000 = _is_udp_in_use(11000)
    udp_11001 = _is_udp_in_use(11001)
    print(f"UDP 11000 : {'ACTIVE (AbletonOSC responding)' if osc_live else ('IN-USE (Ableton Live listening)' if udp_11000 else 'FREE (open Live & select AbletonOSC)')}")
    print(f"UDP 11001 : {'ACTIVE (StageRig OSC listener)' if udp_11001 else 'FREE'}")

    fw = _windows_firewall_status(port)
    if fw == "MISSING":
        print(f"Firewall  : MISSING RULE FOR TCP {port} -> Hotspot/Bluetooth PAN phones may be blocked! Run C:\\StageRig\\Allow-Firewall.ps1.")
    else:
        print(f"Firewall  : {fw}")


def main():
    p = argparse.ArgumentParser(description="StageRig universal cross-platform installer & doctor")
    p.add_argument("--install", action="store_true", help="Install AbletonOSC into Ableton User Library")
    p.add_argument("--force", action="store_true", help="Reinstall AbletonOSC even if present")
    p.add_argument("--doctor", action="store_true", help="Run cross-platform health checks")
    p.add_argument("--port", type=int, default=8765)
    args = p.parse_args()

    if args.install:
        print(install_ableton_osc(force=args.force))
    if args.doctor or not args.install:
        run_doctor(port=args.port)


if __name__ == "__main__":
    main()