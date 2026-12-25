"""A setlist that travels on a USB drive: a plain folder with one manifest that is written last.

    Third Hand Setlists/<name>/
        setlist.json
        Running order.txt
        audio/StageRig-<12 hex>.wav
        charts/<12 hex>.json
        sheets/01 <title>.txt

Opening one checks every name, number and hash before anything reaches the library or Live. The hashes find
damage. They don't prove who made the folder, and nothing in it is ever started.
"""

import errno
import hashlib
import os
import re
import secrets
import stat
import sys
import threading
import time
import unicodedata
from pathlib import Path

import library as lib

FOLDERS = "StageRig Setlists", "Third Hand Setlists"  # Until version 2.0, and now. See library.own_folder().
NEWER = "This list needs a newer Third Hand."
DAMAGED = "This list is damaged."
REMOVED = "The USB drive was removed. Plug it in and copy the list again."
MAX_MANIFEST = 2_000_000
MAX_FOLDERS = 50
HASH = re.compile(r"[0-9a-f]{64}")
DEVICE = re.compile(
    r"(?i)(con|prn|aux|nul|com[0-9\u00b9\u00b2\u00b3]|lpt[0-9\u00b9\u00b2\u00b3]|conin\$|conout\$)(\..*)?"
)


class Away(Exception):
    """The drive is not there."""


class Full(Exception):
    pass


def safe_name(text, size=60):
    """A folder or file name that Windows, FAT and exFAT all accept."""
    text = "".join(
        " " if c in '<>:"/\\|?*' or unicodedata.category(c) in ("Cc", "Cf", "Cs", "Co", "Cn") else c
        for c in unicodedata.normalize("NFC", str(text))
    )
    text = " ".join(text.split())[:size].rstrip(". ").lstrip()
    if not text:
        return "Songs"
    return "_" + text if DEVICE.fullmatch(text) else text


def sealed(body):
    check = hashlib.sha256(lib.canonical(body)).hexdigest()
    return lib.canonical(dict(body, check=check))


def _file(raw, pattern):
    lib.need(isinstance(raw, dict) and pattern.fullmatch(str(raw.get("file"))) and HASH.fullmatch(str(raw.get("sha256"))))


def _song(raw, files):
    need, whole, words = lib.need, lib.whole, lib.words
    need(isinstance(raw, dict))
    version, audio, charts = raw.get("version"), raw.get("audio"), raw.get("charts")
    record = lib.check_recording(raw.get("recording"))
    rid = raw["recording"].get("id")
    need(lib.RECORDING_ID.fullmatch(str(rid)) and isinstance(version, dict))
    made = lib.clean_made(version.get("made"))
    need(version.get("id") == lib.version_id(rid, made))
    need(isinstance(charts, list) and 1 <= len(charts) <= 2)
    for c in charts:
        _file(c, lib.CHART_NAME)
        need(c["file"][:12] == c["sha256"][:12] and c.get("tier") in ("fast", "pro"))
        whole(c.get("size"), 2, lib.MAX_CHART)
        need(files.setdefault(c["file"], c["sha256"]) == c["sha256"])
    if audio is not None:
        _file(audio, lib.WAV_NAME)
        frames = whole(audio.get("frames"), lib.RATE, lib.RATE * 900)
        need(whole(audio.get("size"), 44, 160_000_000) == frames * 4 + 44)
        need(audio["file"] not in files)
        files[audio["file"]] = audio["sha256"]
    edits = lib.check_doc({"edits": raw.get("edits"), "key": raw.get("key")})
    return {
        "title": words(raw.get("title"), 120, False),
        "artist": words(raw.get("artist"), 120),
        "recording": dict(record, id=rid),
        "version": {"id": version["id"], "made": made, "key": words(version.get("key", ""), 8)},
        "audio": audio,
        "charts": charts,
        "edits": edits["edits"],
        "key": edits["key"],
    }


def check_manifest(data):
    """Check setlist.json, given as bytes, and return a clean copy. ValueError with a sentence otherwise."""
    need, whole, words = lib.need, lib.whole, lib.words
    try:
        need(len(data) <= MAX_MANIFEST)
        raw = lib.parse_json(data)
        need(isinstance(raw, dict))
        number = raw.get("stagerig_setlist")
        if type(number) is int and number > 1:
            raise ValueError(NEWER)
        need(type(number) is int and number == 1)
        body = {k: v for k, v in raw.items() if k != "check"}
        need(raw.get("check") == hashlib.sha256(lib.canonical(body)).hexdigest())
        songs, order = raw.get("songs"), raw.get("order")
        need(isinstance(songs, list) and 1 <= len(songs) <= lib.MAX_ITEMS)
        need(isinstance(order, list) and 1 <= len(order) <= lib.MAX_ITEMS)
        files = {}
        clean = [_song(s, files) for s in songs]
        need(len({s["version"]["id"] for s in clean}) == len(clean))
        places = []
        for o in order:
            need(isinstance(o, dict))
            if "song" in o:
                places.append({"song": whole(o["song"], 0, len(clean) - 1)})
            else:
                places.append(
                    {"title": words(o.get("title"), 120, False), "artist": words(o.get("artist"), 120),
                     "why": words(o.get("why"), 60)}
                )
        need({o["song"] for o in places if "song" in o} == set(range(len(clean))))
        need(lib.LIST_ID.fullmatch(str(raw.get("id"))) and type(raw.get("audio")) is bool)
        return {
            "id": raw["id"],
            "name": words(raw.get("name"), 60, False),
            "app": words(raw.get("app"), 30),
            "made": whole(raw.get("made"), 0, 4_000_000_000),
            "audio": raw["audio"],
            "songs": clean,
            "order": places,
            "check": raw["check"],
        }
    except ValueError as e:
        raise ValueError(NEWER if str(e) == NEWER else DAMAGED) from None
    except (TypeError, KeyError, AttributeError, OverflowError):
        raise ValueError(DAMAGED) from None


def plain(path, folder=False):
    """A real file or folder: no link, no junction. Cloud placeholders such as OneDrive are fine."""
    info = os.lstat(path)
    tag = getattr(info, "st_reparse_tag", 0)
    kind = stat.S_ISDIR if folder else stat.S_ISREG
    return kind(info.st_mode) and (not tag or tag & 0xFFFF0FFF == 0x9000001A)


def read_manifest(folder):
    """The manifest of a setlist folder. ValueError when it is not one, OSError when it cannot be read."""
    folder = Path(folder)
    if not plain(folder, True) or not plain(folder / "setlist.json"):
        raise ValueError(DAMAGED)
    for name in ("audio", "charts"):
        if os.path.lexists(folder / name) and not plain(folder / name, True):
            raise ValueError(DAMAGED)
    with open(folder / "setlist.json", "rb") as f:
        return check_manifest(f.read(MAX_MANIFEST + 1))


def same(path, size, sha):
    try:
        return plain(path) and os.path.getsize(path) == size and lib.file_hash(path) == sha
    except OSError:
        return False


def copy(source, target, size, sha, go, check=None):
    """Copy, check and publish one file. target appears only when everything is right.

    Raises Away when the source's folder is gone, lib.Bad when the file is not what the manifest says.
    """
    part = target.parent / ("." + secrets.token_hex(6) + ".part")

    def lost():
        return Away() if not source.parent.is_dir() else lib.Bad(DAMAGED)

    try:
        try:
            if not plain(source):
                raise lib.Bad(DAMAGED)
            read = open(source, "rb")
        except OSError:
            raise lost() from None
        digest, done = hashlib.sha256(), 0
        with read, open(part, "xb") as write:
            while True:
                if not go():
                    raise lib.Halt
                try:
                    data = read.read(1 << 20)
                except OSError:
                    raise lost() from None
                # A pulled drive: Windows fails the read, other systems may go on reading what is open.
                if not source.exists():
                    raise lost()
                if not data:
                    break
                done += len(data)
                if done > size:
                    raise lib.Bad(DAMAGED)
                digest.update(data)
                write.write(data)
            write.flush()
            os.fsync(write.fileno())
        if done != size or digest.hexdigest() != sha:
            raise lib.Bad(DAMAGED)
        if check:
            check(part)
        lib.publish(part, target)
    except OSError as e:
        if e.errno in (errno.ENOSPC, errno.EFBIG):
            raise Full from None
        raise
    finally:
        if os.path.exists(part):
            os.remove(part)


# --- Drives ---
def _windows_drives():
    """Removable and fixed drives. Network drives are left out, they can hang for a long time."""
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = wintypes.HANDLE
    k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                              wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.SetErrorMode(1)  # An empty card reader must not open a box on the PC.

    def on_usb(letter):
        handle = k.CreateFileW("\\\\.\\%s:" % letter, 0, 3, None, 3, 0, None)
        if handle in (None, wintypes.HANDLE(-1).value):
            return False
        try:
            # IOCTL_STORAGE_QUERY_PROPERTY, device property: the bus type is at byte 28.
            query, answer, got = (ctypes.c_byte * 12)(), (ctypes.c_byte * 1024)(), wintypes.DWORD()
            if not k.DeviceIoControl(handle, 0x002D1400, query, 12, answer, 1024, ctypes.byref(got), None):
                return False
            return int.from_bytes(bytes(answer)[28:32], "little") in (7, 0xC, 0xD)  # USB, SD, MMC
        finally:
            k.CloseHandle(handle)

    out, mask = [], k.GetLogicalDrives()
    for bit in range(2, 26):  # Skip A and B.
        if not mask & (1 << bit):
            continue
        letter = chr(65 + bit)
        kind = k.GetDriveTypeW(letter + ":\\")
        if kind not in (2, 3):
            continue
        usb = kind == 2 or on_usb(letter)
        label = ctypes.create_unicode_buffer(64)
        if not k.GetVolumeInformationW(letter + ":\\", label, 64, None, None, None, None, 0):
            continue
        short = ("USB drive " if usb else "Drive ") + letter
        out.append({"path": Path(letter + ":\\"), "short": short, "label": label.value, "usb": usb})
    return out


def drives():
    """[{"path", "name", "short", "usb", "home", "free"}], this PC's Documents last."""
    forced = os.environ.get("STAGERIG_DRIVES")
    if forced is not None:
        found = [{"path": Path(p), "label": Path(p).name, "short": "USB drive", "usb": True}
                 for p in forced.split(os.pathsep) if p]
    else:
        if sys.platform == "win32":
            found = _windows_drives()
        else:
            found = [{"path": p, "label": p.name, "short": "USB drive", "usb": True}
                     for pattern in ("media/*/*", "run/media/*/*", "Volumes/*")
                     for p in Path("/").glob(pattern) if p.is_dir()]
        documents = Path.home() / "Documents"
        found.append({"path": documents, "label": "Documents", "short": "This PC", "usb": False})
    program = str(Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve()).lower()
    out = []
    for d in found:
        try:
            free = lib.free_space(d["path"])
        except OSError:
            continue
        name = d["short"] + (", " + d["label"] if d["label"] else "")
        home = d["short"] != "This PC" and program.startswith(str(d["path"]).lower().rstrip("\\/") + os.sep)
        out.append(dict(d, name=name, home=home, free=free))
    return out


def _megabytes(size):
    return -(-size // 1_000_000)


class Carrier:
    """Takes a setlist along and opens it again. One copy thread, only while there is something to copy.

    changed(): something a page shows is different. busy(): Live records or counts in, so copying waits.
    ready(version): a song can be loaded now.
    """

    KEEP_WORK = 600  # A phone that slept can read how the work ended.

    def __init__(self, library, app="", changed=lambda: None, busy=lambda: False, ready=lambda version: None,
                 clock=time.monotonic, wall=time.time, drives=drives, look_again=3.0):
        self.library, self.app = library, app
        self.changed, self.busy, self.ready = changed, busy, ready
        self.clock, self.wall, self.drives, self.look_again = clock, wall, drives, look_again
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.thread = None
        self.stopping = False
        self._work = None
        self._ended = None
        self._ids = {}  # path -> "d_1" or "f_1"
        self._todo = []  # version IDs still to bring
        self._rows = {}  # setlist row -> version ID

    # --- What the pages read ---
    @property
    def work(self):
        """None or {"kind", "setlist", "state", "done", "total", "title", "percent", "text", "offer"}."""
        with self.lock:
            if self._work and self._ended is not None and self.clock() - self._ended > self.KEEP_WORK:
                self._work = None
            return dict(self._work) if self._work else None

    def coming(self):
        """Versions of the opened folder that are still on their way."""
        with self.lock:
            return set(self._todo)

    def _set(self, **change):
        with self.lock:
            if self._work is None:
                return
            self._work.update(change)
            if self._work["state"] in ("done", "failed"):
                self._ended = self.clock()
        self.changed()

    def clear(self):
        """The next tap on a set button takes an ended result away."""
        with self.lock:
            if self._work and self._ended is not None:
                self._work = None

    # --- Drives and folders ---
    def _id(self, prefix, path):
        with self.lock:
            key = prefix + str(path)
            if key not in self._ids:
                self._ids[key] = "%s_%d" % (prefix, len(self._ids) + 1)
            return self._ids[key]

    def _folders(self, drives_=None):
        """[(folder, manifest, drive)] of every folder that passes the full check."""
        # Both names. Another PC may still take lists along with version 2.0.
        out, roots = [], [(d["path"] / name, d) for d in (drives_ or self.drives()) for name in FOLDERS]
        if getattr(sys, "frozen", False):
            for beside in (Path(sys.executable).parent / name for name in FOLDERS):
                if all(beside != root for root, _ in roots):
                    roots.append((beside, {"short": "This PC", "home": True}))
        for root, drive in roots:
            try:
                names = sorted(os.listdir(root))[:MAX_FOLDERS]
            except OSError:
                continue
            for name in names:
                try:
                    out.append((root / name, read_manifest(root / name), drive))
                except (OSError, ValueError):
                    pass
        return out

    def found(self):
        return [
            {
                "id": self._id("f", folder),
                "name": manifest["name"],
                "offline": sum(
                    1 for o in manifest["order"] if "song" in o and manifest["songs"][o["song"]]["audio"]
                ),
                "total": len(manifest["order"]),
                "where": drive["short"],
            }
            for folder, manifest, drive in self._folders()
        ]

    # --- Taking a setlist along ---
    def _gather(self, setlist, charts_only):
        """The manifest body without its seal, where each file is now, and what stays behind."""
        songs, order, sources, index, missing, pages = [], [], {}, {}, [], []
        for item in self.library.items(setlist):
            version = item["version"]
            state = self.library.fresh(version) if version else "none"
            bundle = self.library.bundle(version) if state == "offline" or (charts_only and version) else None
            if bundle and version not in index:
                page = self.library.chart(version)
                if page is None:
                    bundle = None
                else:
                    about = self.library.about(version)
                    song = dict(bundle["song"], title=about["title"] or item["title"], artist=about["artist"])
                    if charts_only:
                        song["audio"] = None
                    index[version] = len(songs)
                    songs.append(song)
                    pages.append(page)
                    sources.update(bundle["sources"])
            if version in index:
                order.append({"song": index[version]})
            else:
                why = {"none": "not downloaded", "missing": "recording missing"}.get(state, "damaged")
                title = item["title"] or "Untitled"
                order.append({"title": title, "artist": item["artist"], "why": why})
                missing.append({"title": lib.short(title)["title"], "why": why})
        body = {
            "stagerig_setlist": 1, "id": setlist, "name": self.library.name_of(setlist) or "Songs",
            "app": self.app[:30], "made": int(self.wall()), "audio": not charts_only, "songs": songs, "order": order,
        }
        return body, sources, missing, pages

    @staticmethod
    def _size(body):
        audio = sum(s["audio"]["size"] for s in body["songs"] if s["audio"])
        charts = sum(c["size"] for s in body["songs"] for c in s["charts"])
        return audio + charts, charts

    def places(self, setlist):
        self.library.open()
        body, _, missing, _ = self._gather(setlist, False)
        size, small = self._size(body)
        return {
            "total": len(body["order"]),
            "ready": len(body["order"]) - len(missing),
            "size": _megabytes(size),
            "small": _megabytes(small),
            "missing": missing,
            "drives": [
                {"id": self._id("d", d["path"]), "name": d["name"], "free": d["free"] // 1_000_000}
                for d in self.drives()
            ],
            "found": self.found(),
        }

    @staticmethod
    def _obvious(found, size):
        usb = [d for d in found if d["usb"] and d["free"] > size + 20_000_000]
        for group in ([d for d in usb if d["home"]], [d for d in usb if lib.own_folder(d["path"], *FOLDERS).is_dir()], usb):
            if len(group) == 1:
                return group[0]
        return None

    def take(self, setlist, place="", charts_only=False):
        """Starts copying, or returns {"places": ...} when the player has to choose first."""
        self.library.open()
        body, sources, missing, pages = self._gather(setlist, charts_only)
        if not body["songs"]:
            raise ValueError("No song of this list is ready yet.")
        found = self.drives()
        if place:
            drive = next((d for d in found if self._id("d", d["path"]) == place), None)
            if drive is None:
                raise ValueError("That drive is gone. Plug it in and copy the list again.")
        else:
            drive = None if missing else self._obvious(found, self._size(body)[0])
            if drive is None:
                return {"places": self.places(setlist)}
        self._start("take", setlist, len(body["songs"]), self._take, drive, body, sources, pages)
        return {}

    @staticmethod
    def _folder_for(root, body):
        """This list's own folder. Another list with the same name keeps its folder."""
        name, n = safe_name(body["name"]), 2
        folder = root / name
        while os.path.lexists(folder):
            try:
                if not os.path.lexists(folder / "setlist.json") and plain(folder, True):
                    break  # Our own copy that was cut off.
                if read_manifest(folder)["id"] == body["id"]:
                    break
            except ValueError:
                pass
            folder, n = root / ("%s %d" % (name, n)), n + 1
        return folder

    @staticmethod
    def _sheets(body):
        """(sheet file name, index in songs) in running order, each song once."""
        seen, out = set(), []
        for number, o in enumerate(body["order"], 1):
            if "song" in o and o["song"] not in seen:
                seen.add(o["song"])
                out.append(("%02d %s.txt" % (number, safe_name(body["songs"][o["song"]]["title"])), o["song"]))
        return out

    def _take(self, drive, body, sources, pages):
        try:
            root = lib.own_folder(drive["path"], *FOLDERS)
            root.mkdir(parents=True, exist_ok=True)
            folder = self._folder_for(root, body)
            try:
                old = read_manifest(folder)
            except (OSError, ValueError):
                old = None
            for name in ("", "audio", "charts", "sheets"):
                (folder / name).mkdir(exist_ok=True)
                if not plain(folder / name, True):
                    raise ValueError("The folder on the drive is a link. Choose another drive.")
            files = {}
            for n, song in enumerate(body["songs"]):
                for c in song["charts"]:
                    files["charts/" + c["file"]] = (n, c)
                if song["audio"]:
                    files["audio/" + song["audio"]["file"]] = (n, song["audio"])
            needed = 0
            for name, (_, f) in files.items():
                try:
                    there = os.path.getsize(folder / name) == f["size"]
                except OSError:
                    there = False
                needed += 0 if there else f["size"]
            if lib.free_space(folder) < needed + 20_000_000:
                megabytes = -(-(needed + 20_000_000) // 50_000_000) * 50
                raise ValueError("Free at least %d MB on the drive, then copy the list again." % megabytes)
            for name, (n, f) in files.items():
                title = body["songs"][n]["title"]
                self._set(done=n, title=title)
                if not same(folder / name, f["size"], f["sha256"]):
                    try:
                        copy(sources[f["file"]], folder / name, f["size"], f["sha256"], self._go)
                    except (lib.Bad, Away):
                        self.library.verify(body["songs"][n]["version"]["id"])
                        raise ValueError("%s is damaged on this PC. Tap Get on that song, then copy the list again." % title) from None
            sheets = [(name, n) for name, n in self._sheets(body) if not pages[n]["draft"]]
            for name, n in sheets:
                lib.write_file(folder / "sheets" / name, lib.sheet(pages[n], "text").encode("utf-8"))
            lib.write_file(folder / "Running order.txt", self._running_order(body).encode("utf-8"))
            lib.write_file(folder / "setlist.json", sealed(body))
            read_manifest(folder)
            if old:  # Only files that our own older manifest names.
                keep = set(files) | {"sheets/" + name for name, _ in sheets}
                ours = ["sheets/" + name for name, _ in self._sheets(old)]
                ours += ["charts/" + c["file"] for s in old["songs"] for c in s["charts"]]
                ours += ["audio/" + s["audio"]["file"] for s in old["songs"] if s["audio"]]
                for name in set(ours) - keep:
                    try:
                        os.remove(folder / name)
                    except OSError:
                        pass
            text = "%s is on %s. You can unplug it." % (body["name"], drive["short"])
            self._set(state="done", done=len(body["songs"]), title="", percent=100, text=text)
        except lib.Halt:
            self._set(state="failed", text="Stopped.")
        except Full:
            self._set(state="failed", text="The drive is full. Choose another one.", offer="retry")
        except ValueError as e:
            self._set(state="failed", text=str(e), offer="retry")
        except OSError:
            gone = not drive["path"].is_dir()
            text = REMOVED if gone else "The drive can't be written. Choose another one."
            self._set(state="failed", text=text, offer="retry")

    @staticmethod
    def _running_order(body):
        lines = [body["name"], ""]
        for number, o in enumerate(body["order"], 1):
            row = body["songs"][o["song"]] if "song" in o else o
            line = "%2d. %s" % (number, row["title"])
            if row["artist"]:
                line += " - " + row["artist"]
            if "song" not in o:
                line += " (%s)" % row["why"]
            elif lib.is_draft(row["version"]):
                line += " (no chords yet)"
            else:
                line += " (%s, %g BPM)" % (row["version"]["key"], round(row["version"]["made"]["bpm"]))
            lines.append(line)
        return "\n".join(lines) + "\n"

    # --- Opening a setlist ---
    def open(self, found="", item=""):
        """Makes the setlist at once and copies behind it. {"setlist": id}, or {"places": ...} to choose."""
        self.library.open()
        folders = self._folders()
        if found:
            chosen = [f for f in folders if self._id("f", f[0]) == found]
        else:
            home = [f for f in folders if f[2].get("home")]
            chosen = folders if len(folders) == 1 else home if len(home) == 1 else []
        if not chosen:
            if found:
                raise ValueError("That list is gone. Plug the drive in again.")
            if not folders:
                raise ValueError("No list found. Plug in the USB drive.")
            return {"places": {"total": 0, "ready": 0, "size": 0, "small": 0, "missing": [], "drives": [],
                               "found": self.found()}}
        self.stop()
        folder, manifest, _ = chosen[0]
        rows, order = [], []
        for o in manifest["order"]:
            if "song" in o:
                song = manifest["songs"][o["song"]]
                version = song["version"]["id"]
                rows.append({"title": song["title"], "artist": song["artist"],
                             "recording": song["recording"]["id"], "version": version})
                if version not in order:
                    order.append(version)
            else:
                rows.append({"title": o["title"], "artist": o["artist"]})
        lid = self.library.list_from(manifest["id"], manifest["made"], manifest["name"], rows)
        songs = {s["version"]["id"]: s for s in manifest["songs"]}
        with self.lock:
            self._todo = list(order)
            self._rows = {i["id"]: i["version"] for i in self.library.items(lid)}
        behind = [o["title"] for o in manifest["order"] if "song" not in o]
        if item:
            self.first(item)
        self._start("open", lid, len(order), self._open, folder, manifest, songs, behind)
        return {"setlist": lid}

    def first(self, item):
        """The tapped row is copied next. True when it is still on its way."""
        with self.lock:
            version = self._rows.get(item, item)
            if version not in self._todo:
                return False
            self._todo.remove(version)
            self._todo.insert(0, version)
        self.wake.set()
        return True

    def _open(self, folder, manifest, songs, behind):
        total, bad, ready = len(songs), [], 0
        try:
            while True:
                with self.lock:
                    version = self._todo[0] if self._todo else None
                if version is None:
                    break
                song = songs[version]
                self._set(state="running", done=ready, title=song["title"], percent=0, text="", offer="")
                try:
                    self._bring(folder, song)
                except Away:
                    text = "The USB drive was removed. %d of %d songs are ready. Plug it in for the rest."
                    self._set(state="waiting", text=text % (ready, total))
                    folder = self._wait_for(manifest)
                    continue
                except (lib.Bad, OSError):
                    if not folder.is_dir():
                        continue  # The next try finds out that the drive is away.
                    bad.append(song["title"])
                else:
                    ready += 1
                    if song["audio"]:
                        self.ready(version)
                with self.lock:
                    self._todo.remove(version)
            names = [lib.short(title)["title"] for title in bad + behind]
            count = total + len(behind)
            if not manifest["audio"]:
                text = "The charts are here. The recordings are not on this drive."
            elif names:
                text = "%d of %d songs work offline. Not ready: %s." % (ready, count, ", ".join(names))
            else:
                text = "All %d songs work offline." % ready
            self._set(state="done", done=ready, title="", percent=100, text=text)
        except lib.Halt:
            self._set(state="failed", text="Stopped. %d of %d songs are ready." % (ready, total))
        except Full:
            self._set(state="failed", text="The PC is full. Free space, then open the list again.", offer="space")
        except ValueError as e:
            self._set(state="failed", text=str(e), offer="space" if str(e).startswith("Free ") else "retry")
        finally:
            with self.lock:
                self._todo = []

    def _go(self):
        while self.busy() and not self.stopping:
            self.wake.wait(0.2)
            self.wake.clear()
        return not self.stopping

    def _wait_for(self, manifest):
        """The same folder again, also under another drive letter."""
        while not self.stopping:
            self.wake.wait(self.look_again)
            self.wake.clear()
            for folder, seen, _ in self._folders():
                if seen["check"] == manifest["check"]:
                    return folder
        raise lib.Halt

    def _bring(self, folder, song):
        """Charts, then the WAV, then the index. Only then can the song be loaded."""
        if not self._go():
            raise lib.Halt
        charts = self.library.root / "charts"
        for c in song["charts"]:
            if not same(charts / c["file"], c["size"], c["sha256"]):
                copy(folder / "charts" / c["file"], charts / c["file"], c["size"], c["sha256"], self._go,
                     lambda part: lib.check_chart(lib.read_json(part, lib.MAX_CHART)))
        audio, name = song["audio"], None
        version = song["version"]["id"]
        if audio and self.library.fresh(version) != "offline":
            name, output = audio["file"], self.library.output
            if not same(output / name, audio["size"], audio["sha256"]):
                while os.path.lexists(output / name):  # Never over another file.
                    name = "StageRig-" + secrets.token_hex(6) + ".wav"
                lib.require_space(output, audio["size"] + 200_000_000)

                def frames(part):
                    try:
                        lib.need(lib.wav_frames(part) == audio["frames"])
                    except ValueError:
                        raise lib.Bad(DAMAGED) from None

                copy(folder / "audio" / audio["file"], output / name, audio["size"], audio["sha256"], self._go, frames)
        self.library.adopt(song, name)

    # --- The thread ---
    def _start(self, kind, setlist, total, run, *args):
        self.stop()
        with self.lock:
            self.stopping = False
            self._ended = None
            self._work = {"kind": kind, "setlist": setlist, "state": "running", "done": 0, "total": total,
                          "title": "", "percent": 0, "text": "", "offer": ""}
        self.wake.clear()
        self.thread = threading.Thread(target=run, args=args, daemon=True)
        self.thread.start()
        self.changed()

    def stop(self):
        """Ends taking or opening. What is copied stays and works."""
        self.stopping = True
        self.wake.set()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join()
        self.thread = None

    def join(self, timeout=None):
        if self.thread:
            self.thread.join(timeout)

    close = stop
