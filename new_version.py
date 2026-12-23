"""Tells the player that a newer StageRig is out. It looks and links, and never downloads or installs anything.

Only the pairing window on the PC asks for this, so StageRig looks while that window is open and at no other time.
"""

import glob
import http.client
import os
import re
import sys
import threading
import time
import urllib.request

from library import atomic_write_json, parse_json, read_json

API = "https://api.github.com/"
RELEASES = API + "repos/brahimxallal/StageRig/releases?per_page=30"
PAGE = "https://github.com/brahimxallal/StageRig/releases/tag/"
DAY = 24 * 3600
LIMIT = 1024 * 1024  # 30 releases with today's texts are about 150 KB.
PATIENCE = 10  # Seconds.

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
    """Newer than this StageRig. A beta is only for someone who already runs a beta."""
    return order(tag) > order(own) and ("-beta." not in tag or "-beta." in own)


def newest(releases, own):
    """The tag to tell about, or "". A final version goes before any beta, so that nobody is kept on betas."""
    if not isinstance(releases, list):
        raise ValueError("Expected a list of releases")
    tags = []
    for release in releases:
        if not isinstance(release, dict) or release.get("draft") is not False:
            continue
        tag = release.get("tag_name")
        # A final number that is still marked as a pre-release isn't meant for everyone yet.
        if suits(tag, own) and ("-beta." in tag or release.get("prerelease") is False):
            tags.append(tag)
    return max(tags, key=lambda tag: ("-beta." not in tag, order(tag)), default="")


class SameHost(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """GitHub redirects after a repository was renamed. Any other place is an error."""
        return super().redirect_request(req, fp, code, msg, headers, newurl) if newurl.startswith(API) else None


def ask(clock=time.monotonic):
    """GitHub's list of releases. The request names StageRig, because GitHub refuses one without a name."""
    request = urllib.request.Request(RELEASES, headers={"User-Agent": "StageRig",
                                                        "Accept": "application/vnd.github+json"})
    until = clock() + PATIENCE  # The timeout below is for each read. A trickle needs a limit for all of them.
    data = b""
    with urllib.request.build_opener(SameHost).open(request, timeout=PATIENCE) as answer:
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
    return "StageRig-Setup.exe" if installed else "StageRig.exe"


class NewVersion:
    """Kept in its own small file: the choice belongs to this PC, not to the rig that phones share and export."""

    def __init__(self, path, release, ask=ask, clock=time.time):
        self.path, self.ask, self.clock = path, ask, clock
        self.own = "v" + release.replace(" beta ", "-beta.")
        self.file = download_name()
        self.lock = threading.Lock()  # Never held while GitHub is asked.
        self.looking = False
        self.on, self.asked, self.latest = True, None, ""
        try:
            saved = read_json(path, 10_000)
            self.on, self.asked, self.latest = saved["on"] is True, float(saved["asked"]), saved["latest"]
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            self.on = False  # The player may have turned it off, so don't look.

    def _save(self):
        atomic_write_json(self.path, {"on": self.on, "asked": self.asked, "latest": self.latest})

    def page(self, busy):
        """What the pairing window shows. It calls this every few seconds, and that starts a look when one is due."""
        with self.lock:
            now = self.clock()
            if self.on and self.asked is None:
                # The window says that StageRig looks before it does so for the first time, a day from now.
                self.asked = now
                try:
                    self._save()
                except OSError:
                    pass
            # A date in the future comes from a wrong clock.
            elif self.on and not busy and not self.looking and not 0 <= now - self.asked < DAY:
                self.asked, self.looking = now, True
                threading.Thread(target=self._look, name="new-version", daemon=True).start()
            tag = self.latest if self.on and suits(self.latest, self.own) else ""
            return {"on": self.on, "release": tag[1:].replace("-beta.", " beta "), "page": tag and PAGE + tag,
                    "file": self.file}

    def _look(self):
        try:
            with self.lock:
                self._save()  # First. A PC that can't note it doesn't ask, or it would ask at every start.
            latest = newest(self.ask(), self.own)
            with self.lock:
                self.latest = latest
                self._save()
        except (OSError, ValueError, http.client.HTTPException):
            pass  # Offline, refused or not understood. Nobody needs to hear about that at a gig.
        finally:
            self.looking = False

    def turn(self, on):
        with self.lock:
            self.on = on
            self.asked = 0  # Turning it on looks now.
            try:
                self._save()
            except OSError:
                return {"ok": False, "error": "This lasts until StageRig closes. Its folder can't be written to."}
        return {"ok": True}
