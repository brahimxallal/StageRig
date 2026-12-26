"""What the pages read and tap: the active song, corrections, setlists, This PC and the way between two songs."""

import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from chords import chord
from stagerig_bridge import _import_wav

sys.path.insert(0, str(Path(__file__).resolve().parent))

import library as lib  # noqa: E402
import song  # noqa: E402
import studio  # noqa: E402
from test_requests import Case  # noqa: E402
from test_worker import behave, log  # noqa: E402


class NowTests(Case):
    def test_nothing_runs_and_nothing_is_read_before_songs_are_used(self):
        w = self.world()
        w.songs.close()
        fresh = song.Songs(w.rig, lib.Library(w.root / "none", w.root / "Nowhere"), w.studio, clock=w.clock)
        self.addCleanup(fresh.close)
        with patch.object(threading.Thread, "start", side_effect=AssertionError("a thread")):
            now = fresh.now()
            for _ in range(5):
                fresh.poll()
        self.assertEqual((now["active"], now["next"], now["studio"]["busy"]), (None, None, ""))
        self.assertFalse((w.root / "none").exists() or (w.root / "Nowhere").exists())

    def test_the_song_event_has_every_field_of_the_contract(self):
        w = self.world()
        version, _ = w.save("Alpha", "Beta")
        w.load("Alpha")
        w.until(lambda: w.active == "Alpha")
        active = w.now["active"]
        self.assertEqual(set(active), {"rendition", "item", "draft", "rev", "title", "kind", "artist", "key", "bpm", "meter",
                                       "by_hand", "follows", "why", "coming"})
        self.assertEqual((active["rendition"], active["key"], active["meter"]), (version, "C", [4, 4]))
        self.assertEqual(w.songs.chart(version)["rev"], active["rev"])
        w.live.slow = True
        w.load("Beta")
        line = w.next
        self.assertEqual(set(line), {
            "id", "item", "rendition", "rev", "title", "kind", "artist", "key", "bpm", "meter", "seconds", "phase", "percent", "text",
            "text_no", "button", "code", "can_cancel", "show", "source", "offer"})
        self.assertEqual((line["phase"], line["show"], line["source"]), ("loading", True, "player"))
        self.assertEqual(set(w.now), {"seq", "active", "next", "live", "studio", "jobs"})
        self.assertEqual(set(w.now["studio"]), {"state", "online", "size", "provider", "stems", "busy"})
        self.assertEqual(set(w.now["live"]), {"text", "prepare", "check"})
        json.dumps(w.now)

    def test_every_change_gets_a_higher_number(self):
        w = self.world(step=0.02)
        seen = []
        w.songs.changed = lambda what: seen.append(w.songs.rev)
        before = w.now["seq"]
        w.load("Alpha")
        tapped = w.now["seq"]
        w.until(lambda: w.active == "Alpha")
        self.assertLess(before, tapped)
        self.assertLess(tapped, w.now["seq"])
        self.assertGreater(seen[-1], seen[0])

    def test_live_reports_its_song_after_a_restart(self):
        w = self.world()
        w.load("Alpha")
        w.until(lambda: w.active == "Alpha")
        w.songs.close()
        w.library = lib.Library(w.library.root, w.library.output)
        w.songs = song.Songs(w.rig, w.library, w.studio, clock=w.clock)
        self.addCleanup(w.songs.close)
        w.live.sent.clear()
        w.until(lambda: w.active == "Alpha")
        self.assertEqual(log(w.studio)[-1][0], "prepare")  # The process was not asked again.

    def test_an_unknown_file_has_no_chart(self):
        w = self.world()
        w.live.active = dict(file="StageRig-0123456789ab.wav", title="Old", bpm=120.0, beats=10.0, meter=[4, 4])
        w.step()
        self.assertIsNone(w.now["active"])

    def test_no_connection_shows_the_chart_of_the_next_song(self):
        w = self.world()
        w.save("Alpha", "Beta")
        w.load("Alpha")
        w.until(lambda: w.active == "Alpha")
        w.rig.connected = False
        with w.rig.lock:
            w.songs.reset()
        w.load("Beta")
        self.assertEqual((w.next["phase"], w.next["button"], w.next["show"], w.next["code"]),
                         ("prepared", "", True, "offline"))


class BetweenSongsTests(Case):
    def list_of(self, w, *titles):
        for version, title in zip(w.save(*titles), titles):
            w.tap("set", op="add", item=version)
        return [i["id"] for i in w.library.items(w.library.current())]

    def test_two_taps_between_two_songs(self):
        w = self.world()
        w.save("Alpha", "Beta")
        w.load("Alpha")
        w.until(lambda: w.active == "Alpha")
        w.play()
        w.at(4)
        w.load("Beta")
        self.assertEqual((w.next["button"], w.next["text"]), ("Play", ""))
        w.seconds(3)
        self.assertEqual((w.active, w.live.playing), ("Alpha", True))  # Nothing changes before the tap.
        w.tap("activate", id=w.next["id"], agree=w.next["code"])
        w.until(lambda: w.active == "Beta")
        self.assertTrue(w.live.playing)

    def test_live_keeps_the_tracks_of_the_open_list(self):
        w = self.world()
        alpha, beta, _ = w.save("Alpha", "Beta", "Gamma")
        w.tap("set", op="add", item=alpha)
        for title in ("Alpha", "Beta", "Gamma"):
            w.load(title)
            w.until(lambda: w.active == title)
        keep = w.orders("load")[-1]["keep"]
        self.assertEqual([w.library.version(version)["file"][9:21] in keep for version in (alpha, beta)], [True, False])

    def test_play_on_a_row(self):
        w = self.world()
        rows = self.list_of(w, "Alpha", "Beta")
        w.tap("play", item=rows[0])
        w.until(lambda: w.active == "Alpha" and w.live.playing)
        w.tap("play", item=rows[1])                      # Also while another one plays.
        w.until(lambda: w.active == "Beta" and w.live.playing)
        w.tap("play", item=rows[0], go="stop")           # Record needs the song from its start, standing still.
        w.until(lambda: w.active == "Alpha" and not w.live.playing)
        w.tap("set", op="add", text="Gamma")
        with self.assertRaisesRegex(ValueError, "isn't ready yet"):
            w.tap("play", item=w.library.items(w.library.current())[-1]["id"])
        w.rig.connected = False
        with self.assertRaisesRegex(ValueError, "Live isn't connected"):
            w.tap("play", item=rows[1])

    def test_no_other_song_during_a_take(self):
        w = self.world()
        w.save("Alpha", "Beta")
        w.load("Alpha")
        w.until(lambda: w.active == "Alpha")
        w.play()
        w.load("Beta")
        w.rig.performance.take = "recording"
        w.at(30)
        with self.assertRaisesRegex(ValueError, "Finish the take first"):
            w.tap("activate", id=w.next["id"], agree=w.next["code"])
        with self.assertRaisesRegex(ValueError, "Finish the take first"):
            w.tap("play", item=w.next["item"] or "i_000000000000")
        self.assertTrue(w.live.playing)

    def test_the_following_row_is_next_and_loads_with_one_tap(self):
        w = self.world()
        rows = self.list_of(w, "Alpha", "Beta")
        w.tap("load", item=rows[0])
        w.until(lambda: w.active == "Alpha")
        self.assertIsNone(w.next)
        w.play()
        w.at(4)
        self.assertIsNone(w.next)
        w.at(21)
        self.assertEqual((w.next["source"], w.next["item"], w.next["id"], w.next["button"]), ("setlist", rows[1], "", "Play"))
        w.tap("play", item=rows[1])
        w.until(lambda: w.active == "Beta")
        self.assertTrue(w.live.playing)
        w.at(4)
        w.at(30)
        self.assertIsNone(w.next)  # The list ends here.

    def test_a_song_that_is_twice_in_the_list_goes_on_from_the_right_row(self):
        w = self.world()
        rows = self.list_of(w, "Alpha", "Beta")
        first = w.library.items(w.library.current())[0]["version"]
        w.tap("set", op="add", item=first)
        rows = [i["id"] for i in w.library.items(w.library.current())]
        w.tap("set", op="add", item=w.library.items(w.library.current())[1]["version"])
        w.tap("load", item=rows[2])
        w.until(lambda: w.active == "Alpha")
        w.play()
        w.at(21)
        self.assertEqual(w.next["title"], "Beta")
        self.assertNotEqual(w.next["item"], rows[1])

    def evening(self, advance=True):
        w = self.world()
        rows = self.list_of(w, "Alpha", "Beta")
        w.tap("load", item=rows[0])
        w.until(lambda: w.active == "Alpha")
        if advance:
            w.tap("set", op="advance", on=True)
        w.play()
        return w

    def pass_the_end(self, w):
        w.at(19.8)
        w.clock.ahead += 0.5
        w.at(20.8)
        w.seconds(1)

    def test_advance_loads_the_following_song_and_never_plays(self):
        w = self.evening()
        self.pass_the_end(w)
        self.assertEqual(w.active, "Alpha")
        w.clock.ahead += 1
        w.until(lambda: w.active == "Beta")
        self.assertFalse(w.live.playing)

    def test_advance_is_off_and_keeps_out_of_the_way(self):
        for name in ("off", "take", "chosen", "jump"):
            with self.subTest(name):
                w = self.evening(advance=name != "off")
                if name == "take":
                    w.rig.performance.recording = True
                elif name == "chosen":
                    w.load("Gamma")
                if name == "jump":
                    w.at(4)
                    w.at(30)
                else:
                    self.pass_the_end(w)
                w.seconds(3)
                self.assertTrue(w.live.playing)
                self.assertEqual(w.active, "Alpha")
                expected = dict(chosen=("Gamma", "player"), take=None).get(name, ("Beta", "setlist"))
                self.assertEqual(w.next and (w.next["title"], w.next["source"]), expected)
                w.rig.performance.recording = False
                w.songs.close()
                self.folder = self.folder.parent / name


class ChartTests(Case):
    def on(self, **plan):
        w = self.world(**plan)
        version, = w.save("Alpha")
        w.load("Alpha")
        w.until(lambda: w.active == "Alpha")
        return w, version

    def test_a_correction_shows_at_once_and_only_in_its_own_song(self):
        w, version = self.on()
        rev = w.now["active"]["rev"]
        answer = w.tap("edit", rendition=version, rev=rev, beat=8, root=2, bass=2, quality="min7")
        self.assertEqual(answer["chart"]["chords"][1][2:], [2, 2, "min7", 2])
        self.assertEqual({answer["rev"], w.now["active"]["rev"], w.songs.chart(version)["rev"]}, {answer["chart"]["rev"]})
        with self.assertRaisesRegex(ValueError, "This song changed. Tap the chord again."):
            w.tap("edit", rendition=version, rev=rev, beat=8, root=3, bass=3, quality="maj")
        other, = w.save("Beta")
        w.load("Alpha")
        w.until(lambda: w.active == "Alpha")
        w.tap("edit", rendition=other, rev=w.songs.chart(other)["rev"], beat=8, root=3, bass=3, quality="maj")
        self.assertEqual(w.now["active"]["rev"], answer["rev"])  # Another song's chart can be corrected too.
        back = w.tap("undo", rendition=version, rev=answer["rev"], beat=8)
        self.assertEqual(back["rev"], rev)
        with self.assertRaises(ValueError):
            w.tap("edit", rendition=version, rev=rev, beat=8, root=3, bass=3, quality=["maj"])

    def test_the_players_own_key(self):
        w, version = self.on()
        answer = w.tap("key", rendition=version, rev=w.now["active"]["rev"], tonic=9, mode="minor")
        self.assertEqual(w.now["active"]["key"], "Am")
        w.tap("key", rendition=version, rev=answer["rev"], tonic=None)
        self.assertEqual(w.now["active"]["key"], "C")

    def refined(self, w, version, **pro):
        chart = w.songs._raw(version)
        rows = [[a, b, (r + 1) % 12, (r + 1) % 12, "min7", 0.9] for a, b, r, *_ in chart["chords"]]
        w.songs._improve(version, lib.check_chart(dict(chart, tier="pro", chords=rows, **pro)))

    def test_a_better_chart_comes_at_a_bar_line_while_the_song_plays(self):
        chords = [[4, 8, 0, 0, "maj", 0.9], [8, 16, 5, 5, "maj", 0.9], [16, 20, 7, 7, "maj", 0.9]]
        w, version = self.on(chart={"chords": chords})
        old = w.now["active"]["rev"]
        w.play()
        w.at(5)
        self.refined(w, version)
        coming = w.now["active"]["coming"]
        self.assertEqual((w.now["active"]["rev"], coming["beat"]), (old, 16.0))  # Beats 4 to 8 now, 8 to 16 announced.
        self.assertEqual(w.songs.chart(version, old)["chords"][0][4], "maj")
        self.assertEqual(w.songs.chart(version, coming["rev"])["chords"][0][4], "min7")
        w.at(15.9)
        self.assertEqual(w.now["active"]["rev"], old)
        w.at(16.1)
        self.assertEqual((w.now["active"]["rev"], w.now["active"]["coming"]), (coming["rev"], None))

    def test_another_key_waits_until_live_stops(self):
        w, version = self.on()
        old = w.now["active"]
        w.play()
        w.at(5)
        self.refined(w, version, tonic=7)
        w.at(19)
        self.assertEqual(w.now["active"], old)
        w.stop()
        self.assertNotEqual(w.now["active"]["rev"], old["rev"])
        self.assertEqual(w.songs.chart(version)["tonic"], 7)

    def test_a_correction_does_not_wait_for_the_better_chart(self):
        w, version = self.on()
        w.play()
        w.at(5)
        self.refined(w, version)
        answer = w.tap("edit", rendition=version, rev=w.now["active"]["rev"], beat=16, root=2, bass=2, quality="sus4")
        self.assertEqual((w.now["active"]["rev"], w.now["active"]["coming"]), (answer["rev"], None))

    def test_a_better_chart_shows_at_once_while_live_stands_still(self):
        w, version = self.on()
        old = w.now["active"]["rev"]
        self.refined(w, version)
        self.assertNotEqual(w.now["active"]["rev"], old)

    def test_another_mix_becomes_the_next_song(self):
        w, version = self.on()
        w.tap("change", rendition=version, want={"pitch": 2})
        w.until(lambda: w.next is None and w.now["active"]["rendition"] != version)
        self.assertEqual((w.active, w.now["active"]["key"], w.songs.chart(w.now["active"]["rendition"])["shift"]), ("Alpha", "D", 2))
        w.tap("change", rendition=version, want={"pitch": 0})  # Saved, so nothing is made again.
        w.until(lambda: w.now["active"]["rendition"] == version)
        self.assertEqual(len(w.prepared()), 2)
        w.tap("change", rendition=version, want={"move": 1})
        w.until(lambda: w.now["active"]["rendition"] != version)
        made = w.library.data["versions"][w.now["active"]["rendition"]]["made"]
        self.assertEqual(made["downbeat"], 1.0)  # One beat at 120 BPM after 0.5 s.

    def test_files_to_take_along(self):
        w, version = self.on()
        self.assertTrue(w.songs.file(version, "wav").is_file())
        self.assertIn("Key C, 120 BPM", w.songs.file(version, "text"))
        self.assertIn("{title: Alpha}", w.songs.file(version, "chordpro"))
        self.assertIsNone(w.songs.file("r_000000000000", "wav"))
        self.assertIsNone(w.songs.chart("r_000000000000"))

    def test_a_jump_stays_in_the_active_song(self):
        w, version = self.on()
        w.tap("jump", rendition=version, beat=8)
        self.assertEqual(w.jumps, [8.0])
        for body in (dict(rendition="r_000000000000", beat=8), dict(rendition=version, beat=999), dict(rendition=version)):
            with self.assertRaises(ValueError):
                w.tap("jump", **body)
        w.rig.performance.take = "countIn"
        with self.assertRaises(ValueError):
            w.tap("jump", rendition=version, beat=8)


class SetlistTests(Case):
    def fill(self, w, *titles):
        for title in titles:
            w.tap("set", op="add", text=title)
        return w.songs.home()["set"]

    def end(self, w):
        """Every wanted song is here or has failed."""
        w.until(lambda: w.idle() and not w.library.wanted(), 20)
        return [(row["title"], row["state"]) for row in w.songs.home()["set"]["songs"]]

    def test_the_first_list_is_empty(self):
        w = self.world()
        home = w.songs.home(local=True)
        self.assertEqual((home["local"], home["advance"], home["set"]["name"], home["set"]["songs"], home["undo"]),
                         (True, False, "My songs", [], None))

    def test_setlists_can_be_changed(self):
        w = self.world()
        self.fill(w, "Alpha", "Beta")
        rows = w.songs.home()["set"]["songs"]
        self.assertEqual((rows[0]["state"], rows[0]["rendition"]), ("missing", None))
        home = w.tap("set", op="move", item=rows[1]["id"], to=0)["home"]
        self.assertEqual([s["title"] for s in home["set"]["songs"]], ["Beta", "Alpha"])
        home = w.tap("set", op="new", name="Friday")["home"]
        self.assertEqual((home["set"]["name"], len(home["sets"])), ("Friday", 2))
        w.tap("set", op="name", name="Saturday")
        self.assertEqual(w.tap("set", op="delete")["home"]["set"]["name"], "My songs")
        with self.assertRaises(ValueError):
            w.tap("set", op="burn")

    def test_changing_a_setlist_does_nothing_in_live(self):
        w = self.world()
        version = w.save("Alpha")[0]
        # A title that is saved already is ready at once. Another one waits for Prepare.
        rows = self.fill(w, "alpha", "Beta", "Gamma")["songs"]
        self.assertEqual([(r["title"], r["state"]) for r in rows], [("Alpha", "offline"), ("Beta", "missing"), ("Gamma", "missing")])
        self.assertEqual(w.library.items(w.library.current())[0]["version"], version)
        w.live.sent.clear()
        made = len(w.prepared())
        first = w.songs.home()["set"]["id"]
        w.tap("set", op="move", item=rows[2]["id"], to=0)
        w.tap("set", op="remove", item=rows[1]["id"])
        w.tap("set", op="new", name="Friday")
        w.tap("set", op="open", set=first)
        home = w.tap("set", op="delete", set=first)["home"]
        self.assertEqual((home["set"]["name"], home["undo"]["text"]), ("Friday", "Deleted My songs."))
        home = w.tap("set", op="undo", no=home["undo"]["no"])["home"]
        self.assertEqual([s["title"] for s in home["set"]["songs"]], ["Gamma", "Alpha"])
        w.settle()
        self.assertEqual((w.active, w.next, w.live.loads, w.live.sent, len(w.prepared()) - made), (None, None, [], [], 0))

    def test_an_answer_never_claims_to_be_newer_than_it_is(self):
        w = self.world()
        rows = self.fill(w, "Alpha", "Beta")["songs"]
        lists = w.library.lists

        def other_phone():  # Takes a song out while this answer is being put together.
            w.library.lists = lists
            w.library.list_remove(w.library.current(), rows[0]["id"])
            return lists()

        w.library.lists = other_phone
        home = w.songs.home()
        self.assertEqual(home["set"]["total"], 2)
        self.assertLess(home["rev"], w.songs.rev)

    def test_a_song_may_leave_the_list_while_it_is_prepared(self):
        w = self.world(step=0.05)
        rows = self.fill(w, "Alpha", "Beta")["songs"]
        w.tap("prepare")
        w.until(lambda: w.fetched())
        w.tap("set", op="remove", item=rows[0]["id"])
        self.assertEqual(self.end(w), [("Beta", "offline")])
        self.assertEqual(w.errors, [])

    def test_a_list_is_downloaded_and_a_row_says_why_it_is_missing(self):
        w = self.world(error={"yt:beta0000000": "refused"})
        self.fill(w, "Alpha", "Beta", "Gamma")
        w.tap("prepare")
        self.assertEqual(self.end(w), [("Alpha", "offline"), ("Beta", "failed"), ("Gamma", "offline")])
        home = w.songs.home()["set"]
        self.assertEqual(home["songs"][1]["why"], "This recording can't be downloaded. Choose another version.")
        self.assertEqual((home["missing"], home["total"], w.live.loads), (1, 3, []))
        w.until(lambda: [r["live"] for r in w.songs.home()["set"]["songs"]] == [True, False, True])  # As muted tracks.
        behave(w.studio, seconds=8)
        w.tap("prepare")
        self.assertEqual({state for _, state in self.end(w)}, {"offline"})
        self.assertEqual((len(w.fetched()), len(w.prepared())), (4, 3))

    def test_the_player_goes_first_and_takes_over_the_running_song(self):
        w = self.world(step=0.05)
        rows = self.fill(w, "Alpha", "Beta", "Gamma")["songs"]
        w.tap("prepare")
        w.until(lambda: w.fetched() == ["yt:alpha000000"])
        w.tap("load", item=rows[0]["id"])
        w.until(lambda: w.active == "Alpha")
        self.assertEqual((w.fetched().count("yt:alpha000000"), w.row()["draft"]), (1, True))
        w.until(lambda: "yt:beta0000000" in w.prepared())
        w.load("Zulu")
        w.until(lambda: w.active == "Zulu")
        self.end(w)
        names = [name[3:].strip("0") for name in w.prepared()]
        self.assertEqual(names, ["alpha", "beta", "zulu", "beta", "gamma"])
        self.assertEqual((set(w.live.loads), w.live.loads[-1]), ({"Alpha", "Zulu"}, "Zulu"))

    def test_a_crashing_process_ends_the_list_after_three_songs(self):
        w = self.world(die=["*", "downloading"])
        self.fill(w, "Alpha", "Beta", "Gamma", "Delta")
        w.tap("prepare")
        self.assertEqual({state for _, state in self.end(w)}, {"failed"})
        self.assertEqual(({r["offer"] for r in w.songs.home()["set"]["songs"]}, len(w.fetched())), ({"retry"}, 6))

    def test_crashes_with_another_reason_in_between_end_no_list(self):
        sources = ["yt:" + title.lower().ljust(11, "0") for title in ("Alpha", "Beta", "Gamma", "Delta")]
        w = self.world(error=dict(zip(sources, ("twice", "audio", "twice", "twice"))))
        self.fill(w, "Alpha", "Beta", "Gamma", "Delta", "Epsilon")
        w.tap("prepare")
        self.assertEqual([state for _, state in self.end(w)], ["failed"] * 4 + ["offline"])

    def test_stop_ends_the_work(self):
        w = self.world(step=0.1)
        self.fill(w, "Alpha", "Beta")
        w.tap("prepare")
        w.until(lambda: w.fetched())
        w.tap("stop_work")
        self.assertEqual({state for _, state in self.end(w)}, {"missing"})
        w.settle()
        self.assertEqual((w.library.data["versions"], w.now["jobs"]), ({}, []))

    def test_the_list_as_muted_tracks_in_live(self):
        w = self.world()
        self.fill(w, "Alpha", "Beta")
        with self.assertRaisesRegex(ValueError, "No song of this list is ready yet."):
            w.tap("stage")
        w.tap("prepare")
        self.end(w)
        w.tap("stage")
        w.until(lambda: w.now["live"]["prepare"] == {"done": 2, "of": 2, "running": False, "text": ""})
        self.assertEqual([r["live"] for r in w.songs.home()["set"]["songs"]], [True, True])
        self.assertEqual((w.active, w.live.loads), (None, []))

    def test_a_setlist_travels_and_its_first_song_loads_when_it_is_there(self):
        w = self.world()
        self.fill(w, "Alpha", "Beta")
        w.tap("prepare")
        self.end(w)
        stick = w.root / "Stick"
        stick.mkdir()
        drive = {"path": stick, "name": "USB drive E, GIG", "short": "USB drive E", "free": 10 ** 11, "usb": True, "home": False}
        w.songs.carrier.drives = lambda: [drive]
        w.tap("take")
        w.until(lambda: w.songs.home()["set"]["work"]["state"] == "done")
        self.assertEqual(w.songs.places()["ready"], 2)
        w.songs.close()
        self.folder = w.root / "Other PC"
        other = self.world(addon=False)
        other.songs.carrier.drives = lambda: [drive]
        gate = threading.Event()
        bring = other.songs.carrier._bring
        other.songs.carrier._bring = lambda *args: (gate.wait(5), bring(*args))
        home = other.tap("open")["home"]
        rows = home["set"]["songs"]
        self.assertEqual([(r["title"], r["state"]) for r in rows], [("Alpha", "working"), ("Beta", "working")])
        other.tap("load", item=rows[1]["id"])
        self.assertEqual(other.next["phase"], "copying")
        gate.set()
        other.until(lambda: other.active == "Beta")
        other.until(lambda: other.songs.home()["set"]["work"]["state"] == "done")
        self.assertEqual((other.studio.worker.starts, other.studio.ears.starts), (0, 0))

    def test_found_songs_and_ideas(self):
        w = self.world(entries={"alp": [dict(id="a" * 11, title="Band - Alpine (Audio)", channel="Band", duration=200)]})
        w.save("Alpha")
        self.fill(w, "Alps")
        self.assertEqual([r["title"] for r in w.songs.find("alp")], ["Alpha", "Alps"])
        found = []
        thread = threading.Thread(target=lambda: found.extend(w.songs.online("alp")))
        thread.start()
        thread.join(8)
        self.assertEqual(found, ["Alpine Band"])
        self.assertEqual(w.songs.online("alp"), found)
        self.assertEqual([row[1] for row in log(w.studio) if row[0] == "search"].count("alp"), 1)
        w.tap("load", text=found[0])
        w.until(lambda: "yt:aaaaaaaaaaa" in w.prepared())
        self.assertEqual([row[1] for row in log(w.studio) if row[0] == "search"][-1], "alp")
        self.assertEqual(w.songs.online("al"), [])


class GrabTests(Case):
    """Type a song, and everything else happens by itself."""

    def row(self, w, n=0):
        return w.songs.home()["set"]["songs"][n]

    def test_typed_with_mistakes_it_downloads_and_the_set_lines_up(self):
        entries = [dict(id="m" * 11, title="Justin Timberlake - Mirrors (Official Video)", channel="JustinVEVO", duration=490),
                   dict(id="n" * 11, title="Mirrors (Audio)", channel="Justin Timberlake", duration=486),
                   dict(id="o" * 11, title="Mirrors (Live in Paris)", channel="Fan", duration=500)]
        w = self.world(step=0.02, entries={"mirors justn timberlak": entries})
        answer = w.tap("grab", text="mirors justn timberlak")
        first = answer["home"]["set"]["songs"][0]
        self.assertEqual((first["id"], first["title"]), (answer["item"], "mirors justn timberlak"))
        self.assertEqual(w.until(lambda: w.active), "Mirrors")
        w.settle()
        row = self.row(w)
        self.assertEqual((row["title"], row["artist"], row["state"], row["live"], w.now["jobs"], w.next),
                         ("Mirrors", "Justin Timberlake", "offline", True, [], None))
        self.assertFalse(w.live.playing)
        again = w.tap("grab", text="Mirors justn  Timberlak")  # The same words again: the same row, no download.
        w.settle()
        self.assertEqual((again["item"], again["home"]["set"]["total"]), (row["id"], 1))
        self.assertEqual((w.fetched(), w.prepared()), (["yt:" + "n" * 11], ["yt:" + "n" * 11]))

    def test_a_long_title_is_short_wherever_a_song_is_shown(self):
        full = "Alpha (Live at the Old Mill, the Long Version)"
        entries = [dict(id="a" * 11, title=full, channel="Band", duration=200),
                   dict(id="b" * 11, title="Alpha (Live in Paris)", channel="Band", duration=200)]
        gamma = [dict(id="c" * 11, title="Gamma (Live at the Fair)", channel="Band", duration=200)]
        w = self.world(step=0.02, entries={"alpha live": entries, "gamma live": gamma})
        item = w.tap("grab", text="alpha live")["item"]
        w.until(lambda: w.active)
        w.settle()
        row, active = self.row(w), w.now["active"]
        self.assertEqual((row["title"], row["kind"], active["title"], active["kind"]), ("Alpha", "Live", "Alpha", "Live"))
        self.assertEqual([s["kind"] for s in w.songs.find("alpha")], ["Live"])
        self.assertEqual(w.songs.home()["undo"]["text"], "Added alpha live.")  # As it was typed.
        # Who chooses another recording reads all of its name.
        self.assertEqual([c["title"] for c in w.tap("others", item=item)["choices"]], ["Alpha (Live in Paris)"])
        w.save("Beta")
        w.live.slow = True
        w.load("alpha live")
        self.assertEqual((w.next["title"], w.next["kind"], w.next["rendition"]), ("Alpha", "Live", row["rendition"]))
        w.load("gamma live")  # This one has to be found first.
        w.until(lambda: w.next["title"] == "Gamma")
        self.assertEqual((w.next["kind"], w.next["rendition"]), ("Live", None))

    def test_a_copy_says_a_short_title(self):
        w = self.world()
        copied = dict(setlist=w.library.current(), kind="take", title="Alpha (Live at the Old Mill)", state="running")
        with patch.object(song.Carrier, "work", copied):
            self.assertEqual(w.songs.home()["set"]["work"], dict(kind="take", title="Alpha", state="running"))

    def test_songs_queue_up_and_the_newest_is_on_top(self):
        w = self.world(step=0.02, stay=["*", "downloading"])
        w.tap("grab", text="Alpha")
        w.until(lambda: self.row(w)["state"] == "working")  # Before that it has no head start.
        for title in ("Beta", "Gamma"):
            w.tap("grab", text=title)
        rows = w.songs.home()["set"]["songs"]
        self.assertEqual([r["title"] for r in rows], ["Gamma", "Beta", "Alpha"])
        self.assertEqual([self.row(w, n)["state"] for n in (0, 1)], ["waiting", "waiting"])
        self.assertEqual([job["title"] for job in w.now["jobs"]], ["Alpha"])
        behave(w.studio, seconds=8, step=0.02)
        w.settle()
        self.assertEqual([name[3:].strip("0") for name in w.fetched()], ["alpha", "gamma", "beta"])  # The newest wish goes first.
        self.assertEqual((set(w.live.loads), w.active), ({"Alpha"}, "Alpha"))  # The first one lines up the set, the others wait in it.
        w.until(lambda: all(r["live"] for r in w.songs.home()["set"]["songs"]))

    def over(self, w):
        w.until(lambda: w.idle() and not w.library.wanted())
        w.settle()
        return [(r["title"], r["state"]) for r in w.songs.home()["set"]["songs"]]

    def test_two_links_are_two_songs(self):
        w = self.world()
        w.tap("grab", text="https://youtu.be/aaaaaaaaaaa")
        w.tap("grab", text="https://youtu.be/bbbbbbbbbbb")
        self.assertEqual(self.over(w), [("Bbbbbbbbbbb", "offline"), ("Aaaaaaaaaaa", "offline")])
        w.tap("grab", text="https://youtu.be/ccccccccccc")
        self.assertEqual(len(self.over(w)), 3)
        w.tap("grab", text="https://youtu.be/aaaaaaaaaaa")
        self.assertEqual((self.over(w)[0][0], len(w.prepared())), ("Aaaaaaaaaaa", 3))

    def test_the_same_title_again_does_not_start_over(self):
        w = self.world(step=0.05)
        w.tap("grab", text="Alpha")
        w.until(w.fetched)
        w.tap("grab", text="Beta")
        w.until(lambda: w.now["jobs"][0]["percent"] > 20)
        w.tap("grab", text="alpha")
        self.over(w)
        self.assertEqual(w.fetched(), ["yt:alpha000000", "yt:beta0000000"])

    def test_another_song_of_the_artist_is_not_the_typed_one(self):
        def hit(i, title):
            return [dict(id=i * 11, title=title, channel="Michael Jackson", duration=200)]
        w = self.world(entries={"ben michael jackson": hit("a", "Ben"), "bad michael jackson": hit("b", "Bad")})
        w.tap("grab", text="ben michael jackson")
        self.over(w)
        w.tap("grab", text="bad michael jackson")
        self.over(w)
        self.assertEqual(w.prepared(), ["yt:" + "a" * 11, "yt:" + "b" * 11])

    def test_a_refused_recording_makes_way_for_the_next_one(self):
        entries = [dict(id=c * 11, title=t, channel="Band", duration=200) for c, t in (("a", "Alpine"), ("b", "Alpine Two"))]
        w = self.world(entries={"alp": entries, "Alpine Band": entries}, error={"yt:" + "a" * 11: "refused"})
        self.assertIn("Alpine Band", w.songs.online("alp"))
        w.tap("grab", text="Alpine Band")                            # A suggestion, so nothing was searched for it yet.
        self.assertEqual([state for _, state in self.over(w)], ["offline"])
        self.assertEqual(w.fetched(), ["yt:" + "a" * 11, "yt:" + "b" * 11])
        entries = [dict(id=c * 11, title="Gone", channel="Band", duration=200) for c in "cd"]
        behave(w.studio, seconds=8, entries={"gone": entries}, error={"yt:" + c * 11: "refused" for c in "cd"})
        w.tap("grab", text="gone")
        self.assertEqual(self.over(w)[0][1], "failed")               # Each one is tried once, then the row says why.

    def test_versions_of_a_suggestion(self):
        entries = [dict(id=c * 11, title=t, channel="Band", duration=200) for c, t in (("a", "Alpine"), ("b", "Alpine Two"))]
        w = self.world(entries={"alp": entries, "Alpine Band": entries})
        w.songs.online("alp")
        item = w.tap("grab", text="Alpine Band")["item"]
        self.over(w)
        self.assertEqual((self.row(w)["title"], [c["title"] for c in w.tap("others", item=item)["choices"]]),
                         ("Alpine", ["Alpine Two"]))

    def test_a_full_disk_does_not_end_the_queue(self):
        w = self.world(step=0.02, stay=["*", "downloading"])
        w.tap("grab", text="Alpha")
        w.until(w.fetched)
        with patch.object(lib, "write_file", side_effect=OSError(28, "No space left on device")):
            behave(w.studio, seconds=8, step=0.02)
            w.until(lambda: self.row(w)["state"] == "failed")
            w.settle()
            self.assertEqual((len(w.fetched()), self.row(w)["offer"]), (1, "retry"))
        w.errors.clear()
        w.tap("grab", text="Beta")
        self.assertEqual(self.over(w)[0], ("Beta", "offline"))

    def test_songs_that_cannot_be_saved_are_not_made(self):
        w = self.world(step=0.05)
        w.tap("grab", text="Alpha")
        w.until(w.fetched)
        w.songs.close()
        for name, held in (("in use", None), ("no folder", OSError())):
            with self.subTest(name), patch.object(lib, "_lock_file", side_effect=[held]):
                library = lib.Library(w.library.root, w.library.output)
                again = song.Songs(w.rig, library, w.studio, clock=w.clock)
                self.addCleanup(again.close)
                again.carrier.drives = lambda: []
                again._begin()
                library.set_rows = Mock(side_effect=AssertionError("written"))
                w.until(lambda: all(lane.job is None and again._pick(lane) is None for lane in again.lanes))
                self.assertEqual(library.trouble, lib.IN_USE if held is None else lib.NO_FOLDER)
                self.assertEqual(len(w.fetched()), 1)

    def test_a_tap_does_not_wait_for_the_next_try(self):
        w = self.world(offline=True)
        w.tap("grab", text="Alpha")
        w.until(lambda: "No internet" in self.row(w)["why"])
        behave(w.studio, seconds=8)
        w.tap("grab", text="Beta")
        self.assertEqual(self.over(w), [("Beta", "offline"), ("Alpha", "offline")])

    def test_two_songs_close_together_are_both_in_live(self):
        w = self.world()
        first, second = w.save("Alpha", "Beta")
        w.live.slow = True                                           # Live is still at the first one.
        w.tap("grab", item=first)
        w.step()
        w.tap("grab", item=second)
        w.step()
        w.live.slow = False
        w.until(lambda: w.seconds(1) or all(r["live"] for r in w.songs.home()["set"]["songs"]))
        self.assertEqual(w.active, "Alpha")

    def test_while_live_plays_it_joins_and_play_starts_it(self):
        w = self.world()
        w.tap("grab", text="Alpha")
        w.until(lambda: w.active == "Alpha")
        w.play()
        w.at(4)
        item = w.tap("grab", text="Beta")["item"]
        w.until(lambda: self.row(w)["live"])
        w.seconds(2)
        self.assertEqual((w.active, w.live.playing, w.next, w.live.loads), ("Alpha", True, None, ["Alpha"]))
        self.assertNotIn("/live/song/stop_playing", [m[0] for m in w.live.sent])
        w.tap("play", item=item)
        w.until(lambda: w.active == "Beta")
        self.assertTrue(w.live.playing)

    def test_the_wrong_song_is_changed_in_its_row(self):
        entries = [dict(id=c * 11, title=t, channel="Band", duration=200) for c, t in (("a", "Alpha"), ("b", "Alpha two"))]
        w = self.world(entries={"alpha": entries})
        item = w.tap("grab", text="alpha")["item"]
        w.until(lambda: w.active)
        w.settle()
        choices = w.tap("others", item=item)["choices"]
        self.assertEqual([c["title"] for c in choices], ["Alpha two"])
        answer = w.tap("grab", item=item, choice=choices[0]["id"])
        self.assertEqual((answer["item"], answer["home"]["set"]["total"]), (item, 1))
        w.until(lambda: w.prepared()[-1] == "yt:" + "b" * 11)
        w.settle()
        self.assertEqual(w.library.match("alpha")["source"], "yt:" + "b" * 11)  # Next time it is right at once.
        self.assertEqual([c["title"] for c in w.tap("others", item=item)["choices"]], ["Alpha"])

    def test_a_link_and_a_saved_song(self):
        w = self.world()
        saved, = w.save("Alpha")
        item = w.tap("grab", item=saved)["item"]
        self.assertTrue(item.startswith("i_"))
        w.until(lambda: w.active == "Alpha")
        self.assertEqual(len(w.prepared()), 1)
        w.tap("grab", text="https://youtu.be/zzzzzzzzzzz?t=5")
        w.until(lambda: self.row(w)["state"] == "offline")
        self.assertEqual(w.fetched(), ["yt:zzzzzzzzzzz"])
        self.assertNotIn("link", self.row(w)["title"])

    def test_without_the_download_tools_the_row_says_why(self):
        w = self.world(addon=False)

        def install(stop, progress):
            raise song.Trouble("offline")

        with patch.object(w.studio, "install", install):
            w.tap("grab", text="Alpha")
            w.until(lambda: "No internet" in self.row(w)["why"])
        with patch.object(studio, "WINDOWS", False):
            w.studio._state = "none"
            w.clock.ahead += 31
            w.until(lambda: self.row(w)["state"] == "failed")
        self.assertEqual(self.row(w)["why"], "New songs need Third Hand on a Windows PC.")

    def test_a_failed_song_is_tried_again_with_one_tap(self):
        w = self.world(error={"yt:alpha000000": "slow"})
        item = w.tap("grab", text="Alpha")["item"]
        w.until(lambda: self.row(w)["state"] == "failed")
        self.assertEqual((self.row(w)["why"], self.row(w)["offer"]), ("The download stopped. Tap Try again.", "retry"))
        behave(w.studio, seconds=8)
        w.tap("grab", item=item)
        w.until(lambda: w.active == "Alpha")

    def test_a_row_that_leaves_stops_its_download_and_undo_goes_on(self):
        w = self.world(step=0.1)
        item = w.tap("grab", text="Alpha")["item"]
        w.until(lambda: w.fetched())
        home = w.tap("set", op="remove", item=item)["home"]
        w.settle()
        self.assertEqual(w.library.data["versions"], {})
        behave(w.studio, seconds=8)
        w.tap("set", op="undo", no=home["undo"]["no"])
        w.until(lambda: self.row(w)["state"] == "offline")


class PcTests(Case):
    def test_the_page_of_the_pc(self):
        w = self.world()
        version, = w.save("Alpha")
        page = w.songs.pc()
        self.assertEqual(set(page), {"studio", "message", "work", "forced", "space", "songs", "reveal"})
        self.assertEqual(page["songs"][0]["rendition"], version)
        self.assertEqual(set(page["space"]), {"songs", "cache", "studio", "free"})
        self.assertIsNone(page["work"])
        with self.assertRaises(ValueError):
            w.songs.pc_do({"do": "format"})

    def test_a_song_in_live_stays(self):
        w = self.world()
        version, = w.save("Alpha")
        w.load("Alpha")
        w.until(lambda: w.active == "Alpha")
        path = w.songs.file(version, "wav")
        with self.assertRaisesRegex(ValueError, "This song is in the open Live Set."):
            w.songs.pc_do({"do": "remove", "rendition": version, "wav": True})
        w.live.active, w.live.files = None, {}
        w.step()
        w.songs.pc_do({"do": "remove", "rendition": version, "wav": True})
        self.assertFalse(path.exists())

    def test_the_card_is_tested_only_while_live_stands_still(self):
        w = self.world()
        w.songs.home()
        w.settle()
        w.play()
        with self.assertRaisesRegex(ValueError, "Stop Live first."):
            w.songs.pc_do({"do": "recheck_gpu"})
        w.stop()
        for provider, reason, said in (("dml", "", "The graphics card works"), ("cpu", "The processor is faster", "The processor is faster")):
            verdict = dict(provider=provider, reason=reason, forced=False, tested=True)
            with self.subTest(provider), patch.object(w.studio, "try_card", return_value=verdict) as tried:
                w.songs.pc_do({"do": "recheck_gpu"})
                w.until(lambda: w.songs.pc()["message"])
                self.assertEqual(w.songs.pc()["message"], said)
                self.assertEqual(w.now["studio"]["provider"], "GPU" if provider == "dml" else "CPU")
                self.assertTrue(tried.call_args.kwargs["again"])

    def test_free_space_keeps_the_open_list(self):
        w = self.world()
        w.save("Alpha", "Beta")
        w.tap("set", op="add", item=w.library.match("Alpha")["version"])
        folders = {title: w.songs.cache / w.library.match(title)["recording"] for title in ("Alpha", "Beta")}
        for folder in folders.values():
            (folder / "source.npy").write_bytes(b"x" * 1000)
        w.songs.pc_do({"do": "free_space"})
        w.until(lambda: w.songs.pc()["message"])
        self.assertTrue((folders["Alpha"] / "source.npy").exists())
        self.assertFalse((folders["Beta"] / "source.npy").exists())

    def test_free_space_keeps_the_recordings_that_are_still_needed(self):
        """One waits for its chords in a list that isn't open, and one is just being worked on."""
        w = self.world(stay=["*", "beat"])
        w.rig.connected, w.live.deaf = False, True  # So Live has none of them.
        w.songs.reset()
        w.tap("grab", text="Alpha")
        w.until(lambda: w.row()["draft"])
        draft = w.songs.cache / w.library.about(w.row()["rendition"])["recording"] / "source.npy"
        w.tap("set", op="new", name="Friday")
        w.load("Beta", want={"pitch": 2})
        w.until(lambda: len(list(w.songs.cache.glob("*/source.npy"))) == 2)
        work, = [folder / "source.npy" for folder in w.songs.cache.iterdir() if folder != draft.parent]
        half = work.with_name("stems.npy.part")  # What a separation has made so far.
        for file in (draft, work, half):
            file.write_bytes(b"x" * 1000)
        w.songs.pc_do({"do": "free_space"})
        w.until(lambda: w.songs.pc()["message"])
        self.assertEqual([file.exists() for file in (draft, work, half)], [True] * 3)

    def test_a_failed_installation_says_why(self):
        w = self.world(addon=False)

        def install(stop, progress):
            raise song.Trouble("space", 350)

        with patch.object(w.studio, "install", install):
            w.songs.pc_do({"do": "repair"})
            w.until(lambda: w.songs.pc()["message"])
            self.assertEqual(w.songs.pc()["message"], "Free at least 350 MB on the PC, then try again.")
            item = w.tap("grab", text="Alpha")["item"]
            w.until(lambda: w.songs.home()["set"]["songs"][0]["state"] == "failed")
        row = w.songs.home()["set"]["songs"][0]
        self.assertEqual((row["id"], row["why"]), (item, "Free at least 350 MB on the PC, then tap Try again."))

    def test_an_idle_process_ends(self):
        w = self.world()
        w.save("Alpha")
        w.tap("grab", text="Beta")
        w.settle()
        both = (w.studio.worker, w.studio.ears)
        self.assertTrue(all(one.alive() for one in both))
        for one in both:
            one.clock = w.clock
        w.clock.ahead += 901
        w.until(lambda: not any(one.alive() for one in both))


class OldPartsTests(unittest.TestCase):
    """The chord names, and the import that stays in the bridge for an older app."""

    def test_spelling(self):
        for tonic, symbols in [
            (10, ["Bb", "Eb", "Gm7", "F/A"]),
            (0, ["C", "F", "Am7", "G/B"]),
        ]:
            result = [chord(x, dict(tonic_pc=tonic, mode="major")) for x in symbols]
            self.assertEqual([x["symbol"] for x in result], symbols)
            self.assertEqual([x["nashville"] for x in result], ["1", "4", "6m7", "5/7"])

    def test_bridge_validation(self):
        names = "../StageRig-123456789012.wav", "StageRig-file.wav", "song.wav"
        with tempfile.TemporaryDirectory() as home, patch.object(Path, "home", return_value=Path(home)):
            root = Path(home) / "Music" / "Third Hand"
            root.mkdir(parents=True)
            for name in names:  # The files are there, so only their names speak against them.
                (root / name).write_bytes(b"x")
                with self.subTest(name), self.assertRaises(ValueError):
                    _import_wav(None, None, [name, 120])

    def test_repeated_chorus_and_modulation(self):
        from chords import reconcile

        for mod in (False, True):
            chart = dict(chords=[], sections=[])
            for i in range(3):
                chart["sections"].append(
                    dict(
                        name=f"Chorus {i + 1}",
                        beat_start=i * 16,
                        beat_end=(i + 1) * 16,
                        bars=4,
                    )
                )
                symbols = ["C", "F", "Am7", "G/B"]
                if i == 2:
                    symbols = (
                        ["Db", "Gb", "Bbm7", "Ab/C"]
                        if mod
                        else ["C", "G", "Am7", "G/B"]
                    )
                for j, sym in enumerate(symbols):
                    item = chord(
                        sym, dict(tonic_pc=1 if mod and i == 2 else 0, mode="major")
                    )
                    chart["chords"].append(
                        dict(
                            item,
                            confidence=0.3 if i == 2 else 0.9,
                            beat_start=i * 16 + j * 4,
                        )
                    )
            reconcile(chart)
            self.assertEqual(chart["chords"][-3]["symbol"], "Gb" if mod else "F")
            self.assertEqual("+1 Key" in chart["sections"][-1]["name"], mod)

    def test_remote_bridge_and_path_leaks(self):
        from types import SimpleNamespace
        from stagerig_bridge import attach

        handlers = {}
        osc = SimpleNamespace(
            _remote_addr=("192.0.2.1", 8000), add_handler=handlers.__setitem__
        )
        attach(SimpleNamespace(osc_server=osc, song=object()))
        self.assertIsNone(handlers["/stagerig/import"]([]))
        osc._remote_addr = ("127.0.0.1", 8000)
        result = handlers["/stagerig/import"](["StageRig-aaaaaaaaaaaa.wav", "C:/private/path"])
        self.assertNotIn("private", str(result))


if __name__ == "__main__":
    unittest.main()
