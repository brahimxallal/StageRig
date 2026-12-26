"""Which song is on in Ableton Live, and which one comes next.

Active is only what Live itself reports. Next is one wish of the player, and it changes nothing until Live has done it.
Live gets one request at a time. Every request has a number and Live tells what became of it, so a lost packet is sent
again without doing anything twice."""

import json
import random
import re
import time

from library import short, tidy


LOST = 0.5       # seconds after which a state of Live that doesn't know our request means the request is lost
PLAY = 20.0      # seconds a tap on Play counts while Live is still busy with something else
SILENT = 60.0    # seconds Live may be silent while it adds a recording
KEEP = 300       # names that Live takes in one request
NOTE = 8.0       # seconds a passing sentence stays
NAME = 32        # letters in the name of a track, whole words

LOAD, FOLLOW = "Play", "Follow this chart"
CLOSED = "Close and reopen Ableton Live once, then tap Play. If this stays, open Third Hand on the PC."
KNOWN = {"session", "n", "plays", "free", "take", "clip", "data", "active", "songs", "work", "done"}

# What the player reads when a song can't be loaded, and the text of the one button. X stands for a name from Live.
TEXTS = {
    "playing": ("Live is playing. Stop it, then tap Play.", LOAD),
    "take": ("Finish the take first, then tap Play.", LOAD),
    "two": ("This song is in Live twice. Delete one of the two tracks, then tap Play.", LOAD),
    "double": ("The recording on the track X would play at the same time. Mute that track in Live, then tap Play.", LOAD),
    "found": ("This recording is already in Live on the track X. Tap Follow this chart to use it.", FOLLOW),
    "room": ("Live has no room for another track. Delete a track in Live, then tap Play.", LOAD),
    "file": ("The recording is missing on this PC. Get the song again.", ""),
    "import": ("Live couldn't add the recording. Tap Play to try again.", LOAD),
    "cut": ("Live cut the recording. Turn off Auto-Warp Long Samples in Live's settings, then tap Play.", LOAD),
    "clip": ("This version of Live can't add the recording by itself. Update Live 12, or drop the recording at bar 1 on "
             "an empty audio track, then tap Follow this chart.", FOLLOW),
    "data": ("This version of Live can't keep track of songs. Drop the recording at bar 1, then tap Follow this chart.",
             FOLLOW),
    "none": ("Third Hand isn't running inside Live. Drop the recording at bar 1, then tap Follow this chart.", FOLLOW),
    "gone": ("The recording isn't in Live yet. Drop it at bar 1, then tap Follow this chart.", FOLLOW),
    "moved": ("The recording isn't at bar 1. Move it there in Live, then tap Follow this chart.", FOLLOW),
    "shared": ("The track of the recording has something else on it. Drop it on an empty audio track, "
               "then tap Follow this chart.", FOLLOW),
    "switch": ("Live didn't switch to this song. Nothing was changed. Tap Play to try again.", LOAD),
    "uncertain": ("Check tracks in Live.", LOAD),
    "failed": ("Live couldn't do that. Check Live, then tap Play.", LOAD),
    "set": ("Another Live set was opened. Tap Play to add the song there.", LOAD),
    "lost": ("Live didn't answer. Check Live, then tap Play.", LOAD),
    "old": (CLOSED, LOAD),
    "offline": ("Live isn't connected. The song is ready.", ""),
}
CHECKS = {
    "gone": ("The recording of this song was removed in Live.", "Add a new copy"),
    "moved": ("The recording of this song was moved in Live.", "Add a new copy"),
    "changed": ("The recording of this song was changed in Live.", "Add a new copy"),
    "routed": ("The output of this song's track was changed in Live.", "Use it anyway"),
}
SHORT = {   # the same for actions without a Load button
    "playing": "Live is playing. Stop it first.",
    "take": "Finish the take first.",
    "warp": "This recording can't follow Live's tempo. It keeps its own.",
    "lost": "Live didn't answer. Try again.",
}
JOIN = {    # the same in the row of a song that couldn't join the set by itself
    "room": "Live has no room for another track.",
    "import": "Live couldn't add the recording. Tap Play to try again.",
    "cut": "Live cut the recording. Turn off Auto-Warp Long Samples in Live's settings, then tap Play.",
}
TROUBLE = {
    "gone": "The recording of this song was removed in Live. Tap Play on the song to add it again.",
    "moved": "The recording of this song was moved in Live. Tap Play on the song to add it again.",
    "changed": "The recording of this song was changed in Live. Tap Play on the song to add it again.",
    "two": "Two songs are on in Live. Mute one of them there, or tap Play on a song.",
    "tempo": "The tempo was changed in Live. Tap Play on the song to set it back.",
}
LEAVE = {   # why a song can't be deleted now. The first two are questions.
    "changed": "You worked on this song's track in Live. It would go too.",
    "takes": "This song has X takes. They stay in Live, muted.",
    "found": "This recording is also on the track X in Live. Delete it there first.",
    "two": "This song is in Live twice. Delete one of the two tracks there first.",
    "playing": "Live is playing. Stop it first.",
    "take": "Finish the take first.",
    "lost": "Live didn't answer. Try again.",
    "offline": "Live isn't connected any more. Try again.",
    "set": "Another Live set was opened. Try again.",
    "busy": "Live is still loading. Try again in a moment.",
    "reading": "Still reading your Live set. Try again in a moment.",
    "old": "Close Ableton Live and open it again, then delete the song.",
    "failed": "Live couldn't delete this song. Check Live, then try again.",
}
# A tap must answer the question that is on the page now. These codes are such questions.
QUESTIONS = ("other", "check", "found", "clip", "data", "none", "gone", "moved", "shared")
HARMLESS = ("muted", "soloed", "routed")   # the song isn't heard as usual, but its chart still fits


def track_name(title, artist=""):
    """What the track of a song is called in Live: what the pages call the song, short enough to be read there."""
    # For a "Topic" channel, tidy() takes nothing from the title that isn't the artist. "Angie - Acoustic" stays whole.
    name = short(tidy(title, (artist or "?") + " - Topic")[0])
    kind, name = " (%s)" % name["kind"] if name["kind"] else "", name["title"]
    if len(name + kind) > NAME:
        room = NAME - len(kind)
        cut = name[:room + 1].rsplit(" ", 1)[0][:room]
        cut = re.sub(r"\s*[(\[][^)\]]*$", "", cut) or cut   # A bracket that doesn't close any more
        name = re.sub(r"[\s,;:&/|(\[–—-]+$", "", cut) or cut
    # Live turns a "#" in front into the number of the track: https://www.ableton.com/en/manual/mixing/ 18.2
    return (name.lstrip("# ") or name) + kind


def _words(code, detail):
    """The sentence and the button for a code of Live."""
    if code == "other":
        names = [str(name) for name in detail.get("music", ())] if isinstance(detail, dict) else []
        if names:
            music = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
            return ("This Live set already has music on %s. It would play along with the song." % music, "Play anyway")
        return "This Live set changes its tempo by itself. The chart may not fit.", "Play anyway"
    if code == "check":
        return CHECKS.get(detail, CHECKS["changed"])
    if code == "cue":
        text, button = TEXTS["switch"]
        return ("Turn off Loop in Live, then tap Play." if detail == "loop" else text), button
    text, button = TEXTS.get(code, TEXTS["failed"])
    return text.replace("X", str(detail)) if code in ("double", "found") else text, button


def _valid(state):
    """Reject incomplete messages before replacing a confirmed song."""
    if not isinstance(state, dict) or not KNOWN <= state.keys():
        return False
    if not all(type(state[k]) is int and state[k] >= 0 for k in ("session", "n", "plays")):
        return False
    if not all(type(state[k]) is bool for k in ("free", "take", "clip", "data")):
        return False
    for key, size in (("songs", 2), ("done", 3)):
        rows = state[key]
        if not isinstance(rows, list) or any(not isinstance(row, list) or len(row) != size for row in rows):
            return False
    if any(not isinstance(name, str) or not isinstance(code, str) for name, code in state["songs"]):
        return False
    for number, code, detail in state["done"]:
        if type(number) is not int or not isinstance(code, str):
            return False
        if isinstance(detail, dict):
            if code != "other" or not isinstance(detail.get("music", []), list):
                return False
        elif not isinstance(detail, str):
            return False
    if not isinstance(state.get("can", []), list):
        return False
    work = state["work"]
    if work is not None and not (isinstance(work, list) and len(work) == 3 and type(work[0]) is int):
        return False
    active = state["active"]
    return active is None or (isinstance(active, dict) and
                               {"file", "title", "bpm", "beats", "meter", "follows", "ok", "why", "meter_ok"}
                               <= active.keys() and isinstance(active["file"], str)
                               and isinstance(active["why"], str) and isinstance(active["title"], str)
                               and type(active["beats"]) in (int, float) and type(active["bpm"]) in (int, float)
                               and isinstance(active["meter"], list) and len(active["meter"]) == 2
                               and all(type(active[k]) is bool for k in ("ok", "follows", "meter_ok")))


class LiveSongs:
    """Every call happens with the controller's lock held. Nothing here waits, reads the disk or starts a thread."""

    def __init__(self, send, library, changed, clock=time.monotonic):
        self._send_osc, self.library, self.changed, self.clock = send, library, changed, clock
        self._number = random.randrange(1, 2 ** 30)
        self._seen = set()
        self._past_sets = set()
        self._session = None            # the script in Live; another set or a restart of Live makes a new one
        self._count = 0                 # number of its last state, to drop a packet that was overtaken
        self._live = None               # its last state, None without a connection
        self._heard = 0.0
        self._next = self._out = self._active = self._manual = self._run = None
        self._keep = []                 # files that were put into the set together
        self.listed = lambda: ()        # versions of the songs of the open list
        self.tuned = lambda song: ""    # key and octaves of a song, as Live's part takes them with a request
        self.on = lambda song: None     # is told which song is on, so that key and octaves go with it
        self._better = None             # version and numbers that Live was asked to take over
        self._leaving = None            # the song that the player deletes
        self.deleted = set()            # they left Live for good, and the library needs a moment for their files
        self._misses = {}               # version -> why it couldn't join the open set
        self._message, self._note, self._note_until = "", "", 0.0
        self._uncertain = False         # after a failed way back nothing loads without a tap
        self._told = None
        self._forget_bridge()

    def _version(self, version_id):
        """What Live can load. A song that the player just deleted doesn't come back, whoever still asks for it."""
        return None if version_id in self.deleted else self.library.version(version_id)

    def send(self, *args):
        try:
            self._send_osc(*args)
        except OSError:
            pass  # A later status, not a successful send, confirms delivery.

    def _forget_bridge(self):
        self._bridge = ""               # Third Hand's part in Live: "" not known yet, "new", "old" or "none"
        self._polls = self._missing = 0
        self._alive = self._playing = False

    # What comes from Live

    def receive(self, address, args):
        """Looks at every packet. True if it was only meant for songs."""
        if address == "/stagerig/stat_song":
            try:
                state = json.loads(args[1]) if len(args) == 2 and args[0] == 1 else {}
            except (TypeError, ValueError, RecursionError):
                state = {}
            if _valid(state):
                self._read(state)
                self._tell()
            return True
        if address == "/stagerig/song":
            if len(args) > 1 and args[0] == 0 and self._out and args[1] == self._out["number"]:
                self._out["refused"] = True   # Live was busy, or can't read it. The next state decides
            return True
        if address == "/stagerig/status":
            self._missing = 0
            self._polls += 1
            if self._polls > 3 and self._bridge != "new":
                self._bridge = "old"    # it answers, but it has never heard of songs
                self._tell()
        elif address.startswith("/live/"):
            self._alive = True
            if address == "/live/song/get/is_playing" and args:
                self._playing = bool(args[-1])
        return False

    def poll(self):
        """Once a second."""
        if self.clock() >= self._note_until:
            self._note = ""
        if self._alive and not self._bridge:
            self._missing += 1          # silence alone proves nothing, but here only Third Hand's part is silent
            if self._missing > 4:
                self._bridge = "none"
        self._alive = False
        self._stop_timeout()
        self._go_on()
        self._tell()

    def sync(self):
        """After connecting: Live says at once what is on."""
        self.send("/stagerig/stat*")

    def reset(self):
        """The connection is lost. The last song stays, but nothing loads by itself any more."""
        self._live = None
        self._forget_bridge()
        self._lose_permit()
        if self._next and self._next["quiet"]:
            self._next = None
        if self._next and self._next["state"] == "loading":
            self._next["state"] = "prepared"
        if self._out:
            self._out["again"] = False  # if Live never got it, the player decides
        self._stop_run("Live isn't connected.")
        self._left("offline")
        self._tell()

    def expire(self):
        """What was tapped before must not load by itself any more."""
        self._lose_permit()
        self._stop_run("")
        if self._out and self._out["request"]:
            self._cancel()
        self._tell()

    def _permit(self, go):
        """The moment of a tap decides. Without Play, Live must stand still, and its count of starts must not change."""
        if not self._live or self._live["take"]:
            return None
        if go:
            return "now", self.clock() + PLAY
        return self._now() if self._live["free"] and not self._uncertain else None

    def _allowed(self, song):
        """Whether that still holds."""
        live = self._live
        if song["go"]:
            return not live["take"] and self.clock() < song["permit"][1]
        return live["free"] and song["permit"] == self._now()

    def _stop_timeout(self):
        song = self._next
        if song and song["permit"] and song["go"] and self.clock() >= song["permit"][1]:
            self._lose_permit()

    def _lose_permit(self):
        """A song that wasn't sent to Live yet waits for a tap from now on. A quiet one only joins the set."""
        song = self._next
        if song and song["permit"]:
            song["permit"] = None
            if song["quiet"]:
                self._next = None
                self.add(song["id"])
            elif song["state"] == "loading":
                song["state"] = "prepared"

    def _read(self, live):
        """A new state of the script in Live."""
        new = live["session"] != self._session
        if live["session"] in self._past_sets or not new and live["n"] < self._count:
            return
        first = self._session is None
        if new and not first:
            self._past_sets.add(self._session)
        self._stop_timeout()
        self._live, self._heard, self._bridge = live, self.clock(), "new"
        self._session, self._count = live["session"], live["n"]
        if new:
            self._other_set(first)
        # Live runs, or ran since the tap: what was allowed then is over.
        song = self._next
        if song and song["permit"] and not self._allowed(song):
            self._lose_permit()
        self._read_active()
        song = self._live["active"] or self._manual  # Its key counts, also while something about it is wrong in Live.
        self.on(self._own(song["file"]) if song else "")
        for version_id in self._in_live():
            self._misses.pop(version_id, None)
        if self._out:
            if live["take"] or not self._out["along"] and (self._out["plays"] != live["plays"] or not live["free"]):
                self._out["again"] = False
            self._follow_request()
        self._go_on()

    def _other_set(self, first):
        """The old set is gone, with everything Live was asked to do there."""
        out, self._out = self._out, None
        self._manual, self._uncertain, self._note = None, False, ""
        self._keep, self._misses, self._better = [], {}, None
        self._stop_run("Another Live set was opened.")
        self._left("set")
        if first:
            return
        self._lose_permit()
        song = self._next
        if song and song["state"] in ("prepared", "loading"):
            sent = song["state"] == "loading" or out and out["request"] == song["request"]
            # What was asked and agreed to was about the old set.
            song.update(state="prepared", do="load", agree="", code="", message="", button="")
            if song["quiet"]:
                self._next = None
            elif sent:
                self._wait("set")

    def _read_active(self):
        song = self._live["active"]
        self._active, self._message = None, ""
        if song is None:
            return
        self._manual = None
        if not song["ok"] and song["why"] not in HARMLESS:
            self._message = TROUBLE.get(song["why"], TEXTS["uncertain"][0])
            return
        version_id = self.library.by_file(song["file"])
        version = version_id and self.library.version(version_id) or {}
        self._active = {"id": version_id, "file": song["file"], "title": version.get("title", song["title"]),
                        "artist": version.get("artist", ""), "key": version.get("key", ""),
                        "revision": version.get("revision", ""), "bpm": song["bpm"], "beats": song["beats"],
                        "meter": song["meter"], "follows": song["follows"], "ok": song["ok"], "why": song["why"],
                        "meter_ok": song["meter_ok"]}

    # One request at a time

    def _send(self, do, request=None, version=None, agree="", go="", **more):
        self._number = self._number % (2 ** 31 - 1) + 1
        order = dict(more, session=self._session, do=do, agree=agree)
        if go:
            order[go] = True
        if version:
            keep = self._needed()
            # Live removes the songs that nobody needs only if it hears of every one that is needed.
            order.update(plays=self._live["plays"], preload=self._keep,
                         keep=[name for name in keep if name not in self._keep][:KEEP - len(self._keep)],
                         tidy=len(keep) <= KEEP and not self._live.get("more"), title=track_name(version["title"], version["artist"]),
                         **{key: version[key] for key in ("file", "bytes", "seconds", "bpm", "beats", "meter")})
            if do in ("load", "place") and self._can("shift"):
                order["shift"] = self.tuned(self._own(version["file"]))
        self._out = {"number": self._number, "do": do, "request": request, "version": version and version["id"],
                     "go": go, "along": do == "prepare" or bool(go),
                     "text": json.dumps(order), "plays": self._live["plays"],
                     "at": 0.0, "tries": 0, "again": True, "cancel": False, "refused": False}
        self._post(self._out)

    def _needed(self):
        """Files of the songs that stay in the set: put in together, in the open list, or still to be added."""
        wanted = set(self.listed())
        if self._run and self._run["running"]:
            wanted.update(self._run["ids"])
        keep = set(self._keep)
        for name, _ in self._live["songs"]:
            if self.library.by_file("StageRig-%s.wav" % name) in wanted:
                keep.add(name)
        return sorted(keep)

    def _post(self, out):
        out["at"] = self.clock()
        out["tries"] += 1
        self.send("/stagerig/song", out["number"], out["text"])

    def _cancel(self):
        """Live may already be at it, so the answer still counts."""
        out = self._out
        if out and out["do"] in ("load", "place", "prepare"):
            out.update(again=False, cancel=True, at=self.clock())
            self._number = self._number % (2 ** 31 - 1) + 1
            self.send("/stagerig/song", self._number,
                      json.dumps({"session": self._session, "do": "cancel", "about": out["number"]}))

    def _follow_request(self):
        """Finds out from Live's state what became of the request."""
        out, live = self._out, self._live
        for number, code, detail in live["done"]:
            if number == out["number"]:
                self._out = None
                self._ended(out, code, detail)
                return
        if live["work"]:
            if out["cancel"] and live["work"][0] == out["number"] and self.clock() - out["at"] >= LOST:
                self._cancel()          # the first cancel may be lost
            return
        if self.clock() - out["at"] < LOST:
            return                      # this state was on its way before the request
        if out["again"] and out["tries"] < 5:
            self._post(out)
        else:
            self._out = None
            self._ended(out, "cancelled" if out["cancel"] else "old" if out["refused"] else "lost", "")

    def _ended(self, out, code, detail):
        if code == "uncertain":
            self._uncertain = True
            self._lose_permit()
        elif not code and out["do"] in ("load", "place"):
            self._uncertain = False
        if out["do"] == "prepare":
            self._prepared(out, code)
        elif out["do"] == "remove":
            self._left(code, detail)
        elif out["do"] == "renew":
            if code in ("playing", "played", "take", "lost"):
                self._better = None     # next time Live stands still
        elif out["do"] in ("follow", "close"):
            if code:
                self._say(SHORT.get(code) or _words(code, detail)[0])
        elif self._next and (self._next["request"] == out["request"]
                             or not code and self._next["id"] == out["version"] and self._next["go"] == out["go"]):
            if not code or code == "uncertain" and self._is_on(self._next["id"]):
                self._next = None       # it is Active now
            elif code in ("playing", "played", "cancelled"):
                self._next.update(state="prepared", permit=self._next["quiet"] or None)
                self._lose_permit()
            else:
                self._wait(code, detail)

    def _go_on(self):
        """The next step, if there is one: first the player's song, then one that has to leave, then Prepare in Live."""
        if self._live and not self._load() and not self._out:
            if self._leaving and not self._live["work"]:
                self._send("remove", agree=self._leaving["agree"], file=self._leaving["file"])
            elif self._run:
                self._prepare_one()
            if not self._out:
                self._renew()

    def _can(self, what):
        return what in self._live.get("can", ())

    # The next song

    def _now(self):
        return self._session, self._live["plays"]

    def _is_on(self, version_id):
        return bool(self._active and self._active["ok"] and self._active["id"] == version_id)

    def _wait(self, code, detail=""):
        """The song stays ready, and the player reads what to do."""
        text, button = _words(code, detail)
        if self._next["quiet"]:         # nobody tapped Play yet, so nobody is asked anything
            self._next.update(permit=True)
            return self._lose_permit()
        self._next.update(state="prepared" if button else "failed", permit=None, code=code, message=text, button=button)

    def _load(self):
        """Sends the chosen song to Live as soon as nothing speaks against it. False if it only waits for a tap."""
        song, live, out = self._next, self._live, self._out
        if not song or not song["id"] or not song["permit"]:
            return False
        version = self._version(song["id"])
        blocked = ""
        if version is None:
            blocked = "file"
        elif not live["data"]:
            blocked = "data"
        elif not live["clip"] and song["do"] == "load" and song["id"] not in self._in_live():
            blocked = "clip"
        if blocked:
            self._wait(blocked)
            return False
        song["state"] = "loading"
        if out and out["request"] and out["version"] == song["id"] and out["go"] == song["go"] and not out["cancel"]:
            song["permit"] = None
            out["request"] = song["request"]    # Live is at this very song already
        elif out or live["work"]:
            if out and not out["cancel"] and out["version"] != song["id"]:
                self._cancel()          # the player's song goes first, but Live has to answer before
        elif self._allowed(song):
            song["permit"] = None
            self._send(song["do"], song["request"], version, song["agree"], song["go"])
        return True

    def perform(self, kind, body):
        """A tap. False if it isn't about songs, ValueError with a sentence for the player if it can't be done.

        go says what else Live does with a song: "play" stops, switches and plays it, "stop" only stops and switches.
        Without it a song becomes active only while Live stands still. A quiet one never asks anything: if it can't
        become active now, it joins the set as a muted track.
        """
        do = {"chooseSong": self._choose, "loadSong": self._tap, "cancelSong": self._drop, "closeSong": self._close,
              "followTempo": self._follow, "prepareInLive": self._prepare, "stopPrepare": self._stop}.get(kind)
        if do is None:
            return False
        do(body)
        self._tell()
        return True

    @staticmethod
    def _request(body):
        request = body.get("request")
        if not isinstance(request, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request):
            raise ValueError("Tap the song again.")
        return request

    def _choose(self, body):
        request = self._request(body)
        if request in self._seen:
            return                      # the same tap once more, its answer was lost
        version_id, title = body.get("id"), body.get("title")
        if version_id is not None and (not isinstance(version_id, str) or self._version(version_id) is None):
            raise ValueError(TEXTS["file"][0])
        self._seen.add(request)
        self._misses.pop(version_id, None)
        go = body.get("go") if body.get("go") in ("play", "stop") else ""
        if self._out and self._out["request"] and self._out["version"] != version_id:
            self._cancel()
        before = self._next
        self._next = {"request": request, "id": None, "title": str(title or ""), "artist": "", "state": "preparing",
                      "code": "", "message": "", "button": "", "do": "load", "agree": "", "go": go,
                      "quiet": body.get("quiet") is True, "permit": self._permit(go)}
        if version_id is not None:
            self.ready(request, version_id)
        if before and before["quiet"] and before["id"] not in (None, version_id):
            self.add(before["id"])      # it still joins the set, after the player's song

    def ready(self, request, version_id):
        """The song is prepared. An answer for a song that nobody waits for any more changes nothing."""
        song = self._next
        if not song or song["request"] != request or song["state"] != "preparing":
            return
        version = self._version(version_id)
        if version is None:
            self._wait("file")
        elif self._live and not self._live["free"] and self._is_on(version_id) and not song["go"]:
            self._next = None           # it is playing right now
        else:
            song.update(id=version_id, title=version["title"], artist=version["artist"], state="prepared", message="")
            if song["go"] and song["permit"]:
                song["permit"] = self._permit(song["go"])
            elif song["quiet"] and not song["permit"]:
                self._next = None
                self.add(version_id)
            self._go_on()
        self._tell()

    def failed(self, request, message):
        song = self._next
        if song and song["request"] == request and song["state"] == "preparing":
            song.update(state="failed", message=message, permit=None)
            self._tell()

    def progress(self, request, message):
        song = self._next
        if song and song["request"] == request and song["state"] == "preparing":
            song["message"] = message
            self._tell()

    def _tap(self, body):
        """The one button of Next plays the song. It counts only for the song and the question that the player saw."""
        request, song, agree = self._request(body), self._next, body.get("agree", "")
        if not song or song["request"] != request:
            raise ValueError("This song was replaced.")
        if song["state"] == "loading":
            return
        if song["state"] != "prepared":
            raise ValueError("This song isn't ready yet." if song["state"] == "preparing" else "Choose the song again.")
        code = self._shown(song)[0]
        if agree != code and (agree in QUESTIONS or code in QUESTIONS):
            raise ValueError("Something changed in Live. Look at the song again.")
        if code in ("data", "none"):
            self._by_hand(song)
            return
        if code == "old" or not self._live:
            raise ValueError(_words("old" if code == "old" else "offline", "")[0])
        if code in ("other", "check"):
            song["agree"] = (song["agree"] + " " + code).strip()   # Live can ask both, one after the other
        elif code in QUESTIONS:
            song["do"] = "place"
        if self._live["take"]:
            raise ValueError(TEXTS["take"][0])
        song["go"] = song["go"] or "play"
        song.update(code="", message="", button="", state="loading", permit=self._permit(song["go"]))
        self._go_on()

    def _drop(self, body):
        if self._next and self._next["request"] == self._request(body):
            if self._out and self._out["request"]:
                self._cancel()          # also one that went out for an earlier tap on this song
            self._next = None
            self._go_on()

    def _by_hand(self, song):
        """Live can't tell Third Hand what is on, so the player says it. Only tempo, meter and position are set."""
        if self._playing or self._live and not self._live["free"]:
            raise ValueError("Live is playing. Stop it, then tap Follow this chart.")
        version = self.library.version(song["id"])
        if version is None:
            raise ValueError(TEXTS["file"][0])
        self.send("/live/song/set/current_song_time", 0.0)
        self.send("/live/song/set/tempo", float(version["bpm"]))
        self.send("/live/song/set/signature_numerator", int(version["meter"][0]))
        self.send("/live/song/set/signature_denominator", int(version["meter"][1]))
        self._active = None
        self._manual = {key: version[key] for key in
                        ("id", "file", "title", "artist", "key", "revision", "bpm", "beats", "meter")}
        self._manual.update(follows=False, ok=True, why="", meter_ok=True)
        self._next = None

    # The song that is on

    def _own(self, file):
        """What key and octaves belong to: the recording at its pitch. A better version of a song keeps them."""
        version_id = self.library.by_file(file)
        about = version_id and self.library.about(version_id)
        return "%s %+d" % (about["recording"], about["pitch"]) if about else file

    def _renew(self):
        """The analysis of the song that is on ended after it came into Live. It gets the better numbers while Live rests."""
        song, live = self._active, self._live
        version = song and song["ok"] and self.library.version(song["id"])
        if (not version or not live["free"] or live["work"] or live.get("review") or self._next or self._uncertain
                or not self._can("renew")):
            return
        numbers = [version[key] for key in ("bpm", "beats", "meter")]
        if numbers != [song[key] for key in ("bpm", "beats", "meter")] and self._better != (song["id"], numbers):
            self._better = song["id"], numbers
            self._send("renew", version=version)

    def remove(self, version_id, agree="", ended=lambda code, text: None):
        """The player deletes a song, so its track leaves Live first.

        `ended` is called once, now or later, and always with the controller's lock held: with "" when nothing of the
        song is left in the open set, else with a code and a sentence. "takes" and "changed" are questions. To say yes,
        call this again with these words in `agree`."""
        live, version, song = self._live, self.library.version(version_id), self._next
        named = ["StageRig-%s.wav" % name for name, _ in live["songs"]] if live else []
        file = version["file"] if version else next((name for name in named if self.library.by_file(name) == version_id), "")
        code = ""
        if not live:
            code = "old" if self._bridge else "reading" if self._alive else ""   # else Live is closed
        elif not file or file not in named and not self._can("remove"):
            live = None                 # Nothing in the open set belongs to it.
        elif self._leaving or song and song["id"] == version_id and song["state"] == "loading":
            code = "busy"
        elif live["take"] or not live["free"] and file in named:
            code = "take" if live["take"] else "playing"
        elif not self._can("remove"):
            code = "old"
        if code or not live:
            return ended(code, code and LEAVE[code])
        run, out = self._run, self._out
        if run and not (out and out["version"] == version_id):
            run["ids"] = run["ids"][:run["at"]] + [i for i in run["ids"][run["at"]:] if i != version_id]
        self._leaving = {"file": file, "agree": agree, "ended": ended}
        self._go_on()

    def _left(self, code, detail=""):
        song, self._leaving = self._leaving, None
        if not song:
            return
        if not code:
            self._keep = [name for name in self._keep if name != song["file"][9:21]]
        text = LEAVE.get(code, LEAVE["failed"]) if code else ""
        if code == "takes" and detail == "1":
            text = "This song has 1 take. It stays in Live, muted."
        song["ended"](code, text.replace("X", str(detail)))

    def _rest(self):
        """For the actions that need Live to stand still and to be free."""
        if not self._live:
            raise ValueError("Live isn't connected.")
        if not self._live["free"]:
            raise ValueError("Live is playing. Stop it first.")
        if self._out or self._live["work"]:
            raise ValueError("Live is still loading. Try again in a moment.")

    def _close(self, body):
        if self._manual:
            self._manual = None
        elif self._live and self._live["active"]:
            self._rest()
            self._send("close")

    def _follow(self, body):
        if type(body.get("on")) is not bool:
            raise ValueError("Tap Follow Live's tempo again.")
        if not self._active:
            raise ValueError("Load a song first.")
        self._rest()
        self._send("follow", on=body["on"])

    # Songs that join the set as muted tracks, also while Live plays

    def add(self, version_id):
        """A song that was just downloaded. Without a set that can take it, Play adds it later."""
        if not self._live or self._reach() or not self._live["clip"] or version_id in self._in_live():
            return
        run = self._run
        if run and run["running"]:
            if version_id not in run["ids"][run["at"]:]:
                run["ids"].append(version_id)
        else:
            self._run = {"ids": [version_id], "at": 0, "missed": 0, "running": True, "message": "", "all": False}
        self._misses.pop(version_id, None)
        self._go_on()

    def _prepare(self, body):
        ids = body.get("ids")
        if not isinstance(ids, list) or not 1 <= len(ids) <= 100 or not all(isinstance(i, str) for i in ids):
            raise ValueError("Choose up to 100 songs.")
        code = self._reach()
        if self._run and self._run["running"]:
            raise ValueError("Stop preparing songs first.")
        if code or not self._live["clip"]:
            raise ValueError({"offline": "Live isn't connected.", "none": "Third Hand isn't running inside Live.",
                              "old": "Close and reopen Ableton Live once. If this stays, open Third Hand on the PC."}.get(
                                  code, "This version of Live can't add recordings by itself."))
        ids = list(dict.fromkeys(ids))
        songs = [self.library.version(i) for i in ids]
        new = [song["file"][9:21] for song in songs if song]
        self._keep = (new + [name for name in self._keep if name not in new])[:KEEP]  # An earlier list stays ready too.
        self._run = {"ids": ids, "at": 0, "missed": 0, "running": True, "message": "", "all": True}
        self._go_on()

    def _prepare_one(self):
        """Adds the next song of the list that isn't in Live yet."""
        run = self._run
        while run["running"] and self._live and not self._live["work"] and not self._live["take"]:
            if run["at"] == len(run["ids"]):
                self._stop_run("")
                return
            version = self._version(run["ids"][run["at"]])
            if version is None:
                run["missed"] += 1
            elif version["id"] not in self._in_live():
                self._send("prepare", version=version)
                return
            run["at"] += 1

    def _prepared(self, out, code):
        run = self._run
        if not run or not run["running"] or run["ids"][run["at"]] != out["version"]:
            return
        if code in ("cancelled", "take"):
            return                      # it made room for the player's song or for a take, and comes again
        run["at"] += 1
        run["missed"] += bool(code)
        if code:
            self._misses[out["version"]] = JOIN.get(code, "Live couldn't add this song. Tap Play to see why.")
        if run["all"] and code in ("room", "lost", "old", "uncertain"):
            self._stop_run("Live has no room for more tracks." if code == "room" else "Live didn't finish. Check Live.")

    def _stop_run(self, message):
        if self._run and self._run["running"]:
            self._run.update(running=False, message=message)
            if self._out and self._out["do"] == "prepare" and self._live:
                self._cancel()

    def _stop(self, body):
        self._stop_run("")

    # What the server and the page see

    def busy(self):
        """Live may be silent for a while because it adds a recording. That is no lost connection."""
        if not self._live or self.clock() - self._heard >= SILENT:
            return False
        work = self._live["work"]
        if work:
            return work[2] == "import"
        # The push just before the blocking call may also have been lost.
        return bool(self._out and self._out["do"] in ("load", "prepare"))

    def coming(self):
        """Whether a song that nobody tapped Play for is on its way to become the active one. The pages don't see it."""
        return bool(self._next and self._next["quiet"])

    def active_id(self):
        song = self._active or self._manual
        return song and song["id"]

    def span(self):
        """Where the active song lies in the Arrangement."""
        song = self._active
        return {"id": song["id"], "song": song["file"], "title": short(song["title"])["title"], "start": 0.0,
                "end": song["beats"]} if song else None

    def _reach(self):
        """Why Third Hand can't manage songs in Live right now, or an empty string."""
        if self._live:
            return "" if self._live["data"] else "data"
        return self._bridge or "offline"

    def _shown(self, song):
        """Code, sentence and button of a song that waits. What passes by itself is not stored."""
        if song["code"] or song["state"] != "prepared":
            return song["code"], song["message"], song["button"]
        code = self._reach()
        if not code and self._live["take"]:
            code = "take"
        return (code,) + (_words(code, "") if code else ("", LOAD))

    def _in_live(self):
        ids = []
        for name, state in self._live["songs"] if self._live else ():
            version_id = state in ("on", "ready") and self.library.by_file("StageRig-%s.wav" % name)
            if version_id:
                ids.append(version_id)
        return ids

    def _say(self, text):
        self._note, self._note_until = text, self.clock() + NOTE

    def state(self):
        song, run = self._next, self._run
        shown = None
        if song:
            shown = {key: song[key] for key in ("request", "id", "title", "artist", "state")}
            shown["code"], shown["message"], shown["button"] = self._shown(song)
            if song["state"] == "loading" and self._live and self._live["work"] and self._live["work"][2] == "import":
                shown["message"] = "Live is adding the recording. It may stand still for a moment."
            if song["quiet"]:
                shown = None            # its row in the list says enough
        joining = run["ids"][run["at"]:] if run and run["running"] else []
        if song and song["state"] == "loading":
            joining.append(song["id"])
        return {"joining": joining, "misses": dict(self._misses), "active": self._active, "next": shown, "manual": self._manual, "inLive": self._in_live(),
                "prepare": {"done": run["at"] - run["missed"], "of": len(run["ids"]), "running": run["running"],
                            "message": run["message"]} if run and run["all"] else None,
                "message": self._message or (TEXTS["uncertain"][0] if self._uncertain else self._note)}

    def _tell(self):
        state = self.state()
        if state != self._told:
            self._told = state
            self.changed()
