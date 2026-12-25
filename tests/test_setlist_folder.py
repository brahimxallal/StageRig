import copy
import hashlib
import os
import shutil
import threading
import unittest
from unittest import mock

import library as lib
import setlist_folder as sf

from test_library import Case, YT, made, write_wav


def good_body():
    rid = lib.recording_id(YT, 9437184, [50] * 64)
    plan = made(bpm=118.0)
    sha = hashlib.sha256(b"chart").hexdigest()
    song = {
        "title": "Northbound", "artist": "The Halden Trio",
        "recording": {"id": rid, "source": YT, "title": "Northbound", "artist": "The Halden Trio", "upload": "",
                      "seconds": 214.0, "frames": 9437184, "print": [50] * 64},
        "version": {"id": lib.version_id(rid, plan), "made": plan, "key": "Bb"},
        "audio": {"file": "StageRig-0a1b2c3d4e5f.wav", "size": 9437184 * 4 + 44, "frames": 9437184,
                  "sha256": "0" * 64},
        "charts": [{"file": sha[:12] + ".json", "size": 5, "sha256": sha, "tier": "fast"}],
        "edits": [], "key": None,
    }
    return {
        "stagerig_setlist": 1, "id": "l_5f0c21aa", "name": "My songs", "app": "1.0", "made": 1797900000,
        "audio": True, "songs": [song],
        "order": [{"song": 0}, {"title": "After Hours", "artist": "", "why": "not downloaded"}, {"song": 0}],
    }


class ManifestTests(unittest.TestCase):
    def test_good(self):
        clean = sf.check_manifest(sf.sealed(good_body()))
        self.assertEqual((clean["name"], len(clean["order"])), ("My songs", 3))

    def test_every_bad_manifest_is_refused(self):
        def song(b):
            return b["songs"][0]

        bad = {
            "parent path": lambda b: song(b)["audio"].update(file="../StageRig-0a1b2c3d4e5f.wav"),
            "device name": lambda b: song(b)["audio"].update(file="NUL"),
            "stream": lambda b: song(b)["audio"].update(file="StageRig-0a1b2c3d4e5f.wav:x"),
            "chart name": lambda b: song(b)["charts"][0].update(file="000000000000.json"),
            "twice": lambda b: b["songs"].append(copy.deepcopy(song(b))),
            "made against id": lambda b: song(b)["version"]["made"].update(mute=[]),
            "size against frames": lambda b: song(b)["audio"].update(size=100),
            "no songs": lambda b: b.update(songs=[]),
            "order nowhere": lambda b: b.update(order=[{"song": 1}]),
            "song nobody plays": lambda b: b.update(order=[{"title": "x", "artist": "", "why": ""}]),
            "list id": lambda b: b.update(id="l_../../x"),
            "true as number": lambda b: song(b)["audio"].update(frames=True),
            "control letters": lambda b: song(b).update(title="a\u0000b"),
            "long title": lambda b: song(b).update(title="x" * 121),
            "path as id": lambda b: song(b)["recording"].update(id="s_/../../x"),
            "one name two files": lambda b: b["songs"].append(self.second(song(b))),
        }
        for label, change in bad.items():
            body = good_body()
            change(body)
            with self.assertRaisesRegex(ValueError, "damaged", msg=label):
                sf.check_manifest(sf.sealed(body))
        unsealed = lib.canonical(dict(good_body(), check="0" * 64))
        for blob in (unsealed, b"\xff\xfe", b"[" * 200000, b'{"stagerig_setlist": NaN}', b" " * 2_000_001, b"[]"):
            with self.assertRaisesRegex(ValueError, "damaged"):
                sf.check_manifest(blob)
        with self.assertRaisesRegex(ValueError, "newer Third Hand"):
            sf.check_manifest(sf.sealed(dict(good_body(), stagerig_setlist=2)))

    @staticmethod
    def second(song):
        other = copy.deepcopy(song)
        plan = made(bpm=118.0, mute=[])
        other["version"].update(id=lib.version_id(other["recording"]["id"], plan), made=plan)
        other["audio"]["sha256"] = "1" * 64
        return other

    def test_safe_name(self):
        for text, name in (("CON", "_CON"), ("con.txt", "_con.txt"), ("AC/DC: Live?", "AC DC Live"),
                           ("  My songs... ", "My songs"), ("Bühne 音楽 Café", "Bühne 音楽 Café"), ("a\u202eb", "a b"),
                           ("", "Songs"), ("LPT¹", "_LPT¹"), ("x" * 80, "x" * 60)):
            self.assertEqual(sf.safe_name(text), name)


class FolderCase(Case):
    """One PC with a setlist of two songs, a USB drive, and a second PC."""

    def setUp(self):
        super().setUp()
        self.usb = self.home / "GIG"
        self.usb.mkdir(parents=True)
        self.drive_list = [self.drive(self.usb)]
        self.vids = [
            self.add(),
            self.add(title="Open Water", source="yt:bbbbbbbbbbb", query="open water", level=3),
        ]
        self.lid = self.library.current()
        for title, vid in zip(("Northbound", "Open Water"), self.vids):
            self.library.list_add(self.lid, {"title": title, "version": vid,
                                             "recording": self.library.about(vid)["recording"]})
        self.folder = self.usb / sf.FOLDERS[1] / "My songs"

    @staticmethod
    def drive(path, **more):
        return dict({"path": path, "name": "USB drive E, " + path.name, "short": "USB drive E", "usb": True,
                     "home": False, "free": 10**10}, **more)

    def carrier(self, library=None, **more):
        carrier = sf.Carrier(library or self.library, app="1.0", drives=lambda: self.drive_list,
                             wall=lambda: self.time, look_again=0.01, **more)
        self.addCleanup(carrier.close)
        return carrier

    def take(self, **options):
        carrier = self.carrier()
        self.assertEqual(carrier.take(self.lid, **options), {})
        carrier.join(10)
        return carrier.work

    def other(self):
        return self.open("second")

    def opened(self, library, **more):
        carrier = self.carrier(library, **more)
        result = carrier.open()
        carrier.join(10)
        return carrier, result["setlist"]


class TakeTests(FolderCase):
    def test_take_and_open_on_a_clean_pc_then_without_the_drive(self):
        self.library.edit(self.vids[0], None, 4, 2, 2, "maj")
        work = self.take()
        self.assertEqual((work["state"], work["text"]), ("done", "My songs is on USB drive E. You can unplug it."))
        self.assertEqual(sorted(p.name for p in (self.folder / "sheets").iterdir()),
                         ["01 Northbound.txt", "02 Open Water.txt"])
        self.assertIn("2. Open Water", (self.folder / "Running order.txt").read_text(encoding="utf-8"))
        ready = []
        second = self.other()
        carrier, lid = self.opened(second, ready=ready.append)
        self.assertEqual(carrier.work["text"], "All 2 songs work offline.")
        self.assertEqual(ready, self.vids)
        shutil.rmtree(str(self.usb))
        for vid in self.vids:
            self.assertEqual(second.fresh(vid), "offline")
            self.assertTrue(second.verify(vid))
            self.assertTrue(second.version(vid))
        self.assertEqual(second.chart(self.vids[0]), self.library.chart(self.vids[0]))
        self.assertEqual([i["version"] for i in second.items(lid)], self.vids)

    def test_a_song_without_chords_goes_along_and_nothing_is_made_up_about_it(self):
        draft = self.draft(source="yt:ccccccccccc")
        self.library.list_add(self.lid, {"title": "Northbound", "version": draft,
                                         "recording": self.library.about(draft)["recording"]})
        self.assertEqual(self.take()["state"], "done")
        order = (self.folder / "Running order.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(order[-1], " 3. Northbound - The Halden Trio (no chords yet)")
        self.assertEqual(sorted(p.name for p in (self.folder / "sheets").iterdir()),
                         ["01 Northbound.txt", "02 Open Water.txt"])
        second = self.other()
        carrier, _ = self.opened(second)
        self.assertEqual(carrier.work["text"], "All 3 songs work offline.")
        self.assertEqual(second.drafts(), [draft])  # So the other PC looks for its chords.

    def test_places_first_when_something_stays_behind(self):
        self.library.list_add(self.lid, {"title": "After Hours (Live at the Old Mill)"})
        carrier = self.carrier()
        places = carrier.take(self.lid)["places"]
        self.assertEqual((places["total"], places["ready"]), (3, 2))
        self.assertEqual(places["missing"], [{"title": "After Hours", "why": "not downloaded"}])
        self.assertFalse(self.folder.exists())
        self.assertEqual(carrier.take(self.lid, place=places["drives"][0]["id"]), {})
        carrier.join(10)
        self.assertEqual(carrier.work["state"], "done")
        opened, lid = self.opened(self.other())
        self.assertEqual(opened.work["text"], "2 of 3 songs work offline. Not ready: After Hours.")

    def test_charts_only(self):
        carrier = self.carrier()
        place = carrier.places(self.lid)["drives"][0]["id"]
        carrier.take(self.lid, place=place, charts_only=True)
        carrier.join(10)
        self.assertEqual(list((self.folder / "audio").iterdir()), [])
        second = self.other()
        opened, _ = self.opened(second)
        self.assertIn("charts are here", opened.work["text"])
        self.assertIsNone(second.version(self.vids[0]))
        second.close()
        second = self.other()
        self.assertEqual(second.state(self.vids[0]), "missing")
        self.assertIsNone(second.version(self.vids[0]))
        self.assertTrue(second.chart(self.vids[0]))

    def test_nothing_ready_and_another_list_with_the_name(self):
        empty = self.library.list_new("Empty", [{"title": "x"}])
        with self.assertRaisesRegex(ValueError, "No song of this list is ready"):
            self.carrier().take(empty)
        self.take()
        other = self.library.list_new("My songs", self.library.items(self.lid))
        carrier = self.carrier()
        carrier.take(other)
        carrier.join(10)
        self.assertTrue((self.usb / sf.FOLDERS[1] / "My songs 2" / "setlist.json").is_file())

    def test_a_drive_from_version_2_0_keeps_its_folder(self):
        (self.usb / sf.FOLDERS[0]).mkdir(parents=True)
        self.take()
        self.assertTrue((self.usb / sf.FOLDERS[0] / "My songs" / "setlist.json").is_file())
        self.assertFalse((self.usb / sf.FOLDERS[1]).exists())
        # A drive with both folders shows the lists of both.
        (self.usb / sf.FOLDERS[1]).mkdir()
        self.take()
        folders = {folder for folder, *_ in self.carrier()._folders()}
        self.assertEqual(folders, {self.usb / name / "My songs" for name in sf.FOLDERS})

    def test_taking_again_removes_only_our_own_files(self):
        self.take()
        mine = self.folder / "audio" / "notes.txt"
        mine.write_text("mine")
        gone = self.folder / "audio" / self.library.version(self.vids[1])["file"]
        self.library.list_remove(self.lid, self.library.items(self.lid)[1]["id"])
        self.take()
        self.assertFalse(gone.exists())
        self.assertFalse((self.folder / "sheets" / "02 Open Water.txt").exists())
        self.assertTrue(mine.exists())

    def test_drive_pulled_out_while_taking(self):
        real = sf.copy
        def pull(source, target, *args, **kwargs):
            if target.name.endswith(".wav"):
                shutil.rmtree(str(self.usb))
            return real(source, target, *args, **kwargs)

        with mock.patch.object(sf, "copy", pull):
            work = self.take()
        self.assertEqual((work["state"], work["text"]), ("failed", sf.REMOVED))
        self.usb.mkdir()
        self.assertEqual(self.take()["state"], "done")

    def test_full_drive(self):
        with mock.patch.object(sf.lib, "free_space", return_value=0):
            self.assertIn("MB on the drive", self.take()["text"])
        self.assertFalse((self.folder / "setlist.json").exists())


class OpenTests(FolderCase):
    def setUp(self):
        super().setUp()
        self.take()

    def wav(self, n):
        return self.folder / "audio" / self.library.version(self.vids[n])["file"]

    def test_damaged_file_is_skipped_and_named(self):
        data = bytearray(self.wav(0).read_bytes())
        data[100] = 1
        self.wav(0).write_bytes(data)
        second = self.other()
        carrier, _ = self.opened(second)
        self.assertEqual(carrier.work["text"], "1 of 2 songs work offline. Not ready: Northbound.")
        self.assertIsNone(second.version(self.vids[0]))
        self.assertTrue(second.version(self.vids[1]))
        self.assertEqual(list(second.output.glob(".*.part")), [])

    def test_link_in_place_of_a_file(self):
        real = self.home / "elsewhere.wav"
        shutil.copy(str(self.wav(0)), str(real))
        self.wav(0).unlink()
        try:
            os.symlink(str(real), str(self.wav(0)))
        except OSError:
            self.skipTest("no links here")
        second = self.other()
        self.opened(second)
        self.assertIsNone(second.version(self.vids[0]))
        shutil.rmtree(str(self.folder / "charts"))
        os.symlink(str(self.home), str(self.folder / "charts"))
        with self.assertRaisesRegex(ValueError, "No list found"):
            self.carrier(self.other()).open()

    def test_bad_folder_is_not_listed(self):
        (self.folder / "setlist.json").write_bytes(b"{}")
        carrier = self.carrier(self.other())
        self.assertEqual(carrier.found(), [])
        with self.assertRaisesRegex(ValueError, "No list found"):
            carrier.open()

    def test_choose_between_two(self):
        shutil.copytree(str(self.folder), str(self.folder.parent / "Copy"))
        second = self.other()
        carrier = self.carrier(second)
        places = carrier.open()["places"]
        self.assertEqual([(f["name"], f["offline"], f["total"]) for f in places["found"]], [("My songs", 2, 2)] * 2)
        carrier.open(found=places["found"][0]["id"])
        carrier.join(10)
        self.assertEqual(carrier.work["state"], "done")

    def test_tapped_song_first(self):
        third = self.add(title="After Hours", source="yt:ccccccccccc", query="after hours", level=5)
        self.library.list_add(self.lid, {"title": "After Hours", "version": third})
        self.take()
        second, ready = self.other(), []
        waiting, go = threading.Event(), threading.Event()

        def busy():
            waiting.set()
            return not go.is_set()

        carrier = self.carrier(second, ready=ready.append, busy=busy)
        lid = carrier.open()["setlist"]
        self.assertTrue(waiting.wait(5))  # The opener is in hand, Live records.
        self.assertEqual(carrier.coming(), {*self.vids, third})
        self.assertTrue(carrier.first(second.items(lid)[2]["id"]))
        go.set()
        carrier.join(10)
        self.assertEqual(ready, [self.vids[0], third, self.vids[1]])  # The one in hand, then the tapped one.
        self.assertEqual(carrier.coming(), set())

    def test_drive_pulled_out_and_put_back_under_another_name(self):
        second = self.other()
        away = self.home / "pocket"
        moved = self.home / "OTHER"
        real, pulled = sf.copy, []

        def pull(source, target, *args, **kwargs):
            if target.suffix == ".wav" and target.name.endswith(self.vids[1][2:] + ".wav") and not pulled:
                pulled.append(1)
                self.usb.rename(away)
            return real(source, target, *args, **kwargs)

        texts = []

        def changed():
            work = carrier.work
            if work["state"] == "waiting" and not texts:
                texts.append(work["text"])
                away.rename(moved)
                self.drive_list = [self.drive(moved)]

        with mock.patch.object(sf, "copy", pull):
            carrier = self.carrier(second, changed=changed)
            carrier.open()
            carrier.join(10)
        self.assertEqual(texts, ["The USB drive was removed. 1 of 2 songs are ready. Plug it in for the rest."])
        self.assertEqual(carrier.work["text"], "All 2 songs work offline.")
        self.assertTrue(second.version(self.vids[1]))

    def test_stopped_in_the_middle(self):
        second = self.other()
        carrier = self.carrier(second, busy=lambda: True)
        carrier.open()
        carrier.stop()
        self.assertEqual(carrier.work["text"], "Stopped. 0 of 2 songs are ready.")
        self.assertEqual(list(second.output.iterdir()), [])

    def test_opened_twice(self):
        second = self.other()
        _, lid = self.opened(second)
        second.edit(self.vids[0], None, 4, 7, 7, "min")
        _, again = self.opened(second)
        self.assertEqual(again, lid)
        self.assertEqual(len(list(second.output.glob("*.wav"))), 2)
        self.assertEqual(second.chart(self.vids[0])["chords"][0][2], 7)
        second.list_add(lid, {"title": "After Hours"})
        _, third = self.opened(second)
        self.assertNotEqual(third, lid)
        self.assertEqual([e["name"] for e in second.lists()][-2:], ["My songs 2", "My songs 3"])

    def test_fewer_songs_the_second_time(self):
        second = self.other()
        _, lid = self.opened(second)
        self.library.list_remove(self.lid, self.library.items(self.lid)[1]["id"])
        self.time += 10
        self.take()
        _, again = self.opened(second)
        self.assertEqual((again, len(second.items(again))), (lid, 1))
        self.assertTrue(second.version(self.vids[1]))

    def test_a_wav_of_that_name_is_never_written_over(self):
        second = self.other()
        second.open()
        name = self.library.version(self.vids[0])["file"]
        write_wav(second.output / name, level=9)
        before = (second.output / name).read_bytes()
        self.opened(second)
        self.assertEqual((second.output / name).read_bytes(), before)
        self.assertNotEqual(second.version(self.vids[0])["file"], name)

    def test_old_result_goes_after_ten_minutes(self):
        now = [0.0]
        carrier, _ = self.opened(self.other(), clock=lambda: now[0])
        now[0] = 599
        self.assertEqual(carrier.work["state"], "done")
        now[0] = 601
        self.assertIsNone(carrier.work)


class DriveTests(Case):
    def test_drives_from_the_environment(self):
        stick = self.home / "STICK"
        stick.mkdir(parents=True)
        with mock.patch.dict(os.environ, {"STAGERIG_DRIVES": str(stick) + os.pathsep}):
            found = sf.drives()
        self.assertEqual([(d["name"], d["usb"]) for d in found], [("USB drive, STICK", True)])
        self.assertGreater(found[0]["free"], 0)


if __name__ == "__main__":
    unittest.main()
