"""An installed Third Hand brings itself up to date on Windows, from a stand-in for GitHub on this PC.

Run it after scripts/build-exe.ps1, on a PC without a Third Hand of your own: it installs, updates and uninstalls the
real thing. The older copy is built from the same source with three changes: its version, the stand-in's address, and
five seconds of quiet instead of five minutes. What it updates to is dist/ThirdHand-Setup.exe as people get it.

With --released it also starts from the Setup that people have now, exactly as GitHub sends it: once with the new Setup
run by hand while the old version is open, and once with the old version updating itself.
"""

import argparse
import contextlib
import hashlib
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
APP = Path(os.environ.get("LOCALAPPDATA", ""), "Programs", "Third Hand")
STATE, LOG, WAITING = (APP / "runtime" / name for name in ("new-version.json", "update.log", "update"))
STAND_IN = "http://127.0.0.1:8790/"
BASE = "http://127.0.0.1:8765/api/"
LIVE = ("127.0.0.1", 11001)
SILENT = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]


class GitHub(http.server.BaseHTTPRequestHandler):
    release, sends, seen = {}, b"", []

    def do_GET(self):
        self.seen.append(self.path)
        print("  asked for", self.path, flush=True)
        body = json.dumps([self.release]).encode() if "releases" in self.path else self.sends
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        with contextlib.suppress(OSError):  # Third Hand stops a download when something plays.
            self.wfile.write(body)

    def log_message(self, *args):
        pass


class Live(threading.Thread):
    """Says what the bridge in Live says, again and again. None: Live is closed."""

    def __init__(self):
        super().__init__(daemon=True)
        self.playing = self.take = None
        self.start()

    def run(self):
        out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        while True:
            if self.playing is not None:
                out.sendto(osc("/live/song/get/is_playing", self.playing), LIVE)
            if self.take:
                out.sendto(osc("/stagerig/stat_take", 1, 7, self.take, 0.0, 8.0, 0.0, ""), LIVE)
            time.sleep(0.2)


def osc(address, *args):
    def text(value):
        return value.encode() + b"\0" * (4 - len(value) % 4)

    kinds = {int: ("i", ">i"), float: ("f", ">f")}
    return text(address) + text("," + "".join("s" if type(a) is str else kinds[type(a)][0] for a in args)) + b"".join(
        text(a) if type(a) is str else struct.pack(kinds[type(a)][1], a) for a in args)


def offer(tag, setup, sent=None):
    """GitHub has this release from now on. sent: what comes when somebody downloads it."""
    GitHub.release = {"tag_name": tag, "draft": False, "prerelease": "-beta." in tag, "assets": [
        {"name": "ThirdHand-Setup.exe", "state": "uploaded", "size": len(setup),
         "digest": "sha256:" + hashlib.sha256(setup).hexdigest()}]}
    GitHub.sends = sent or setup
    GitHub.seen.clear()


def ask(path, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(BASE + path, data, {"Content-Type": "application/json"})
    try:
        try:
            answer = urllib.request.urlopen(request, timeout=20)
        except urllib.error.HTTPError as refusal:
            answer = refusal  # It says why.
        with answer:
            return json.load(answer)
    except (OSError, ValueError):
        return {}


def release():
    return ask("health").get("release")


def state():
    return (ask("network").get("versions") or {}).get("state")


def wait(what, value, seconds):
    until, now = time.monotonic() + seconds, None
    while time.monotonic() < until:
        now = what()
        if now == value:
            return
        time.sleep(0.5)
    raise AssertionError(f"Expected {what.__name__} to become {value!r} within {seconds} s. It is {now!r}.")


def stays(seconds, **expected):
    """Nothing changes for a while: the old version answers, and Setup was not started."""
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        found = dict(release=release(), state=state(), setup_ran=LOG.exists(), requests=len(GitHub.seen))
        assert found == dict(found, **expected), f"Expected {expected}, found {found}"
        time.sleep(1)


def install(setup):
    code = subprocess.run([str(setup), *SILENT], timeout=300).returncode
    assert code == 0, f"{setup} returned {code}"


def start(asked=0):
    """Third Hand as it is a day after its window was first open, without a memory of earlier updates."""
    LOG.unlink(missing_ok=True)
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps({"on": True, "asked": asked, "latest": None, "tried": None}))
    process = subprocess.Popen([str(APP / "ThirdHand.exe"), "--background", "--no-uac"])
    wait(lambda: bool(release()), True, 60)
    return process


def end(process, **body):
    ask("local/shutdown", body)
    process.wait(30)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def older_setup(folder, iscc):
    copy = folder / "older"
    shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns(".git", "dist", "_build", "tools", "runtime", "addon-cache"))
    for name, old, new in (
            ("server.py", r"^RELEASE = .*$", 'RELEASE = VERSION + " beta 0"'),
            ("new_version.py", r"^API = .*$", f'API = "{STAND_IN}"'),
            ("new_version.py", r"^CALM = .*$", "CALM = 5"),
            ("self_update.py", r"^FILES = .*$", f'FILES = "{STAND_IN}"')):
        text, count = re.subn(old, new, (copy / name).read_text(encoding="utf-8"), flags=re.M)
        assert count == 1, f"{old} is {count} times in {name}"
        (copy / name).write_text(text, encoding="utf-8")
    subprocess.run([sys.executable, "-m", "venv", str(copy / "tools" / "build-env")], check=True)
    subprocess.run(["powershell", "-ExecutionPolicy", "Bypass", "-File", str(copy / "scripts" / "build-exe.ps1"),
                    "-Iscc", iscc], check=True)
    return copy / "dist" / "ThirdHand-Setup.exe"


def other_setup(folder, iscc, name, exe):
    """A Setup that calls itself name and brings this program."""
    copy = folder / name.replace(" ", "-")
    for part in ("dist", "scripts"):
        (copy / part).mkdir(parents=True)
    for file in ("scripts/ThirdHand.iss", "stagerig.ico", "LICENSE", "THIRD-PARTY-NOTICES.txt"):
        shutil.copy(ROOT / file, copy / file)
    shutil.copy(exe, copy / "dist" / "ThirdHand.exe")
    subprocess.run([iscc, "/Qp", "/DAppVersion=" + name.split()[0], "/DAppRelease=" + name,
                    str(copy / "scripts" / "ThirdHand.iss")], check=True)
    return (copy / "dist" / "ThirdHand-Setup.exe").read_bytes()


def check(older, newer, broken, new):
    old = new.split()[0] + " beta 0"
    tag = "v" + new.replace(" beta ", "-beta.")
    live = Live()

    print("A changed download is refused, and the old copy goes on", flush=True)
    offer(tag, newer, newer[:-1] + bytes([newer[-1] ^ 1]))
    install(older)
    process = start()
    assert release() == old
    ask("perform", {"type": "configure", "songs": [{"name": "Kept"}]})
    keys = digest(APP / "runtime" / "pairing.json")
    wait(state, "refused", 150)  # The request above counts as a phone in use for a minute.
    stays(10, release=old, state="refused", setup_ran=False, requests=2)
    assert not list(WAITING.iterdir()), "The changed download is still there."

    print("A version that doesn't start here is not installed", flush=True)
    end(process)
    offer(tag, broken)
    process = start()
    wait(state, "failed", 120)
    assert release() == old and process.poll() is None, "The old copy was stopped for a version that doesn't start."
    assert "does not start on this PC" in LOG.read_text(encoding="utf-8", errors="replace")

    print("Nothing happens while Live plays, and nothing is installed while Live is open", flush=True)
    end(process)
    offer(tag, newer)
    live.playing = 1
    time.sleep(1)
    process = start()
    stays(12, release=old, state="", setup_ran=False, requests=0)
    live.playing = 0
    wait(state, "ready", 60)
    stays(12, release=old, state="ready", setup_ran=False)
    assert "Close Ableton Live" in ask("local/versions-now", {})["error"]["message"]
    live.take = "review"
    time.sleep(1)
    assert "busy" in ask("local/versions-now", {})["error"]["message"]
    stays(12, release=old, state="ready", setup_ran=False)

    print("With Live closed it updates itself and comes back", flush=True)
    links = [Path.home() / "Desktop" / "Third Hand.lnk"]
    for link in links:
        link.unlink(missing_ok=True)
    live.playing = live.take = None
    wait(release, new, 120)
    process.wait(30)
    assert state() == "updated"
    assert "Kept" in (APP / "rig_data.json").read_text(encoding="utf-8"), "The rig is gone."
    assert digest(APP / "runtime" / "pairing.json") == keys, "The phones have to pair again."
    assert not any(link.exists() for link in links), "A deleted shortcut is back."
    ask("local/shutdown", {})
    wait(release, None, 30)

    print("After Quit it updates itself and stays closed", flush=True)
    time.sleep(3)
    install(older)
    live.playing = 0  # Otherwise five seconds of quiet are over before Quit.
    process = start()
    wait(state, "ready", 60)
    end(process, window=True)
    wait(lambda: LOG.exists() and "Log closed." in LOG.read_text(encoding="utf-8", errors="replace"), True, 120)
    stays(5, release=None)
    live.playing = None
    process = start()
    assert release() == new
    end(process)
    assert "Kept" in (APP / "rig_data.json").read_text(encoding="utf-8"), "The rig is gone."
    print("Updating passed.")


def uninstall():
    ask("local/shutdown", {})
    if (APP / "unins000.exe").exists():
        subprocess.run([str(APP / "unins000.exe"), *SILENT], timeout=120)
        wait((APP / "ThirdHand.exe").exists, False, 60)


def work():
    """What somebody made with the older version, and would miss."""
    return {"rig": [song["name"] for song in ask("state").get("songs") or []],
            "lists": sorted(one["name"] for one in ask("songs").get("sets") or []),
            "phones": digest(APP / "runtime" / "pairing.json")}


def check_released(released, folder, iscc, new):
    """From the version that people have now, with everything they made in it."""
    print("The new Setup is run by hand over the released version while that is open", flush=True)
    uninstall()
    install(released)
    process = start(time.time())  # The real one asks GitHub itself, and not today.
    was = release()
    assert was and was != new, f"The released version is {was!r}."
    ask("perform", {"type": "configure", "songs": [{"name": "FromBefore"}]})
    ask("songs", {"do": "set", "op": "new", "name": "Saturday"})
    wait(lambda: "Saturday" in work()["lists"] and work()["rig"] == ["FromBefore"], True, 20)
    kept = work()
    script = Path(ask("health")["osc_install"]["path"])
    assert (script / "stagerig_bridge.py").is_file(), "The released version did not install its script for Live."

    def new_script():
        ours = [path for path in ROOT.glob("stagerig_*.py") if path.name != "stagerig_app.py"]
        return all((script / path.name).is_file() and digest(script / path.name) == digest(path) for path in ours)

    assert not new_script(), "Both versions have the same script for Live, so this check proves nothing."
    install(ROOT / "dist" / "ThirdHand-Setup.exe")
    process.wait(30)
    process = start(time.time())
    assert release() == new, f"After Setup the version is {release()!r}."
    wait(work, kept, 30)
    assert new_script(), "Live still has the script of the older version."
    end(process)
    print(f"  {was} became {new} and kept {kept['rig']} and {kept['lists']}", flush=True)

    print("The released version updates itself", flush=True)
    uninstall()
    install(released)
    # Only a final version is for everyone. This is the same program in a Setup that calls itself one.
    number = new.split()[0]
    final = other_setup(folder, iscc, number, ROOT / "dist" / "ThirdHand.exe")
    process = start(time.time())
    assert release() == was
    end(process)
    WAITING.mkdir(parents=True, exist_ok=True)
    (WAITING / "ThirdHand-Setup.exe").write_bytes(final)
    STATE.write_text(json.dumps({"on": True, "asked": time.time(), "tried": None, "latest": {
        "tag": "v" + number, "size": len(final), "sha": hashlib.sha256(final).hexdigest()}}))
    process = subprocess.Popen([str(APP / "ThirdHand.exe"), "--background", "--no-uac"])
    wait(state, "ready", 180)
    wait(lambda: dict(work(), phones=""), dict(kept, phones=""), 30)  # Uninstalling only takes the phones' keys.
    kept = work()
    wait(lambda: ask("local/versions-now", {}).get("ok"), True, 120)
    wait(release, new, 180)
    process.wait(30)
    wait(work, kept, 30)
    assert new_script(), "Live still has the script of the older version."
    print("Updating from the released version passed.")


def tell(path, lines):
    print(f"--- {path}")
    if path.is_file():
        print("\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iscc", required=True, help="ISCC.exe of Inno Setup 7")
    parser.add_argument("--older", type=Path, help="An older Setup that was built for this check before")
    parser.add_argument("--released", type=Path, help="The Setup that people have now, from the releases on GitHub")
    args = parser.parse_args()
    if sys.platform != "win32" or (APP / "ThirdHand.exe").exists():
        raise SystemExit("Run this on Windows without an installed Third Hand.")
    source = (ROOT / "server.py").read_text(encoding="utf-8")
    new = re.search('^VERSION = "(.*)"', source, re.M)[1] + (re.search('^RELEASE = VERSION \\+ "(.*)"', source, re.M) or ("", ""))[1]
    server = http.server.ThreadingHTTPServer(("127.0.0.1", int(STAND_IN.split(":")[2][:-1])), GitHub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        folder = Path(folder).resolve()
        older = args.older or older_setup(folder, args.iscc)
        try:
            newer = (ROOT / "dist" / "ThirdHand-Setup.exe").read_bytes()
            taskkill = Path(os.environ["SystemRoot"], "System32", "taskkill.exe")  # It does not start as Third Hand.
            check(older, newer, other_setup(folder, args.iscc, new, taskkill), new)
            if args.released:
                check_released(args.released, folder, args.iscc, new)
        except BaseException:
            print("--- Answers:", release(), state(), "--- Requests:", GitHub.seen)
            tell(STATE, 5)
            tell(LOG, 60)
            tell(APP / "runtime" / "events.jsonl", 40)
            raise
        finally:
            uninstall()


if __name__ == "__main__":
    main()
