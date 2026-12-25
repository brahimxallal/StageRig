"""What Third Hand follows in Live besides the tracks: transport, tempo, meter, key, cues and the view that is open.
And its Automation Arm button, which decides whether the moves of the phones become automation.

Runs inside Live next to stagerig_bridge.py. A listener only notes that something changed, and step() tells it. All of
these listeners are in Live since 11.0.
"""

import json
import logging
import os
import sys
import time
import zlib


QUIET = 5     # Seconds without a question from Third Hand until it counts as closed.
GAP = 0.05    # The shortest time between two messages of the same kind.
PART = 7800   # The most text in one packet
CALM = 0.6    # Seconds after the last move until it counts as finished
PATIENCE = 0.3  # Seconds that Live has for switching its Automation Arm button
BUTTON = "session_automation_record"  # Automation Arm
AUTO = "stagerig_auto"    # In the data of the set: Auto Write is on
ARMED = "stagerig_armed"  # In the data of the set: the player's Automation Arm button, while a move has changed it

# Our name for a fact about the song, and its name in Live.
FACTS = (("playing", "is_playing"), ("recording", "record_mode"), ("click", "metronome"), ("tempo", "tempo"),
         ("top", "signature_numerator"), ("bottom", "signature_denominator"), ("root", "root_note"), ("scale", "scale_name"))
VIEWS = {"Session": "session", "Arranger": "arrangement"}


def plain(value):
    # Half an emoji, as Live may cut one, can't be sent on as UTF-8.
    return str(value).encode("utf-8", "replace").decode("utf-8")


def song_of(manager):
    song = manager.song
    return song() if callable(song) else song


def records(song):
    """Live records into the Arrangement, over the clips of the Session, or into a slot, which only the last one tells."""
    return bool(song.record_mode or song.session_record or getattr(song, "session_record_status", 0))


def hear(ears, thing, what, callback):
    """Listen to one property. Not every version of Live reports all of them."""
    try:
        getattr(thing, "add_%s_listener" % what)(callback)
    except Exception:
        return
    ears.append((thing, what, callback))  # Removing a listener takes the very same callback.


def deafen(ears):
    for thing, what, callback in ears:
        try:
            if getattr(thing, what + "_has_listener")(callback):
                getattr(thing, "remove_%s_listener" % what)(callback)
        except Exception:
            pass  # A deleted object took its listeners along. Live complains about that in many ways.
    del ears[:]


class Faults(logging.Handler):
    """Errors that must not stop the rest of the script. They are counted, and Third Hand hears of the last one.

    The parts that handle an error themselves write it into the log of AbletonOSC. Those count too."""
    LOG = logging.getLogger("abletonosc")

    def __init__(self):
        super().__init__()
        self.count, self.last = 0, ""
        self.LOG.addHandler(self)

    def emit(self, record):
        # AbletonOSC writes here too, also when Third Hand is just closed. All of our own lines begin like this.
        if str(record.msg).startswith("Third Hand") and sys.exc_info()[0]:
            self.note()

    def close(self):
        self.LOG.removeHandler(self)
        super().close()

    def note(self):
        """To be called where the error was caught."""
        kind, _, trace = sys.exc_info()
        while trace.tb_next is not None:
            trace = trace.tb_next
        self.count += 1
        # Only what and where. The text of an error can hold names of tracks and folders.
        self.last = "%s, %s line %d" % (kind.__name__, os.path.basename(trace.tb_frame.f_code.co_filename), trace.tb_lineno)


class Later(Exception):
    """A move that waits in the queue of the guard until Live has switched its Automation Arm button."""


class MixGuard:
    """Auto Write, and what keeps the moves of the phones out of Live's automation while it is off.

    As long as Live records with its Automation Arm button on, it writes every change of a control into the Arrangement,
    also ours. So while something moves, the button is what Auto Write says, and then the player's own setting comes back.
    Live switches the button a moment after it was asked to, so the moves wait for that. A take of ours holds the button
    from its beginning to its end, see stagerig_take.py.
    """

    def __init__(self, manager, take):
        self.manager = manager
        self.take = take
        self.theirs = None        # The player's setting of the button, while a move has changed it
        self.queue = []           # Moves that wait for the button: work(whether it may be done)
        self.last = self.limit = 0.0
        self.count = 0            # How often the button was held off, for a move or for a take
        self.taken = False        # A take holds it off.
        self.touched = lambda: False  # A finger is on a control.
        try:
            # Live restarts its scripts also when a MIDI device comes or goes. What they knew is in the data of the set, and
            # the process tells whether that was this Live. After a fresh start Auto Write is off.
            song = song_of(manager)
            take.auto, self.theirs = self._recall(song, AUTO) is True, self._recall(song, ARMED)
        except Exception:
            pass

    def handlers(self):
        return {}

    @property
    def auto(self):
        """Auto Write. The take has it, because it can change in the middle of one."""
        return self.take.auto

    def armed(self, song):
        """Automation Arm as the player has set it, also while we have changed it."""
        lent = [self.theirs] if self.theirs is not None else [old for _, name, old, _ in self.take.held if name == BUTTON]
        return bool(lent[0] if lent else getattr(song, BUTTON, False))

    @staticmethod
    def _recall(song, key):
        owner, value = json.loads(song.get_data(key, "") or "[0, null]")
        return value if owner == os.getpid() else None

    @staticmethod
    def _note(song, key, value):
        song.set_data(key, json.dumps([os.getpid(), value]))

    def switch(self, song, on):
        """Auto Write stays until somebody switches it again, another set is opened or Live is closed."""
        self.take.handlers()["/stagerig/take"](song, [0, "auto", int(on)])  # A take that is running goes on with it.
        self._note(song, AUTO, on)

    def check(self, song, writes):
        """Raises Later if a change can't be made yet. writes: Live could record it as automation."""
        if self.queue:
            raise Later  # Behind the others, so that the order stays.
        if not writes or not records(song):
            return
        self.last = time.perf_counter()
        button = bool(getattr(song, BUTTON, False))
        if button == self.auto:
            return
        if self.theirs is None:
            self.theirs = button
            self._note(song, ARMED, self.theirs)
            self.count += not self.auto
        self.limit = self.last + PATIENCE
        setattr(song, BUTTON, self.auto)
        raise Later

    def step(self):
        taken, self.taken = self.taken, any(name == BUTTON and old and not ours for _, name, old, ours in self.take.held)
        self.count += self.taken and not taken
        if not self.queue and self.theirs is None:
            return
        now, song = time.perf_counter(), song_of(self.manager)
        still = not records(song)
        if self.queue:
            right = still or bool(getattr(song, BUTTON)) == self.auto
            if right or now > self.limit:
                queue, self.queue, self.last = self.queue, [], now
                for work in queue:
                    work(right)
        elif still or now - self.last > CALM and not self.touched():
            self._give_back(song)

    def close(self):
        self._give_back(song_of(self.manager))

    def _give_back(self, song):
        if self.theirs is not None:
            setattr(song, BUTTON, self.theirs)
            self.theirs = None
            self._note(song, ARMED, None)


class Transport:
    """What the phones show of the song. Third Hand asks once a second, and is told at once when something changes."""

    def __init__(self, manager, say):
        self.manager, self.say = manager, say
        self.hush = lambda: None       # Ends the notes that still sound when Live stops
        self.asked = None              # When Third Hand last asked
        self.ears, self.cue_ears = [], []
        self.changed = self.moved = self.recount = self.switched = False
        self.told = self.sent = -GAP   # When the facts and the position went out last
        self.beat = 0.0
        self.cues, self.key = [], 0

    def handlers(self):
        return {"/stagerig/stat_live": self._status, "/stagerig/cues": self._send_cues}

    def step(self):
        now = time.perf_counter()
        switched, self.switched = self.switched, False
        if self.asked is None or now - self.asked > QUIET:
            return
        if switched and not song_of(self.manager).is_playing:
            self.hush()
        if self.recount:
            self._read_cues()
        if self.changed and now - self.told >= GAP:
            self.changed, self.told = False, now
            self.say("/stagerig/stat_live", *self._facts())
        if self.moved and now - self.sent >= GAP:
            self.moved = False
            song = song_of(self.manager)
            before, self.beat = self.beat, float(song.current_song_time)
            playing = bool(song.is_playing)
            if not playing or before // 1 != self.beat // 1:  # While Live plays, a phone counts on by itself.
                self.sent = now
                self.say("/stagerig/position", self.beat, float(song.tempo), int(playing))

    def close(self):
        deafen(self.ears)
        deafen(self.cue_ears)

    def _status(self, song, args):
        self.asked = time.perf_counter()
        if not self.ears:
            for _, what in FACTS:
                hear(self.ears, song, what, self._changed)
            hear(self.ears, song, "is_playing", self._switched)
            hear(self.ears, song, "current_song_time", self._moved)
            hear(self.ears, song, "cue_points", self._cues_changed)
            hear(self.ears, self._view(), "focused_document_view", self._changed)
            self._read_cues()
        return self._facts()

    def _changed(self):
        self.changed = True

    def _switched(self):
        self.switched = True

    def _moved(self):
        self.moved = True

    def _cues_changed(self):
        self.recount = True

    @staticmethod
    def _view():
        import Live  # It is only there inside of Live.
        return Live.Application.get_application().view

    def _facts(self):
        song = song_of(self.manager)
        facts = {"beat": round(float(song.current_song_time), 3), "cues": self.key,
                 "view": VIEWS.get(self._view().focused_document_view, "")}
        for name, what in FACTS:
            value = getattr(song, what, None)
            if value is not None:
                facts[name] = plain(value) if name == "scale" else round(float(value), 3)
        return 1, json.dumps(facts, separators=(",", ":"))

    # --- Cues ---

    def _read_cues(self):
        """Live lists its cues in the order they were made in, and a jump counts in that order."""
        self.recount = False
        deafen(self.cue_ears)
        self.cues = []
        for cue in song_of(self.manager).cue_points:
            for what in ("name", "time"):
                hear(self.cue_ears, cue, what, self._cues_changed)
            self.cues.append([plain(cue.name)[:200], round(float(cue.time), 6)])
        self.key = zlib.crc32(json.dumps(self.cues).encode()) & 0x7fffffff
        self.changed = True

    def _send_cues(self, song, args):
        parts, room = [[]], 0
        for cue in self.cues:
            size = len(json.dumps(cue)) + 1
            if room + size > PART - 100:
                parts.append([])
                room = 0
            parts[-1].append(cue)
            room += size
        for number, part in enumerate(parts, 1):
            self.say("/stagerig/cues", 1, json.dumps({"key": self.key, "part": number, "parts": len(parts), "cues": part},
                                                    separators=(",", ":")))
