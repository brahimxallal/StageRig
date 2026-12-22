"""Find the Live User Library and install a bundled script without losing edits."""

import ctypes
import hashlib
import os
import platform
import re
import shutil
import tempfile
import threading
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

_INSTALL_LOCK = threading.Lock()
_MARKER = ".stagerig-managed"
# Python files shipped inside the v1.0.0 portable Windows release.
_V1_FINGERPRINT = "966ef65e859a819539ccc46ee2ea26b3321196721e8016a1590834ee94a04f5b"


def _documents(home):
    if os.name == "nt":
        buf = ctypes.create_unicode_buffer(32768)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0:
            return Path(buf.value)
    return home / "Documents"


def _configured_path(cfg):
    try:
        if cfg.stat().st_size > 8_000_000:
            return
        root = ET.parse(cfg)
        for tag in ("UserLibrary/Path", "UserLibrary/LibraryPath", "UserLibraryPath", "UserLibrary", "UserLibrary//Path"):
            for node in root.findall(".//" + tag):
                path = Path(node.get("Value") or node.get("Path") or "").expanduser()
                if path.is_absolute() and path != Path(path.anchor):
                    return path
    except (ET.ParseError, OSError, RuntimeError, ValueError):
        pass


def live_program():
    if platform.system() != "Windows":
        return None
    candidates = []
    for key in ("PROGRAMDATA", "ProgramFiles"):
        if not os.environ.get(key):
            continue
        root = Path(os.environ[key]) / "Ableton"
        for program in root.glob("Live */Program/Ableton Live *.exe"):
            match = re.fullmatch(r"Ableton Live (\d+)(?:\.\d+)* (Lite|Intro|Standard|Suite)( Beta)?", program.stem)
            if match and program.is_file() and not program.is_symlink():
                candidates.append((not match[3], int(match[1]), program))
    return max(candidates)[-1] if candidates else None


def discover():
    home = Path.home()
    system = platform.system()
    if system == "Darwin":
        base = home / "Library" / "Preferences" / "Ableton"
        defaults = [home / "Music"]
    else:
        base = Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming") / "Ableton"
        defaults = [_documents(home)]
        if system == "Windows" and os.environ.get("OneDrive"):
            defaults.append(Path(os.environ["OneDrive"]) / "Documents")
        defaults.append(home / "Documents")
        if system != "Windows":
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
    paths = [p for *_, cfg in configs if (p := _configured_path(cfg))]
    fallback = [p / "Ableton" / "User Library" for p in defaults]
    fallback.sort(key=lambda p: not p.is_dir())
    candidates = list(dict.fromkeys(paths + fallback))
    program = live_program()
    return {
        "version": configs[0][2] if configs else program.stem if program else "",
        "configured": bool(paths),
        "directories": [str(p / "Remote Scripts") for p in candidates],
    }


def _fingerprint(folder):
    digest = hashlib.sha256()
    for path in sorted(folder.rglob("*.py")):
        if path.is_symlink() or path.stat().st_size > 4_000_000:
            return ""
        digest.update(path.relative_to(folder).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def install(bundle, force=False):
    """Replace only an untouched distribution, or a user-confirmed custom copy."""
    with _INSTALL_LOCK:
        try:
            return _install(Path(bundle), force)
        except OSError as exc:
            return {"ok": False, "status": "io_error", "error": str(exc)}


def _install(bundle, force):
    info = discover()
    parent = Path(info["directories"][0])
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

    parent.mkdir(parents=True, exist_ok=True)
    backup = None
    with tempfile.TemporaryDirectory(dir=parent, prefix=".stagerig-") as tmp:
        staged = Path(tmp) / "AbletonOSC"
        shutil.copytree(bundle, staged, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        if _fingerprint(staged) != fingerprint:
            return dict(result, ok=False, status="bundle_invalid")
        (staged / _MARKER).write_bytes(fingerprint.encode())
        if dest.exists():
            backups = parent.parent / "StageRig Backups"
            backups.mkdir(exist_ok=True)
            backup = backups / ("AbletonOSC-" + uuid.uuid4().hex[:12])
            dest.rename(backup)
            result["backup"] = str(backup)
        try:
            staged.rename(dest)
        except OSError:
            if backup:
                backup.rename(dest)
            raise
    return dict(result, ok=True, status="updated" if backup else "installed_offline")
