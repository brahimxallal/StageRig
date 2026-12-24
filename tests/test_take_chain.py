"""Takes from the tap on the phone to Live and back: the real server part, the real bridge and a stand-in for Live."""

import random
import time
import unittest
from unittest.mock import Mock, patch

from performance import Performance
from server import osc_decode, osc_encode
from test_performance import rig_stub
from test_takes import TakeStage, notes


class Chain(TakeStage):
    def __init__(self, test):
        self.p = None
        super().__init__(test)
        clock = patch.object(time, "monotonic", lambda: self.live.now)
        clock.start()
        test.addCleanup(clock.stop)
        rig = rig_stub([])
        rig.send_osc = self.send
        rig.connected, rig.raw_tracks = True, {0: {"arm": True}}
        self.films, camera = [], Mock()
        camera.expected.return_value, camera.trouble.return_value = True, ""
        camera.roll.side_effect = lambda *a, **k: self.films.append(k) or "film%d" % len(self.films)
        camera.show_take.side_effect = lambda number: "of%d" % number
        camera.put_away.return_value = True
        self.camera = rig.camera = camera
        self.rig, self.p = rig, Performance(rig)
        self.p.sync()
        self.wait(1.5)

    def send(self, address, *args):
        address, args = osc_decode(osc_encode(address, *args))
        if address == "/live/song/stop_playing":  # This one belongs to AbletonOSC, which isn't here.
            self.song.stop()
        else:
            self.live.ask(address, *args)

    def receive(self, address, args, way):
        super().receive(address, args, way)
        if self.p:
            self.p.receive(address, list(args))

    def wait(self, seconds, until=None):
        for _ in range(int(seconds * 100)):
            self.live.run(.01)
            self.rig.is_playing = self.song.running
            if round(self.live.now * 100) % 100 == 0:
                self.p.poll()
            if until and until():
                return True
        return until is None

    def tap(self, kind, **more):
        try:
            self.p.perform({"type": kind, **more})
        except ValueError as no:
            return str(no)

    def rest(self):
        assert self.wait(80, lambda: self.p.take in ("idle", "review") and not self.p.playing and not self.song.running), \
            (self.p.take, self.p.playing)
        self.wait(.3)


class ChainTests(unittest.TestCase):
    def test_redo_twice_then_the_first_take_again(self):
        chain = Chain(self)
        for number, pitch in enumerate((60, 72, 84)):
            chain.live.played = notes(pitch)
            chain.tap("retake" if number else "recordTake", bars=0)
            chain.wait(4 - number)
            chain.tap("stopTake")
            chain.rest()
            self.assertEqual([c[2] for c in chain.heard()["Keys"]], [[pitch]])
        takes = chain.p.snapshot()["takes"]
        self.assertEqual([(t["on"], t["open"]) for t in takes], [(True, True), (False, False), (False, False)])
        self.assertIsNone(chain.tap("openTake", id=takes[2]["id"]))
        self.assertTrue(chain.wait(3, lambda: chain.p.playing), chain.p.error)
        chain.rest()
        self.assertEqual([c[2] for c in chain.heard()["Keys"]], [[60]])
        self.assertEqual([t["open"] for t in chain.p.snapshot()["takes"]], [False, False, True])
        chain.camera.show_take.assert_called_once_with(takes[2]["id"])

    def test_any_order_of_taps_keeps_one_take_heard_and_both_sides_agree(self):
        for seed in range(40):
            with self.subTest(seed=seed):
                dice, chain, done = random.Random(seed), Chain(self), []
                for _ in range(12):
                    chain.live.played = notes(dice.randrange(40, 90)) if dice.random() < .85 else []
                    takes = chain.p.snapshot()["takes"] or [{"id": 0}]
                    kind = dice.choice(("recordTake", "retake", "retake", "keepTake", "openTake", "openTake", "deleteTake",
                                        "undoTake", "replayTake", "play", "toStart", "panic"))
                    done.append(kind)
                    if kind == "panic":
                        chain.p.panic()
                    else:
                        chain.tap(kind, bars=0, film=False, id=dice.choice(takes)["id"])
                    chain.wait(dice.choice((.02, .4, 2, 4)))
                    if chain.p.take in ("countIn", "recording"):
                        chain.tap("stopTake")
                    chain.wait(.5)  # Play may only just have arrived.
                    if chain.song.running and chain.p.take == "idle":
                        chain.tap("stop")
                    chain.rest()
                    chain.wait(3)  # Reports that are still on their way.
                    self.assertEqual(chain.p.take, chain.states[-1][1], done)
                    heard = [c for clips in chain.heard().values() for c in clips]
                    self.assertLessEqual(len({p for c in heard for p in c[2]}), 1, (done, heard))
                    takes = chain.p.snapshot()["takes"] or []
                    self.assertLessEqual(sum(t["on"] and not t["gone"] for t in takes), 1, (done, takes))
                    self.assertEqual(bool(heard), any(t["on"] and not t["gone"] for t in takes), (done, heard, takes))
                    self.assertFalse(chain.live.errors + chain.live.misuse)


if __name__ == "__main__":
    unittest.main()
