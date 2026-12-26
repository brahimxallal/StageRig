"""The picture of the Live set, as stagerig_follow.py sends it from inside Live."""

import contextlib
import json
import threading
import time

from api import Refused

# To what a phone asked for
ANSWERS = ("/stagerig/put", "/stagerig/remove", "/stagerig/undo", "/stagerig/reenable", "/stagerig/auto")
ADDRESSES = ("/stagerig/stat_follow", "/stagerig/set", "/stagerig/values", "/stagerig/meters", *ANSWERS)
GONE = "The Live set just changed. Try again."  # The bridge says the same, and this too:
OLDER = "Something else was changed in Live just now. Tap again if you still want to."
NO_ANSWER = "Live didn't answer. Try again."
SLOT = 1 / 60  # Seconds between two packets with the moves of all fingers. No phone shows more than that.
LATE = 1.0     # Seconds until a change without an answer counts as lost. The script holds one back for 0.3 at most.
GIVE_UP = 3.0  # Seconds until the player hears that a change didn't arrive
# What a move does to Live's automation although Auto Write is off
NOTES = {"lane": "This control follows automation in Live. It stays where you put it until you tap Re-enable automation.",
         "clip": "A Session clip is playing on this track, so Live writes this move into the Arrangement."}

# The mixer controls: their names in the picture, and in the state the phones get.
MIXER = {"volume": "volume", "pan": "pan", "arm": "arm", "mute": "mute", "solo": "solo",
         **{"send%d" % n: "send_" + chr(97 + n) for n in range(12)}}
SWITCHES = ("arm", "mute", "solo")


class Levels:
    """How loud every track is right now, for the phones that show it: {track: [left, right]} in dB, without the silent ones.

    Only the newest levels count. They never wait in a line, so a slow phone is never behind.
    """

    def __init__(self):
        self.news = threading.Condition()
        self.shown, self.number, self.eyes = {}, 0, 0
        self.heard = float("-inf")  # When Live last said something about them

    def put(self, shown):
        self.heard = time.monotonic()
        with self.news:
            if shown or self.shown:  # Also the same again. Else nobody knows a steady tone from a dead line.
                self.shown, self.number = shown, self.number + 1
                self.news.notify_all()

    @contextlib.contextmanager
    def watched(self):
        with self.news:
            self.eyes += 1
        try:
            yield
        finally:
            with self.news:
                self.eyes -= 1

    def events(self, stays, asked=lambda: None, quiet=3.0):
        """What one phone hears for as long as it stays. A ping tells silence from a dead line."""
        known = -1
        with self.watched():
            asked()
            while stays():
                with self.news:
                    if self.number == known:
                        self.news.wait(quiet)
                    number, shown = self.number, self.shown
                if stays():
                    yield "event: ping\ndata: 1\n\n" if number == known else f"event: levels\ndata: {json.dumps(shown)}\n\n"
                known = number


class LivePicture:
    """Keeps the rig like the set that one running Live script describes. Calls use the controller's lock.

    The script numbers its packets. A value counts only if no newer packet brought one before, so packets that
    come late or twice do no harm. A gap in the numbers means that one was lost.
    """

    def __init__(self, rig, instance, count, over=frozenset()):
        self.rig = rig
        self.instance = instance
        self.over = over            # Scripts that ran before this one.
        self.complete = False       # The rig shows this set.
        self.seen = time.monotonic()
        self.stats = {}
        self.last = count           # The newest packet we know of.
        self.missing = count        # The newest packet that was lost. None once a later picture is complete.
        self.asked = float("-inf")
        self.key = 0                # The picture that is coming in, and its parts.
        self.parts = {}
        self.values = {}            # Control: (packet, value)
        self.places = {}            # Control: (track or list of values, key) where the rig keeps its value
        self.can_rehearse = False
        self.automation = None      # {"auto", "armed", "overridden"}. None: a script from before version 3
        self.guards = 0             # How often the script had to hold Automation Arm off
        # Live's own Undo and Redo: {"on", "id", "text"}. The text only where the script knows it. None: this Live can't
        self.undo = self.redo = None
        self.scale = None           # The dB texts of Live's faders, see stagerig_follow.py.
        self.outputs = {}
        self.controls = {}          # (track, "volume") or (track, (device, parameter)): control
        self.number = 0             # The last change we sent.
        self.waiting = {}           # Changes without an answer: (sent, first sent, {control: value} or None)
        self.latest = {}            # Control: the last change that has a value for it
        self.moves, self.fingers = {}, {}  # Values and touches of the controls under a finger, until their slot comes
        self.slot, self.turn = float("-inf"), 0  # When the last moves went out, and how often that was
        self.complaint, self.complained = None, 0.0

    def receive(self, address, args):
        """Read one message from Live. Returns True if the phones have something new to show."""
        if address in ANSWERS:
            self.waiting.pop(args[1], None)
            text = str(args[2]) if len(args) > 2 else ""
            text = NOTES.get(text, "") if args[0] == 1 else text
            return bool(text) and self._complain(text)
        if address == "/stagerig/stat_follow":
            if args[1] != self.instance:
                return False
            self.can_rehearse = len(args) > 6 and args[6] == 1
            changed = self._read_status(*args[2:6])
            if len(args) > 12:
                auto, self.guards, offer, name, armed, overridden = args[7:13]
                before = self.automation, self.undo, self.redo
                self.automation = dict(auto=auto == 1, armed=armed == 1, overridden=overridden == 1)
                if len(args) > 16:
                    self.undo, self.redo = ({"on": on == 1, "id": number, "text": f"Delete {track}" if number else ""}
                                            for on, number, track in ((args[13], offer, name), (args[14], *args[15:17])))
                changed = changed or before != (self.automation, self.undo, self.redo)
        elif address == "/stagerig/meters":
            told = json.loads(args[1])
            if told["i"] == self.instance:
                # Live's meters are even in dB from -70 to 6. So said people who measured them, and here nobody could.
                at = {number: index for (index, what), number in self.controls.items() if what == "volume"}
                self.rig.levels.put({at[number]: [round(.076 * level - 70, 1) for level in both] for number, *both in told["v"] if number in at})
            return False
        else:
            packet = json.loads(args[1])
            if packet["i"] != self.instance:
                return False
            self._expect(packet["n"] - 1)
            self.last = max(self.last, packet["n"])
            changed = self._read_part(packet) if "part" in packet else self._read_values(packet)
        # A picture that was started after the loss makes up for it.
        coming = min((part["n"] for part in self.parts.values()), default=0)
        if self.missing is not None and coming <= self.missing:
            self.ask()
        return changed

    def renew(self):
        """Read the whole set again. The rig stays as it is until the new picture is complete."""
        self.missing = self.last
        self.ask()

    def ask(self):
        now = time.monotonic()
        if now - self.asked > 0.9:  # The question or the answer may get lost, so ask again once a second.
            self.asked = now
            self.rig.send_osc("/stagerig/set", 2)

    def put(self, changes):
        """Send [(track, what, value), ...] as one change. The phones see it when Live reports it.

        A finger may have moved something a moment before. That stays in front.
        """
        wish = {self._find(index, what): value for index, what, value in changes}
        self._send_moves()
        self._put(wish)

    def move(self, index, what, value, touch=None):
        """A finger moved a fader or a knob. Returns the turn it goes out with, for flush().

        touch: 1 while the finger is down, 0 when it has left. None if the page doesn't say.
        """
        control = self._find(index, what)
        self.moves[control] = value
        if touch is not None:
            self.fingers[control] = touch
        return self.turn

    def flush(self, turn):
        """Send the newest values of this turn if it is time again. Returns the seconds to wait if it isn't."""
        wait = self.slot + SLOT - time.perf_counter()
        if turn != self.turn:
            return 0  # Another finger took them along.
        if wait > 0:
            return wait
        self._send_moves()
        return 0

    def _find(self, index, what):
        try:
            return self.controls[index, what]
        except (KeyError, TypeError):
            raise Refused(GONE, "stale") from None

    def _send_moves(self):
        if self.moves:
            self.slot, self.turn = time.perf_counter(), self.turn + 1
            moves, fingers, self.moves, self.fingers = self.moves, self.fingers, {}, {}
            self._put({control: value for control, value in moves.items() if control in self.places}, fingers)

    def _put(self, wish, fingers=None, first=None):
        self.latest.update(dict.fromkeys(wish, self.number + 1))
        self._ask("/stagerig/put", wish, first, v=list(wish.items()), **({"t": fingers} if fingers else {}))

    def auto(self, on):
        """Auto Write: from now on, Live writes what the phones move while it records."""
        self._ask("/stagerig/auto", on=on)

    def reenable(self):
        """Every automation that a move switched off plays again."""
        self._ask("/stagerig/reenable")

    def remove(self, control, name):
        """Ask Live to delete one track. A control says which, the name that it is still the one on the phone."""
        self._ask("/stagerig/remove", id=control, name=name)

    def step(self, redo, number):
        """Live's own Undo or Redo. The number belongs to the text on the button, so it does that or nothing."""
        button = self.redo if redo else self.undo
        if not button or number != button["id"]:
            raise Refused(OLDER, "stale")
        if not button["on"]:
            raise Refused("There is nothing to %s in Live." % ("redo" if redo else "undo"), "stale")
        self._ask("/stagerig/undo", id=number, redo=int(redo))

    def _ask(self, address, values=None, first=None, **wish):
        now = time.monotonic()
        if self.rig.performance.error == self.complaint and now - self.complained > 1:
            self.rig.performance.error = ""  # A phone shows the same sentence only once in a row.
        self.number += 1
        self.waiting[self.number] = now, first or now, values
        self.rig.send_osc(address, self.number, json.dumps(dict(wish, i=self.instance), separators=(",", ":")))

    def _complain(self, message):
        self.complaint = self.rig.performance.error = message
        self.complained = time.monotonic()
        return True

    def _look_for_lost(self):
        """Live answers in the order it was asked in, so what is still open now is lost. What a control should have is said
        again, unless somebody has wished for something else since."""
        lost, again, began = False, {}, self.seen
        for number, (sent, first, values) in list(self.waiting.items()):
            if self.seen - sent <= LATE:
                continue
            del self.waiting[number]
            if values is None or self.seen - first > GIVE_UP:
                lost = True
            else:
                again.update((c, v) for c, v in values.items() if self.latest[c] == number and c in self.places)
                began = min(began, first)
        if again:
            self._put(again, first=began)
        return lost and self._complain(NO_ANSWER)

    def _expect(self, sent):
        """Live has sent this many packets. Those we haven't seen by now are lost."""
        if sent > self.last:
            self.last = self.missing = sent

    def _read_status(self, count, listeners, runs, longest):
        self.seen = time.monotonic()
        self.stats = {"packets": count, "listeners": listeners, "runs": runs, "longest_ms": round(longest, 1)}
        self._expect(count)
        return self._look_for_lost()

    def _read_values(self, packet):
        new = [control for control, value in packet["v"] if self._store(packet["n"], control, value)]
        if any(self.places[control][1] == "arm" for control in new):
            self.rig.performance.sync_shift()  # Armed in Live, or from another phone.
        return bool(new)

    def _store(self, packet, control, value):
        """Keep a value. Returns True if the rig shows something new."""
        if packet < self.values.get(control, (0, None))[0]:
            return False
        self.values[control] = (packet, value)
        if control not in self.places:
            return False  # Part of a picture that isn't complete yet.
        shown, key = self.places[control]
        if key in SWITCHES:
            value = bool(value)
        before, shown[key] = shown[key], value
        return before != value

    def _read_part(self, packet):
        if packet["key"] < self.key:
            return False
        if packet["key"] > self.key:
            self.key, self.parts = packet["key"], {}
        self.parts[packet["part"]] = packet
        new = False
        for track in packet["tracks"]:
            for control, *_, value in [*track["c"].values(), *track.get("controls", ())]:
                new = self._store(packet["n"], control, value) or new
        if len(self.parts) < packet["parts"]:
            return new
        parts = [self.parts[number] for number in sorted(self.parts)]
        self.parts = {}
        self._show(parts)
        return True

    def _show(self, parts):
        """The picture is complete. Make the rig look like it."""
        rig = self.rig
        rig.raw_tracks, rig.device_params = {}, {}
        self.places, self.controls, self.outputs = {}, {}, {}
        self.scale = parts[0].get("scale") or None
        for part in parts:
            for track in part["tracks"]:
                self._show_track(track)
        rig.num_tracks = len(rig.raw_tracks)
        rig.last_track_sig = tuple(track["raw_name"] for track in rig.raw_tracks.values())
        returns = parts[0]["returns"]
        rig.send_slots_ok = {0: len(returns) > 0, 1: len(returns) > 1}
        rig.performance.set_send_names(returns)

        first = min(part["n"] for part in parts)
        self.values = {c: v for c, v in self.values.items() if c in self.places or v[0] > first}
        if self.missing is not None and self.missing < first:
            self.missing = None
        self.complete = True
        rig.send_osc("/stagerig/stat*")  # The bridge lists transposed tracks by their place, which may be new.

    def _show_track(self, track):
        index = track["t"]
        row = self.rig._ensure_track(index)
        if index < 0:
            self.outputs[index] = self.rig.raw_tracks.pop(index)
        row["role"] = track.get("role", "")
        row["color"] = f"#{track.get('color', 0) & 0xFFFFFF:06x}"
        row.update(raw_name=track["name"], group=track["group"], has_midi_input=track["midi"] == 1,
                   can_be_armed="arm" in track["c"], routing={"type", "channel"})
        for name, (control, _) in track["c"].items():
            row.setdefault(MIXER[name], 0.0)  # Sends after the second one.
            self._place(control, index, MIXER[name], row, MIXER[name])
        if not row["has_midi_input"]:
            return
        row.update(color=f"#{track['color'] & 0xFFFFFF:06x}", input_type=track["in"][0], input_channel=track["in"][1],
                   devices=[name for name, _, _ in track["devices"]],
                   device_types=[kind for _, kind, _ in track["devices"]],
                   devices_can_chain=[bool(chains) for _, _, chains in track["devices"]])
        if track["main"] >= 0:
            # Every device has "Device On" as its first parameter. Saved snapshots count from there.
            controls = [[0, "Device On", 0.0, 1.0, 1.0], *track["controls"]]
            _, names, mins, maxs, values = map(list, zip(*controls))
            self.rig.device_params[index, track["main"]] = dict(names=names, mins=mins, maxs=maxs, values=values)
            for number, control in enumerate(track["controls"], 1):
                self._place(control[0], index, (track["main"], number), values, number)

    def _place(self, control, index, what, shown, key):
        self.controls[index, what] = control
        self.places[control] = (shown, key)
        packet, value = self.values[control]
        self._store(packet, control, value)
