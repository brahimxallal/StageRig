"""Find the Live User Library and install a bundled script without losing edits."""

import ctypes
import hashlib
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

_INSTALL_LOCK = threading.Lock()
_MARKER = ".stagerig-managed"
# Python files shipped inside the v1.0.0 portable Windows release.
_V1_FINGERPRINT = "966ef65e859a819539ccc46ee2ea26b3321196721e8016a1590834ee94a04f5b"


_LIVE_OPEN = "Close Ableton Live to finish the update of AbletonOSC. Then open it again."
_BLOCKED = ("Windows is blocking the AbletonOSC folder. Close Ableton Live and any window showing that folder, then click "
            "Check again. If this stays, allow ThirdHand.exe in Windows Security under Controlled folder access.")


def live_running():
    """Look for Ableton Live among Windows processes, without starting another program."""
    if sys.platform != "win32":
        return False
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    for walk in (kernel.Process32FirstW, kernel.Process32NextW):
        walk.argtypes = (wintypes.HANDLE, ctypes.POINTER(Entry))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot in (None, wintypes.HANDLE(-1).value):
        return False
    try:
        entry = Entry(dwSize=ctypes.sizeof(Entry))
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            if re.match(r"ableton live\b.*\.exe$", entry.szExeFile, re.I):
                return True
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    return False


def _rename(source, target):
    """Move a folder in one step. Antivirus and sync tools can hold it for a moment on Windows."""
    for delay in (0.1, 0.2, 0.4, 0.8, None):
        try:
            source.rename(target)
            return
        except PermissionError:
            if delay is None:
                raise
            time.sleep(delay)


def _documents(home):
    if os.name == "nt":
        buf = ctypes.create_unicode_buffer(32768)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0:
            return Path(buf.value)
    return home / "Documents"


def _configured_path(cfg):
    """The User Library as Live 11 and 12 write it into Library.cfg: the folder it lies in, and its name.

    Ableton doesn't describe this file. Other tools read it the same way, for example user-library-path.ts of
    https://github.com/adamjmurray/producer-pal"""
    try:
        if cfg.stat().st_size > 8_000_000:
            return None
        for project in ET.parse(cfg).iterfind(".//UserLibrary/LibraryProject"):
            folder, name = (project.find(tag) for tag in ("ProjectPath", "ProjectName"))
            folder = Path(folder.get("Value", "") if folder is not None else "")
            name = name.get("Value", "") if name is not None else ""
            if folder.is_absolute() and name and name == Path(name).name:
                return folder / name
    except (ET.ParseError, OSError, ValueError):
        pass
    return None


def live_program():
    if sys.platform != "win32":
        return None
    candidates = []
    for key in ("PROGRAMDATA", "ProgramFiles"):
        if not os.environ.get(key):
            continue
        root = Path(os.environ[key]) / "Ableton"
        for program in root.glob("Live */Program/Ableton Live *.exe"):
            match = re.fullmatch(r"Ableton Live (\d+)(?:\.\d+)*(?: (?:Lite|Intro|Standard|Suite|Trial))?( Beta)?", program.stem)
            if match and program.is_file() and not program.is_symlink():
                candidates.append((not match[2], int(match[1]), program))
    return max(candidates)[-1] if candidates else None


def discover():
    home = Path.home()
    if sys.platform == "darwin":
        base = home / "Library" / "Preferences" / "Ableton"
        defaults = [home / "Music"]
    else:
        base = Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming") / "Ableton"
        defaults = [_documents(home)]
        if sys.platform == "win32" and os.environ.get("OneDrive"):
            defaults.append(Path(os.environ["OneDrive"]) / "Documents")
        defaults.append(home / "Documents")
        if sys.platform != "win32":
            defaults.append(home)

    configs = []
    for folder in base.glob("Live *"):
        if not re.fullmatch(r"Live \d+(?:\.\d+)*(?:[ab]\d+| Beta)?", folder.name):
            continue
        version = tuple(map(int, re.findall(r"\d+", folder.name)))
        for cfg in (folder / "Preferences" / "Library.cfg", folder / "Library.cfg"):
            if cfg.is_file():
                try:
                    configs.append((cfg.stat().st_mtime_ns, version, folder.name, cfg))
                except OSError:
                    continue
    configs.sort(reverse=True)
    paths = list(dict.fromkeys(p for *_, cfg in configs if (p := _configured_path(cfg))))
    fallback = [p / "Ableton" / "User Library" for p in defaults]
    fallback.sort(key=lambda p: not p.is_dir())
    candidates = list(dict.fromkeys(paths + fallback))
    program = live_program()
    return {
        "version": configs[0][2] if configs else program.stem if program else "",
        "configured": bool(paths),
        "directories": [str(p / "Remote Scripts") for p in candidates],
        "others": [str(p / "Remote Scripts") for p in paths[1:]],
    }


def _fingerprint(folder):
    digest = hashlib.sha256()
    for path in sorted(folder.rglob("*.py")):
        if path.is_symlink() or path.stat().st_size > 4_000_000:
            return ""
        digest.update(path.relative_to(folder).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _failed(exc):
    if isinstance(exc, PermissionError):
        return {"ok": False, "status": "blocked", "error": _BLOCKED, "detail": str(exc)}
    return {"ok": False, "status": "io_error", "detail": str(exc),
            "error": "AbletonOSC could not be installed. Check free disk space and your User Library folder."}


def install(bundle, force=False):
    """Replace only an untouched distribution, or a user-confirmed custom copy.

    The answer is about the Live that was used last. "others" says how it went for each Live with a User Library of its own."""
    bundle, others = Path(bundle), []
    with _INSTALL_LOCK:
        try:
            info = discover()
            result = _install(bundle, force, info, Path(info["directories"][0]))
        except OSError as exc:
            return _failed(exc)
        for place in info["others"]:
            try:
                others.append(_install(bundle, False, info, Path(place))["status"])
            except OSError as exc:
                others.append(_failed(exc)["status"])
    return dict(result, others=others)


def _install(bundle, force, info, parent):
    dest = parent / "AbletonOSC"
    result = dict(path=str(dest), live=info["version"], configured=info["configured"])
    available = (bundle / "__init__.py").is_file()
    installed = (dest / "__init__.py").is_file()
    if info["configured"] and not parent.parent.is_dir():
        return dict(result, ok=False, status="library_offline")
    if not available:
        return dict(result, ok=installed, status="already_installed" if installed else "bundle_missing")

    fingerprint = _fingerprint(bundle)
    if not fingerprint:
        return dict(result, ok=False, status="bundle_invalid")
    result["fingerprint"] = fingerprint  # The script in Live says the same, or it is another one.
    if dest.exists():
        if dest.is_symlink() or getattr(dest, "is_junction", lambda: False)() or not dest.is_dir():
            return dict(result, ok=installed, status="linked_script")
        current = _fingerprint(dest)
        if current == fingerprint:
            return dict(result, ok=True, status="already_installed")
        if not force:
            marker = dest / _MARKER
            managed = (current and marker.is_file() and marker.stat().st_size == 64
                       and marker.read_bytes() == current.encode())
            if not managed and current != _V1_FINGERPRINT:
                return dict(result, ok=installed, status="custom_script")

        # AbletonOSC keeps its log open inside this folder while Live runs, so Windows can't move it.
        if live_running():
            return dict(result, ok=False, status="live_running", error=_LIVE_OPEN)

    parent.mkdir(parents=True, exist_ok=True)
    backup = None
    with tempfile.TemporaryDirectory(dir=parent, prefix=".stagerig-") as tmp:
        staged = Path(tmp) / "AbletonOSC"
        shutil.copytree(bundle, staged, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        if _fingerprint(staged) != fingerprint:
            return dict(result, ok=False, status="bundle_invalid")
        (staged / _MARKER).write_bytes(fingerprint.encode())
        if dest.exists():
            backups = parent.parent / "Third Hand Backups"
            backups.mkdir(exist_ok=True)
            backup = backups / ("AbletonOSC-" + uuid.uuid4().hex[:12])
            # A rename is all or nothing, so a refused update leaves the installed script complete.
            _rename(dest, backup)
            result["backup"] = str(backup)
        try:
            _rename(staged, dest)
        except OSError:
            if backup:
                _rename(backup, dest)
            raise
    return dict(result, ok=True, status="updated" if backup else "installed_offline")
