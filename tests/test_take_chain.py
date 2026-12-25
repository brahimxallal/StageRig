"""Takes from the tap on the phone to Live and back: the real server part, the real bridge and a stand-in for Live."""

import json
import random
import time
import unittest
from unittest.mock import Mock, patch

from performance import Performance
from server import osc_decode, osc_encode
from test_bridge import StageCase
from test_performance import Take, rig_stub
from test_takes import TakeStage, notes


class Chain(TakeStage):
    def __init__(self, test, **options):
        self.p = None
        super().__init__(test, **options)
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


class ChainTests(StageCase):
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

    def test_a_filmed_take_hands_over_its_parts_and_gets_a_new_sound_after_an_edit(self):
        chain = Chain(self)
        chain.tap("recordTake", bars=0, film=True)
        chain.p.film_started("film1")
        chain.wait(4)
        chain.tap("stopTake")
        chain.rest()
        chain.wait(4)
        (film, report, ahead, have, _), _ = chain.camera.take_sound.call_args
        self.assertEqual((film, ahead, [part["name"] for part in report["stems"]]), ("film1", 0, ["Keys"]))
        have()
        chain.wait(1)
        self.assertEqual([t.name for t in chain.song.tracks], ["Keys"])
        (take,) = chain.p.snapshot()["takes"]
        self.assertNotIn("edited", take)
        chain.keys.mixer_device.volume.put("value", .3)
        chain.wait(1)
        self.assertTrue(chain.p.snapshot()["takes"][0]["edited"])
        self.assertEqual(chain.camera.take_sound.call_count, 1)  # Nothing plays by itself.
        self.assertIsNone(chain.tap("recapture", id=take["id"]))
        self.assertTrue(chain.wait(3, lambda: chain.p.playing), chain.p.error)
        chain.rest()
        chain.wait(4)
        (film, again, _, have, _), _ = chain.camera.take_sound.call_args
        self.assertEqual((film, chain.camera.take_sound.call_count, chain.p.error), ("of%d" % take["id"], 2, ""))
        self.assertNotEqual(again["file"], report["file"])
        self.assertEqual([part["name"] for part in again["stems"]], ["Keys"])
        self.assertNotIn("edited", chain.p.snapshot()["takes"][0])
        have()
        chain.wait(1)
        self.assertEqual([t.name for t in chain.song.tracks], ["Keys"])
        self.assertFalse(chain.live.errors + chain.live.misuse)

    def test_a_restart_of_the_script_in_mid_take_costs_neither_the_take_nor_its_video(self):
        for when in (.2, 2):
            with self.subTest(when=when):
                chain = Chain(self, count_in=1)
                chain.tap("recordTake", bars=1, film=True)
                chain.p.film_started("film1")
                number = chain.p._film[1]
                self.assertTrue(chain.wait(5, lambda: chain.p.take == "countIn"))
                chain.wait(when)
                if when > 1:
                    self.assertTrue(chain.wait(5, lambda: chain.p.take == "recording"))
                chain.restart()
                chain.p.reset()  # As the server does it when another script answers
                chain.p.sync()
                self.assertTrue(chain.wait(5, lambda: chain.p.take == "recording"))
                chain.wait(2)
                self.assertEqual((chain.p.take, chain.p._take_id, chain.p.can_record), ("recording", number, True))
                chain.tap("stopTake")
                chain.rest()
                chain.wait(4)
                chain.camera.cut.assert_called_once_with("film1", True)
                (film, report, _, _, _), _ = chain.camera.take_sound.call_args
                self.assertEqual((film, [part["name"] for part in report["stems"]]), ("film1", ["Keys"]))
                self.assertEqual([(t["id"], t["on"]) for t in chain.p.snapshot()["takes"]], [(number, True)])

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


class FilmTests(Take):
    """The sound of a filmed take, from Live's answers to the camera."""

    def setUp(self):
        super().setUp()
        self.camera = self.rig.camera = Mock()
        self.camera.trouble.return_value, self.camera.roll.return_value = "", "film1"
        self.camera.has_video.side_effect = self.camera.show_take.side_effect = lambda number: number == 7 and "film7"
        clock = patch("time.perf_counter", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.p.receive("/stagerig/sound", [1, 0, ""])  # This bridge can record sound.

    def filmed(self):
        self.tap("recordTake", film=True, bars=0)
        self.p.film_started("film1")
        number = self.number()
        for state in ("countIn", "recording", "playing"):
            self.stat(state, number)
        return number

    def sound(self, number, **report):
        return self.p.receive("/stagerig/sound", [1, number, json.dumps(dict({"now": self.now, "file": "mix.wav"}, **report))])

    def stem(self, number, place, name):
        self.p.receive("/stagerig/stems", [1, number, place, json.dumps({"kind": "played", "name": name})])

    def given(self):
        """What the camera got: the film, the names of the parts, and whether Live may tidy up."""
        self.camera.take_sound.assert_called()
        (film, report, ahead, have, lines), _ = self.camera.take_sound.call_args
        have()
        self.assertEqual(ahead, 0.0)
        self.assertNotIn("parts", report)
        return film, [stem["name"] for stem in report.get("stems", ())], self.sent[-1]

    def test_the_parts_are_asked_for_and_the_camera_gets_all_of_it_at_once(self):
        number = self.filmed()
        self.assertEqual(self.sent[-1], ("/stagerig/sound", number))
        self.sound(number, parts=2)
        self.assertEqual(self.sent[-2:], [("/stagerig/stems", number, 0), ("/stagerig/stems", number, 1)])
        self.sent.clear()
        self.stem(number, 1, "Keys")
        self.stem(number, 1, "Keys again")
        self.stem(number + 1, 0, "Of another take")
        self.assertEqual(self.sent, [])  # The other question is on its way.
        self.now += 1
        self.p.poll()
        self.assertIn(("/stagerig/stems", number, 0), self.sent[-20:])  # This one got lost.
        self.camera.take_sound.assert_not_called()
        self.stem(number, 0, "Song")
        self.assertEqual(self.given(), ("film1", ["Song", "Keys"], ("/stagerig/sound", number, 1)))
        self.stem(number, 0, "Song")
        self.sound(number, parts=2)
        self.camera.take_sound.assert_called_once()

    def test_a_part_that_never_comes_holds_nothing_up(self):
        number = self.filmed()
        self.sound(number, parts=2)
        self.stem(number, 0, "Song")
        for _ in range(4):
            self.now += 1
            self.p.poll()
        self.assertEqual(self.given()[:2], ("film1", []))  # A video without one of the instruments is no use.
        self.stem(number, 1, "Keys")
        self.camera.take_sound.assert_called_once()

    def test_a_last_part_that_comes_late_but_before_anybody_looked_counts(self):
        number = self.filmed()
        self.sound(number, parts=1)
        self.now += 5
        self.stem(number, 0, "Keys")
        self.assertEqual(self.given()[:2], ("film1", ["Keys"]))

    def test_a_sound_without_parts_goes_on_at_once(self):
        why = "Live has no room for another track."
        for more, alone in (({}, ""), ({"parts": 0, "alone": why}, why)):
            with self.subTest(**more):
                self.camera.take_sound.reset_mock()
                number = self.filmed()
                self.sound(number, **more)
                self.assertEqual(self.given()[:2], ("film1", []))
                self.assertEqual(set(self.camera.take_sound.call_args[0][1]), {"now", "file"})
                self.camera.log.assert_called_with("take-sound", parts=0, late=False, alone=alone)
                self.stat("review", number)

    def test_a_first_take_without_a_sound_says_why(self):
        number = self.filmed()
        self.assertTrue(self.sound(number, why="Live has no room for another track."))
        self.camera.no_sound.assert_called_once_with("film1", "Live has no room for another track.")
        self.assertEqual(self.sent[-1], ("/stagerig/sound", number, 1))
        older = "Close and reopen Ableton Live once. If this stays, open Third Hand on the PC."
        for can, seconds, why in ((True, 20, "Live did not answer."), (False, 0, older)):
            self.stat("review", number)
            self.camera.no_sound.reset_mock()
            self.p.can_sound = can
            number = self.filmed()
            for _ in range(seconds):
                self.now += 1
                self.p.poll()
            self.camera.no_sound.assert_called_once_with("film1", why)

    def test_a_new_message_alone_reaches_the_phone(self):
        number = self.review()
        self.assertTrue(self.stat("review", number, message="Redo records on Pad now."))
        self.assertFalse(self.stat("review", number, message="Redo records on Pad now."))

    def test_where_a_take_was_recorded_and_that_it_was_edited_reach_the_phone(self):
        number = self.record()
        self.p.receive("/stagerig/stat_take", [1, number, "recording", 0.0, 128.0, 0.0, "", "session"])
        self.assertEqual(self.p.snapshot()["take_info"]["view"], "session")
        self.stat("recording", number)
        self.assertEqual(self.p.snapshot()["take_info"]["view"], "arrangement")  # As an older bridge says it.
        rows = [dict(id=n, name="Take", at=1, song="", start=0, end=8, on=True, gone=False, **more)
                for n, more in ((1, {}), (2, {"edited": 1}), (3, {"view": "session"}))]
        self.p.receive("/stagerig/takes", [1, json.dumps(dict(key=1, part=1, parts=1, takes=rows))])
        self.assertEqual([{k: v for k, v in take.items() if k in ("edited", "view")} for take in self.p.snapshot()["takes"]],
                         [{}, {"edited": True}, {"view": "session"}])

    def test_the_phone_knows_which_takes_have_a_video(self):
        self.again()
        self.assertEqual([(t["id"], t["video"]) for t in self.p.snapshot()["takes"]], [(7, True), (8, False)])
        self.rig.camera = None
        self.assertEqual([(t["id"], t["video"]) for t in self.p.snapshot()["takes"]], [(7, False), (8, False)])

    def again(self):
        rows = [dict(id=n, name="Take", at=1, song="", start=0, end=8, on=True, gone=False) for n in (7, 8)]
        self.p.receive("/stagerig/takes", [1, json.dumps(dict(key=1, part=1, parts=1, takes=rows))])
        self.tap("recapture", id=7)
        self.assertEqual(self.asked(), ("recapture", 7))
        return self.number()

    def test_a_take_is_played_once_more_for_the_sound_of_its_video(self):
        self.again()
        self.stat("playing", 7)
        for _ in range(100):  # A long take. Live has nothing to say before it is over.
            self.now += 1
            self.p.poll()
        self.camera.take_sound.assert_not_called()
        self.stat("review", 7)
        self.p.poll()
        self.assertEqual(self.sent.count(("/stagerig/sound", 7)), 1)
        self.sound(7)
        self.assertEqual(self.given()[:2], ("film7", []))
        self.camera.wants_sound.assert_not_called()  # The video keeps its sound until the new one is here.
        self.camera.cut.assert_not_called()

    def test_a_recapture_that_came_to_nothing_leaves_the_sound(self):
        self.again()
        self.stat("playing", 7)
        self.stat("review", 7)
        self.assertTrue(self.sound(7, why="It was stopped before the end."))
        self.assertIn("keeps the sound it had", self.p.error)
        self.camera.no_sound.assert_not_called()
        self.camera.take_sound.assert_not_called()

    def test_a_recapture_that_live_refuses_is_forgotten(self):
        self.p.receive("/stagerig/take", [0, self.again(), "Play the song of this take first."])
        self.assertEqual(self.p.error, "Play the song of this take first.")
        self.sent.clear()
        self.p.poll()
        self.assertNotIn(("/stagerig/sound", 7), self.sent)

    def test_the_video_of_a_take_that_live_cannot_open_any_more_is_shown(self):
        self.again()
        for number in (8, 7):
            self.now += 5
            self.camera.show_take.reset_mock()
            self.tap("openTake", id=number)
            self.p.receive("/stagerig/take", [0, self.number(), "Only the last takes can come back."])
            self.assertEqual((self.p.error, self.p.take), ("Only the last takes can come back.", "idle"))
            self.assertEqual(self.camera.show_take.call_count, number == 7)

    def test_no_other_refusal_shows_a_video(self):
        self.again()
        self.camera.show_take.reset_mock()
        self.now += 5
        self.tap("deleteTake", id=7)
        self.p.receive("/stagerig/take", [0, self.number(), "Finish the take first."])
        self.assertEqual((self.p.error, self.camera.show_take.call_count), ("Finish the take first.", 0))
        self.rig.camera = None
        self.tap("openTake", id=7)
        self.p.receive("/stagerig/take", [0, self.number(), "Only the last takes can come back."])
        self.assertEqual(self.p.error, "Only the last takes can come back.")

    def test_only_a_take_with_a_video_is_recaptured(self):
        self.again()
        self.stat("idle", 7)
        self.camera.show_take.reset_mock()
        for camera, number in ((self.camera, 8), (None, 7)):
            self.rig.camera = camera
            with self.assertRaisesRegex(ValueError, "This take has no video"):
                self.p.perform({"type": "recapture", "id": number})
        self.camera.show_take.assert_not_called()  # The phone goes on showing the video that it has.


if __name__ == "__main__":
    unittest.main()
