"""The picture of the Live set for Third Hand: tracks, devices, controls and their values.

Runs inside Live next to stagerig_bridge.py. Live's interface waits for every line in here, and Live refuses
changes from inside a listener. So listeners only note what changed, and step() does the work in small slices.
"""

import itertools
import json
import random
import time

try:
    from .stagerig_live import CALM, deafen, hear, plain, records, song_of
except ImportError:
    from stagerig_live import CALM, deafen, hear, plain, records, song_of


SLICE = 0.005   # Seconds of work in one step.
SETTLE = 0.05   # One action in Live reports many changes. Look a moment after the first one.
SWEEP = 3       # Seconds between two looks without any report. Groups have no listener.
GAP = 0.03      # The shortest time between two values of one control.
VALUES = 250    # The most values in one step.
PART = 7800     # The most text in one part of the picture. Packets stay below 8 KB.
QUIET = 5       # Seconds without a question from Third Hand until it counts as closed.
HOLD = 2.5      # Seconds without a sign of a finger until it counts as gone. A phone that holds still repeats itself.
LOOK = 0.04     # Seconds between two looks at the meters, while a phone shows them
LEASE = 3       # Seconds until a question for the meters is too old to go on
STEPS = 0.25    # Seconds between two looks at what Undo and Redo could do
SENDS = 12      # Live has no more returns than this.
SCALE = 100     # Steps of a fader for which Live is asked what it would show.

OWN = "Third Hand Pitch", "StageRig Pitch"  # The same names as in stagerig_bridge.py.
GONE = "The Live set just changed. Try again."
OLDER = "Something else was changed in Live just now. Tap again if you still want to."
NEWER = "That took back something newer in Live. Tap Undo again."
STAYS = "Stop Live first. This would take a track away."


def _main_device(devices):
    """The device whose controls a phone shows, or -1. The same rule as _primary_device in server.py."""
    names, kinds, chains = zip(*devices) if devices else ((), (), ())
    if 1 in kinds:
        return kinds.index(1)
    if 1 in chains:
        return chains.index(1)
    return next((i for i, name in enumerate(names) if name != OWN[0]), -1)


class Control:
    """One value a phone can show or change. Its number belongs to one object in Live and is never used again."""

    def __init__(self, number, row, thing, attribute):
        self.number, self.row = number, row
        self.thing = thing          # The track, or a parameter of its mixer or main device.
        self.attribute = attribute  # "value" for parameters.
        self.low, self.high = 0.0, 1.0
        self.held = None            # When we last heard of the finger on it
        self.gesture = False        # Live knows of the finger.
        self.sent = -GAP
        self.ears = []

    def read(self):
        value = getattr(self.thing, self.attribute)
        return round(float(value), 4) if self.attribute == "value" else int(value)

    def write(self, song, value, auto):
        """Set the value. Returns what the player has to know about it: "clip", "lane" or nothing."""
        value = min(self.high, max(self.low, value))
        # Skip what is already right, so Live's undo history stays short and a lane that plays isn't switched off.
        if round(value, 4) == self.read():
            return ""
        note = self._note(song, auto) if self.writes else ""
        setattr(self.thing, self.attribute, value if self.attribute == "value" else bool(value))
        return note

    @property
    def writes(self):
        """Live can record it as automation. It can't do that with Arm and Solo."""
        return self.attribute in ("value", "mute")

    def _note(self, song, auto):
        """What nobody can keep out of Live's automation, or what this move switches off there."""
        recording = song.record_mode and song.is_playing
        try:
            session = self.row.track.playing_slot_index >= 0
        except Exception:
            session = False  # Returns and Main have no slots.
        if recording and session and not auto and not self.row.told:
            # Moves on a track that is recorded from the Session always go into the Arrangement, whatever the button says:
            # https://www.ableton.com/en/manual/automation-and-editing-envelopes/ 25.1
            self.row.told = True
            return "clip"
        # A lane that exists stops at the first change that isn't recorded: 25.4 there.
        return "lane" if getattr(self.thing, "automation_state", 0) == 1 and not (recording and (auto or session)) else ""

    def touch(self, held, auto=False):
        """A finger is on it, heard of at the time held, or it has left (None).

        With Auto Write, Live hears where a move begins and ends, as from its own mouse. Switches have no such thing.
        """
        if self.attribute != "value":
            return
        self.held = held
        if auto and not self.gesture and self.thing.is_enabled:
            self.thing.begin_gesture()
            self.gesture = True
        elif self.gesture and not auto:
            self.gesture = False
            if self.thing != None:  # noqa: E711  This is how a deleted track looks.
                self.thing.end_gesture()


def _decibels(parameter):
    """Live's own dB texts along a mixer control as numbers, None for -inf. Only Live knows its fader curve."""
    table = []
    for step in range(SCALE + 1):
        db = float(parameter.str_for_value(step / SCALE).split()[0].replace(",", "."))
        table.append(db if db > -1000 else None)
    return table


class Row:
    """One track: what we know about it, and where we listen."""

    def __init__(self, track):
        self.track = track
        self.changed = None    # The listener for everything but values.
        self.stale = True      # Something changed since it was read.
        self.told = False      # The phones know that this recording also takes down their moves on this track.
        self.facts = {}        # What the picture says about it, without place, group and values.
        self.group = ""
        self.controls = []
        self.ears = []         # Listeners on the track itself.
        self.device_ears = []  # Listeners on its devices, attached again with every reading.


class Follow:
    """Tells Third Hand what the set looks like, reports every change, and applies what the phones ask for."""

    def __init__(self, manager, say, guard):
        self.manager, self.say, self.guard = manager, say, guard
        guard.touched = lambda: bool(self.fingers)
        self.instance = random.randint(1, 0x7fffffff)
        self.numbers = itertools.count(1)
        self.count = 0          # Packets sent so far. Third Hand sees from it when one got lost.
        self.key = 0            # Pictures sent so far.
        self.rows = []          # In the order of the set.
        self.role = lambda track: ""
        self.app = 1
        self.controls = {}      # Number: Control
        self.moved = {}         # Controls whose value Third Hand doesn't know yet, the longest waiting first.
        self.shape = None       # The picture Third Hand has, without values.
        self.returns = ()
        self.scale = {}         # "volume" and "send": the dB texts of Live's faders.
        self.ears, self.return_ears = [], []
        self.work = None        # The picture that is being made.
        self.wanted = False     # Third Hand asked for the whole picture.
        self.failed = False
        self.due = 0.0          # When to look at the set again.
        self.asked = None       # When Third Hand last asked for anything.
        self.fingers = []       # The controls that a finger on a phone holds
        self.written = None     # When a phone last changed something, until that is a step of Live's Undo
        self.news = False       # Automation Arm, Re-Enable Automation, Auto Write, or what Undo and Redo would do changed.
        self.offer = None       # The deleted track that Live's Undo would bring back: (number, name, names then, when, names now)
        self.again = None       # The one that Live's Redo would delete again, told in the same way
        self.steps_told = 0, 0  # Whether Live's Undo and Redo have something to do, as Third Hand knows it
        self.steps_due = 0.0    # When we look at them next. Live tells nobody that they have changed.
        self.undoing = None     # What Live is doing for a tap on Undo or Redo. See _look_at_undo().
        self.metered = None     # When Third Hand last asked how loud the tracks are
        self.looked = 0.0       # When we last looked
        self.loud = None        # What it knows of them. None: nothing yet
        self.busy = lambda: ""  # Why the tracks have to stay as they are, for the player
        self.hush = lambda: None  # Ends the notes of a sound that goes off
        self.listening = self.runs = self.steps = 0
        self.longest = self.slowest = 0.0
        self.since = time.perf_counter()

    def handlers(self):
        return {"/stagerig/stat_follow": self._status, "/stagerig/set": self._ask, "/stagerig/put": self._put,
                "/stagerig/remove": self._remove, "/stagerig/undo": self._undo, "/stagerig/reenable": self._reenable,
                "/stagerig/auto": self._auto, "/stagerig/meters": self._meters}

    def step(self):
        now = time.perf_counter()
        self._tidy(now)
        if self.undoing is not None:
            self._look_at_undo(now)
        if (self.offer or self.again) and self._why_not(song_of(self.manager)):
            self.forget_offer()  # What is recorded now is a step of its own.
        self.steps += 1
        if now - self.since >= 1:
            self.runs, self.longest = self.steps, self.slowest
            self.since, self.steps, self.slowest = now, 0, 0.0
        if self.asked is None or now - self.asked > QUIET:
            return  # Third Hand is closed. What changes meanwhile stays noted.
        self._send_values(now)
        self._send_levels(now)
        if now >= self.steps_due:
            self.steps_due = now + STEPS
            self.news = self.news or self.steps_told != self._undo_and_redo(song_of(self.manager))
        if self.news:
            self.news = False
            self.say("/stagerig/stat_follow", *self._facts())
        if self.work is None and now >= self.due:
            self.due = now + SWEEP
            self.work = self._picture()
        if self.work is not None:
            self._go_on(now)
        self.slowest = max(self.slowest, (time.perf_counter() - now) * 1000)

    def close(self):
        """Live drops the script. Take every listener back and leave the set as it is."""
        self.work = self.asked = None
        for row in self.rows:
            self._drop(row)
        self.rows = []
        self._deafen(self.ears)
        self._deafen(self.return_ears)

    # --- Questions and wishes from Third Hand ---

    def _status(self, song, args):
        self.asked = time.perf_counter()
        if not song.record_mode:
            for row in self.rows:
                row.told = False
        return self._facts()

    def _facts(self):
        song, offer, again = song_of(self.manager), self.offer or (0, ""), self.again or (0, "")
        self.steps_told = self._undo_and_redo(song)
        return (1, self.instance, self.count, self.listening, self.runs, self.longest, 1, int(self.guard.auto), self.guard.count,
                *offer[:2], int(self.guard.armed(song)), int(bool(getattr(song, "re_enable_automation_enabled", False))),
                *self.steps_told, *again[:2])

    def _meters(self, song, args):
        """A phone shows how loud every track is. Third Hand says so once a second, and gets the whole of it again."""
        self.metered, self.loud = time.perf_counter(), None

    def _send_levels(self, now):
        """The meters of all tracks that aren't silent, in thousandths of their height in Live. Live waits meanwhile, so only on demand."""
        if self.metered is None or now - self.metered > LEASE or now - self.looked < LOOK:
            return
        self.looked, loud = now, []
        for row in self.rows:
            number = row.facts and row.facts["c"].get("volume")
            if number:
                try:
                    both = [round(1000 * level) for level in (row.track.output_meter_left, row.track.output_meter_right)]
                except (RuntimeError, TypeError):
                    continue  # It is gone, or has just lost its instrument. The next picture says so.
                if any(both):
                    loud.append([number, *both])
        if loud != self.loud:
            self.loud = loud
            self.say("/stagerig/meters", 1, json.dumps({"i": self.instance, "v": loud}, separators=(",", ":")))

    def _tidy(self, now):
        """End the touch of a finger that is gone, and make the last move a step of its own in Live's Undo."""
        for control in self.fingers:
            if control.held is not None and now - control.held > HOLD:
                control.touch(None)
        self.fingers = [control for control in self.fingers if control.held is not None]
        if self.written is not None and now - self.written > CALM and not self.fingers:
            self.written = None
            song_of(self.manager).end_undo_step()

    def _ask(self, song, args):
        self.app = args[0] if args else 1  # What the app can read. Older ones say nothing.
        self.wanted = True
        self.due = 0.0

    def _put(self, song, args):
        """Apply all changes in order, or none if one of the controls is gone."""
        wish = json.loads(args[1])
        controls = [self.controls.get(number) for number, _ in wish["v"]]
        fingers = [(self.controls[int(number)], on) for number, on in wish.get("t", {}).items() if int(number) in self.controls]
        # A deleted object of Live is not None, but it equals None.
        if wish["i"] != self.instance or any(c is None or c.thing == None for c in controls):  # noqa: E711
            raise ValueError(GONE)
        writes = any(control.writes for control in controls)
        self.guard.check(song, writes)
        if writes:
            self.forget_offer()
        if self.written is None:
            song.end_undo_step()  # A new move. AbletonOSC leaves its last change open.
        for control in controls:
            self.moved[control.number] = control  # Tell the phones how it ended, also if nothing changed.
        off = any(c.attribute == "arm" and not value and c.read() for c, (_, value) in zip(controls, wish["v"]))
        now, note, auto = time.perf_counter(), "", self.guard.auto
        for control, _ in fingers:
            control.touch(now, auto)  # Also one that has left already: a quick tap comes in one piece.
            self.fingers += [control] * (control not in self.fingers)
        for control, (_, value) in zip(controls, wish["v"]):
            note = control.write(song, value, auto) or note
        for control, on in fingers:
            if not on:
                control.touch(None)
        self.written = now
        if off:
            self.hush()
        return 1, args[0], note

    def _auto(self, song, args):
        """Switch Auto Write. A finger that is down goes on with it at its next sign."""
        wish = json.loads(args[1])
        if wish["i"] != self.instance:
            raise ValueError(GONE)
        self.guard.switch(song, wish["on"] is True)
        self.news = True
        return (1, args[0])

    def _reenable(self, song, args):
        """Every lane that a move switched off plays again. The faders jump to it, so only a tap may ask for this."""
        if json.loads(args[1])["i"] != self.instance:
            raise ValueError(GONE)
        song.re_enable_automation()
        return (1, args[0])

    def _remove(self, song, args):
        """Take one track out of the set. The phone names it by one of its controls and the name it shows, never by place."""
        wish = json.loads(args[1])
        row = next((r for r in self.rows if any(c.number == wish["id"] for c in r.controls)), None)
        if wish["i"] != self.instance or row is None or row.track == None or plain(row.track.name) != wish["name"]:  # noqa: E711
            raise ValueError(GONE)
        if self._why_not(song):
            raise ValueError(self._why_not(song))
        if row.facts["role"]:
            raise ValueError("This track can't be deleted from the phone.")
        if len(song.tracks) == 1:
            raise ValueError("Live needs at least one track.")
        names = self._names(song)
        # Everything that was changed before stays when Live's Undo brings the track back.
        song.end_undo_step()
        song.delete_track(next(index for index, track in enumerate(song.tracks) if track == row.track))
        song.end_undo_step()
        if row.track != None:  # noqa: E711
            raise ValueError("Live didn't delete the track.")
        self.offer, self.again, self.news = (next(self.numbers), wish["name"], names, time.perf_counter(), self._names(song)), None, True
        return (1, args[0])

    def _why_not(self, song):
        """Why no track may come or go now, or nothing."""
        if records(song) or song.is_counting_in:
            return "Stop the recording first."
        return self.busy()

    @staticmethod
    def _names(song):
        return [plain(track.name) for track in song.tracks]

    # --- Undo and Redo ---
    # They are Live's own, for the last step of anybody, and nobody can ask Live which one that is. Only a track that was deleted
    # from a phone has its name on the button, until anything else is seen to change. What a script can't see, like a note that was
    # moved, shows afterwards: the track isn't back, and the phone says why.

    @staticmethod
    def _undo_and_redo(song):
        return int(bool(getattr(song, "can_undo", False))), int(bool(getattr(song, "can_redo", False)))

    def forget_offer(self):
        self.offer, self.again, self.news = None, None, self.news or bool(self.offer or self.again)

    def _offer_is_old(self, now):
        """What moves in Live in the first second is the deleted track itself, or what came back with it."""
        known = self.offer or self.again
        return known is not None and now - known[3] > 1

    def _undo(self, song, args):
        wish = json.loads(args[1])
        redo = bool(wish.get("redo"))
        known = self.again if redo else self.offer
        if wish["i"] != self.instance:
            raise ValueError(GONE)
        # The names: the player has just used Undo in Live, and the news of it is on its way.
        if wish.get("id") and (known is None or wish["id"] != known[0] or self._names(song) == known[2]):
            raise ValueError(OLDER)
        if self._why_not(song):
            raise ValueError(self._why_not(song))
        if self.fingers:
            raise ValueError("Let go of the faders first.")
        if not self._undo_and_redo(song)[redo]:
            raise ValueError("There is nothing to %s in Live." % ("redo" if redo else "undo"))
        if self.undoing is not None:
            self._look_at_undo(float("inf"))  # A second quick tap. The first one is done by now.
        song.end_undo_step()  # The last move may still be open.
        self.written = None
        now = time.perf_counter()
        # Then the other button would do that same step the other way round.
        turned = known and (next(self.numbers), known[1], known[4], now, known[2])
        self.offer, self.again, self.news = (turned, None, True) if redo else (None, turned, True)
        self.undoing = args[0], redo, known, song.is_playing and [*song.tracks, *song.return_tracks], now + .5
        (song.redo if redo else song.undo)()

    def _look_at_undo(self, now):
        """Live does it a moment later. Did it do what the button said? And while it plays, no track may go."""
        number, redo, known, playing, limit = self.undoing
        song, said = song_of(self.manager), None
        if playing and any(track == None for track in playing):  # noqa: E711
            (song.undo if redo else song.redo)()
            self.offer, self.again = (None, known) if redo else (known, None)
            said = STAYS
        elif known and self._names(song) == known[2] or not known and not playing:
            said = ""
        elif now > limit:
            said = NEWER if known else ""
            if known:
                self.forget_offer()
        if said is not None:
            self.undoing, self.news = None, True
            self.say("/stagerig/undo", int(not said), number, said)

    # --- Listeners ---

    def _hear(self, ears, thing, what, callback):
        self.listening -= len(ears)
        hear(ears, thing, what, callback)
        self.listening += len(ears)

    def _deafen(self, ears):
        self.listening -= len(ears)
        deafen(ears)

    def _changed(self, row=None):
        if row is not None:
            row.stale = True
        self.due = min(self.due, time.perf_counter() + SETTLE)

    def _automation_changed(self):
        self.news = True

    # --- Values ---

    def _send_values(self, now):
        values = []
        for number, control in list(self.moved.items()):
            if now - control.sent < GAP:
                continue
            if len(values) == VALUES or time.perf_counter() - now > SLICE:
                break
            del self.moved[number]
            control.sent = now
            try:
                values.append([number, control.read()])
            except Exception:
                continue  # Deleted. The next picture is without it.
            if control.writes and self._offer_is_old(now) and getattr(control.thing, "automation_state", 0) != 1:
                self.forget_offer()  # Somebody moved it in Live.
        if values:
            self._post("/stagerig/values", v=values)

    def _post(self, address, **content):
        self.count += 1
        content.update(i=self.instance, n=self.count)
        self.say(address, 1, json.dumps(content, separators=(",", ":")))

    # --- The picture ---

    def _go_on(self, now):
        try:
            for sent in self.work:
                if sent or time.perf_counter() - now > SLICE:
                    return
            self.failed = False
        except Exception:
            # Something was deleted while we looked. Look again soon, but don't keep Live busy if that fails too.
            self.wanted = True
            self.due = now + (SWEEP if self.failed else SETTLE)
            self.failed = True
        self.work = None

    def _picture(self):
        """Look at everything that changed, and send a new picture if there is something to tell.

        Every yield is a place to pause. True means that a packet went out, which is enough for one step.
        """
        whole = self.wanted  # Then read everything again, in case a report from Live was missed.
        song = song_of(self.manager)
        if not self.ears:
            for what in ("tracks", "return_tracks"):
                self._hear(self.ears, song, what, self._changed)
            for what in ("session_automation_record", "re_enable_automation_enabled"):
                self._hear(self.ears, song, what, self._automation_changed)

        returns = tuple(song.return_tracks)
        if returns != self.returns:
            self._deafen(self.return_ears)
            for track in returns:
                self._hear(self.return_ears, track, "name", self._changed)
            self.returns = returns
        names = [plain(track.name) for track in returns]

        rows, near = [], 0
        main = getattr(song, "master_track", None)
        if main is not None and not hasattr(main.mixer_device, "volume"):
            main = None  # Some bridges provide tempo only. Keep the regular channels.
        regular = tuple(song.tracks)
        tracks = regular
        if self.app >= 2:  # An app from before version 3 would take these for playable tracks.
            tracks += returns + ((main,) if main is not None else ())
        for index, track in enumerate(tracks):
            role = self.role(track) if index < len(regular) else "main" if track == main else "return"
            # Our row is mostly the one after the row we found last.
            row = next((r for r in self.rows[near:] + self.rows[:near] if r.track == track), None)
            if row is None:
                row = self._add(track)
            else:
                near = self.rows.index(row) + 1
            if whole or row.stale or row.facts.get("role") != role:
                self._read(row, role)
            group = getattr(track, "group_track", None)
            row.group = "" if group == None else plain(group.name)  # noqa: E711  Deleted groups equal None too.
            rows.append(row)
            yield False
        for row in self.rows:
            if row not in rows:
                self._drop(row)
        self.rows = rows

        for name, key in (("volume", "volume"), ("send", "send0")):
            number = next((row.facts["c"][key] for row in rows if key in row.facts["c"]), None)
            if name not in self.scale and number is not None:
                try:
                    self.scale[name] = _decibels(self.controls[number].thing)
                except Exception:
                    pass  # The phones then work it out themselves, and only where they are sure.
                yield False

        shape = (names, sorted(self.scale), [(row.group, row.facts) for row in rows])
        if shape == self.shape and not self.wanted:
            return
        if shape != self.shape and self._offer_is_old(time.perf_counter()):
            self.forget_offer()
        self.wanted = False
        head = len(json.dumps(names)) + len(json.dumps(self.scale)) + 100
        parts, room = [[]], PART - head
        for place, row in enumerate(rows):
            size = len(json.dumps([row.facts, row.group])) + 14 * len(row.controls) + 20  # With room for the values.
            if size > room and parts[-1]:
                parts.append([])
                room = PART - len(json.dumps(names)) - 100  # Only the first part has the scale.
            # Return/Main controls must never be mistaken for normal track indices.
            parts[-1].append((place if place < len(regular) else len(regular) - place - 1, row))
            room -= size
        self.key += 1
        for number, part in enumerate(parts, 1):
            # Values are read now, so that a later packet never has an older one.
            extra = {"scale": self.scale} if number == 1 else {}
            self._post("/stagerig/set", key=self.key, part=number, parts=len(parts), returns=names,
                       tracks=[self._describe(place, row) for place, row in part], **extra)
            yield True
        self.shape = shape

    def _describe(self, place, row):
        track = dict(row.facts, t=place, group=row.group)
        track["c"] = {name: [number, self.controls[number].read()] for name, number in row.facts["c"].items()}
        if row.facts["midi"]:
            track["controls"] = [control + [self.controls[control[0]].read()] for control in row.facts["controls"]]
        return track

    def _add(self, track):
        row = Row(track)
        row.changed = lambda: self._changed(row)
        self.rows.append(row)
        for what in ("name", "color"):
            self._hear(row.ears, track, what, row.changed)
        if hasattr(track.mixer_device, "sends"):
            self._hear(row.ears, track.mixer_device, "sends", row.changed)
        if getattr(track, "has_midi_input", False):
            for what in ("devices", "input_routing_type", "input_routing_channel"):
                self._hear(row.ears, track, what, row.changed)
        return row

    def _drop(self, row):
        self._deafen(row.ears)
        self._deafen(row.device_ears)
        for control in row.controls:
            self._forget(control)

    def _read(self, row, role):
        """Only instrument tracks need device and input routing details."""
        row.stale = False
        track = row.track
        used = []
        numbers = {}
        midi = not role and track.has_midi_input
        facts = {"name": plain(getattr(track, "name", "Main")), "midi": int(bool(midi)), "c": numbers, "role": role,
                 "color": int(getattr(track, "color", 0))}
        if not role and track.can_be_armed:
            numbers["arm"] = self._control(row, used, track, "arm")
        self._deafen(row.device_ears)
        mixer = track.mixer_device
        # A MIDI track without an instrument makes no sound, and Live shows no fader for it.
        audible = getattr(track, "has_audio_output", True)
        if role != "private" and audible:
            numbers["volume"] = self._control(row, used, mixer.volume)
            if self.app >= 2 and hasattr(mixer, "panning"):
                numbers["pan"] = self._control(row, used, mixer.panning, "value", -1.0, 1.0)
        if role not in ("main", "private", "backing"):
            numbers["mute"] = self._control(row, used, track, "mute")
            numbers["solo"] = self._control(row, used, track, "solo")
            if role != "return" and audible:
                for place, send in enumerate(tuple(mixer.sends)[:SENDS if self.app >= 2 else 2]):
                    numbers["send%d" % place] = self._control(row, used, send)
        if midi:
            facts["in"] = [plain(track.input_routing_type.display_name), plain(track.input_routing_channel.display_name)]
            try:
                facts.update(self._read_devices(row, used))
            except Exception:
                # One odd device must not hide the track.
                facts.update(devices=[], main=-1, drums=0, controls=[])
        for control in row.controls:
            if control not in used:
                self._forget(control)
        row.controls = used
        row.facts = facts

    def _read_devices(self, row, used):
        devices = tuple(row.track.devices)
        facts = []
        for device in devices:
            self._hear(row.device_ears, device, "name", row.changed)
            name = plain(device.name)
            # The name of our own effect also shows its setting. That is no new device chain.
            facts.append([OWN[0] if name.startswith(OWN) else name, int(device.type), int(bool(device.can_have_chains))])
        main = _main_device(facts)
        controls = []
        if main >= 0:
            device = devices[main]
            self._hear(row.device_ears, device, "parameters", row.changed)
            self._hear(row.device_ears, device, "visible_macro_count", row.changed)
            parameters = tuple(device.parameters)
            if parameters and parameters[0].original_name == "Device On":
                parameters = parameters[1:]
            for parameter in parameters[:min(8, getattr(device, "visible_macro_count", 8))]:
                self._hear(row.device_ears, parameter, "name", row.changed)
                low, high = float(parameter.min), float(parameter.max)
                controls.append([self._control(row, used, parameter, "value", low, high), plain(parameter.name),
                                 round(low, 4), round(high, 4)])
        drums = any(getattr(device, "can_have_drum_pads", False) for device in devices)
        return {"devices": facts, "main": main, "drums": int(drums), "controls": controls}

    def _control(self, row, used, thing, attribute="value", low=0.0, high=1.0):
        """The number of one value. An object we know already keeps its number."""
        for control in row.controls:
            if control.attribute == attribute and control.thing == thing:
                break
        else:
            control = Control(next(self.numbers), row, thing, attribute)
            row.controls.append(control)
            self.controls[control.number] = control
            self._hear(control.ears, thing, attribute, lambda: self.moved.setdefault(control.number, control))
        control.low, control.high = low, high
        used.append(control)
        return control.number

    def _forget(self, control):
        self._deafen(control.ears)
        control.touch(None)
        self.controls.pop(control.number, None)
        self.moved.pop(control.number, None)
