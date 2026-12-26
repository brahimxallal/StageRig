"""What the bridge and Live would do with a take, and the camera phone with its film, for the demo without them.

It takes the same messages and answers with the same reports, so the demo phones behave like real ones.
"""

import base64
import json
import math
import secrets
import struct
import tempfile
import threading
import time
from types import SimpleNamespace

import cover
import live_picture
from api import Refused

TICK = 0.1
# What the demo's camera films: a keyboard and the word Demo, two pictures of 256 by 144 in VP8, as a browser wrote them.
PICTURES = [base64.b64decode(picture) for picture in (
    "cBkAnQEqAAGQAAqHCIWFiJmEiDgCIkt4unK/zNLJdHLtQn6A9EWHCOutm1sMweVqRH/W/q8qWdzKYl6iNrUfEZ5WpEgDWJ5QzinawHWHJc8+Y/SXhP3e5RnS"
    "z+0QQC95/rYZg8rUeqjrrZs49VIkHmze5miQWRui/XtEZtZy8q2HXZIy267/uT0CPfZNcewfMeQUvqbSFaa1zy9LWta1rWta1eePiMa5aAWY8xhSZ56f1+0z"
    "0Mgmaq7zOdSu7rR5RbGFJnhbzsBGFFIN72+HEmABQDsA/pZuI/nGzBKMdHQUSGRIfIqJ6A190tLInFsByVkmD8K8zvx7GHsPbK6cdje/hu51GoHRK5ERzwHO"
    "uyhIASSCiaqCsGPbRK+TGPYhEumugVaqSx8E/iTptey6jLULc6FNj1LLwbYzjFY5BBxBuz0oJ/BUwk07bc9SDYnRP/iLpv2xwUuiQuSoq2aZz1OhXfb4PGR1"
    "2ctcCjThFUEbEm5pwA4iKBIdnl084RwrfB4yOuzfa3HIe7Mi3ZZNUxg9rRgyudlHNUSmjH3wJgJDyjLgMvxoaVITgHavyMDuHiA3niUBcq3iy+MMRD4WbDiU"
    "wA==",
    "cBkAnQEqAAGQAAqHCIWFiJmEiDgCIkawg3K79YpZfo5dqSZYr/KaDJiRtswqNPFDwf5xxXAS8ryQEfxOxkOVSNtmFQFIxrJbjxvK8FVGAktW0CCEio6mhaGJ"
    "9NAL3n9BkxI22X7EMmJGyJP/wXs2TgLFkYYaE9v71uF4kSRA7wRGVsk5CstX7TV/uBIEEEYiPuNHzY97oXhQ9LjDxNn6F/ZXnWlRrdfhDqISBTC/m4gcYGCB"
    "qG+X2fN/wVMJXr4KWnmsQ3XwBiPhA3G54NSI8q9C8HAA/pZs4/nGuBGKdHQUSGMF7cO3jjSX0tLInFr9KMbFtXbzsEwKIz4XL3XiRKbEqH/9nzS6Kxmh53Kr"
    "X7jIASSCiaqCsGPbRK+TzRCk9nbld8cR8cvdQzSWCmIpwxJQKAn7vg8slwnRVv3zIC5YMAWCbeLodgA9sEBIiPR0n5COA3753Bd3RP7nEF5bh9dUa1wC+Zkp"
    "7Kn5COA375jgeoCaecNIU3weL/s6/0fZtZ6s9p4D1p7K1V/aqBEW4oQNGu8YwKGauokc3PMj9nqsIX8nOVDGsykzSmQRNzrfRiJ+duS+KWtSkwHf7HNsYGTd"
    "1AA=")]


class DemoLive:
    """What the script in Live can do with the mixer, for the demo without Live."""

    CAN = ["automation", "gestures", "levels", "remove", "undo", "pan"]

    def __init__(self, rig):
        self.rig = rig
        self.auto, self.number = False, 0
        self.written = {(3, "volume"): .85}  # The automation of the song: the level of one track
        self.over = set()                    # What a move has switched off
        self.done, self.undone = [], []      # The steps that Undo and Redo know, the newest last: see _step()
        self.sounding = False

    def state(self):
        return {"live": {"script": "demo", "major": 12, "version": "12.3", "view": "arrangement", "can": self.CAN, "update": ""},
                "automation": {"auto": self.auto, "armed": False, "overridden": bool(self.over)},
                **{name: {"on": bool(steps), "id": steps[-1]["id"] if steps else 0, "text": steps[-1]["text"] if steps else ""}
                   for name, steps in (("undo", self.done), ("redo", self.undone))}}

    def sound(self):
        """Somebody looks at the meters, so they move until nobody does."""
        def run():
            while self.rig.levels.eyes:
                self.rig.levels.put(self.levels())
                time.sleep(.04)
            self.sounding = False
        if not self.sounding:
            self.sounding = True
            threading.Thread(target=run, name="demo-levels", daemon=True).start()

    def levels(self):
        """How loud the sounds that are on would be while a song plays, each in a rhythm of its own."""
        with self.rig.lock:
            rows, beat, shown = self.rig.raw_tracks, time.monotonic() * self.rig.tempo / 60, {}
            alone = any(row["solo"] for row in rows.values())
            for index, row in rows.items():
                if not self.rig.is_playing or not row["arm"] or row["mute"] or alone and not row["solo"]:
                    continue
                fader = 40 * row["volume"] - 34 if row["volume"] > .4 else 130 * row["volume"] - 70
                struck = math.exp(-3 * (beat * (1 + index % 3) / 2 % 1))
                loud = fader - 4 - index % 4 * 2 + 16 * (struck - 1)
                shown[index] = [round(max(-70, loud - less), 1) for less in (0, 2 * math.sin(beat / 4 + index) ** 2)]
            return shown

    def changed(self, index, what, value):
        """A phone moves something. A recording keeps the move while Auto Write is on. Else what is written there stops."""
        if what not in ("arm", "solo"):  # Those are no steps in Live's Undo.
            last, now = self.done[-1] if self.done else {"at": -1}, time.monotonic()
            if last["at"] < 0 or now - last["at"] > .5:
                last = self._step(at=now)
            last["at"], self.undone = now, []
            last["values"][index, what] = (last["values"].get((index, what), [self._value(index, what)])[0], value)
        self.rig.performance._demo.edited()
        if self.auto and self.rig.is_recording():
            self.written[index, what] = value
        elif (index, what) in self.written:
            self.over.add((index, what))

    def _step(self, at=-1, text="", track=None):
        """A step for Undo: values before and after, or a track that went. A finger that goes on moving goes on with its step."""
        self.number += 1 if text else 0
        self.done.append({"id": self.number if text else 0, "text": text, "at": at, "values": {}, "track": track})
        self.undone = []
        return self.done[-1]

    def _value(self, index, what, value=None):
        """What a control shows. Give a value to change it."""
        place, key = (self.rig.device_params[index, what[0]]["values"], what[1]) if isinstance(what, tuple) else (self.rig.raw_tracks[index], what)
        if value is not None:
            place[key] = value
        return place[key]

    def perform(self, intent):
        """Do what only the script can. Returns False if this is something else."""
        kind, tracks = intent.get("type"), self.rig.raw_tracks
        if kind == "autoWrite":
            self.auto = intent.get("on") is True
        elif kind == "reenableAutomation":
            for index, what in self.over & {(i, w) for i, w in self.written if i in tracks}:
                tracks[index][what] = self.written[index, what]
            self.over.clear()
        elif kind == "deleteTrack":
            row = self.rig._meant(self.rig._mix_tracks(), intent)
            if intent.get("name") != row["name"] or not row.get("removable"):
                raise Refused(live_picture.GONE, "stale")
            self._step(text="Delete " + row["name"], track=(row["index"], tracks.pop(row["index"])))
        elif kind in ("undoLive", "redoLive"):
            here, there = (self.done, self.undone)[::1 if kind == "undoLive" else -1]
            if not here or intent.get("id") != here[-1]["id"]:
                raise Refused(live_picture.OLDER, "stale")
            step = here.pop()
            there.append(dict(step, at=-1))
            for (index, what), values in step["values"].items():
                self._value(index, what, values[kind == "redoLive"])
            if step["track"] and kind == "redoLive":
                tracks.pop(step["track"][0])
            elif step["track"]:
                self.rig.raw_tracks = dict(sorted([*tracks.items(), step["track"]]))
        else:
            return False
        return True


def film(seconds):
    """A silent WebM film of the two pictures in turn, in which a browser finds every place at once."""
    def part(name, *inside):
        body = b"".join(inside)
        return bytes.fromhex(name) + (1 << 56 | len(body)).to_bytes(8, "big") + body

    def number(name, value):
        return part(name, value.to_bytes(4, "big"))

    rows = [part("1f43b675", number("e7", 500 * n), part("a3", b"\x81\0\0\x80", PICTURES[n % 2])) for n in range(int(2 * seconds) + 1)]
    about = part("1549a966", number("2ad7b1", 1000000), part("4489", struct.pack(">d", 1000 * seconds)), part("4d80", b"demo"),
                 part("5741", b"demo")) + part("1654ae6b", part("ae", number("d7", 1), number("73c5", 1), number("83", 1), part("86", b"V_VP8"),
                                                                part("e0", number("b0", 256), number("ba", 144))))
    return part("1a45dfa3", number("4286", 1), number("42f7", 1), number("42f2", 4), number("42f3", 8), part("4282", b"webm"),
                number("4287", 2), number("4285", 2)) + part("18538067", about, *rows)


class DemoCamera:
    """The camera phone and what becomes of its films. The phone comes by itself a moment after the camera was turned on, and the
    video goes through its steps as time passes. It answers like camera.Camera and like its covers."""

    COMES, SENDS, STEP = 8, 2, 3  # Seconds until the phone is there, until a film has arrived, and for each step of its video

    def __init__(self, rig):
        self.rig, self.covers = rig, self
        self.code = secrets.token_hex(8)  # Opens nothing.
        self.comes = time.monotonic() + self.COMES
        self.known, self.last, self.told = {}, None, None  # The films by their key, the one that counts, and what the phones know
        self.wish = {"style": cover.STYLES[-1], "mix": 0, "sound_ms": 0, "sound": cover.VOICES[0]}

    def here(self):
        return time.monotonic() >= self.comes

    def trouble(self):
        return "" if self.here() else "In the demo no phone is needed. The camera comes by itself."

    def expected(self):
        return True

    def busy(self):
        return False

    def log(self, *args, **more):
        pass

    def window(self):
        here = self.here()
        return {"on": True, "here": here, "ready": here, "error": "", "test": None, "text": self.trouble() or "Ready to film.",
                **({"picture": "It films in 4K (3840 × 2160) at 30 pictures a second."} if here else {})}

    def view(self):
        now, last, text = time.monotonic(), self.last, ""
        if last:
            text = {"asked": "Starting the camera", "filming": "Filming", "sending": "Saving the video"}.get(last.state) or self._cover(last)["text"]
            if last.state == "sending":
                text += f", {min(99, int(100 * (now - last.since) / self.SENDS))} %"
        return {"ready": self.here(), "here": self.here(), "text": self.trouble(), "format": "4K 30", "film": text, "state": last.state if last else "",
                "take": last.take if last else 0, "cover": self._cover(last) if last and last.state == "done" else None}

    def _cover(self, last):
        done = (time.monotonic() - last.since) / self.STEP
        step = [*cover.STEPS, ""][min(4, int(done))]
        percent = int(100 * (done % 1)) if step else 0
        return {**self.wish, "key": last.key, "state": "making" if step else "ready", "preview": 1, "again": False, "step": step, "percent": percent,
                "text": cover.STEPS[step] + (f", {percent} %" if percent else "") if step else "Video ready",
                "sounds": [voice for voice in cover.VOICES if voice == "raw" or done >= 2], "job": "", "seen": last.seen}

    def tick(self):
        """Once a second."""
        last = self.last
        if last and last.state == "sending" and time.monotonic() - last.since > self.SENDS:
            last.state, last.since = "done", time.monotonic()
        if self.view() != self.told:
            self.told = self.view()
            self.rig._schedule_broadcast()

    # --- A take ---

    def roll(self, title="", instead=None):
        last = SimpleNamespace(key=secrets.token_hex(8), take=0, state="asked", began=0.0, since=0.0, seen=False, before=self.last,
                               name="Third Hand demo.webm")
        self.known[last.key] = self.last = last

        def started():
            last.state, last.began = "filming", time.monotonic()
            self.rig.film_started(last.key)
        timer = threading.Timer(.4, started)
        timer.daemon = True
        timer.start()
        return last.key

    def belongs(self, key, take):
        self.known[key].take = take

    def cut(self, key, keep=True):
        last = self.known.get(key)
        if last and keep:
            last.state, last.since = "sending", time.monotonic()
            last.long = last.since - last.began
            last.shown = {"late": 0, "plans": {style: [
                {"start": 0, "end": last.long, "fade_in": .3, "fade_out": .8, "aim": [.5, .5],
                 "keyframes": [[0, 1], *([last.long * at, 1.15] for at in places), [last.long, 1]]} for places in ways]
                for style, ways in zip(cover.STYLES, (((),), ((.2,), (.5,), (.8,)), ((.7,),)))}}
        elif last:
            del self.known[key]
            self.last = last.before

    def has_video(self, take):
        return any(one.take == take and one.state != "asked" for one in list(self.known.values()))

    def show_take(self, take):
        self.last = next((one for one in list(self.known.values()) if one.take == take), None)
        return self.last and self.last.key

    def put_away(self, take, away):
        if away and self.last and self.last.take == take:
            self.last = None
        return True

    # --- Its video ---

    def _again(self, step):
        """This step has to be done again, and all that follow."""
        if self.last:
            self.last.since, self.last.seen = max(self.last.since, time.monotonic() - step * self.STEP), False
        self.tick()

    def take_sound(self, key, report, ahead, have, lines):
        have()
        self._again(0)

    def choose_edit(self, style, mix):
        self.wish.update(style=style, mix=mix)
        self._again(2)

    def move_sound(self, by):
        self.wish["sound_ms"] = cover.within(self.wish["sound_ms"] + by)
        self._again(2)

    def choose_sound(self, sound):
        self.wish["sound"] = sound
        self._again(3)

    def was_seen(self, key):
        self.known[key].seen = True
        self.tick()

    def file(self, key, kind, sound=""):
        """It is written while it is asked for, so nothing of it stays on the disk."""
        last = self.known.get(key)

        def opened(mode):
            stream = tempfile.TemporaryFile()
            stream.write(film(last.long))
            stream.seek(0)
            return stream
        return last and SimpleNamespace(name=last.name, open=opened)


class DemoTake:
    def __init__(self, performance):
        self.performance = performance
        self.state, self.id = "idle", 0
        self.start = self.end = self.limit = -1.0
        self.stopped_at = 0.0  # Where the recording ended, so where playback stops.
        self.before = None     # What Cancel goes back to.
        self.after = 0.0       # When recording begins.
        self.rehearsal = None
        self.takes = []        # The list of takes, oldest first
        self.again = 0         # The take that plays once more for the sound of its video
        self._last = 0.0
        self._timer = None

    @property
    def rig(self):
        return self.performance.rig

    def send(self, address, *args):
        if address == "/stagerig/take":
            self._take(*args)
        elif address == "/stagerig/t*kes":
            self._list()
        elif address == "/stagerig/locate":
            self._leave()
            self.performance.song_time = args[1]
        elif address == "/stagerig/play":
            self._leave()
            if args[1] >= 0:
                self.performance.song_time = args[1]
            self.rehearsal = args[1:4] if len(args) >= 4 else None
            self._run(True)
        elif address == "/live/song/continue_playing":
            self._run(True)
        elif address == "/live/song/stop_playing":
            self._run(False)
        elif address == "/live/song/stop_all_clips":  # Panic.
            self.state = "idle"
            self._run(False)
        elif address == "/live/song/cue_point/jump":
            self.performance.song_time = next(c["time"] for c in self.performance.locators if c["index"] == args[0])

    def _report(self):
        wait = max(0.0, self.after - time.monotonic()) if self.state == "countIn" else 0.0
        self.performance.receive("/stagerig/stat_take",
                                 [1, self.id, self.state, self.start, self.end, wait, ""])

    def _to(self, state):
        self.state = state
        self._report()

    def _run(self, playing):
        if not playing:
            self.rehearsal = None
        self.rig.is_playing = playing
        self._last = time.monotonic()
        self._arm()

    def _list(self):
        self.performance.receive("/stagerig/takes", [1, json.dumps(
            {"key": 0, "part": 1, "parts": 1, "takes": self.takes[::-1]})])

    def _add(self):
        """A finished recording. The take that it redoes is still in the list, but not heard."""
        span = self.performance._prepared()
        song = span["song"] if span else ""
        for take in self.takes:
            if take["song"] == song and take["start"] == self.start:
                take["on"] = False
        nr = 1 + sum(take["song"] == song for take in self.takes)
        self.takes.append({"id": self.id, "name": "Take %d" % nr, "at": int(time.time()), "song": song,
                           "start": self.start, "end": self.stopped_at, "on": True, "gone": False})
        self._list()

    def edited(self):
        """The mix isn't the one any more in which the takes were played."""
        fresh = [take for take in self.takes if take["on"] and not take.get("edited")]
        for take in fresh:
            take["edited"] = True
        if fresh:
            self._list()

    def _heard(self, why=""):
        """A take that plays once more for its video has come to its end, or why it did not."""
        number, self.again = self.again, 0
        if number:
            if not why:
                next(take for take in self.takes if take["id"] == number)["edited"] = False
                self._list()
            self.performance.receive("/stagerig/sound", [1, number, json.dumps({"why": why} if why else {"now": time.perf_counter()})])

    def _change(self, action, number, name=""):
        take = next(take for take in self.takes if take["id"] == number)
        if action in ("open", "recapture"):
            self.again = number if action == "recapture" else 0
            for other in self.takes:
                if other["song"] == take["song"] and other["start"] == take["start"]:
                    other["on"] = other is take
            self._run(False)
            self.id, self.start, self.stopped_at = number, take["start"], take["end"]
            self._play_back()
        elif action == "rename":
            take["name"] = name
        else:
            take["gone"] = action == "delete"
            if take["gone"] and number == self.id:
                self._leave()
        self._list()

    def _play_back(self):
        self.performance.song_time = self.start
        self._run(True)
        self._to("playing")

    def _leave(self):
        """Moving on in review keeps the take."""
        if self.state in ("playing", "review"):
            if self.state == "playing":
                self._run(False)
            self._to("idle")

    def _take(self, number, action, *values):
        if action in ("record", "redo"):
            if self.state not in ("idle", "playing", "review"):
                return
            self.before = (self.state, self.id, self.performance.song_time)
            if action == "record":
                start, self.end, self.limit, _quiet, bars = values[:5]  # A sixth one asks for the sound.
                self.start = self.performance.song_time if start < 0 else start
            else:
                bars = values[0]
                self.before = ("review", self.id, self.start)
            self._run(False)
            self.id = number
            self.performance.song_time = self.start
            beats = bars * self.performance.numerator * 4 / self.performance.denominator
            self.after = time.monotonic() + beats * 60 / self.rig.tempo
            self._to("countIn")
            self._arm()
        elif action == "stop" and self.state == "countIn":
            state, self.id, self.performance.song_time = self.before
            self._to("idle" if state == "idle" else "review")
        elif action == "stop" and self.state == "recording":
            self.stopped_at = self.performance.song_time
            self._add()
            self._play_back()
        elif action == "stop" and self.state == "playing":
            self._run(False)
            self._to("review")
            self._heard("Let the take play to its end.")
        elif action == "keep" and self.state in ("playing", "review"):
            self._run(False)
            self.performance.song_time = self.stopped_at if values[1] else self.start
            self._to("idle")
        elif action == "replay" and self.state == "review":
            self._play_back()
        elif action in ("open", "recapture", "rename", "delete", "undelete"):
            self._change(action, *values)

    def step(self):
        """Move the playhead and go on to the next state when it is time."""
        now = time.monotonic()
        passed, self._last = (now - self._last) * self.rig.tempo / 60, now
        if self.state == "countIn" and now >= self.after:
            self.performance.song_time = self.start
            self.rig.is_playing = True
            self._to("recording")
            return
        if not self.rig.is_playing:
            return
        self.performance.song_time += passed
        if self.rehearsal:
            start, end, repeat = self.rehearsal
            if self.performance.song_time >= end:
                self.performance.song_time = start if repeat else end
                if not repeat:
                    self._run(False)
            return
        stops = [beat for beat in (self.end, self.limit) if beat >= 0]
        if self.state == "recording" and stops and self.performance.song_time >= min(stops):
            self.stopped_at = self.performance.song_time = min(stops)
            self._add()
            self._play_back()
        elif self.state == "playing" and self.performance.song_time >= self.stopped_at:
            self.performance.song_time = self.stopped_at
            self._run(False)
            self._to("review")
            self._heard()

    def _arm(self):
        """Tick while something moves."""
        if self._timer or not (self.rig.is_playing or self.state == "countIn"):
            return

        def tick():
            with self.rig.lock:
                self._timer = None
                self.step()
                self.rig._schedule_broadcast()
                self._arm()

        self._timer = threading.Timer(TICK, tick)
        self._timer.daemon = True
        self._timer.start()
