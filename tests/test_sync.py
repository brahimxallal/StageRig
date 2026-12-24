"""What the phones are told: one full state, then patches and clock events. A virtual clock, no user data."""

import contextlib
import http.client
import json
import queue
import random
import threading
import unittest
from unittest.mock import patch

import server


def decode(message):
    """(name, data) of every event in one queued message."""
    for block in message.split("\n\n")[:-1]:
        name, data = block.split("\n", 1)
        yield name[len("event: "):], json.loads(data[len("data: "):])


class Phone:
    """Applies the live stream the way ui.html does."""

    def __init__(self, test, rig):
        self.test, self.queue, self.state = test, rig.subscribe(), None
        self.seen = []  # (name, bytes) of every event.
        self.read()

    def read(self):
        with contextlib.suppress(queue.Empty):
            while True:
                for name, data in decode(self.queue.get_nowait()):
                    self.seen.append((name, len(f"event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n")))
                    self.apply(name, data)
        return self.state

    def apply(self, name, data):
        if name == "state":
            self.state = data
            return
        self.test.assertEqual(data["run"], self.state["run"])
        if name == "clock":
            self.state.update(data)
            return
        self.test.assertEqual(data["base"], self.state["version"], "A patch didn't fit.")
        self.test.assertGreater(data["version"], data["base"])
        self.state.update(data["set"], version=data["version"])
        for track in self.state["tracks"]:
            track.update(data["tracks"].get(str(track["index"]), {}))
        for channel in self.state.get("mix_tracks", ()):
            channel.update(data["tracks"].get("m" + str(channel["index"]), {}))


class SyncCase(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        for target in (patch.object(server, "DEMO", True), patch.object(server, "obs"),
                       patch.object(server, "ensure_ableton_osc_installed", return_value={}),
                       patch("time.monotonic", lambda: self.now)):
            target.start()
            self.addCleanup(target.stop)
        with patch.object(server.threading, "Thread"):  # No heartbeat or broadcaster: the test decides when.
            self.rig = server.RigController()

    def truth(self):
        return json.loads(json.dumps(self.rig.get_snapshot()))

    def add_track(self, index, controls=4):
        self.rig._ensure_track(index).update(
            raw_name=f"Keyboard sound {index}", has_midi_input=True, input_type="Upper", input_channel="Ch. 1",
            devices=["Instrument Rack"], devices_can_chain=[True])
        self.rig.device_params[index, 0] = dict(
            names=["Device On"] + [f"Macro {i}" for i in range(controls)], values=[1] + [64] * controls,
            mins=[0] * (controls + 1), maxs=[1] + [127] * controls)


class PatchTests(SyncCase):
    def change(self, chance):
        """One random thing that can happen to a rig, including edits in place."""
        rig, data = self.rig, self.rig.data
        indices = sorted(rig.raw_tracks)
        free = [i for i in range(14) if i not in rig.raw_tracks]
        track = rig.raw_tracks[chance.choice(indices)] if indices else None
        macros = rig.device_params.get((track["index"], 0)) if track else None
        kind = chance.choice(("level", "level", "macro", "switch", "name", "add", "remove", "reorder", "set",
                              "songs", "edit", "connected", "position", "countIn", "locators", "nothing"))
        if kind == "level" and track:
            track[chance.choice(("volume", "send_a", "send_b"))] = round(chance.random(), 2)
        elif kind == "macro" and macros:
            slot = chance.randrange(1, len(macros["values"]))
            if chance.random() < 0.8:
                macros["values"][slot] = chance.randrange(128)
            else:
                macros["names"][slot] = f"Macro {chance.randrange(99)}"
        elif kind == "switch" and track:
            key = chance.choice(("arm", "mute", "solo"))
            track[key] = not track[key]
        elif kind == "name" and track:
            track[chance.choice(("raw_name", "group", "input_type"))] = f"Name {chance.randrange(6)}"
        elif kind == "add" and free:
            self.add_track(chance.choice(free))
        elif kind == "remove" and track:
            del rig.raw_tracks[track["index"]]
        elif kind == "reorder" and len(indices) > 1:
            a, b = (rig.raw_tracks[i] for i in chance.sample(indices, 2))
            a["raw_name"], b["raw_name"] = b["raw_name"], a["raw_name"]
            a["volume"], b["volume"] = b["volume"], a["volume"]
        elif kind == "set":
            rig.raw_tracks.clear()
            rig.device_params.clear()
            for i in range(chance.randrange(6)):
                self.add_track(i, chance.randrange(1, 9))
        elif kind == "songs":
            data["songs"] = [{"id": str(i), "name": f"Song {i}"} for i in range(chance.randrange(4))]
        elif kind == "edit":
            data["combos"].append({"id": str(chance.randrange(99)), "name": "Layer", "armedNames": []})
            data["ui"].setdefault("notes", {})["[\"Verse\",16]"] = f"Dm{chance.randrange(9)}"
        elif kind == "connected":
            rig.connected = not rig.connected
        elif kind == "position":
            rig.performance.song_time += chance.choice((0.0, 0.5, 1.0))
            rig.is_playing = chance.random() < 0.7
            rig.tempo = chance.choice((108.0, 120.0))
        elif kind == "countIn":
            rig.performance.take = chance.choice(("idle", "countIn", "review"))
            rig.performance._count_end = self.now + chance.randrange(9)
        elif kind == "locators":
            rig.performance.locators = [{"index": 0, "name": "Verse", "time": chance.randrange(3)}]

    def test_any_chain_of_changes_reaches_the_phones_exactly(self):
        for seed in range(8):
            chance = random.Random(seed)
            phones = [Phone(self, self.rig)]
            for step in range(150):
                for _ in range(chance.choice((1, 1, 1, 3))):
                    self.change(chance)
                self.now += chance.choice((0.0, 0.3))
                before = self.rig.sent
                self.rig._broadcast_now()
                after = self.truth()
                if step % 40 == 20:
                    phones.append(Phone(self, self.rig))  # Joins in the middle.
                for phone in phones:
                    self.assertEqual(phone.read(), after, f"seed {seed}, step {step}")
                if before and before["version"] != after["version"]:
                    moved = {k for k in after if after[k] != before[k]}
                    self.assertTrue(moved - {"version", "song_time", "count_in"}, f"seed {seed}: empty version")
            self.rig.sse_clients.clear()

    def test_position_only_sends_a_clock_and_nothing_sends_nothing(self):
        phone = Phone(self, self.rig)
        version, phone.seen = self.rig.version, []
        self.rig._broadcast_now()
        self.now += 60  # Time alone changes nothing that phones see.
        self.rig._broadcast_now()
        phone.read()
        self.assertEqual(phone.seen, [])
        self.rig.performance.song_time = 4.5
        self.rig._broadcast_now()
        self.assertEqual(phone.read()["song_time"], 4.5)
        self.assertEqual([name for name, _ in phone.seen], ["clock"])
        self.assertEqual(self.rig.version, version)

    def test_a_state_asked_for_between_two_broadcasts_fits_the_next_patch(self):
        phone = Phone(self, self.rig)
        self.rig.raw_tracks[1]["arm"] = True
        asked = self.rig._broadcast_now()  # As /api/state does it.
        self.rig.raw_tracks[1]["arm"] = False
        self.rig._broadcast_now()
        late = Phone(self, self.rig)
        late.state = json.loads(json.dumps(asked))
        other = phone.queue.queue[-1]
        for name, data in decode(other):
            late.apply(name, data)
        self.assertEqual(late.state, self.truth())
        self.assertEqual(phone.read(), self.truth())


class RaceTests(SyncCase):
    def test_a_phone_that_connects_during_a_broadcast_misses_nothing(self):
        first = Phone(self, self.rig)
        joined, encode = [], server.sse_event
        thread = threading.Thread(target=lambda: joined.append(self.rig.subscribe()))

        def during(name, data):
            if name == "patch" and not thread.ident:
                thread.start()
                thread.join(0.1)
                self.assertTrue(thread.is_alive(), "A phone joined between a snapshot and its patch.")
                self.rig.raw_tracks[0]["volume"] = 0.3  # And the rig moves on meanwhile.
            return encode(name, data)

        self.rig.raw_tracks[0]["volume"] = 0.2
        with patch.object(server, "sse_event", during):
            self.rig._broadcast_now()
            thread.join(5)
        second = Phone.__new__(Phone)
        second.test, second.queue, second.state, second.seen = self, joined[0], None, []
        self.rig._broadcast_now()
        self.assertEqual(first.read(), self.truth())
        self.assertEqual(second.read(), self.truth())

    def test_changes_from_several_threads_stay_in_order(self):
        phone = Phone(self, self.rig)
        phone.queue.maxsize = 0  # Every patch is kept, so each one has to fit the one before.
        together = threading.Barrier(5)

        def player(number):
            together.wait(5)
            for i in range(40):
                with self.rig.lock:
                    self.rig.raw_tracks[number]["volume"] = i / 100
                    self.rig.performance.song_time += 1
                    self.rig._schedule_broadcast(immediate=True)  # Some callers hold the lock.
                if i % 8 == 0:
                    self.rig._broadcast_now()  # A phone without the stream asks for the answer.

        with patch.object(server.time, "sleep", lambda seconds: None):
            loop = threading.Thread(target=self.rig._broadcast_loop, daemon=True)
            players = [threading.Thread(target=player, args=(n,), daemon=True) for n in range(4)]
            loop.start()
            for thread in players:
                thread.start()
            together.wait(5)
            for thread in players:
                thread.join(5)
            self.rig._running = False
            self.rig._changed.set()
            loop.join(5)
        self.assertFalse(loop.is_alive(), "The broadcaster did not stop.")
        self.rig._broadcast_now()
        self.assertEqual(phone.read(), self.truth())

    def test_a_phone_that_stalls_for_minutes_gets_one_full_state(self):
        phone = Phone(self, self.rig)
        for i in range(1000):
            self.rig.raw_tracks[0]["volume"] = (i % 90) / 100
            self.rig.performance.song_time += 1
            self.rig._broadcast_now()
            self.assertLessEqual(phone.queue.qsize(), server.PHONE_QUEUE)
        phone.seen = []
        self.assertEqual(phone.read(), self.truth())
        self.assertEqual([name for name, _ in phone.seen].count("state"), 1)

    def test_the_first_change_goes_at_once_and_close_ones_together(self):
        phone = Phone(self, self.rig)
        sent, waits = [], []

        def wait(seconds):
            waits.append(seconds)
            sent.append(phone.queue.qsize())
            if len(waits) == 1:
                for volume in (0.1, 0.2, 0.3):
                    self.rig.raw_tracks[0]["volume"] = volume
                    self.rig._schedule_broadcast()
            else:
                self.rig._running = False
                self.rig._changed.set()

        self.rig.raw_tracks[0]["arm"] = False
        self.rig._schedule_broadcast()
        with patch.object(server.time, "sleep", wait):
            self.rig._broadcast_loop()
        self.assertEqual(waits, [0.035, 0.035])
        self.assertEqual(sent, [1, 2])  # One before the first wait, three changes in one after it.
        self.assertEqual(phone.read(), self.truth())


class SizeTests(SyncCase):
    def test_a_big_rig_costs_a_few_hundred_bytes_per_change(self):
        self.rig.raw_tracks.clear()
        self.rig.device_params.clear()
        for i in range(40):
            self.add_track(i, controls=8)
        self.rig.performance.sync_shift = lambda **kwargs: None
        phone = Phone(self, self.rig)
        self.assertGreater(phone.seen[0][1], 30000)

        def cost(change):
            phone.seen = []
            change()
            self.rig._broadcast_now()
            self.assertEqual(phone.read(), self.truth())
            return sum(size for _, size in phone.seen)

        self.rig.is_playing = True
        self.rig._broadcast_now()
        phone.read()
        self.assertLess(cost(lambda: setattr(self.rig.performance, "song_time", 1.0)), 150)
        self.assertLess(cost(lambda: self.rig.perform({"type": "selectPatch", "track": 7})), 300)
        self.assertLess(cost(lambda: self.rig.perform(
            {"type": "setParam", "track": 7, "param": "volume", "value": 0.5})), 200)
        # A rack control is sent with the other seven of its track.
        self.assertLess(cost(lambda: self.rig.perform(
            {"type": "setDeviceParam", "track": 7, "device": 0, "param": 2, "value": 90})), 1000)


class AnswerTests(SyncCase):
    def setUp(self):
        super().setUp()
        self.http = server.StageHTTPServer(("127.0.0.1", 0), server.Handler)
        self.addCleanup(self.http.server_close)
        thread = threading.Thread(target=self.http.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(self.http.shutdown)
        previous, server.rig = server.rig, self.rig
        self.addCleanup(setattr, server, "rig", previous)

    def ask(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.http.server_address[1], timeout=5)
        self.addCleanup(conn.close)
        conn.request(method, path, body and json.dumps(body), {"Content-Type": "application/json"} if body else {})
        return json.loads(conn.getresponse().read())

    def test_perform_answers_small_unless_the_phone_has_no_stream(self):
        phone = Phone(self, self.rig)
        answer = self.ask("POST", "/api/perform", {"type": "selectPatch", "track": 2})
        self.assertEqual(sorted(answer), ["ok", "version"])
        full = self.ask("POST", "/api/perform", {"type": "selectPatch", "track": 3, "full": True})
        self.assertEqual(full, self.truth())
        self.assertEqual(phone.read(), full)
        self.assertEqual(self.ask("GET", "/api/state"), full)
        error = self.ask("POST", "/api/perform", {"type": "selectPatch", "track": 99, "full": True})
        self.assertFalse(error["ok"])

    def test_band_page_gets_names_and_notes_again_only_when_they_change(self):
        first = self.ask("GET", "/api/band")
        self.assertEqual(len(first["locators"]), 5)
        again = self.ask("GET", "/api/band?rev=" + first["rev"])
        self.assertNotIn("locators", again)
        self.assertNotIn("notes", again)
        self.assertEqual(again["rev"], first["rev"])
        self.rig.data["ui"]["notes"] = {"[\"Verse\",16]": "Dm7"}
        changed = self.ask("GET", "/api/band?rev=" + first["rev"])
        self.assertEqual(changed["notes"], {"[\"Verse\",16]": "Dm7"})
        self.assertNotEqual(changed["rev"], first["rev"])


if __name__ == "__main__":
    unittest.main()
