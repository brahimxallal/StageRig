"""What the bridge and Live would do with a take, for the demo without Live.

It takes the same messages and answers with the same reports, so the demo phones behave like real ones.
"""

import json
import threading
import time

TICK = 0.1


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

    def _change(self, action, number, name=""):
        take = next(take for take in self.takes if take["id"] == number)
        if action == "open":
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
                start, self.end, self.limit, _quiet, bars = values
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
        elif action == "keep" and self.state in ("playing", "review"):
            self._run(False)
            self.performance.song_time = self.stopped_at if values[1] else self.start
            self._to("idle")
        elif action == "replay" and self.state == "review":
            self._play_back()
        elif action in ("open", "rename", "delete", "undelete"):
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
