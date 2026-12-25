"""Finds out about a newer Third Hand, and brings an installed Third Hand up to date when nobody needs it.

What it does by itself, and when:
- Looks: once a day while Third Hand runs, for the first time a day after its window was first open.
- Downloads: when nothing plays, no take is open and no phone was touched for a minute.
- Installs: when Live is closed and no phone was here for five minutes, or when the player quits Third Hand.
A portable copy only tells. It may sit on a stick in somebody else's PC, and it has no Setup that puts it back.
"""

import contextlib
import glob
import http.client
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from library import atomic_write_json, parse_json, read_json
from self_update import SETUP, Refused, Stopped, download, fetch, run, stop, tag_of, trusted

API = "https://api.github.com/"
RELEASES = API + "repos/brahimxallal/Third-Hand/releases?per_page=30"
PAGE = "https://github.com/brahimxallal/Third-Hand/releases/tag/"
DAY, HOUR = 24 * 3600, 3600
CALM = 5 * 60
TRIES = 2
LIMIT = 1024 * 1024  # 30 releases with today's texts are about 150 KB.
MOST = 100 * 1024 * 1024  # Setup is about 12 MB.
SPACE = 500 * 1000 * 1000  # Setup, what it unpacks, and room to spare.
PATIENCE = 10  # Seconds.
SETUP_TIME = 5 * 60

# How much Third Hand may do by itself. The server says which one it is.
BUSY = 0  # Something plays or is recorded, a song is being prepared, or a phone was just touched.
IDLE = 1  # Live is open.
CLOSED = 2  # Live is closed.
ALONE = 3  # Live is closed and no phone is connected.

_NUMBER = r"(0|[1-9][0-9]{0,3})"
_TAG = re.compile(rf"v{_NUMBER}\.{_NUMBER}\.{_NUMBER}(?:-beta\.{_NUMBER})?")


def order(tag):
    """Sorts versions, with a beta before its final version. Anything that isn't one of our tags comes first."""
    found = _TAG.fullmatch(tag) if isinstance(tag, str) else None
    if not found:
        return ()
    *numbers, beta = found.groups()
    return (*map(int, numbers), beta is None, int(beta or 0))


def suits(tag, own):
    """Newer than this Third Hand. A beta is only for someone who already runs a beta."""
    return order(tag) > order(own) and ("-beta." not in tag or "-beta." in own)


def setup_of(release):
    """Size and SHA-256 of the release's Setup. Without both there is nothing to check a download with."""
    files = release.get("assets")
    for file in files if isinstance(files, list) else ():
        if isinstance(file, dict) and file.get("name") == SETUP and file.get("state") == "uploaded":
            size, digest = file.get("size"), file.get("digest")
            if type(size) is int and 0 < size <= MOST and isinstance(digest, str) \
                    and re.fullmatch("sha256:[0-9a-f]{64}", digest):
                return size, digest[7:]
    return 0, ""


def newest(releases, own):
    """The release for this Third Hand, or None. A final version goes before any beta, so that nobody is kept on betas."""
    if not isinstance(releases, list):
        raise ValueError("Expected a list of releases")
    found = []
    for release in releases:
        if not isinstance(release, dict) or release.get("draft") is not False:
            continue
        tag = release.get("tag_name")
        # A final number that is still marked as a pre-release isn't meant for everyone yet.
        if suits(tag, own) and ("-beta." in tag or release.get("prerelease") is False):
            size, sha = setup_of(release)
            found.append({"tag": tag, "size": size, "sha": sha})
    return max(found, key=lambda one: ("-beta." not in one["tag"], order(one["tag"])), default=None)


def look(clock=time.monotonic):
    """GitHub's list of releases."""
    until = clock() + PATIENCE  # The timeout of a request is for each read. A trickle needs a limit for all of them.
    data = b""
    with fetch(RELEASES, (API,), "application/vnd.github+json") as answer:  # A renamed repository redirects.
        while True:
            chunk = answer.read1(65536)
            if not chunk:
                return parse_json(data)
            data += chunk
            if len(data) > LIMIT or clock() > until:
                raise ValueError("Too much or too slow")


def download_name():
    """The file this copy is updated with. Empty when it runs from source."""
    if not getattr(sys, "frozen", False):
        return ""
    installed = glob.glob(os.path.join(glob.escape(os.path.dirname(sys.executable)), "unins*.exe"))
    return SETUP if installed else "ThirdHand.exe"


class NewVersion:
    """Kept in its own small file: the choice belongs to this PC, not to the rig that phones share and export."""

    def __init__(self, path, release, rest, log=lambda *args, **more: None, look=look, clock=time.time):
        self.path, self.rest, self.log, self.look, self.clock = Path(path), rest, log, look, clock
        self.own = tag_of(release)
        self.file = download_name()
        self.setup = self.path.parent / "update" / SETUP
        self.lock = threading.Lock()  # Never held on the network, or while Setup runs.
        self.work = ""  # "look", "download" or "install": what a thread is doing.
        self.ready = ""  # The SHA-256 of the Setup that was checked and waits.
        self.busy = self.updated = self.sent_back = False
        self.seen = self.since = self.again = 0  # Last tick, nobody here since, no download before.
        self.needs = ALONE
        self.on, self.asked, self.latest, self.tried = True, None, None, None
        try:
            saved = read_json(path, 10_000)
            self.on, self.asked = saved["on"] is True, float(saved["asked"])
            if "tried" in saved:  # Not in the notes of the version that only told about a newer one. Look again.
                self.latest = self._read(saved["latest"], tag=str, size=int, sha=str)
                self.tried = self._read(saved["tried"], tag=str, sha=str, times=int, at=float, refused=bool)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, OverflowError) as error:
            self.log("update-notes-lost", level="warn", reason=repr(error))
            self.on, self.latest, self.tried = False, None, None  # The player may have turned it off.
        if self.tried and self.tried["tag"] == self.own:
            self.updated, self.tried = True, None
            self._save_if_possible()
        if not self._newer():
            shutil.rmtree(self.setup.parent, ignore_errors=True)

    @staticmethod
    def _read(saved, **kinds):
        if saved is None:
            return None
        if not order(saved["tag"]):
            raise ValueError("No version")
        return {name: kind(saved[name]) for name, kind in kinds.items()}

    def _save(self):
        atomic_write_json(self.path, {"on": self.on, "asked": self.asked, "latest": self.latest, "tried": self.tried})

    def _save_if_possible(self):
        with contextlib.suppress(OSError):
            self._save()

    def _newer(self):
        return self.latest if self.on and self.latest and suits(self.latest["tag"], self.own) else None

    def _tries(self):
        return self.tried if self.tried and self.latest and self.tried["sha"] == self.latest["sha"] else None

    def _wanted(self, now):
        """The release that this copy may install by itself now: not a portable one, and not the same file forever."""
        release, tries = self._newer(), self._tries()
        if not release or not release["sha"] or self.file != SETUP:
            return None
        return None if tries and (tries["times"] >= TRIES or 0 <= now - tries["at"] < DAY) else release

    def page(self):
        """What the pairing window shows. Opening it for the first time starts the day before the first look."""
        with self.lock:
            if self.on and self.asked is None:
                self.asked = self.clock()
                self._save_if_possible()
            release, tries = self._newer(), self._tries()
            if not release:
                state = "updated" if self.updated and self.on else ""
            elif self.file != SETUP or not release["sha"]:
                state = "manual"
            elif self.work == "install":
                state = "installing"
            elif tries:
                state = "refused" if tries["refused"] else "failed"
            else:
                state = "ready" if self.ready == release["sha"] else "waiting"
            tag = release["tag"] if release else self.own if state else ""
            return {"on": self.on, "release": tag[1:].replace("-beta.", " beta "), "page": tag and PAGE + tag,
                    "file": self.file, "state": state}

    def tick(self):
        """Every second, from the thread that watches Live. Starts one piece of work when it is due and does no harm."""
        with self.lock:
            now = self.clock()
            if not 0 <= now - self.seen < 10:  # The PC slept, or its clock was set. Count again.
                self.since, self.again = now, 0
            self.seen = now
            if not self.on or self.asked is None:
                return
            due = not 0 <= now - self.asked < DAY
            release = self._wanted(now)
            if not due and not release:
                self.since = now
                return
            rest = self.rest()
            self.busy = rest == BUSY
            if rest != ALONE:
                self.since = now
            if self.work or self.busy:
                return
            if due:
                self.asked = now
                self._start("look", self._look)
            elif self.ready != release["sha"]:
                if now >= self.again:
                    self._start("download", self._get, release)
            elif now - self.since >= CALM:
                self.needs = ALONE
                self._start("install", self._install, release, "reopen")

    def _start(self, work, target, *args):
        self.work = work

        def job():
            try:
                target(*args)
            except (OSError, ValueError, http.client.HTTPException, subprocess.SubprocessError) as exc:
                # Offline, a full disk, a locked file. Nobody needs to hear about that at a gig.
                self.log("update-" + work, level="warn", err=repr(exc))
                with self.lock:
                    self.since = self.clock()
                    if work == "look":  # Without an answer the next look is in an hour, not in a day.
                        self.asked = self.since - DAY + HOUR
                        self._save_if_possible()
                    self.again = self.since + (CALM if isinstance(exc, Stopped) else HOUR)
            finally:
                self.work = ""

        threading.Thread(target=job, name="new-version", daemon=True).start()

    def _look(self):
        with self.lock:
            self._save()  # First. A PC that can't note it doesn't ask, or it would ask at every start.
        latest = newest(self.look(), self.own)
        with self.lock:
            self.latest = latest
            self._save()

    def _get(self, release):
        if not trusted(self.setup, release):  # It may be here from before a restart.
            self.setup.parent.mkdir(exist_ok=True)
            self.setup.unlink(missing_ok=True)
            if shutil.disk_usage(self.setup.parent).free < SPACE:
                raise OSError("The disk is almost full.")
            try:
                download(release, self.setup, lambda: self.on and not self.busy)
            except Refused:
                return self._note(release, True)
            if not trusted(self.setup, release):
                there = self.setup.exists()  # A virus scanner may have taken it away.
                self.setup.unlink(missing_ok=True)
                return self._note(release, there)
        self.log("update-ready", release=release["tag"])
        self.ready = release["sha"]

    def _note(self, release, refused):
        """Count a try. The same file gets two, on two days. After that the window says what the player can do."""
        with self.lock:
            tries = self._tries()
            self.tried = {"tag": release["tag"], "sha": release["sha"], "times": (tries["times"] if tries else 0) + 1,
                          "at": self.clock(), "refused": refused}
            self.ready = ""
            self._save()
        self.log("update-refused" if refused else "update-try", level="warn" if refused else "info",
                 release=release["tag"], times=self.tried["times"])

    def _install(self, release, after):
        sha, self.ready, self.sent_back = self.ready, "", False
        if not trusted(self.setup, release):
            return self._note(release, self.setup.exists())
        self._note(release, False)  # First. A PC that can't note it doesn't install, or it would do so forever.
        process = run(self.setup, after, self.path.parent / "update.log")
        if after == "quit":
            return
        # Setup asks this Third Hand to quit when it is ready to replace it. What follows is only for one that doesn't.
        try:
            code = process.wait(SETUP_TIME)
        except subprocess.TimeoutExpired:
            stop(process)
            code = "none"
        self.log("update-failed", level="warn", release=release["tag"], code=code, sent_back=self.sent_back)
        with self.lock:
            self.since = self.clock()
            if self.sent_back:
                self.ready = sha

    def may_replace(self):
        """Setup asks this right before it replaces Third Hand. Somebody may have come back since it was started."""
        with self.lock:
            if self.work == "install" and self.on and self.rest() >= self.needs:
                return True
            self.sent_back = True
            if self.tried:  # That was no failure.
                self.tried = dict(self.tried, times=self.tried["times"] - 1) if self.tried["times"] > 1 else None
                self._save_if_possible()
            return False

    def now(self):
        """The player's own choice in the window. Phones may be connected, Live may not be open."""
        rest = self.rest()
        with self.lock:
            release = self._wanted(self.clock())
            if self.work or not release or self.ready != release["sha"]:
                return {"ok": False, "error": "The update isn’t ready yet."}
            if rest < CLOSED:
                return {"ok": False, "error": "Third Hand is busy. Try again in a minute." if rest == BUSY else
                        "Close Ableton Live first."}
            self.needs = CLOSED
            self._start("install", self._install, release, "reopen")
        return {"ok": True}

    def leave(self):
        """The player quit Third Hand and Live is closed. Setup takes over, and this Third Hand ends without waiting."""
        with self.lock:
            release = self._wanted(self.clock())
        if release and self.ready == release["sha"] and not self.work:
            self._install(release, "quit")

    def turn(self, on):
        with self.lock:
            self.on = on
            self.asked = 0  # Turning it on looks now.
            try:
                self._save()
            except OSError:
                return {"ok": False, "error": "This lasts until Third Hand closes. Its folder can’t be written to."}
        return {"ok": True}
