"""The picture of the Live set, as stagerig_follow.py sends it from inside Live."""

import json
import time

ADDRESSES = ("/stagerig/stat_follow", "/stagerig/set", "/stagerig/values", "/stagerig/put")
GONE = "The Live set just changed. Try again."  # The bridge says the same.
NO_ANSWER = "Live didn't answer. Try again."

# The mixer controls: their names in the picture, and in the state the phones get.
MIXER = {"volume": "volume", "arm": "arm", "mute": "mute", "solo": "solo",
         **{"send%d" % n: "send_" + chr(97 + n) for n in range(12)}}
SWITCHES = ("arm", "mute", "solo")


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
        self.scale = None           # The dB texts of Live's faders, see stagerig_follow.py.
        self.outputs = {}
        self.controls = {}          # (track, "volume") or (track, (device, parameter)): control
        self.number = 0             # The last change we sent.
        self.waiting = {}           # Changes without an answer: when they were sent
        self.complaint = None

    def receive(self, address, args):
        """Read one message from Live. Returns True if the phones have something new to show."""
        if address == "/stagerig/put":
            self.waiting.pop(args[1], None)
            return args[0] != 1 and self._complain(str(args[2]))
        if address == "/stagerig/stat_follow":
            if args[1] != self.instance:
                return False
            self.can_rehearse = len(args) > 6 and args[6] == 1
            changed = self._read_status(*args[2:6])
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
            self.rig.send_osc("/stagerig/set")

    def put(self, changes):
        """Send [(track, what, value), ...] as one change. The phones see it when Live reports it."""
        try:
            wish = [[self.controls[index, what], value] for index, what, value in changes]
        except KeyError:
            raise ValueError(GONE) from None
        if self.rig.performance.error == self.complaint:
            self.rig.performance.error = ""  # A phone shows the same sentence only once in a row.
        self.number += 1
        self.waiting[self.number] = time.monotonic()
        self.rig.send_osc("/stagerig/put", self.number, json.dumps({"i": self.instance, "v": wish}))

    def _complain(self, message):
        self.complaint = self.rig.performance.error = message
        return True

    def _expect(self, sent):
        """Live has sent this many packets. Those we haven't seen by now are lost."""
        if sent > self.last:
            self.last = self.missing = sent

    def _read_status(self, count, listeners, runs, longest):
        self.seen = time.monotonic()
        self.stats = {"packets": count, "listeners": listeners, "runs": runs, "longest_ms": round(longest, 1)}
        self._expect(count)
        if any(self.seen - sent > 2 for sent in self.waiting.values()):
            self.waiting.clear()
            return self._complain(NO_ANSWER)
        return False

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
