"""The picture of the Live set for Third Hand: tracks, devices, controls and their values.

Runs inside Live next to stagerig_bridge.py. Live's interface waits for every line in here, and Live refuses
changes from inside a listener. So listeners only note what changed, and step() does the work in small slices.
"""

import itertools
import json
import random
import time


SLICE = 0.005   # Seconds of work in one step.
SETTLE = 0.05   # One action in Live reports many changes. Look a moment after the first one.
SWEEP = 3       # Seconds between two looks without any report. Groups have no listener.
GAP = 0.03      # The shortest time between two values of one control.
VALUES = 250    # The most values in one step.
PART = 7800     # The most text in one part of the picture. Packets stay below 8 KB.
QUIET = 5       # Seconds without a question from Third Hand until it counts as closed.
SENDS = 12      # Live has no more returns than this.
SCALE = 100     # Steps of a fader for which Live is asked what it would show.

OWN = "Third Hand Pitch", "StageRig Pitch"  # The same names as in stagerig_bridge.py.
GONE = "The Live set just changed. Try again."


def _text(value):
    # Half an emoji, as Live may cut one, can't be sent on as UTF-8.
    return str(value).encode("utf-8", "replace").decode("utf-8")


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

    def __init__(self, number, thing, attribute):
        self.number = number
        self.thing = thing          # A track, or a parameter of its mixer or main device.
        self.attribute = attribute  # "value" for parameters.
        self.low, self.high = 0.0, 1.0
        self.sent = -GAP
        self.ears = []

    def read(self):
        value = getattr(self.thing, self.attribute)
        return round(float(value), 4) if self.attribute == "value" else int(value)

    def write(self, value):
        value = min(self.high, max(self.low, value))
        # Skip what is already right, so Live's undo history stays short.
        if round(value, 4) != self.read():
            setattr(self.thing, self.attribute, value if self.attribute == "value" else bool(value))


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
        self.facts = {}        # What the picture says about it, without place, group and values.
        self.group = ""
        self.controls = []
        self.ears = []         # Listeners on the track itself.
        self.device_ears = []  # Listeners on its devices, attached again with every reading.


class Follow:
    """Tells Third Hand what the set looks like, reports every change, and applies what the phones ask for."""

    def __init__(self, manager, say):
        self.manager, self.say = manager, say
        self.instance = random.randint(1, 0x7fffffff)
        self.numbers = itertools.count(1)
        self.count = 0          # Packets sent so far. Third Hand sees from it when one got lost.
        self.key = 0            # Pictures sent so far.
        self.rows = []          # In the order of the set.
        self.role = lambda track: ""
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
        self.listening = self.runs = self.steps = 0
        self.longest = self.slowest = 0.0
        self.since = time.perf_counter()

    def handlers(self):
        return {"/stagerig/stat_follow": self._status, "/stagerig/set": self._ask, "/stagerig/put": self._put}

    def step(self):
        now = time.perf_counter()
        self.steps += 1
        if now - self.since >= 1:
            self.runs, self.longest = self.steps, self.slowest
            self.since, self.steps, self.slowest = now, 0, 0.0
        if self.asked is None or now - self.asked > QUIET:
            return  # Third Hand is closed. What changes meanwhile stays noted.
        self._send_values(now)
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
        return (1, self.instance, self.count, self.listening, self.runs, self.longest, 1)

    def _ask(self, song, args):
        self.wanted = True
        self.due = 0.0

    def _put(self, song, args):
        """Apply all changes in order, or none if one of the controls is gone."""
        wish = json.loads(args[1])
        controls = [self.controls.get(number) for number, _ in wish["v"]]
        # A deleted object of Live is not None, but it equals None.
        if wish["i"] != self.instance or any(c is None or c.thing == None for c in controls):  # noqa: E711
            raise ValueError(GONE)
        for control in controls:
            self.moved[control.number] = control  # Tell the phones how it ended, also if nothing changed.
        for control, (_, value) in zip(controls, wish["v"]):
            control.write(value)
        return (1, args[0])

    # --- Listeners ---

    def _hear(self, ears, thing, what, callback):
        """Listen to one property. Not every version of Live reports all of them."""
        try:
            getattr(thing, "add_%s_listener" % what)(callback)
        except Exception:
            return
        ears.append((thing, what, callback))  # Removing a listener takes the very same callback.
        self.listening += 1

    def _deafen(self, ears):
        for thing, what, callback in ears:
            self.listening -= 1
            try:
                if getattr(thing, what + "_has_listener")(callback):
                    getattr(thing, "remove_%s_listener" % what)(callback)
            except Exception:
                pass  # A deleted object took its listeners along. Live complains about that in many ways.
        del ears[:]

    def _changed(self, row=None):
        if row is not None:
            row.stale = True
        self.due = min(self.due, time.perf_counter() + SETTLE)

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
                pass  # Deleted. The next picture is without it.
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
        song = self.manager.song
        song = song() if callable(song) else song
        if not self.ears:
            for what in ("tracks", "return_tracks"):
                self._hear(self.ears, song, what, self._changed)

        returns = tuple(song.return_tracks)
        if returns != self.returns:
            self._deafen(self.return_ears)
            for track in returns:
                self._hear(self.return_ears, track, "name", self._changed)
            self.returns = returns
        names = [_text(track.name) for track in returns]

        rows, near = [], 0
        main = getattr(song, "master_track", None)
        if main is not None and not hasattr(main.mixer_device, "volume"):
            main = None  # Some bridges provide tempo only. Keep the regular channels.
        regular = tuple(song.tracks)
        tracks = regular + returns + ((main,) if main is not None else ())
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
            row.group = "" if group == None else _text(group.name)  # noqa: E711  Deleted groups equal None too.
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
        facts = {"name": _text(getattr(track, "name", "Main")), "midi": int(bool(midi)), "c": numbers, "role": role,
                 "color": int(getattr(track, "color", 0))}
        if not role and track.can_be_armed:
            numbers["arm"] = self._control(row, used, track, "arm")
        self._deafen(row.device_ears)
        mixer = track.mixer_device
        # A MIDI track without an instrument makes no sound, and Live shows no fader for it.
        audible = getattr(track, "has_audio_output", True)
        if role != "private" and audible:
            numbers["volume"] = self._control(row, used, mixer.volume)
        if role not in ("main", "private", "backing"):
            numbers["mute"] = self._control(row, used, track, "mute")
            numbers["solo"] = self._control(row, used, track, "solo")
            if role != "return" and audible:
                for place, send in enumerate(tuple(mixer.sends)[:SENDS]):
                    numbers["send%d" % place] = self._control(row, used, send)
        if midi:
            facts["in"] = [_text(track.input_routing_type.display_name), _text(track.input_routing_channel.display_name)]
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
            name = _text(device.name)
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
                controls.append([self._control(row, used, parameter, "value", low, high), _text(parameter.name),
                                 round(low, 4), round(high, 4)])
        drums = any(getattr(device, "can_have_drum_pads", False) for device in devices)
        return {"devices": facts, "main": main, "drums": int(drums), "controls": controls}

    def _control(self, row, used, thing, attribute="value", low=0.0, high=1.0):
        """The number of one value. An object we know already keeps its number."""
        for control in row.controls:
            if control.attribute == attribute and control.thing == thing:
                break
        else:
            control = Control(next(self.numbers), thing, attribute)
            row.controls.append(control)
            self.controls[control.number] = control
            self._hear(control.ears, thing, attribute, lambda: self.moved.setdefault(control.number, control))
        control.low, control.high = low, high
        used.append(control)
        return control.number

    def _forget(self, control):
        self._deafen(control.ears)
        self.controls.pop(control.number, None)
        self.moved.pop(control.number, None)
