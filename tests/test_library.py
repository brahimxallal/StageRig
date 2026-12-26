import array
import json
import math
import os
import random
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

import library as lib
import stagerig_songs

FRAMES = lib.RATE * 6  # 6 s are 24 beats at 240 BPM: one silent bar and five bars of music.
YT = "yt:aaaaaaaaaaa"


def chart(**change):
    """A chart as the worker answers it."""
    out = {
        "tier": "fast", "analysis": 3, "bpm": 240.0, "meter": [4, 4], "beats": 24.0, "start": 4.0, "lock": True,
        "drift_ms": 3.0, "tonic": 10, "mode": "major",
        "map": [[4.0 * (i + 1), 0.417 + i] for i in range(5)],
        "sections": [[4.0, 12.0, "A"], [12.0, 24.0, "B"]],
        "chords": [[4.0, 8.0, 10, 10, "maj", 0.9], [8.0, 12.0, 3, 7, "maj", 0.3], [12.0, 24.0, 7, 7, "min7", 0.9]],
    }
    out.update(change)
    return out


def made(**change):
    out = {"offset": 0.0, "downbeat": 0.417, "meter": [4, 4], "factor": 1.0, "bpm": 240.0, "lock": True,
           "pitch": 0, "mute": ["bass"], "renderer": 2}
    out.update(change)
    return out


def write_wav(path, frames=FRAMES, level=0):
    with wave.open(str(path), "wb") as w:
        w.setparams((2, 2, lib.RATE, 0, "NONE", "NONE"))
        w.writeframes(array.array("h", [level]).tobytes() * (frames * 2))


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / "Bühne 音楽"
        self.time = 1_000_000.0
        self.library = self.open()

    def open(self, name="pc"):
        library = lib.Library(self.home / name / "library", self.home / name / "Music", clock=lambda: self.time)
        library.open()
        self.addCleanup(library.close)
        return library

    def reopen(self):
        self.library.close()
        self.library = self.open()
        return self.library

    def add(self, title="The Halden Trio - Northbound (Official Audio)", source=YT, wish=None, query="northbound",
            level=0, name=None, library=None, **change):
        library = library or self.library
        part = library.temp()
        write_wav(part, level=level)
        answer = {
            "recording": {"source": source, "frames": FRAMES, "print": [50] * 64, "title": title,
                          "channel": "HaldenTrioVEVO"},
            "made": made(**change.pop("made", {})), "wav": {"frames": FRAMES}, "chart": chart(**change),
        }
        self.time += 1
        return library.add(answer, part, lib.want({"mute": ["bass"]} if wish is None else wish), query, name)

    def draft(self, offset=0.0, source=YT, wish=None):
        """6 s of the recording as it came: 12 beats of 120 BPM."""
        part = self.library.temp()
        write_wav(part, level=1)
        plan, sheet = lib.draft(offset, 6)
        answer = {"recording": {"source": source, "frames": FRAMES, "print": [50] * 64, "channel": "HaldenTrioVEVO",
                                "title": "The Halden Trio - Northbound (Official Audio)"},
                  "made": plan, "wav": {"frames": FRAMES}, "chart": sheet}
        self.time += 1
        return self.library.add(answer, part, lib.want({"offset": offset} if wish is None else wish), "northbound")


class PureTests(unittest.TestCase):
    def test_a_folder_from_version_2_0_stays_in_use(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.object(Path, "home", return_value=Path(home)):
            music = Path(home) / "Music"
            # A new PC, one that had 2.0, and one where 2.0 ran again later and made its folder.
            for there, used in (((), "Third Hand"), (("StageRig",), "StageRig"), (("Third Hand",), "Third Hand"),
                                (("Third Hand", "StageRig"), "Third Hand")):
                for name in there:
                    (music / name).mkdir(parents=True)
                with self.subTest(there=there):
                    self.assertEqual(lib.own_folder(music), music / used)
                    self.assertEqual(stagerig_songs.music_folder(), music / used)
                for name in there:
                    (music / name).rmdir()

    def test_identities(self):
        self.assertEqual(
            lib.canonical(lib.want({"mute": ["drums", "bass", "bass"], "bpm": None})),
            b'{"bpm":null,"downbeat":null,"factor":1.0,"lock":true,"meter":null,"mute":["bass","drums"],'
            b'"offset":0.0,"pitch":0}',
        )
        rid = lib.recording_id(YT, 9437184, [50] * 64)
        self.assertEqual(rid, "s_bbaa03632cb0")
        plan = made(bpm=118.0)
        self.assertEqual(lib.version_id(rid, plan), "r_d35370a6612e")
        self.assertEqual(lib.version_id(rid, dict(plan, mute=[])), "r_4a60698c8bc4")
        self.assertEqual(lib.version_id(rid, dict(plan, mute=[], pitch=2)), "r_93724f3e6641")

    def test_wish_is_refused_with_a_sentence(self):
        for raw in ({"mute": ["banjo"]}, {"pitch": 13}, {"pitch": True}, {"factor": 3}, {"bpm": float("nan")},
                    {"meter": [4, 3]}, {"meter": "44"}, {"lock": 1}, {"downbeat": -1}, "x"):
            with self.assertRaises(ValueError, msg=repr(raw)):
                lib.want(raw)

    def test_same_recording(self):
        a = {"source": YT, "frames": 1000000, "print": [50] * 64}
        self.assertTrue(lib.same_recording(a, dict(a, frames=1004410, print=[53] * 64)))
        self.assertFalse(lib.same_recording(a, dict(a, frames=1004411)))
        self.assertFalse(lib.same_recording(a, dict(a, print=[54] * 64)))
        self.assertFalse(lib.same_recording(a, dict(a, source="yt:bbbbbbbbbbb")))
        self.assertTrue(lib.same_recording(a, dict(a, print=[], frames=5)))

    def test_fold_and_tidy(self):
        self.assertEqual(lib.fold("Beyoncé – Déjà Vu (Live) ﬁn"), "beyonce deja vu live fin")
        for a, b in (("กา", "กี"), ("मेरा", "मेरी"), ("か", "が")):
            self.assertNotEqual(lib.fold(a), lib.fold(b))
        self.assertEqual(lib.fold("÷"), "÷")
        for title, channel, wanted in (
            ("The Halden Trio - Northbound (Official Audio)", "HaldenTrioVEVO", ("Northbound", "The Halden Trio")),
            ("Northbound (2011 Remaster)", "The Halden Trio - Topic", ("Northbound", "The Halden Trio")),
            ("Northbound | The Halden Trio", "The Halden Trio", ("Northbound", "The Halden Trio")),
            ("Northbound - Live", "The Halden Trio - Topic", ("Northbound - Live", "The Halden Trio")),
            ("(Official Video)", "X", ("(Official Video)", "X")),
            # The same words without brackets.
            ("The Halden Trio - Northbound Official Music Video HD", "HaldenTrioVEVO", ("Northbound", "The Halden Trio")),
            ("Northbound with Lyrics", "The Halden Trio", ("Northbound", "The Halden Trio")),
            ("Lyrics", "The Halden Trio", ("Lyrics", "The Halden Trio")),
            # Who plays it, also when "live" stands in the title. Only "Live at the Fair" alone is no title.
            ("The Halden Trio - Northbound (Live 1977)", "Some Fan", ("Northbound (Live 1977)", "The Halden Trio")),
            ("Oasis - Live Forever", "Some Fan", ("Live Forever", "Oasis")),
            ("Northbound - Live at the Fair", "Some Fan", ("Northbound - Live at the Fair", "Some Fan")),
        ):
            with self.subTest(title):
                self.assertEqual(lib.tidy(title, channel), wanted)

    def test_a_long_title_becomes_a_name_and_a_word_for_the_recording(self):
        for title, wanted in (
            ("Northbound (Live at the Old Mill, the Long Version)", ("Northbound", "Live")),
            ("Northbound - Live at The Forum, Los Angeles, CA, 10/20-22/1976", ("Northbound", "Live")),
            ("Northbound (Live Paris 1997)", ("Northbound", "Live")),
            ("Northbound (Official Live Video)", ("Northbound", "Live")),
            ("Northbound (Acoustic) [Live at the Fair]", ("Northbound", "Acoustic live")),
            ("Northbound (Live) [Live at the Fair]", ("Northbound", "Live")),
            ("Northbound - Acoustic Version", ("Northbound", "Acoustic")),
            ("Northbound (Ida Holm and the Others Remix)", ("Northbound", "Remix")),
            ("Northbound (Piano Cover by Ida Holm)", ("Northbound", "Cover")),
            ("Northbound - Live \u00e0 l'Olympia", ("Northbound", "Live")),
            ("Northbound (En direct)", ("Northbound", "En direct")),
            ("Northbound (Live at the Old Mill, the Lo", ("Northbound", "Live")),  # A title is cut after 120 letters.
            ("Northbound (feat. Ida Holm)", ("Northbound", "")),
            ("Northbound ft. Ida Holm", ("Northbound", "")),
        ):
            with self.subTest(title):
                self.assertEqual(lib.short(title), dict(title=wanted[0], kind=wanted[1]))

    def test_what_belongs_to_a_title_stays(self):
        for title in ("Northbound", "Don't You (Forget About Me)", "(Sittin' On) The Dock of the Bay", "Love Story (Taylor's Version)",
                      "Killing Me Softly (With His Song)", "Oasis - Live Forever", "Live and Let Die", "Northbound (We Live for Love)",
                      "Northbound (Cover Me)", "6 Ft Under", "Live", "(Live)", "mirors justn timberlak"):
            with self.subTest(title):
                self.assertEqual(lib.short(title), dict(title=title, kind=""))

    def test_rank_prefers_the_asked_version(self):
        def top(query, *titles):
            entries = [{"id": "%011d" % i, "title": t, "channel": "Band", "duration": 200} for i, t in enumerate(titles)]
            return lib.rank(query, entries)[0]["title"]

        for query, other, good in (
            ("Alive band", "Band - Alive (Live at the Fair)", "Band - Alive (Official Audio)"),
            ("Uncover band", "Uncover - Band (Cover by Ida)", "Band - Uncover (Official Video)"),
            ("Oliver", "Oliver (Live)", "Oliver (Lyrics)"),
            ("Je te chante", "Je te chante - Karaoké", "Je te chante (Clip officiel)"),
            ("Northbound live", "Northbound (Official Audio)", "Northbound (Live at the Mill) Live"),
            ("Live for Rain", "Band - Live for Rain (Live 1994)", "Band - Live for Rain"),
        ):
            self.assertEqual(top(query, other, good), good, query)
        # The first hit of the music search is the album's recording, however the words were typed.
        found = [dict(id="s" * 11, title="Mirrors", channel="Justin Timberlake", duration=485, song=True),
                 dict(id="v" * 11, title="Justin Timberlake - Mirrors (Official Video)", channel="justintimberlakeVEVO", duration=491),
                 dict(id="l" * 11, title="Justin Timberlake - Mirrors (Lyrics)", channel="Words", duration=486)]
        for typed in ("mirrors justin timberlake", "mirors justn timberlak", "mirorz jastin timberleik"):
            self.assertEqual(lib.rank(typed, found)[0]["source"], "yt:" + "s" * 11, typed)
        self.assertEqual(lib.rank("mirrors justin timberlake live", found + [
            dict(id="c" * 11, title="Justin Timberlake - Mirrors (Live)", channel="Fan", duration=500)])[0]["source"], "yt:" + "c" * 11)
        # But not another song, when what was asked for is there.
        self.assertEqual(lib.rank("open water ida holm", [
            dict(id="s" * 11, title="Big Hit", channel="Someone", duration=200, song=True),
            dict(id="o" * 11, title="Open Water", channel="Ida Holm", duration=200)])[0]["source"], "yt:" + "o" * 11)
        # Somebody's version on a channel of its own, and the original with its views. As YouTube answered on 2026-12-23.
        eagles = [("n", "Hotel California \u2013 Eagles Reggae", "XANIYA - Topic", 196087, None),
                  ("o", "Eagles - Hotel California (Official Audio)", "Eagles", 135282167, True),
                  ("l", "Eagles - Hotel California (Live 1977) (Official Video) [HD]", "Eagles", 989631241, True)]
        eagles = [dict(id=i * 11, title=t, channel=c, duration=390, view_count=v, channel_is_verified=s)
                  for i, t, c, v, s in eagles]
        for typed in ("hotel california eagles", "hotel califrnia eagels"):
            self.assertEqual(lib.rank(typed, eagles)[0]["source"], "yt:" + "o" * 11, typed)
        self.assertEqual(lib.rank("hotel california live", eagles)[0]["source"], "yt:" + "l" * 11)
        self.assertEqual(lib.rank("x", [{"id": "../x", "title": "x", "duration": 100},
                                        {"id": "a" * 11, "title": "x", "duration": 3600}]), [])

    def test_a_saved_song_is_found_with_typing_mistakes(self):
        for query, title, same in (
            ("mirors justn timberlak", "mirrors justin timberlake", True), ("halelujah lenard cohen", "hallelujah leonard cohen", True),
            ("part 2 nova", "part 3 nova", False), ("open water band", "open door band", False),
            ("nova part 2", "part 2 nova", True), ("closer band", "close band", False), ("mirrors", "mirrors band", False),
            ("bad michael jackson", "ben michael jackson", False), ("halo beyonce", "hello beyonce", False),
            ("home michael buble", "hope michael buble", False), ("stay rihanna", "say rihanna", False),
            ("fire bruce springsteen", "wire bruce springsteen", False), ("bad michal jackson", "bad michael jackson", True),
        ):
            words = title.split()
            cut = -2 if len(words) > 2 and words[-1] not in ("nova", "band") else -1
            self.assertEqual(lib.same_name(query, " ".join(words[:cut]), " ".join(words[cut:])), same, query)

    def test_links(self):
        self.assertEqual(lib.youtube_link("https://youtu.be/aaaaaaaaaaa?t=1m5s"),
                         ("https://www.youtube.com/watch?v=aaaaaaaaaaa", 65))
        for bad in ("file:///etc/passwd", "https://example.org/watch?v=aaaaaaaaaaa", "https://youtu.be/short"):
            with self.assertRaises(ValueError):
                lib.youtube_link(bad)

    def test_corrections_follow_the_grid(self):
        drift = random.Random(1)
        grid = chart(bpm=118.0, beats=400.0,
                     map=[[4.0 * (i + 1), 0.4 + i * 240 / 118 * (1 + drift.uniform(-0.005, 0.005))]
                          for i in range(99)])
        worst = max(abs(lib.to_beat(grid, lib.to_seconds(grid, x / 2)) - x / 2) for x in range(8, 800))
        self.assertLess(worst, 0.001)
        plain = chart()
        edit = {"id": "e_00000001", "at": lib.to_seconds(plain, 14), "until": lib.to_seconds(plain, 16),
                "beats": 2.0, "root": 9, "bass": 9, "quality": "min7", "made": 1}
        rows, left = lib.merge(plain, [edit])
        self.assertEqual([r[:3] for r in rows][2:], [[12.0, 14, 7], [14, 16, 9], [16, 24.0, 7]])
        self.assertEqual(left, [])
        later = dict(edit, id="e_00000002", at=lib.to_seconds(plain, 15), root=4, bass=4, made=2)
        self.assertEqual([r[:3] for r in lib.merge(plain, [later, edit])[0]][3:5], [[14, 15, 9], [15, 16, 4]])
        # A first beat moved by a third of a beat: kept, and the chord there is marked.
        moved = chart(map=[[b, s + 60 / 240 / 3] for b, s in plain["map"]])
        rows, left = lib.merge(moved, [edit])
        self.assertEqual(left, [edit])
        self.assertTrue(any(r[5] & 4 for r in rows))
        # Double tempo is the same music counted twice as fast.
        double = chart(bpm=480.0, beats=48.0, map=[[4.0 * (i + 1), 0.417 + i / 2] for i in range(11)])
        self.assertEqual(lib.place(double, edit), (24.0, 28.0))

    def test_page_and_sheets(self):
        version = {"id": "r_d35370a6612e", "made": made(pitch=2), "charts": {"fast": "0" * 12 + ".json", "pro": ""}}
        record = {"title": "Northbound", "artist": "The Halden Trio"}
        page = lib.page_chart(version, record, lib.check_chart(chart()), {"edits": [], "key": None})
        self.assertEqual((page["tonic"], page["shift"], page["bar"], page["pulse"]), (0, 2, 4.0, 4))
        self.assertEqual(page["chords"][1], [8.0, 12.0, 5, 9, "maj", 1])
        self.assertNotIn("map", page)
        self.assertEqual(len(page["rev"]), 10)
        free = lib.page_chart(version, record, chart(lock=False), {"edits": [], "key": [0, "minor"]})
        self.assertEqual((free["tonic"], free["mode"], "map" in free), (2, "minor", True))
        text = lib.sheet(page, "text")
        self.assertIn("Key C, 240 BPM, 4/4", text)
        self.assertIn("| C        | F/A      |", text)
        pro = lib.sheet(page, "chordpro")
        self.assertIn('{start_of_grid shape="4x4" label="A"}\n| C . . . | F/A . . . |\n{end_of_grid}', pro)
        six = lib.page_chart(version, record, chart(meter=[6, 8]), {})
        self.assertEqual((six["bar"], six["pulse"]), (3.0, 6))

    def test_a_bar_without_a_chord_reads_nc_in_every_sheet(self):
        version = {"id": "r_d35370a6612e", "made": made(), "charts": {"fast": "0" * 12 + ".json", "pro": ""}}
        silent = chart(chords=[[4.0, 8.0, -1, -1, "maj", 0.9], [8.0, 12.0, -2, -2, "maj", 0.9], [12.0, 24.0, 7, 7, "min7", 0.9]])
        page = lib.page_chart(version, {"title": "Northbound", "artist": ""}, lib.check_chart(silent), {"edits": [], "key": None})
        self.assertIn("| N.C.     | N.C.     |", lib.sheet(page, "text"))
        self.assertIn("| N.C. . . . | N.C. . . . |", lib.sheet(page, "chordpro"))

    def test_chart_and_wav_checks(self):
        for bad in (chart(beats=True), chart(chords=[[5.0, 8.0, 0, 0, "maj", 1]]), chart(map=[]),
                    chart(chords=[[4.0, 8.0, 0, 0, "huge", 1]]), chart(bpm=float("inf")), chart(meter=[4, 3])):
            with self.assertRaises(ValueError):
                lib.check_chart(bad)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "a.wav"
            write_wav(path)
            self.assertEqual(lib.wav_frames(path), FRAMES)
            path.write_bytes(path.read_bytes()[:-4])
            with self.assertRaises(ValueError):
                lib.wav_frames(path)


class LibraryTests(Case):
    def test_saved_song_opens_again(self):
        self.assertTrue(self.library.new)
        self.assertEqual([e["name"] for e in self.library.lists()], ["My songs"])
        vid = self.add()
        library = self.reopen()
        self.assertFalse(library.new)
        song = library.version(vid)
        self.assertEqual(
            {k: song[k] for k in ("title", "artist", "bpm", "beats", "meter", "key", "seconds", "file")},
            {"title": "Northbound", "artist": "The Halden Trio", "bpm": 240.0, "beats": 24.0, "meter": [4, 4],
             "key": "Bb", "seconds": 6.0, "file": "StageRig-" + vid[2:] + ".wav"},
        )
        self.assertEqual(library.by_file(song["file"]), vid)
        self.assertEqual(library.chart(vid)["rev"], song["revision"])
        self.assertEqual(list(library.output.glob(".*.part")), [])

    def test_a_long_title_is_shown_short_and_kept_whole(self):
        full = "Northbound (Live at the Old Mill, the Long Version)"
        library, vid = self.library, self.add(title="The Halden Trio - " + full, query="northbound live")
        page = library.chart(vid)
        self.assertEqual((page["title"], page["kind"], page["full"], page["artist"]), ("Northbound", "Live", full, "The Halden Trio"))
        self.assertIn(full, lib.sheet(page, "text"))
        self.assertIn("{title: %s}" % full, lib.sheet(page, "chordpro"))
        self.assertEqual((library.version(vid)["title"], library.about(vid)["title"]), (full, full))
        self.assertEqual(library.find("old mill"), [vid])
        library.list_add(library.current(), {"title": full, "version": vid})
        self.assertEqual(library.undo_line()["text"], "Added Northbound.")

    def test_a_phone_asks_again_for_a_chart_from_before_the_short_titles(self):
        # A phone keeps a chart for good under this name, and the version before gave this song the one written here.
        self.assertNotEqual(self.library.chart(self.add())["rev"], "6624177711")

    def test_memory_methods_never_touch_the_disk(self):
        vid = self.add()
        with mock.patch("builtins.open", side_effect=AssertionError), mock.patch("os.stat", side_effect=AssertionError):
            self.assertTrue(self.library.version(vid))
            self.assertEqual(self.library.find("north"), [vid])
            self.assertEqual(self.library.match("Northbound")["version"], vid)

    def test_one_render_per_version_and_wishes(self):
        first = self.add()
        again = self.add(wish={"mute": ["bass"], "bpm": 240}, level=5)
        self.assertEqual(first, again)
        other = self.add(wish={}, made={"mute": []}, level=5)
        self.assertEqual(len(list(self.library.output.glob("*.wav"))), 2)
        self.assertEqual(self.library.match("northbound", lib.want({"mute": ["bass"], "bpm": 240}))["version"], first)
        self.assertEqual(self.library.match("northbound", lib.want({}))["version"], other)
        self.assertEqual(self.library.match("northbound", lib.want({"pitch": 1}))["version"], "")

    def test_a_failed_add_leaves_nothing(self):
        for spoil in ({"chart": chart(beats=999.0)}, {"wav": {"frames": 1}}, {"made": made(bpm=None)}):
            part = self.library.temp()
            write_wav(part)
            answer = {"recording": {"source": YT, "frames": FRAMES, "title": "x"}, "made": made(),
                      "wav": {"frames": FRAMES}, "chart": chart()}
            with self.assertRaises(ValueError):
                self.library.add(dict(answer, **spoil), part, None, "x")
        part = self.library.temp()
        write_wav(part)
        with mock.patch.object(self.library, "_write", side_effect=OSError), self.assertRaises(OSError):
            self.library.add(dict(answer), part, None, "x")
        self.assertEqual(list(self.library.output.iterdir()), [])
        self.assertEqual(self.library.match("x")["recording"], "")

    def test_wav_gone_or_changed(self):
        vid = self.add()
        path = self.library.output / self.library.version(vid)["file"]
        os.utime(str(path), ns=(1, 1))
        self.assertEqual(self.library.fresh(vid), "changed")
        self.assertIsNone(self.library.version(vid))
        self.assertTrue(self.library.verify(vid))
        self.assertEqual(self.library.fresh(vid), "offline")
        data = bytearray(path.read_bytes())
        data[100] = 1
        path.write_bytes(data)
        self.assertFalse(self.library.verify(vid))
        self.assertEqual(self.reopen().state(vid), "damaged")
        path.unlink()
        self.assertEqual(self.library.fresh(vid), "missing")
        self.assertIsNone(self.library.version(vid))
        self.assertEqual(self.add(), vid)  # Made again, and it works again.
        self.assertEqual(self.library.fresh(vid), "offline")

    def test_bad_chart_file(self):
        vid = self.add()
        next((self.library.root / "charts").glob("*.json")).write_text("{}")
        self.assertIsNone(self.library.chart(vid))
        self.assertEqual(self.library.state(vid), "damaged")

    def test_match_and_find(self):
        a = self.add()
        b = self.add(title="Northbound (Live)", source="yt:bbbbbbbbbbb", query="northbound live")
        self.library.used(a)
        self.assertEqual(self.library.find("Northbound"), [a, b])
        self.assertEqual(self.library.find("northbound live"), [b])
        self.assertEqual(self.library.find("halden"), [a, b])
        found = self.library.match("northbound")
        self.assertEqual((found["version"], found["sure"]), (a, True))
        self.assertEqual(self.library.match("The Halden Trio Northbound")["version"], a)
        self.assertEqual(self.library.match("northbound live")["version"], b)
        self.assertEqual(self.library.match("southbound")["recording"], "")
        self.assertEqual(self.library.match("https://youtu.be/bbbbbbbbbbb")["version"], b)
        # The player's choice for a text wins from then on.
        record = self.library.about(b)["recording"]
        self.library.learn("northbound", record, b, True, [{"source": YT}])
        self.assertEqual(self.reopen().match("Northbound")["version"], b)
        self.library.learn("northbound", self.library.about(a)["recording"], a, False, [])
        self.assertEqual(self.library.match("northbound")["version"], b)

    def test_own_chords_and_key(self):
        vid = self.add(made={"pitch": 2})
        page = self.library.chart(vid)
        new = self.library.edit(vid, page["rev"], 10.1, 2, None, "min7")
        self.assertIn([10.0, 12.0, 2, 2, "min7", 2], new["chords"])
        self.assertNotEqual(new["rev"], page["rev"])
        with self.assertRaisesRegex(ValueError, "This song changed"):
            self.library.edit(vid, page["rev"], 4, 0, None, "maj")
        keyed = self.library.set_key(vid, new["rev"], 9, "minor")
        self.assertEqual((keyed["tonic"], keyed["mode"], self.library.version(vid)["key"]), (9, "minor", "Am"))
        library = self.reopen()
        self.assertEqual(library.chart(vid), keyed)
        self.assertEqual(library.version(vid)["revision"], keyed["rev"])
        # The same recording without the pitch change shows the correction at its own pitch.
        plain = self.add()
        self.assertIn([10.0, 12.0, 0, 0, "min7", 2], library.chart(plain)["chords"])
        back = library.set_key(vid, keyed["rev"], None)
        self.assertEqual(back["tonic"], 0)
        undone = library.undo(vid, back["rev"], 11)
        self.assertEqual(undone["chords"], page["chords"])
        with self.assertRaises(ValueError):
            library.undo(vid, undone["rev"], 11)

    def test_correction_that_no_longer_fits(self):
        vid = self.add()
        self.library.edit(vid, None, 10, 2, 2, "maj")
        third = 60 / 240 / 3
        moved = self.add(made={"downbeat": 0.5}, wish={"downbeat": 0.5},
                         map=[[4.0 * (i + 1), 0.417 + third + i] for i in range(5)])
        page = self.library.chart(moved)
        self.assertEqual((page["check"], self.library.about(moved)["review"]), (1, 1))
        left = self.library.unfit(moved)
        kept = self.library.settle(moved, left[0]["edit"], True)
        self.assertEqual(kept["check"], 0)
        self.assertEqual(self.library.settle(moved, left[0]["edit"], False)["check"], 0)
        self.assertEqual(self.library.chart(vid)["chords"][1][5], 1)

    def test_pro_chart(self):
        vid = self.add()
        rev = self.library.version(vid)["revision"]
        self.assertFalse(self.library.better(vid, chart(tier="pro", bpm=241.0)))
        self.assertTrue(self.library.better(vid, chart(tier="pro", tonic=3)))
        self.assertNotEqual(self.library.version(vid)["revision"], rev)
        page = self.reopen().chart(vid)
        self.assertEqual((page["tier"], page["tonic"]), ("pro", 3))

    def test_the_list_shows_the_key_of_the_better_chart(self):
        vid = self.add()
        self.library.better(vid, chart(tier="pro", tonic=3))
        self.assertEqual([look(vid)["key"] for look in (self.library.version, self.library.about)], ["Eb", "Eb"])

    def test_second_stagerig_only_reads(self):
        vid = self.add()
        second = self.open()
        self.assertTrue(second.read_only)
        self.assertEqual(second.trouble, lib.IN_USE)
        self.assertTrue(second.version(vid))
        with self.assertRaisesRegex(ValueError, "already running"):
            second.list_new("x")
        second.used(vid)

    def test_newer_format_is_never_written(self):
        self.add()
        self.library.close()
        path = self.home / "pc" / "library" / "library.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw.update(stagerig_library=2, hologram=True)
        path.write_text(json.dumps(raw))
        before = path.read_bytes()
        self.library = self.open()
        self.assertEqual(self.library.trouble, lib.NEWER)
        self.assertEqual(len(self.library.find("northbound")), 1)
        with self.assertRaises(ValueError):
            self.add()
        self.library.close()
        self.assertEqual(path.read_bytes(), before)

    def test_damaged_index(self):
        vid = self.add()
        self.library.edit(vid, None, 4, 0, 0, "maj")
        root = self.library.root
        self.reopen()  # Writes the backup.
        (root / "library.json").write_bytes(b"{half")
        self.assertTrue(self.reopen().version(vid))
        self.assertEqual(self.library.trouble, "")
        for name in ("library.json", "library.json.bak"):
            (root / name).write_bytes(b"[" * 100000)
        library = self.reopen()
        self.assertEqual(library.trouble, lib.REBUILT)
        self.assertEqual(library.version(vid)["title"], "Northbound")
        self.assertEqual(library.chart(vid)["chords"][0][5], 2)
        self.assertEqual([(e["name"], e["total"]) for e in library.lists()], [("My songs", 0)])
        library.list_add(library.current(), {"title": "Northbound"})  # There is a setlist to begin again with.

    def test_one_bad_entry_does_not_block_the_others(self):
        vid = self.add()
        self.library.close()
        path = self.home / "pc" / "library" / "library.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["versions"]["r_000000000000"] = {"recording": "nothing"}
        raw["recordings"]["s_000000000000"] = 7
        path.write_text(json.dumps(raw), encoding="utf-8")
        self.library = self.open()
        self.assertTrue(self.library.version(vid))

    def test_setlists(self):
        vid = self.add()
        lid = self.library.current()
        row = self.library.list_add(lid, {"title": "Northbound", "recording": self.library.about(vid)["recording"],
                                          "version": vid})
        other = self.library.list_add(lid, {"title": "After Hours"})
        self.library.list_move(lid, other, 0)
        self.library.list_name(lid, "  Friday \n night ")
        second = self.library.list_new("Sunday", [{"title": "Open Water", "want": {"mute": ["bass"]}}])
        library = self.reopen()
        self.assertEqual([i["id"] for i in library.items(lid)], [other, row])
        self.assertEqual([e["name"] for e in library.lists()], ["Friday night", "Sunday"])
        self.assertEqual(library.current(), second)
        self.assertEqual([i["title"] for i in library.waiting("after")], ["After Hours"])
        library.setting("online", False)
        library.list_delete(second)
        self.assertEqual((library.setting("online"), library.current()), (False, lid))
        library.list_remove(lid, other)
        for wrong in (lambda: library.list_add(lid, {"title": ""}), lambda: library.list_add("l_no", {"title": "x"}),
                      lambda: library.list_new("x", [{"title": "y"}] * 201)):
            with self.assertRaises(ValueError):
                wrong()

    def test_every_change_of_a_setlist_can_be_taken_back(self):
        library = self.library
        lid = library.current()
        rows = [library.list_add(lid, {"title": title}) for title in ("Alpha", "Beta", "Gamma")]
        start = library.items(lid), library.name_of(lid)
        steps = (("move", {"item": rows[2], "to": 0}, "Moved to 01: Gamma."), ("remove", {"item": rows[1]}, "Took out Beta."),
                 ("add", {"text": "Delta"}, "Added Delta."), ("name", {"name": "Friday"}, "Renamed My songs to Friday."),
                 ("delete", {}, "Deleted Friday."))
        for op, body, text in steps:
            library.list_do(op, lid, body)
            self.assertEqual(library.undo_line()["text"], text)
        for _, _, text in reversed(steps):
            self.assertEqual(library.undo_line()["text"], text)
            library.list_undo(library.undo_line()["no"])
        self.assertEqual((library.items(lid), library.name_of(lid)), start)
        self.assertEqual((library.current(), len(library.lists())), (lid, 1))
        self.assertEqual(self.reopen().items(lid), start[0])

    def test_undo_changes_nothing_else(self):
        vid = self.add()
        library = self.library
        lid = library.current()
        rows = [library.list_add(lid, {"title": title}) for title in ("Northbound", "Beta", "Gamma")]
        library.list_move(lid, rows[0], 2)
        library.set_row(lid, rows[0], library.about(vid)["recording"], vid)  # Prepared in the meantime.
        library.list_undo(library.undo_line()["no"])
        self.assertEqual([i["version"] for i in library.items(lid)], [vid, "", ""])
        # Another phone changed something after this one was drawn: its change stays.
        library.list_remove(lid, rows[1])
        seen = library.undo_line()["no"]
        library.list_remove(lid, rows[2])
        with self.assertRaisesRegex(ValueError, "Check it before you undo"):
            library.list_undo(seen)
        self.assertEqual(len(library.items(lid)), 1)
        # A step in a setlist that isn't open is not offered, because nobody would see it happen.
        other = library.list_new("Sunday")
        self.assertIsNone(library.undo_line())
        library.list_open(lid)
        self.assertEqual(library.undo_line()["text"], "Took out Gamma.")
        library.list_move(lid, rows[0], 0)  # It is there already.
        self.assertEqual(library.undo_line()["text"], "Took out Gamma.")
        for n in range(lib.MAX_UNDO + 5):
            library.list_name(other, "Sunday %d" % n)
        self.assertEqual(len(library.undos), lib.MAX_UNDO)

    def test_there_is_always_a_setlist(self):
        library = self.library
        lid = library.current()
        library.list_add(lid, {"title": "Alpha"})
        library.list_delete(lid)
        spare = library.current()
        self.assertEqual([(e["id"], e["total"]) for e in library.lists()], [(spare, 0)])
        library.list_undo(library.undo_line()["no"])
        self.assertEqual([(e["id"], e["total"]) for e in library.lists()], [(lid, 1)])
        self.assertEqual(library.current(), lid)

    def test_remove_keeps_what_the_player_made(self):
        vid = self.add()
        self.library.edit(vid, None, 4, 0, 0, "maj")
        wav = self.library.output / self.library.version(vid)["file"]
        self.library.list_add(self.library.current(), {"title": "Northbound", "version": vid})
        self.library.remove(vid, True)
        self.assertFalse(wav.exists())
        self.assertEqual(self.library.find("northbound"), [])
        self.assertEqual(self.library.items(self.library.current())[0]["version"], "")
        self.assertEqual(len(list((self.library.root / "edits").glob("*.json"))), 1)

    def test_times_of_use_wait_up_to_five_seconds(self):
        vid = self.add()
        path = self.library.root / "library.json"
        before = path.read_bytes()
        self.time += 100
        self.library.used(vid)
        self.assertEqual(path.read_bytes(), before)
        self.time += 6
        self.library.used(vid)
        self.assertNotEqual(path.read_bytes(), before)

    def test_atomic_write_json_waits_for_a_held_file(self):
        real, calls = os.replace, []

        def held(a, b):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError
            real(a, b)

        with mock.patch("os.replace", held), mock.patch("time.sleep"):
            lib.atomic_write_json(self.home / "x.json", {"a": "é"})
        self.assertEqual(json.loads((self.home / "x.json").read_text(encoding="utf-8")), {"a": "é"})


# The cache of the Song tab as it stored a song, two semitones up.
OLD = {
    "meta.json": {"options": {"offset": 0.0, "grid_lock": True, "factor": 1.0, "pitch": 2, "mute": ["bass"]},
                  "pinned": True, "title": "The Halden Trio - Northbound (Official Audio)", "artist": "HaldenTrioVEVO"},
    "grid.json": {"bpm": 240.0, "downbeat": 0.417, "meter": 4, "drift": 3.0,
                  "beats": [0.417 + i * 0.25 for i in range(20)]},
    "chart_fast.json": {
        "schema_version": 2, "tier": "fast", "video_id": "ccccccccccc", "bpm": 240.0, "time_signature": [4, 4],
        "grid_locked": True, "original_drift_ms": 3.0, "count_in_beats": 4, "total_beats": 24.0,
        "audio_file": "StageRig-0123456789ab.wav", "key": {"tonic_pc": 0, "mode": "major"},
        "sections": [{"name": "Song", "beat_start": 4, "beat_end": 24.0}],
        "chords": [{"beat_start": 4.0, "beat_end": 12.0, "root_pc": 0, "bass_pc": 0, "quality": "maj",
                    "confidence": 0.8},
                   {"beat_start": 12.0, "beat_end": 24.0, "root_pc": 5, "bass_pc": 5, "quality": "min",
                    "confidence": 0.4}],
    },
    "overrides.json": {"8.0": {"root_pc": 7, "bass_pc": 11, "quality": "7", "edited": True}},
}


class DraftTests(Case):
    """A song that was downloaded, but that nobody has listened to yet."""

    def finished(self, **change):
        return self.add(wish={}, made={"mute": []}, tier="pro", **change)

    def row(self, version, library=None):
        library = library or self.library
        return library.list_add(library.current(), {"title": "Northbound", "version": version,
                                                    "recording": library.about(version)["recording"]})

    def test_it_can_be_played_and_says_that_nothing_is_known_about_it(self):
        vid = self.draft()
        for _ in range(2):  # Also after a restart.
            library = self.reopen()
            song, about, page = library.version(vid), library.about(vid), library.chart(vid)
            self.assertEqual([song[k] for k in ("bpm", "beats", "seconds", "meter", "key")], [120.0, 12.0, 6.0, [4, 4], ""])
            self.assertEqual((about["draft"], about["bpm"], about["key"]), (True, None, ""))
            self.assertEqual((page["draft"], page["chords"], page["start"], page["end"]), (True, [], 0.0, 12.0))
            self.assertEqual((library.find("northbound"), library.drafts(), library.finished(vid)), ([vid], [vid], ""))
        done = self.finished()
        self.assertEqual((library.about(done)["draft"], library.chart(done)["draft"]), (False, False))

    def test_the_finished_song_takes_its_place(self):
        other, draft, library = self.draft(source="yt:bbbbbbbbbbb"), self.draft(), self.library
        rows, before = [self.row(other), self.row(draft)], library.undo_line()
        self.assertEqual(library.finish(draft), "")
        self.assertEqual(library.items(library.current())[1]["version"], draft)
        done = self.finished()
        library.used(draft)  # The one that Live played last.
        self.assertEqual((library.finished(draft), library.drafts()), (done, [draft, other]))  # A row still means the draft.
        self.assertEqual((library.find("northbound"), library.recent()), ([done, other], [done, other]))
        self.assertEqual((library.match("northbound")["version"], library.match("northbound", lib.want({}))["version"]), (done, done))
        self.assertEqual(library.finish(draft), done)
        for library in (library, self.reopen()):
            self.assertEqual([(i["id"], i["version"]) for i in library.items(library.current())], list(zip(rows, [other, done])))
            self.assertEqual(library.drafts(), [other])
        self.assertEqual(before["text"], "Added Northbound.")

    def test_taking_its_place_is_no_step_to_undo(self):
        draft = self.draft()
        self.row(draft)
        self.finished()
        before = self.library.undo_line()
        self.library.finish(draft)
        self.assertEqual(self.library.undo_line(), before)

    def test_another_mix_or_another_start_is_not_the_finished_song(self):
        draft, later = self.draft(), self.draft(offset=2.5)
        self.add()  # Without bass.
        self.assertEqual((self.library.finished(draft), self.library.drafts()), ("", [later, draft]))
        done = self.finished()
        self.assertEqual((self.library.finished(draft), self.library.finished(later)), (done, ""))

    def test_a_draft_stands_in_while_the_finished_song_is_missing(self):
        library, draft, done = self.library, self.draft(), self.finished()
        self.assertEqual((library.find("northbound"), library.recent()), ([done], [done]))
        (library.output / library.version(done)["file"]).unlink()
        self.assertEqual(library.fresh(done), "missing")
        self.assertEqual((library.finished(draft), library.drafts(), library.match("northbound", lib.want({}))["version"]),
                         ("", [draft], done))
        self.assertEqual((library.find("northbound"), library.recent()), ([done, draft], [done, draft]))
        (library.output / library.version(draft)["file"]).unlink()
        library.fresh(draft)
        self.assertEqual(library.drafts(), [])  # Nothing is left to listen to.

    def test_the_finished_chords_show_while_the_draft_still_plays(self):
        draft = self.draft()
        rev = self.library.version(draft)["revision"]
        self.assertFalse(self.library.better(draft, chart()))  # Only what the networks have heard.
        self.assertTrue(self.library.better(draft, chart(tier="pro")))
        for library in (self.library, self.reopen()):
            page = library.chart(draft)
            self.assertNotEqual(page["rev"], rev)
            # The music begins after 0.417 s, a bar of 240 BPM lasts 1 s, and every second has two beats.
            self.assertEqual([row[:5] for row in page["chords"]],
                             [[.834, 2.834, 10, 10, "maj"], [2.834, 4.834, 3, 7, "maj"], [4.834, 10.834, 7, 7, "min7"]])
            self.assertEqual(page["sections"], [[.834, 4.834, "A"], [4.834, 10.834, "B"]])
            self.assertEqual(page["map"], [[.834, .417], [2.834, 1.417], [4.834, 2.417], [6.834, 3.417], [8.834, 4.417]])
            self.assertEqual([page[k] for k in ("bpm", "bar", "pulse", "start", "end", "lock")], [120.0, 2.0, 4, .834, 12.0, False])
            song = library.version(draft)
            self.assertEqual((song["key"], song["bpm"], song["beats"], library.about(draft)["bpm"]), ("Bb", 120.0, 12.0, None))

    def test_chords_that_begin_before_the_recording_or_end_after_it_are_cut(self):
        draft = self.draft()
        rows = [[4.0, 4.5, 0, 0, "maj", .9], [4.5, 8.0, 5, 5, "maj", .9], [8.0, 29.0, 7, 7, "maj", .9], [29.0, 32.0, 9, 9, "min", .9]]
        # The first bar line lies before the first sample, so the map begins with that sample.
        self.assertTrue(self.library.better(draft, chart(
            tier="pro", beats=32.0, chords=rows, map=[[4.5, 0.0], [8.0, .875], [12.0, 1.875], [32.0, 6.875]],
            sections=[[4.0, 30.0, "A"], [30.0, 32.0, "B"]])))
        page = self.library.chart(draft)
        self.assertEqual([row[:3] for row in page["chords"]], [[0.0, 1.75, 5], [1.75, 12.0, 7]])
        self.assertEqual((page["start"], page["end"], page["sections"]), (0.0, 12.0, [[0.0, 12.0, "A"]]))
        self.assertEqual(page["map"], [[0.0, 0.0], [1.75, .875], [3.75, 1.875]])

    def test_a_long_way_to_the_first_bar_line_is_counted_in_seconds(self):
        # 40 s of silence before the music, or a first beat the player has set there.
        song = chart(tier="pro", map=[[4.0 * (i + 1), 40.0 + i] for i in range(5)])
        page = lib.check_chart(lib.laid(song, lib.draft(0, 60)[1]["beats"]))
        self.assertEqual((page["start"], page["beats"], page["chords"][0][:2], page["chords"][-1][1]), (80.0, 120.0, [80.0, 82.0], 90.0))

    def test_corrections_wait_for_the_finished_song(self):
        done = self.finished()
        self.library.edit(done, None, 8, 0, 0, "maj")
        draft = self.draft()
        self.library.better(draft, chart(tier="pro"))
        page = self.library.chart(draft)
        self.assertEqual(([row[5] for row in page["chords"]], page["check"]), ([0, 1, 0], 0))  # None of the player's own.
        for tap in (lambda: self.library.edit(draft, "old", 8, 0, 0, "maj"), lambda: self.library.undo(draft, None, 8),
                    lambda: self.library.set_key(draft, None, 3, "major")):
            with self.assertRaisesRegex(ValueError, "still being analyzed"):
                tap()

    def test_what_was_asked_for_is_known_also_after_the_list_was_lost(self):
        wish = lib.want({"offset": 2.5, "bpm": 90, "meter": [3, 4]})
        self.draft(2.5)  # The same recording was asked for twice. The second time counts.
        draft, plain, mixed = self.draft(2.5, wish=wish), self.draft(1.5, "yt:bbbbbbbbbbb"), self.add()
        self.assertEqual(self.library.wish(draft), wish)
        self.assertEqual(self.library.wish(mixed), lib.want({"mute": ["bass"]}))
        for name in ("library.json", "library.json.bak"):
            (self.library.root / name).write_text("{")
        library = self.reopen()
        self.assertEqual(library.trouble, lib.REBUILT)
        self.assertEqual((library.wish(plain), library.wish(draft)), (lib.want({"offset": 1.5}), lib.want({"offset": 2.5})))
        self.assertEqual(library.wish(mixed), lib.want({"mute": ["bass"], "downbeat": .417, "meter": [4, 4]}))
        self.assertEqual((library.version(plain)["key"], sorted(library.drafts())), ("", sorted([draft, plain])))

    def test_the_newest_wish_is_first_and_a_whole_list_keeps_its_order(self):
        library, lid = self.library, self.library.current()
        for title, get in (("Alpha", 5), ("Beta", 7), ("Gamma", 9), ("Delta", 9), ("Here", 0)):
            library.list_add(lid, {"title": title, "text": title, "get": get})

        def wanted():
            return [row["title"] for _, row in library.wanted()]

        self.assertEqual(wanted(), ["Gamma", "Delta", "Beta", "Alpha"])
        old = library.items(lid)[0]["id"]
        self.assertEqual(library.list_top(lid, {"title": "alpha", "text": "alpha", "get": 20}), old)  # Asked for once more.
        self.assertEqual(wanted(), ["Alpha", "Gamma", "Delta", "Beta"])


class OldCacheTests(Case):
    def test_from_schema_2(self):
        out = lib.from_schema_2(OLD["chart_fast.json"], OLD["grid.json"], OLD["meta.json"]["options"])
        self.assertEqual((out["start"], out["beats"], out["tonic"]), (4.0, 24.0, 10))
        self.assertEqual(out["chords"][1], [12.0, 24.0, 3, 3, "min", 0.4])
        self.assertEqual(out["map"][:2], [[4.0, 0.417], [8.0, 1.417]])
        stretched = dict(OLD["chart_fast.json"], original_drift_ms=40.0)
        self.assertEqual(lib.from_schema_2(stretched, OLD["grid.json"], {})["map"][-1], [20.0, 4.417])
        with self.assertRaises(ValueError):
            lib.from_schema_2({}, {}, {})

    def test_bring_old_data_along(self):
        cache = self.home / "cache"
        folder = cache / "ccccccccccc"
        folder.mkdir(parents=True)
        for name, value in OLD.items():
            (folder / name).write_text(json.dumps(value), encoding="utf-8")
        frames = 4096
        header = "{'descr': '<i2', 'fortran_order': False, 'shape': (%d, 2), }" % frames
        header = header.ljust(117) + "\n"
        samples = array.array("h", [int(1000 * math.sin(i)) for i in range(frames * 2)])
        (folder / "source.npy").write_bytes(
            b"\x93NUMPY\x01\x00" + len(header).to_bytes(2, "little") + header.encode() + samples.tobytes()
        )
        (cache / "index.json").write_text(json.dumps({"northbound please": "ccccccccccc"}))
        write_wav(self.library.output / "StageRig-0123456789ab.wav")
        (cache / "bad__folder").mkdir()
        (cache / "bad__folder" / "meta.json").write_text("{}")
        folders = self.library.old_folders(cache)
        self.assertEqual([self.library.bring_old(f) for f in folders], [False, True])
        library = self.reopen()
        self.assertEqual(library.old_folders(cache), [cache / "bad__folder"])
        vid = library.find("northbound")[0]
        self.assertEqual(library.version(vid)["title"], "Northbound")
        self.assertEqual(library.match("northbound please")["version"], vid)
        self.assertIn([8.0, 12.0, 7, 11, "7", 2], library.chart(vid)["chords"])
        rid = library.about(vid)["recording"]
        self.assertTrue((cache / rid / "source.npy").is_file())
        self.assertTrue((folder / "meta.json").is_file())
        self.assertEqual(len(library.recording_of("yt:ccccccccccc")["print"]), 64)


class SpaceTests(unittest.TestCase):
    def test_what_is_needed(self):
        self.assertEqual(lib.space_needed("song", 100), 250_000_000)
        self.assertEqual(lib.space_needed("separate", lib.RATE * 240), lib.RATE * 240 * 48 + 200_000_000)
        lib.require_space(Path("x"), 10, free=lambda p: 10)
        with self.assertRaisesRegex(ValueError, "Free at least 300 MB"):
            lib.require_space(Path("x"), 251_000_000, free=lambda p: 0)

    def test_tidying_takes_what_can_be_made_again_in_order(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cache, output = root / "cache", root / "Music"
            output.mkdir()
            names = {"s_aaaaaaaaaaaa": 1, "s_bbbbbbbbbbbb": 2, "s_cccccccccccc": 3, "s_dddddddddddd": 4}
            for name, used in names.items():
                (cache / name).mkdir(parents=True)
                for part in ("stems.npy", "source.npy", "grid.json"):
                    (cache / name / part).write_bytes(b"x" * 10)
                    os.utime(str(cache / name / part), (used, used))
            (root / "scratch").mkdir()
            (root / "scratch" / "tmp").write_bytes(b"x")
            for name in (".0123456789ab.part", "take.part", "StageRig-0123456789ab.wav"):
                (output / name).write_bytes(b"x")
                os.utime(str(output / name), (1, 1))

            stale, fresh = cache / "s_cccccccccccc", cache / "s_dddddddddddd"
            for folder in (stale, fresh):  # A separation that nobody went on with, and one of a moment ago.
                for name in ("stems.npy.part", "stems.npy.done"):
                    (folder / name).write_bytes(b"x")
                    os.utime(str(folder / name), (3, 3) if folder is stale else None)

            def run(enough):
                return lib.tidy_cache(cache, root / "scratch", output, pinned={"s_aaaaaaaaaaaa"},
                                      protected={"s_dddddddddddd"}, enough=enough)

            def left(part):
                return sorted(p.parent.name[2] for p in cache.glob("*/" + part))

            gone = iter([False, True])
            run(lambda: next(gone))
            self.assertEqual(left("stems.npy"), ["a", "c", "d"])
            self.assertEqual(sorted(p.name for p in output.iterdir()), ["StageRig-0123456789ab.wav", "take.part"])
            self.assertEqual([len(list(folder.glob("stems.npy.*"))) for folder in (stale, fresh)], [0, 2])
            run(None)  # "Clear temporary files" leaves the open setlist alone.
            self.assertEqual((left("stems.npy"), left("source.npy")), (["a", "d"], ["a", "d"]))
            run(lambda: False)
            self.assertEqual((left("stems.npy"), left("source.npy"), len(left("grid.json"))), (["d"], ["d"], 4))


if __name__ == "__main__":
    unittest.main()
