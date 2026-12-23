"""Gets the Setup of a newer Third Hand, checks it and runs it. new_version.py decides what and when.

GitHub is the proof: its release interface names the version, the size and the SHA-256 of the file, over HTTPS with the
usual certificate check. Whoever controls the project's GitHub account can therefore also publish an update.
"""

import contextlib
import ctypes
import os
import subprocess
import sys
import time
import urllib.request

from library import file_hash

SETUP = "ThirdHand-Setup.exe"
FILES = "https://github.com/brahimxallal/Third-Hand/releases/download/"
STORE = "https://release-assets.githubusercontent.com/"  # Where GitHub sends every download of a release.
PACE = 1024 * 1024  # Bytes a second, so that phones on the same hotspot keep their share.
PATIENCE = 10  # Seconds without a byte.
LONGEST = 30 * 60  # Seconds for the whole file.


class Refused(ValueError):
    """GitHub sends something else than its release says. That is no matter of trying again in an hour."""


class Stopped(OSError):
    """Something started to play."""


class Within(urllib.request.HTTPRedirectHandler):
    def __init__(self, *places):
        self.places = places

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Any place that isn't named is an error."""
        return super().redirect_request(req, fp, code, msg, headers, newurl) if newurl.startswith(self.places) else None


def fetch(url, places, accept):
    """Every request names Third Hand, because GitHub refuses one without a name."""
    request = urllib.request.Request(url, headers={"User-Agent": "ThirdHand", "Accept": accept})
    return urllib.request.build_opener(Within(*places)).open(request, timeout=PATIENCE)


def tag_of(name):
    return "v" + name.replace(" beta ", "-beta.")


def download(release, path, go, clock=time.monotonic, sleep=time.sleep):
    """Write the Setup of this release to path. Stops as soon as go() says no."""
    until, left = clock() + LONGEST, release["size"]
    with fetch(FILES + release["tag"] + "/" + SETUP, (FILES, STORE), "application/octet-stream") as answer:
        if answer.headers.get("Content-Length") != str(left):
            raise Refused("Another size")
        with open(path, "wb") as out:
            while left:
                chunk = answer.read1(65536)
                if not go():
                    raise Stopped
                if not chunk or clock() > until:
                    raise OSError("The connection ended, or it took too long.")
                out.write(chunk)
                left -= len(chunk)
                sleep(len(chunk) / PACE)


def release_in(path):
    """The version that a Setup carries in its Windows properties, such as "2.0.1" or "2.1.0 beta 1"."""
    if sys.platform != "win32":
        return ""
    api, path = ctypes.WinDLL("version"), str(path)
    data = ctypes.create_string_buffer(api.GetFileVersionInfoSizeW(path, None) or 1)
    text, size = ctypes.c_wchar_p(), ctypes.c_uint()
    if not api.GetFileVersionInfoW(path, 0, len(data), data) or not api.VerQueryValueW(
            data, r"\StringFileInfo\000004b0\ProductVersion", ctypes.byref(text), ctypes.byref(size)):
        return ""
    return text.value.strip()


def trusted(path, release):
    """The one check before a downloaded file may run: is it the file that GitHub lists for this release?

    The version inside the file proves nothing about who made it. It catches a Setup that was uploaded to the wrong
    release, before it runs.
    """
    try:
        return (os.path.getsize(path) == release["size"] and file_hash(path) == release["sha"]
                and tag_of(release_in(path)) == release["tag"])
    except OSError:
        return False


@contextlib.contextmanager
def _own_libraries():
    """ThirdHand.exe tells Windows to look for DLLs among its unpacked files. A program it starts must not."""
    if sys.platform != "win32" or not hasattr(sys, "_MEIPASS"):
        yield
        return
    kernel = ctypes.WinDLL("kernel32")
    kernel.SetDllDirectoryW(None)
    try:
        yield
    finally:
        kernel.SetDllDirectoryW(sys._MEIPASS)


def run(setup, after, log):
    """Start Setup without a window. after is "reopen" or "quit". ThirdHand.iss says what it does with that."""
    with _own_libraries():
        return subprocess.Popen(
            [str(setup), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/UPDATE=" + after, "/LOG=" + str(log)],
            # Without the variable, the new ThirdHand.exe would take itself for a part of this one.
            env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"))


def stop(process):
    """End a Setup that hangs, with what it started."""
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, timeout=30,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        process.kill()
