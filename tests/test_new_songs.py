"""A new song plays right after its download. Its beats and chords come afterwards, and no other song is ever in its way."""

import importlib.util
import json
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import PropertyMock, patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "scripts")]

import library  # noqa: E402
import song  # noqa: E402
import studio  # noqa: E402
from test_api import misfits  # noqa: E402
from test_requests import Case  # noqa: E402
from test_worker import behave, log  # noqa: E402

ALPHA, BETA, GAMMA = "yt:alpha000000", "yt:beta0000000", "yt:gamma000000"
NO_INTERNET = "No internet on the PC. This goes on when it is back."


class PlaysAtOnceTests(Case):
    def draft(self, w, title="Alpha"):
        """A typed song that is on in Live, while its analysis stands still."""
        w.tap("grab", text=title)
        w.until(lambda: w.active == title)
        w.until(lambda: "yt:" + (title.lower() + "0" * 11)[:11] in w.prepared())
        return w.now["active"]["rendition"]

    def heard(self, w, draft):
        """The analysis goes on, and the row means the finished song."""
        behave(w.studio, seconds=8)
        w.until(lambda: w.row()["rendition"] != draft)
        return w.row()["rendition"]

    def test_a_typed_song_is_on_in_live_before_anybody_has_heard_it(self):
        w = self.world(stay=["*", "beat"])
        draft = self.draft(w)
        row, active = w.row(), w.now["active"]
        self.assertEqual((row["state"], row["live"], row["draft"], row["key"], row["bpm"]), ("offline", True, True, "", None))
        self.assertEqual((active["item"], active["draft"], active["key"], active["bpm"]), (row["id"], True, "", None))
        self.assertEqual((w.songs.chart(draft)["chords"], w.songs.chart(draft)["draft"]), ([], True))
        self.assertEqual((w.live.loads, w.live.active["bpm"], w.live.playing), (["Alpha"], 120.0, False))
        self.assertIsNone(w.songs.file(draft, "text"))  # A chord sheet without chords is no use to anybody.

    def test_the_finished_song_takes_its_place_while_live_rests(self):
        w = self.world(stay=["*", "beat"])
        draft = self.draft(w)
        w.play()  # The player doesn't wait for the chords.
        final = self.heard(w, draft)
        w.until(lambda: w.row()["live"] and w.songs.chart(draft)["chords"])
        self.assertEqual((w.now["active"]["rendition"], w.live.loads, w.live.playing), (draft, ["Alpha"], True))
        # The chords stand under what plays: the first one begins half a second into the recording, and Live counts two beats a second.
        page = w.songs.chart(draft)
        self.assertEqual((page["chords"][0][:2], w.now["active"]["key"], w.now["active"]["item"]), ([1.0, 5.0], "C", w.row()["id"]))
        w.stop()
        w.seconds(3)
        self.assertEqual(w.now["active"]["rendition"], draft)  # Whoever only stops for a moment is left alone.
        w.seconds(4)
        w.until(lambda: w.now["active"]["rendition"] == final)
        w.settle()
        self.assertEqual((w.now["active"]["draft"], w.now["active"]["bpm"], w.live.playing), (False, 120.0, False))
        self.assertEqual((w.row()["draft"], w.next, w.now["jobs"]), (False, None, []))

    def test_a_phone_that_still_names_the_song_without_chords_deletes_the_whole_song(self):
        w = self.world(stay=["*", "beat"])
        draft = self.draft(w)
        w.play()
        final = self.heard(w, draft)
        w.stop()
        self.assertTrue(self.later(w, rendition=draft)["ok"])
        w.settle()
        self.assertEqual((w.library.version(final), w.library.items(w.library.current())), (None, []))

    def test_a_song_is_deleted_together_with_what_live_played_before_its_chords_came(self):
        w = self.world(stay=["*", "beat"])
        draft = self.draft(w)
        w.play()
        final = self.heard(w, draft)
        no = self.later(w, rendition=final)
        self.assertEqual((str(no), no.code), ("Live is playing. Stop it first.", "refused"))
        self.assertIsNotNone(w.library.version(final))
        w.stop()
        self.assertTrue(self.later(w, rendition=final)["ok"])
        w.until(lambda: w.library.version(final) is None)
        w.settle()
        self.assertEqual((w.live.files, w.active, list(w.library.output.glob("*.wav"))), ({}, None, []))

    def test_a_song_that_is_deleted_while_its_chords_arrive_does_not_come_back(self):
        w = self.world(stay=["*", "beat"])
        draft = self.draft(w)
        finish, take_over, drop, remove = w.library.finish, w.songs._take_over, w.library.drop, w.library.remove
        left, over = threading.Event(), threading.Event()

        def finishes(version):
            finish(version)
            left.wait(20)  # The lists mean the finished song, and Live hears of it only when the player has deleted it.

        def takes_over(*both):
            take_over(*both)
            over.set()

        def drops(rows):  # Live has let both versions go. The rows and the files are still there.
            left.set()
            over.wait(20)
            drop(rows)

        def removes(*more):
            over.wait(20)
            return remove(*more)
        with patch.object(w.library, "finish", finishes), patch.object(w.songs, "_take_over", takes_over), \
                patch.object(w.library, "drop", drops), patch.object(w.library, "remove", removes):
            final = self.heard(w, draft)
            self.assertTrue(self.later(w, rendition=final)["ok"])
            w.until(lambda: w.library.version(final) is None)
            w.settle()
        self.assertEqual((w.live.files, w.active, list(w.library.output.glob("*.wav"))), ({}, None, []))
        self.assertEqual(w.songs.live.deleted, set())

    def test_what_live_refuses_is_not_asked_every_second(self):
        w = self.world(stay=["*", "beat"])
        draft = self.draft(w)
        w.live.code = {"*": "room"}
        self.heard(w, draft)
        w.seconds(20)
        w.settle()
        asked = len(w.orders("load"))
        w.seconds(20)
        self.assertEqual((len(w.orders("load")), w.now["active"]["rendition"]), (asked, draft))
        w.live.code = {}
        w.play()
        w.stop()
        w.seconds(7)
        w.until(lambda: w.now["active"]["rendition"] != draft)  # After the player has played there may be room.

    def test_that_live_has_no_room_matters_more_than_missing_chords(self):
        w = self.world(error={ALPHA: "beat"})
        w.live.code = {"*": "room"}
        w.tap("grab", text="Alpha")
        w.until(lambda: w.row()["why"])
        w.settle()
        self.assertEqual(w.jobs.last("analysis", w.row()["rendition"])["code"], "beat")
        self.assertEqual((w.row()["why"], w.row()["offer"]), ("Live has no room for another track.", ""))

    def test_a_take_keeps_the_song_it_was_played_to(self):
        for told in (True, False):
            with self.subTest("Live has told of its takes" if told else "Live hasn't told of its takes yet"):
                w = self.world(stay=["*", "beat"])
                title = "Alpha" if told else "Beta"
                draft = self.draft(w, title)
                file = w.library.version(draft)["file"]
                w.rig.performance.book = [{"id": 1, "song": file, "gone": False}] if told else None
                self.heard(w, draft)
                w.seconds(10)
                w.settle()
                self.assertEqual(w.now["active"]["rendition"], draft)
                w.close()
                self.folder = self.folder.parent / title

    def test_the_songs_of_a_whole_list_join_live_once_and_leave_one_file_each(self):
        w = self.world()
        for title in ("Alpha", "Beta"):
            w.tap("set", op="add", text=title)
        w.tap("prepare")
        w.until(lambda: w.row(0)["live"] and w.row(1)["live"])
        w.settle()
        files = {w.library.version(w.row(n)["rendition"])["file"] for n in (0, 1)}
        self.assertEqual({order["file"] for order in w.orders("load", "prepare")}, files)
        self.assertEqual({path.name for path in (w.root / "Music").iterdir()}, files)
        self.assertEqual((w.fetched(), w.prepared()), ([ALPHA, BETA], [ALPHA, BETA]))

    def test_a_file_that_live_got_stays_on_the_disk(self):
        """The set may have been saved with it."""
        w = self.world(stay=["*", "beat"])
        draft = self.draft(w)
        file = w.library.version(draft)["file"]
        self.heard(w, draft)
        w.seconds(7)
        w.until(lambda: w.now["active"]["rendition"] != draft)
        w.settle()
        self.assertTrue((w.root / "Music" / file).is_file())

    def test_a_file_that_live_got_stays_though_another_version_needs_the_same_download(self):
        w = self.world(stay=["*", "beat"])
        draft = self.draft(w)
        file = w.library.version(draft)["file"]
        first = self.heard(w, draft)
        w.tap("change", rendition=first, want={"meter": [3, 4]})
        w.until(lambda: w.row()["rendition"] != first)
        w.settle()
        waltz = w.row()["rendition"]
        (w.root / "Music" / w.library.version(waltz)["file"]).unlink()
        w.library.fresh(waltz)
        w.live.active, w.live.files = None, {}  # Another set is open now. The first one may have been saved with the file.
        w.seconds(1)
        w.tap("prepare")
        w.until(lambda: w.library.fresh(waltz) == "offline")
        w.settle()
        self.assertTrue((w.root / "Music" / file).is_file())

    def test_a_file_that_is_being_copied_stays_on_the_disk(self):
        w = self.world(stay=["*", "beat"])
        w.tap("set", op="add", text="Alpha")
        w.tap("prepare")  # Live hears only of the finished song.
        w.until(lambda: w.prepared())
        draft = w.row()["rendition"]
        file = w.library.version(draft)["file"]
        copy = dict(kind="take", setlist="My songs", state="running", done=0, total=1, title="Alpha", percent=5, text="", offer="")
        with patch.object(type(w.songs.carrier), "work", new_callable=PropertyMock, return_value=copy):
            self.heard(w, draft)
            w.settle()
            self.assertTrue((w.root / "Music" / file).is_file())

    def test_a_file_that_the_player_has_looked_up_stays_on_the_disk(self):
        w = self.world(stay=["*", "beat"])
        w.rig.connected, w.live.deaf = False, True
        w.songs.reset()
        w.tap("grab", text="Alpha")
        w.until(lambda: w.row()["draft"])
        draft = w.row()["rendition"]
        w.songs.pc_do({"do": "reveal", "rendition": draft})
        file = w.library.version(draft)["file"]
        w.clock.ahead += 60  # A lost connection doesn't mean that Live has stopped, so the PC is spared for a minute.
        self.heard(w, draft)
        w.settle()
        self.assertTrue((w.root / "Music" / file).is_file())

    def test_a_song_without_a_beat_plays_and_says_why_it_has_no_chords(self):
        w = self.world(error={ALPHA: "beat"})
        item = w.tap("grab", text="Alpha")["item"]
        w.until(lambda: w.row()["why"])
        w.settle()
        row = w.row()
        self.assertEqual((row["state"], row["live"], row["offer"], w.active), ("offline", True, "", "Alpha"))
        self.assertEqual(row["why"], "No beat found, so this song has no chords.")
        w.clock.ahead += 7200
        w.seconds(2)
        w.settle()
        self.assertEqual(len(w.prepared()), 1)  # Hearing it once more would end the same way.
        behave(w.studio, seconds=8)
        w.tap("grab", item=item)                # Unless the player wants it.
        w.until(lambda: not w.row()["draft"])

    def test_a_song_of_a_list_that_is_not_open_gets_its_chords_too(self):
        w = self.world()
        w.play()
        for title in ("Alpha", "Beta"):  # The first one is on in Live, so only the second one says something here.
            w.tap("grab", text=title)
            w.until(lambda: w.row()["draft"])
        mine = w.library.current()
        w.tap("set", op="new", name="Friday")
        w.stop()
        w.until(lambda: not any(w.library.about(row["version"])["draft"] for row in w.library.items(mine)))
        self.assertEqual(sorted(w.prepared()), [ALPHA, BETA])

    def test_a_song_in_another_key_comes_whole(self):
        """What plays has to sound as the player wanted it, so there is no draft of it."""
        w = self.world()
        version, = w.save("Alpha")
        w.tap("set", op="add", item=version)
        w.tap("change", rendition=version, want={"pitch": 2})
        w.until(lambda: w.row()["rendition"] != version)
        w.settle()
        (w.root / "Music" / w.library.version(w.row()["rendition"])["file"]).unlink()
        w.library.fresh(w.row()["rendition"])
        before = len(w.prepared())
        w.tap("grab", item=w.row()["id"])
        w.until(lambda: w.row()["state"] == "offline")
        self.assertEqual((w.row()["draft"], w.fetched(), len(w.prepared())), (False, [], before + 1))

    def test_a_full_disk_is_told_at_once_for_every_song(self):
        w = self.world()
        w.play()
        for title in ("Alpha", "Beta"):
            w.tap("grab", text=title)
        w.until(lambda: w.row(0)["draft"] and w.row(1)["draft"])
        w.settle()
        w.stop()
        with patch("studio_device.free", return_value=100_000_000), patch.object(song, "free", return_value=100_000_000):
            w.seconds(7)
            w.until(lambda: w.row(0)["why"] and w.row(1)["why"])
        self.assertEqual([w.row(n)["why"][:13] for n in (0, 1)], ["Free at least"] * 2)

    def test_an_analysis_that_fails_is_tried_again_later_but_not_for_ever(self):
        w = self.world(error={ALPHA: "failed"})
        w.tap("grab", text="Alpha")
        for time_ in range(1, 6):
            w.until(lambda: len(w.prepared()) == time_)
            w.settle()
            w.seconds(20)
            w.settle()
            self.assertEqual(len(w.prepared()), time_)
            self.assertEqual(w.row()["why"], "" if time_ < 5 else "The chords couldn't be found. Tap Try again.")
            w.clock.ahead += 7200
            w.seconds(6)
        w.settle()
        self.assertEqual((len(w.prepared()), w.row()["state"], w.row()["offer"]), (5, "offline", "retry"))

    def test_a_song_whose_chords_were_not_found_is_heard_again_on_a_tap(self):
        w = self.world()
        w.play()
        w.tap("grab", text="Alpha")
        w.until(lambda: w.row()["draft"])
        w.stop()
        with patch("studio_device.free", return_value=100_000_000), patch.object(song, "free", return_value=100_000_000):
            w.seconds(7)
            w.until(lambda: w.row()["offer"] == "space")
        w.settle()
        self.assertEqual(w.prepared(), [])
        w.tap("refine", rendition=w.row()["rendition"])
        w.until(lambda: not w.row()["draft"])
        self.assertEqual((len(w.songs.home()["set"]["songs"]), w.row()["why"], len(w.fetched())), (1, "", 1))

    def waits(self):
        """A world where the chords of a song weren't found, and the next try comes in a minute."""
        w = self.world(error={ALPHA: "failed"})
        w.tap("grab", text="Alpha")
        w.until(lambda: w.prepared())
        w.settle()
        self.assertTrue(w.row()["draft"])
        behave(w.studio, seconds=8)
        return w

    def test_looking_for_the_chords_again_does_not_wait_for_the_next_try(self):
        w = self.waits()
        w.tap("refine", rendition=w.row()["rendition"])
        w.until(lambda: not w.row()["draft"])

    def test_a_tap_on_the_song_does_not_wait_for_the_next_try_either(self):
        w = self.waits()
        w.tap("grab", item=w.row()["id"])
        w.until(lambda: not w.row()["draft"])

    def test_a_process_that_always_crashes_does_not_try_every_song_five_times(self):
        w = self.world(stay=["*", "beat"])
        for title in ("Alpha", "Beta", "Gamma", "Delta", "Omega"):
            w.tap("grab", text=title)
        w.until(lambda: all(w.row(n)["state"] == "offline" for n in range(5)))
        behave(w.studio, seconds=8, die=["*", "beat"])
        w.until(lambda: all(w.row(n)["why"] for n in range(5)))
        w.settle()
        self.assertEqual({w.row(n)["state"] for n in range(5)}, {"offline"})
        self.assertEqual(len(w.prepared()), 6)  # Three songs, twice each.

    def test_a_song_without_a_beat_is_not_blamed_on_another_fault(self):
        w = self.world(error={ALPHA: "beat"})
        w.tap("grab", text="Alpha")
        w.until(lambda: w.row()["why"])
        behave(w.studio, seconds=8, die=["*", "beat"])
        for title in ("Beta", "Gamma", "Delta"):
            w.tap("grab", text=title)
        w.until(lambda: all(w.row(n)["why"] for n in range(4)))
        w.settle()
        self.assertEqual([w.row(n)["why"] for n in (3, 0)],
                         ["No beat found, so this song has no chords.", "The chords couldn't be found. Tap Try again."])

    def test_nobody_listens_while_live_plays(self):
        w = self.world()
        w.save("Zulu")
        w.load("Zulu")
        w.until(lambda: w.active == "Zulu")
        w.play()
        w.seconds(1)
        w.tap("grab", text="Alpha")
        w.until(lambda: w.row()["live"])  # It is there to be played, right after the running song.
        w.seconds(5)
        w.settle()
        self.assertEqual((w.prepared().count(ALPHA), w.row()["draft"], w.row()["why"]), (0, True, ""))
        said = [event for event in w.events if event["event"] == "audio-guard-deferred"]
        self.assertEqual([(event["kind"], event["reason"]) for event in said], [("analysis", "Live plays")])
        self.assertEqual(said[0]["flowId"], w.jobs.last("analysis", w.row()["rendition"])["id"])
        w.stop()
        w.seconds(7)
        w.until(lambda: not w.row()["draft"])

    def test_live_plays_its_own_song_first(self):
        """The one that is on goes first, then those of the open list. A song that no list has waits for a list."""
        w = self.world()
        w.save("Zulu")
        w.load("Zulu")
        w.until(lambda: w.active == "Zulu")
        w.play()
        w.seconds(1)
        for title in ("Alpha", "Beta", "Gamma"):
            w.tap("grab", text=title)
            w.until(lambda: w.row()["live"])
        w.tap("set", op="remove", item=w.row(0)["id"])  # Gamma
        w.tap("play", item=w.row(1)["id"], go="stop")   # Alpha
        w.until(lambda: w.active == "Alpha")
        behave(w.studio, seconds=8, step=0.02)
        w.seconds(7)
        w.until(lambda: len(w.prepared()) == 3)
        w.settle()
        self.assertEqual(w.prepared()[1:], [ALPHA, BETA])
        w.tap("set", op="undo", no=w.songs.home()["undo"]["no"])
        w.until(lambda: len(w.prepared()) == 4)
        self.assertEqual(w.prepared()[3], GAMMA)

    def test_a_song_whose_file_was_lost_before_anybody_heard_it(self):
        """What is known about it are two beats a second, and that is no wish of the player."""
        w = self.world(stay=["*", "beat"])
        draft = self.draft(w)
        w.tap("set", op="remove", item=w.row()["id"])
        w.tap("close")  # Neither a list nor Live has it now.
        w.until(lambda: w.jobs.last("analysis", draft)["state"] == "cancelled")
        (w.root / "Music" / w.library.version(draft)["file"]).unlink()
        behave(w.studio, seconds=8)
        w.tap("grab", item=draft)
        w.until(lambda: w.row()["state"] == "offline" and not w.row()["draft"])
        made = w.library.data["versions"][w.row()["rendition"]]["made"]
        self.assertEqual((made["lock"], made["downbeat"]), (True, 0.5))

    def test_the_network_for_chords_comes_when_the_first_song_needs_it(self):
        """The add-on of an older Third Hand doesn't have it."""
        w, answers = self.world(), [song.Trouble("offline"), None]
        (w.studio.tools / studio.name_of(studio.CHORD)).unlink()

        def get(name, stop, progress):
            self.assertEqual(name, "chords")
            answer = answers.pop(0)
            if answer:
                raise answer
            (w.studio.tools / studio.name_of(studio.CHORD)).write_bytes(b"x")

        with patch.object(w.studio, "get", get):
            w.tap("grab", text="Alpha")
            w.until(lambda: w.active == "Alpha" and len(answers) == 1)
            w.settle()
            self.assertEqual((w.prepared(), w.row()["draft"], w.row()["why"]), ([], True, ""))
            w.clock.ahead += 31
            w.until(lambda: not w.row()["draft"])
        self.assertEqual(w.prepared(), [ALPHA])

    def test_a_song_that_was_changed_before_it_was_heard(self):
        w = self.world(stay=["*", "beat"])
        draft = self.draft(w)
        with self.assertRaisesRegex(ValueError, "still being analyzed"):
            w.tap("change", rendition=draft, want={"move": 1})  # There is no first beat yet.
        w.tap("change", rendition=draft, want={"pitch": 2})
        behave(w.studio, seconds=8)
        w.until(lambda: w.next is None and w.now["active"]["key"] == "D")
        w.settle()
        self.assertEqual(w.fetched(), [ALPHA])  # The recording was there already.


class NeverBehindTests(Case):
    def test_a_new_song_comes_while_another_one_is_heard(self):
        w = self.world(stay=[ALPHA, "beat"])
        w.tap("grab", text="Alpha")
        w.until(lambda: ALPHA in w.prepared())
        w.tap("grab", text="Beta")
        w.until(lambda: w.row()["state"] == "offline")
        self.assertEqual((w.row(1)["draft"], w.prepared()), (True, [ALPHA]))

    def test_a_song_that_waits_for_the_internet_is_in_nobodys_way(self):
        w = self.world(error={ALPHA: "offline"})
        w.tap("grab", text="Alpha")
        w.until(lambda: w.row()["why"])
        self.assertEqual((w.row()["state"], w.row()["why"]), ("waiting", NO_INTERNET))
        w.settle()
        self.assertFalse(w.songs.at_work())  # Nor does it hold up an update of Third Hand.
        w.tap("grab", text="Houdini")
        w.until(lambda: w.row()["state"] == "offline")
        w.settle()  # The tap brings another try of the first one too, but only after the new one.
        self.assertEqual((w.row(1)["state"], w.row(1)["why"], w.fetched()),
                         ("waiting", NO_INTERNET, [ALPHA, "yt:houdini0000", ALPHA]))
        behave(w.studio, seconds=8)
        w.clock.ahead += 31
        w.until(lambda: w.row(1)["state"] == "offline")

    def test_without_internet_it_is_tried_twice_a_minute_and_after_ten_minutes_less_often(self):
        w = self.world(error={ALPHA: "offline"})
        w.tap("grab", text="Alpha")
        tries = lambda: len(w.fetched())  # noqa: E731
        w.until(lambda: tries() == 1 and w.idle())
        for ahead, count in ((25, 1), (6, 2), (570, 3), (100, 3), (195, 3), (10, 4)):
            w.clock.ahead += ahead
            w.step(poll=True)
            w.settle()
            self.assertEqual(tries(), count, ahead)

    def test_a_download_that_stands_still_makes_way_for_a_newer_song(self):
        w = self.world(stay=[ALPHA, "downloading"])
        w.tap("grab", text="Alpha")
        w.until(lambda: w.now["jobs"] and w.now["jobs"][0]["stage"] == "downloading")
        w.seconds(20)
        w.tap("grab", text="Beta")
        w.until(lambda: w.row()["state"] == "offline")
        said = next(event for event in w.events if event["event"] == "job-preempted")
        self.assertEqual((said["kind"], said["flowId"]), ("download", w.jobs.last("download", w.row(1)["id"])["id"]))
        w.until(lambda: w.fetched() == [ALPHA, BETA, ALPHA])  # Its turn comes again.
        behave(w.studio, seconds=8)
        w.until(lambda: w.row(1)["state"] == "offline")

    def test_a_download_that_stops_moving_later_makes_way_too(self):
        w = self.world(stay=[ALPHA, "downloading"])
        w.tap("grab", text="Alpha")
        w.until(lambda: w.now["jobs"] and w.now["jobs"][0]["stage"] == "downloading")
        w.tap("grab", text="Beta")
        w.seconds(5)
        self.assertEqual(w.fetched(), [ALPHA])  # It may still come.
        w.seconds(5)
        w.until(lambda: w.row()["state"] == "offline")

    def test_a_download_that_goes_on_is_finished_first(self):
        w = self.world(step={ALPHA: 0.05}, steps=12)
        w.tap("grab", text="Alpha")
        w.until(lambda: w.now["jobs"] and w.now["jobs"][0]["percent"] > 10)
        w.clock.ahead += 7
        w.until(lambda: w.now["jobs"][0]["percent"] > 30)
        w.tap("grab", text="Beta")
        w.clock.ahead += 7
        w.step(poll=True)
        w.until(lambda: [w.row(n)["state"] for n in (0, 1)] == ["offline"] * 2)
        self.assertEqual(w.fetched(), [ALPHA, BETA])

    def test_an_older_song_pushes_no_newer_one_aside(self):
        w = self.world(stay=["*", "downloading"])
        w.tap("grab", text="Alpha")
        w.until(lambda: w.fetched())
        w.tap("grab", text="Beta")
        w.seconds(10)
        w.until(lambda: w.fetched() == [ALPHA, BETA])
        w.seconds(30)
        pushed = [event["flowId"] for event in w.events if event["event"] == "job-preempted"]
        self.assertEqual(pushed, [w.jobs.last("download", w.row(1)["id"])["id"]])  # Only Alpha, once.

    def test_a_download_that_breaks_while_it_makes_way_only_waits(self):
        w = self.world()

        def breaks(op, stop=None, progress=None, held=None, **fields):
            progress("downloading", 10)
            stop.wait(10)
            raise song.Trouble("slow")

        with patch.object(w.studio.worker, "ask", side_effect=breaks) as ask:
            w.tap("grab", source=ALPHA)
            w.until(lambda: ask.call_count == 1)
            w.tap("grab", source=BETA)
            w.seconds(10)
            w.until(lambda: ask.call_count == 2)
            self.assertEqual([w.row(n)["state"] for n in (0, 1)], ["working", "waiting"])

    def test_two_threads_never_work_on_the_same_recording(self):
        """Both keep it in the same folder. Whoever comes second waits, and nobody hears of it over and over."""
        w = self.world(stay=[ALPHA, "beat"])
        w.load("Alpha", want={"pitch": 2})
        w.until(lambda: w.prepared() == [ALPHA])
        w.tap("grab", text="Alpha")
        searched = lambda: [row[1] for row in log(w.studio) if row[0] == "search"]  # noqa: E731
        w.until(lambda: searched() == ["Alpha", "Alpha"] and w.songs.get.job is None)
        said = w.now["seq"]
        time.sleep(0.3)
        w.step(poll=True)
        self.assertEqual((w.fetched(), searched()), ([], ["Alpha", "Alpha"]))
        self.assertLess(w.now["seq"] - said, 3)  # A thread that asks for it over and over tells the pages each time.
        w.tap("grab", text="Beta")
        w.until(lambda: w.row()["state"] == "offline")  # The others don't wait for it.
        behave(w.studio, seconds=8)
        w.until(lambda: w.row(1)["state"] == "offline")

    def test_a_song_is_not_heard_while_its_recording_is_fetched(self):
        w = self.world()
        w.play()
        w.tap("grab", text="https://youtu.be/alpha000000")
        w.until(lambda: w.row()["draft"])
        behave(w.studio, seconds=8, stay=[ALPHA, "decoding"])
        w.tap("grab", text="https://youtu.be/alpha000000?t=2")
        w.until(lambda: len(w.fetched()) == 2)
        w.stop()
        w.seconds(7)
        said = w.now["seq"]
        time.sleep(0.3)
        self.assertEqual(w.prepared(), [])
        self.assertLess(w.now["seq"] - said, 3)
        behave(w.studio, seconds=8)
        w.until(lambda: [w.row(n)["draft"] for n in (0, 1)] == [False] * 2)

    def test_what_an_earlier_start_left_does_not_come_by_itself(self):
        w = self.world(offline=True, disk=True)
        item = w.tap("grab", text="Alpha")["item"]
        w.until(lambda: w.row()["why"])
        before = w.jobs.last("download", item)["id"]
        w.restart()
        behave(w.studio, seconds=8)
        self.assertEqual((w.row()["state"], w.row()["why"], w.jobs.get(before)["state"]), ("missing", "", "expired"))
        w.seconds(30)
        w.settle()
        self.assertEqual((w.fetched(), w.row()["state"]), ([], "missing"))
        w.tap("grab", item=item)
        w.until(lambda: w.row()["state"] == "offline")

    def test_a_song_that_was_not_heard_yet_is_heard_after_the_next_start(self):
        w = self.world(stay=["*", "beat"])
        w.tap("grab", text="Alpha")
        w.until(lambda: w.prepared())
        w.live.active = None  # Another Live set is open.
        w.restart()
        behave(w.studio, seconds=8)
        w.seconds(19)
        w.settle()
        self.assertFalse(w.library.opened)  # Third Hand starts first, then it reads the disk.
        w.seconds(3)
        w.until(lambda: len(w.prepared()) == 2)
        w.until(lambda: not w.row()["draft"])

    def test_a_song_that_was_finished_just_before_the_end_has_its_chords_after_the_next_start(self):
        """The PC went off when the song was saved, but not noted in the list yet."""
        w = self.world()
        with patch.object(w.library, "finish", side_effect=OSError):
            w.tap("grab", text="Alpha")
            w.until(lambda: w.prepared())
            w.until(lambda: w.errors and w.songs.hear.job is None)
        self.assertTrue(w.row()["draft"])
        w.errors.clear()
        w.restart()
        w.until(lambda: not w.row()["draft"])
        self.assertEqual(w.prepared(), [ALPHA])  # Nobody had to listen to it again.

    def test_a_song_without_a_beat_stays_as_it_is_after_the_next_start(self):
        """Its recording will be the same tomorrow. Any other reason may be gone by then."""
        w = self.world(error={ALPHA: "beat", BETA: "failed"}, disk=True)
        for title in ("Alpha", "Beta"):
            w.tap("grab", text=title)
        w.until(lambda: BETA in w.prepared() and ALPHA in w.prepared())
        w.settle()
        heard = w.prepared()
        w.restart()
        w.songs.home()
        w.seconds(7)
        w.until(lambda: w.prepared()[len(heard):] == [BETA])
        w.settle()
        self.assertEqual(w.prepared()[len(heard):], [BETA])

    def test_why_a_song_failed_is_known_after_the_next_start_too(self):
        w = self.world(error={ALPHA: "refused"}, disk=True, entries={"Alpha": [
            dict(id="alpha000000", title="Alpha", channel="Band", duration=200)]})
        w.tap("grab", text="Alpha")
        w.until(lambda: w.row()["state"] == "failed")
        w.restart()
        self.assertEqual((w.row()["state"], w.row()["why"], w.row()["offer"]),
                         ("failed", "This recording can't be downloaded. Choose another version.", ""))

    def test_a_wrong_song_is_not_heard_to_its_end(self):
        entries = [dict(id=c * 11, title=t, channel="Band", duration=200) for c, t in (("a", "Alpha"), ("b", "Alpha two"))]
        w = self.world(entries={"alpha": entries}, stay=["yt:" + "a" * 11, "beat"])
        item = w.tap("grab", text="alpha")["item"]
        w.until(lambda: w.prepared())
        w.tap("grab", item=item, choice=w.tap("others", item=item)["choices"][0]["id"])
        w.until(lambda: w.row()["state"] == "offline" and not w.row()["draft"] and w.row()["title"] == "Alpha two")
        self.assertEqual(w.prepared(), ["yt:" + "a" * 11, "yt:" + "b" * 11])


class JobTests(Case):
    def test_a_phone_can_follow_a_song_from_its_words_to_its_chords(self):
        plan = dict(seconds=8, step=0.03, steps=8)
        w = self.world(stay=["*", "finding"], **plan)
        answer = w.tap("grab", text="Alpha")
        said, seen, heard = [], [], set()

        def look():
            self.assertEqual(list(misfits(w.now, {"$ref": "#/components/schemas/SongState"})), [])  # As openapi.json says.
            for job in w.now["jobs"]:
                if job["kind"] == "download":
                    self.assertEqual((job["id"], job["item"], job["rendition"]), (answer["job"], answer["item"], None))
                else:
                    self.assertEqual(job["item"], "")
                    heard.add(job["rendition"])
                if not said or said[-1] != (job["kind"], job["stage"]):
                    said.append((job["kind"], job["stage"]))
                seen.append((job["kind"], job["stage"], job["percent"]))
            return not w.row()["draft"] and w.row()["state"] == "offline"

        behave(w.studio, **plan)
        w.until(look)
        w.settle()
        order = [("download", "searching"), ("download", "downloading"), ("download", "downloaded"), ("analysis", "analyzing")]
        self.assertEqual(said, [stage for stage in order if stage in said])
        self.assertTrue({order[1], order[3]} <= set(said))
        for stage in (order[1], order[3]):
            percent = [row[2] for row in seen if row[:2] == stage]
            self.assertEqual(percent, sorted(percent))  # What is counted never goes back.
            self.assertGreater(len(set(percent)), 3)
        draft, = heard
        self.assertEqual((w.jobs.get(answer["job"])["state"], w.jobs.last("analysis", draft)["state"]), ("done", "done"))

    def test_a_song_that_is_downloaded_doesnt_start_again_at_nothing(self):
        """Its file is still written then, and nobody counts that."""
        w = self.world(stay=["*", "decoding"])
        w.tap("grab", text="Alpha")
        w.until(lambda: w.now["jobs"] and w.now["jobs"][0]["stage"] == "downloaded")
        self.assertEqual(w.now["jobs"][0]["percent"], 100)

    def test_the_pages_are_told_what_is_fetched_by_its_name(self):
        w = self.world(stay=["*", "downloading"])
        w.tap("grab", text="Alpha")
        job, = w.until(lambda: w.now["jobs"])
        self.assertEqual((job["kind"], job["title"]), ("download", "Alpha"))

    def test_only_what_has_to_be_fetched_has_a_job(self):
        w = self.world()
        saved, = w.save("Alpha")
        self.assertIsNone(w.tap("grab", item=saved)["job"])
        self.assertTrue(w.tap("grab", text="Beta")["job"])

    def test_songs_that_wait_for_their_turn_say_nothing_every_second(self):
        """A list of 100 songs would send a long message to every phone four times a second."""
        w = self.world(stay=["*", "downloading"])
        for title in ("Alpha", "Beta", "Gamma"):
            w.tap("set", op="add", text=title)
        w.tap("prepare")
        w.until(lambda: w.now["jobs"] and w.now["jobs"][0]["stage"] == "downloading")
        self.assertEqual(([job["title"] for job in w.now["jobs"]], [w.row(n)["state"] for n in range(3)]),
                         (["Alpha"], ["working", "waiting", "waiting"]))

    def test_a_song_that_is_deleted_in_this_very_moment_stops_no_other(self):
        """Somebody deletes it on the PC while the list of jobs is made after a start."""
        w = self.world(stay=["*", "beat"])
        w.tap("grab", text="Alpha")
        w.until(lambda: w.prepared())
        w.live.active = None
        w.restart()
        about = w.library.about

        def deleted(version):
            w.library.about = about
            w.library.remove(version, True)
            return about(version)

        w.library.about = deleted
        self.assertEqual([(row["title"], row["state"]) for row in w.songs.home()["set"]["songs"]], [("Alpha", "missing")])

    def test_what_waits_for_its_chords_is_in_the_list_right_after_a_start(self):
        """Live plays, so nobody listens yet. The list says already what will come."""
        w = self.world(stay=["*", "beat"])
        w.tap("grab", text="Alpha")
        w.until(lambda: w.prepared())
        draft = w.row()["rendition"]
        w.play()
        w.restart()
        w.songs.home()
        self.assertEqual([(job["item"], job["title"], job["state"]) for job in w.jobs.active()], [(draft, "Alpha", "queued")])

    def test_the_list_says_when_a_song_is_in_live(self):
        w = self.world()
        w.play()  # So nobody listens to it yet.
        w.tap("grab", text="Alpha")
        w.until(lambda: w.row()["live"])
        job = w.jobs.last("analysis", w.row()["rendition"])
        self.assertEqual((job["state"], job["stage"]), ("queued", "synced"))

    def test_songs_that_were_stopped_by_online_search_come_when_it_is_on(self):
        w = self.world()
        w.library.setting("online", False)
        for title in ("Alpha", "Beta"):
            w.tap("grab", text=title)
        w.until(lambda: [(w.row(n)["state"], w.row(n)["offer"]) for n in (0, 1)] == [("failed", "online")] * 2)
        w.songs.pc_do({"do": "online", "on": True})
        w.until(lambda: [w.row(n)["state"] for n in (0, 1)] == ["offline"] * 2)

    def test_a_recording_that_is_known_comes_without_online_search(self):
        w = self.world()
        for title in ("Alpha", "Beta"):
            w.tap("set", op="add", text=title)
        w.library.set_rows({w.row(1)["id"]}, source=BETA)
        w.library.setting("online", False)
        w.tap("prepare")
        w.until(lambda: w.row(1)["state"] == "offline")
        self.assertEqual((w.row(0)["state"], w.row(0)["offer"]), ("failed", "online"))

    def test_an_analysis_that_a_recording_stops_keeps_its_number(self):
        """A phone that follows it would see a failure otherwise."""
        w = self.world(stay=["*", "beat"], deaf=True)  # It doesn't answer in time, so it is ended.
        w.tap("grab", text="Alpha")
        w.until(lambda: w.prepared())
        number = w.jobs.last("analysis", w.row()["rendition"])["id"]
        with patch.object(w.rig.performance, "recording", True):
            w.until(lambda: w.jobs.get(number)["state"] != "running")
            self.assertEqual(w.jobs.get(number)["state"], "queued")
        behave(w.studio, seconds=8)
        w.until(lambda: w.jobs.get(number)["state"] == "done")
        self.assertFalse(w.row()["draft"])

    def test_the_tools_are_replaced_only_when_nobody_works_with_them(self):
        w = self.world(hang="beat")  # It hears no Stop, so it has to be ended, and that takes two seconds.
        w.tap("grab", text="Alpha")
        w.until(lambda: w.prepared())
        seen = []
        with patch.object(w.studio, "install", lambda stop, progress: seen.append((w.now["jobs"], w.studio.ears.alive()))):
            w.songs.pc_do({"do": "repair"})
            w.until(lambda: seen)
        self.assertEqual(seen, [([], False)])

    def test_a_repair_gives_every_song_another_try(self):
        w = self.world(error={ALPHA: "start"})
        w.tap("grab", text="Alpha")
        w.until(lambda: w.row()["why"])
        w.settle()
        with patch.object(w.studio, "install", lambda stop, progress: behave(w.studio, seconds=8)):
            w.songs.pc_do({"do": "repair"})
            w.until(lambda: not w.row()["draft"])

    def test_a_second_third_hand_says_who_has_the_download_tools(self):
        w = self.world()
        other = library._lock_file(w.studio.base / "studio.lock")
        self.addCleanup(other.close)
        w.tap("grab", text="Alpha")
        w.until(lambda: w.row()["why"])
        self.assertEqual((w.row()["why"], w.row()["offer"]), (
            "Another Third Hand on this PC has the download tools. Close it, then tap Try again.", "retry"))
        w.songs.pc_do({"do": "repair"})
        w.until(lambda: w.songs.pc()["message"])
        self.assertEqual(w.songs.pc()["message"], "Another Third Hand on this PC has the download tools. Close it, then try again.")
        other.close()
        w.tap("grab", text="Alpha")
        w.until(lambda: w.fetched())

    def test_a_request_says_that_the_tools_did_not_come(self):
        w = self.world(addon=False)

        def install(stop, progress):
            stop.wait(10)
            raise song.Stopped

        with patch.object(w.studio, "install", install):
            w.load("Alpha")
            w.until(lambda: w.next["phase"] == "tools")
            w.songs.pc_do({"do": "stop"})
            w.until(lambda: w.next["phase"] == "failed")
        self.assertEqual((w.next["text"], w.next["offer"]), ("The download tools aren't ready. Tap Try again.", "retry"))

    def test_a_repair_does_not_wait_for_a_download_that_hangs(self):
        w = self.world(stay=["*", "downloading"])
        w.tap("grab", text="Alpha")
        w.until(lambda: w.fetched())
        with patch.object(w.studio, "install", lambda stop, progress: behave(w.studio, seconds=8)):
            w.songs.pc_do({"do": "repair"})
            w.until(lambda: w.row()["state"] == "offline")
        self.assertEqual(w.fetched(), [ALPHA, ALPHA])

    def test_a_job_that_nobody_wants_any_more_is_over(self):
        w = self.world(stay=["*", "downloading"])
        first = w.tap("grab", text="Alpha")
        w.until(lambda: w.fetched())
        second = w.tap("grab", text="Beta")
        for one in (first, second):
            w.tap("set", op="remove", item=one["item"])
        w.settle()
        self.assertEqual([w.jobs.get(one["job"])["state"] for one in (first, second)], ["cancelled"] * 2)
        self.assertEqual(w.library.data["versions"], {})

    def test_a_recording_that_was_offered_can_be_asked_for_directly(self):
        w = self.world()
        w.tap("grab", source=BETA)
        w.until(lambda: w.row()["state"] == "offline")
        self.assertEqual(w.fetched(), [BETA])
        for wrong in ("yt:short", "https://example.com/x", "file:///etc/passwd", 5, ""):
            with self.subTest(wrong), self.assertRaises(ValueError):
                w.tap("grab", source=wrong)

    def test_the_download_tools_come_first_and_the_row_says_so(self):
        w = self.world(addon=False)
        half, go_on = threading.Event(), threading.Event()

        def install(stop, progress):
            progress(50)
            half.set()
            go_on.wait(5)
            (w.studio.tools / "installed").write_text(json.dumps(dict(pack=studio.PACK_ID)), encoding="utf-8")
            w.studio.look()

        with patch.object(w.studio, "install", install):
            answer = w.tap("grab", text="Alpha")
            half.wait(5)
            job, = w.until(lambda: w.now["jobs"])
            self.assertEqual((job["id"], job["stage"], job["percent"]), (answer["job"], "tools", 50))
            self.assertEqual(w.row()["state"], "working")
            go_on.set()
            w.until(lambda: w.active == "Alpha")

    def test_the_songs_that_nobody_can_download_say_why_at_once(self):
        w = self.world(addon=False)

        tried = []

        def install(stop, progress):
            tried.append(1)
            raise song.Trouble("space", 350)

        with patch.object(w.studio, "install", install):
            for title in ("Alpha", "Beta"):
                w.tap("set", op="add", text=title)
            w.settle()  # The tools were tried once already, because a phone opened Songs.
            tried.clear()
            w.tap("prepare")
            w.until(lambda: [w.row(n)["state"] for n in (0, 1)] == ["failed"] * 2)
        self.assertEqual({w.row(n)["why"] for n in (0, 1)}, {"Free at least 350 MB on the PC, then tap Try again."})
        self.assertEqual(len(tried), 1)

    def come(self, w):
        """The tools arrive, as Studio.install leaves them."""
        def install(stop, progress):
            (w.studio.tools / "installed").write_text(json.dumps(dict(pack=studio.PACK_ID)), encoding="utf-8")
            w.studio.look()
        return patch.object(w.studio, "install", install)

    def test_every_song_without_tools_and_internet_keeps_its_reason(self):
        w = self.world(addon=False)
        with patch.object(w.studio, "install", side_effect=song.Trouble("offline")):
            for title in ("Alpha", "Beta"):  # The second one asks for the tools again.
                w.tap("grab", text=title)
                w.settle()
            self.assertEqual([w.row(n)["why"] for n in (0, 1)], [NO_INTERNET] * 2)

    def test_a_new_song_is_not_told_why_the_tools_failed_hours_ago(self):
        w = self.world(addon=False)
        with patch.object(w.studio, "install", side_effect=song.Trouble("offline")) as install:
            w.songs.home()  # A phone opens Songs, and the tools don't come.
            w.until(lambda: install.called)
            w.settle()
        w.clock.ahead += 7200
        with self.come(w):
            w.tap("grab", text="Alpha")
            w.until(lambda: self.assertEqual(w.row()["why"], "") or w.active == "Alpha")

    def test_what_waits_for_the_internet_goes_on_when_the_tools_came(self):
        w = self.world(addon=False)
        with patch.object(w.studio, "install", side_effect=song.Trouble("offline")):
            w.tap("grab", text="Alpha")
            w.settle()
        with self.come(w):
            w.songs.pc_do({"do": "repair"})
            w.until(lambda: w.active == "Alpha")


class OldChartTests(Case):
    """A chart that an older version of Third Hand has made. Its chords are found again."""

    def old(self, w, *titles):
        """These songs are in the list, and the next Third Hand hears more than the one that made them."""
        versions = w.save(*titles)
        for version in versions:
            w.tap("set", op="add", item=version)
        w.settle()
        newer = patch.object(song, "ANALYSIS", 5)
        newer.start()
        self.addCleanup(newer.stop)
        w.restart()
        w.library.open()
        return versions

    def again(self, w):
        return [row[1] for row in log(w.studio) if row[0] == "refine"]

    def names(self, w, version):
        return {row[4] for row in w.songs.chart(version)["chords"]}

    @unittest.skipUnless(importlib.util.find_spec("numpy") and importlib.util.find_spec("onnxruntime"), "Needs numpy and onnxruntime")
    def test_a_chart_of_today_is_not_old(self):
        """The app and its worker have the number on their own. If only one is raised, every song is heard again and again."""
        import song_chords
        self.assertEqual(song_chords.ANALYSIS, song.ANALYSIS)

    def test_it_is_heard_again_when_nobody_plays(self):
        w = self.world()
        version, = self.old(w, "Alpha")
        self.assertEqual(self.names(w, version), {"maj"})
        w.play()
        w.songs.home()
        w.seconds(12)
        w.songs.home()
        w.settle()
        self.assertEqual(self.again(w), [])
        w.stop()
        w.seconds(7)
        w.until(lambda: self.names(w, version) == {"maj7"})
        w.settle()
        w.clock.ahead += 60
        w.songs.home()
        w.settle()
        self.assertEqual(self.again(w), [ALPHA])  # Once is enough.

    def test_nobody_listens_before_third_hand_has_looked_at_live(self):
        """A phone opens the songs in the first second after a start. Nobody knows yet whether Live plays."""
        w = self.world()
        version, = self.old(w, "Alpha")
        w.songs.home()
        while not w.idle():
            time.sleep(0.005)
        self.assertEqual(self.again(w), [])
        w.seconds(7)
        w.until(lambda: self.names(w, version) == {"maj7"})

    def test_the_song_that_is_on_is_heard_again_though_nobody_opens_the_list(self):
        w = self.world()
        version, = self.old(w, "Alpha")
        w.load("Alpha")
        w.until(lambda: self.names(w, version) == {"maj7"})

    def test_only_the_song_that_is_on_is_downloaded_for_it(self):
        w = self.world()
        first, second = self.old(w, "Alpha", "Beta")
        for version in (first, second):
            (w.songs.cache / w.library.about(version)["recording"] / "source.npy").unlink()
        w.songs.home()
        w.settle()
        self.assertEqual(self.again(w), [])
        w.load("Alpha")
        w.until(lambda: w.active == "Alpha")
        w.until(lambda: self.names(w, first) == {"maj7"})
        w.settle()
        self.assertEqual(self.again(w), [ALPHA])

    def test_without_online_search_nothing_is_downloaded_for_it(self):
        w = self.world()
        version, = self.old(w, "Alpha")
        (w.songs.cache / w.library.about(version)["recording"] / "source.npy").unlink()
        w.library.setting("online", False)
        w.load("Alpha")
        w.until(lambda: w.active == "Alpha")
        w.seconds(7)  # Live stands still long enough.
        w.settle()
        self.assertEqual(self.again(w), [])
        w.songs.pc_do({"do": "online", "on": True})
        w.until(lambda: self.names(w, version) == {"maj7"})

    def test_the_player_may_ask_for_it(self):
        w = self.world()
        version, = w.save("Alpha")
        w.songs.home()
        w.settle()
        self.assertEqual(self.again(w), [])  # Its chart is of today.
        w.tap("refine", rendition=version)
        w.until(lambda: self.names(w, version) == {"maj7"})

    def test_a_song_that_is_being_heard_is_not_heard_twice(self):
        w = self.world(stay=["*", "beat"])
        w.tap("grab", text="Alpha")
        w.until(lambda: w.prepared())
        w.tap("refine", rendition=w.row()["rendition"])
        behave(w.studio, seconds=8)
        w.until(lambda: not w.row()["draft"])
        w.settle()
        self.assertEqual((w.prepared(), self.again(w)), ([ALPHA], []))

    def test_a_song_that_cannot_be_heard_again_keeps_its_chart(self):
        w = self.world()
        version, = self.old(w, "Alpha")
        behave(w.studio, seconds=8, die=["*", "chords"])
        w.songs.home()
        w.until(lambda: self.again(w))
        w.settle()
        w.clock.ahead += 7200
        w.songs.home()
        w.settle()
        self.assertEqual((self.again(w), self.names(w, version), w.row()["why"]), ([ALPHA] * 2, {"maj"}, ""))


class MemoryTests(Case):
    def test_without_memory_only_the_analysis_waits(self):
        w = self.world(stay=["*", "beat"])
        w.tap("grab", text="Alpha")
        w.until(lambda: w.prepared())
        with patch.object(song, "memory_tight", return_value=True):
            w.seconds(5)
            w.until(lambda: not w.studio.ears.alive())  # What it had is free.
            w.tap("grab", text="Beta")
            w.until(lambda: w.row()["state"] == "offline")
            w.clock.ahead += 3600
            w.seconds(6)
            w.settle()
            self.assertEqual(w.prepared(), [ALPHA])
        behave(w.studio, seconds=8)
        with patch.object(song, "memory_tight", return_value=False):
            w.seconds(6)
            w.until(lambda: not w.row(0)["draft"] and not w.row(1)["draft"])

    def test_without_memory_a_process_that_only_waits_ends_too(self):
        w = self.world()
        w.tap("grab", text="Alpha")
        w.until(lambda: not w.row()["draft"])
        w.settle()
        self.assertTrue(w.studio.ears.alive())
        with patch.object(song, "memory_tight", return_value=True):
            w.seconds(6)
            w.until(lambda: not w.studio.ears.alive())

    def test_a_pc_that_never_has_enough_memory_is_left_alone(self):
        w = self.world(stay=["*", "beat"])
        w.tap("grab", text="Alpha")
        w.until(lambda: w.jobs.last("analysis", w.row()["rendition"]))
        with patch.object(song, "memory_tight", side_effect=lambda was: w.studio.ears.alive()):
            for tries in range(1, 5):
                w.until(lambda: w.jobs.last("analysis", w.row()["rendition"])["tries"] == tries)
                self.assertEqual(w.row()["why"], "")
                w.clock.ahead += 7200
            w.until(lambda: w.row()["why"])
            w.settle()
            asked = len(w.prepared())
            w.clock.ahead += 7200
            w.seconds(6)
            w.settle()
            self.assertEqual(len(w.prepared()), asked)
        self.assertEqual((w.row()["state"], w.row()["why"]), ("offline", song.WHY["memory"][0]))

    def test_a_request_that_waits_for_memory_says_so(self):
        w = self.world(stay=["*", "beat"])
        w.tap("grab", text="Alpha")
        w.until(lambda: w.prepared())
        with patch.object(song, "memory_tight", return_value=True):
            w.seconds(5)
            w.until(lambda: not w.studio.ears.alive())
            w.load("Beta")
            self.assertEqual((w.next["phase"], w.next["text"]), ("paused", "The PC is short of memory. This goes on when more is free."))


class ServerTests(Case):
    def test_an_update_waits_for_songs_that_are_at_work(self):
        w = self.world(stay=["*", "downloading"])
        self.assertFalse(w.songs.at_work())
        w.tap("grab", text="Alpha")
        self.assertTrue(w.songs.at_work())
        w.until(lambda: w.fetched())
        self.assertTrue(w.songs.at_work())
        w.tap("set", op="remove", item=w.row()["id"])
        w.settle()
        self.assertFalse(w.songs.at_work())

    def test_a_failed_request_is_no_work(self):
        plan = dict(seconds=8, error={ALPHA: "slow"})
        w = self.world(stay=[ALPHA, "finding"], **plan)
        w.load("Alpha")
        self.assertTrue(w.songs.at_work())
        behave(w.studio, **plan)
        w.until(lambda: w.next["phase"] == "failed")
        w.settle()
        self.assertFalse(w.songs.at_work())


if __name__ == "__main__":
    unittest.main()
