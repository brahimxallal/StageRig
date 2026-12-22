import argparse
import os
import platform
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser

import server


def is_server_running(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=0.8) as r:
            return r.status == 200
    except Exception:
        return False


def open_desktop_window(url: str) -> None:
    if platform.system().lower() == "windows":
        candidates = [
            os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
            os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
            os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        ]
        for exe in candidates:
            if os.path.isfile(exe):
                try:
                    subprocess.Popen(
                        [exe, f"--app={url}", "--window-size=980,760"],
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    return
                except OSError:
                    pass
    webbrowser.open(url)


def main():
    p = argparse.ArgumentParser(description="StageRig Portable Executable")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--background", action="store_true", help="Run silently without opening the pairing window")
    p.add_argument("--no-uac", action="store_true", help="Skip automatic first-run firewall UAC prompt")
    args = p.parse_args()

    url = f"http://127.0.0.1:{args.port}/connect"

    # 1. Always verify offline AbletonOSC is installed into User Library
    server.ensure_ableton_osc_installed(force=False)

    # 2. If StageRig is already running on this port, just open the desktop window and exit cleanly
    if is_server_running(args.port):
        if not args.background:
            open_desktop_window(url)
        return

    # 3. On interactive double-click, auto-setup Windows Firewall once if missing
    if not args.background and not args.no_uac and not server.check_firewall_ok(args.port):
        server.ensure_firewall_rule_elevated(args.port, wait=True)

    # 4. Launch server in background thread if interactive, or foreground if background daemon
    if not args.background:
        def _open_when_ready():
            for _ in range(30):
                if is_server_running(args.port):
                    open_desktop_window(url)
                    return
                time.sleep(0.15)
        threading.Thread(target=_open_when_ready, daemon=True).start()

    server.run_server(args.port)


if __name__ == "__main__":
    main()