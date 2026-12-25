"""A take belongs to the song it was played to. The real recorder and the real songs part share one stand-in Live."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests import fake_live, test_bridge, test_songs_in_live

FILE = "StageRig-%012x.wav"


class SongsLive(test_songs_in_live.Stage):
    """Live that can bring a recording in. The test adds the keyboard track itself."""

    def __init__(self):
        super().__init__()
        self.song.tracks = []


class Stage(test_bridge.Stage):
    LIVE = SongsLive

    def __init__(self, test):
        self.mix = []
        self.said = []  # What the songs part reports
        super().__init__(test)
        self.song.view.selected_track = self.keys

    def receive(self, address, args, way):
        if address == "/stagerig/set":
            self.mix = json.loads(args[1])["tracks"]
        if address == "/stagerig/stat_song":
            self.said.append(json.loads(args[1]))
        super().receive(address, args, way)

    def load(self, n, agree=""):
        """Bring song n in and make it the active one."""
        bpm = 120
        now = self.said[-1]
        order = dict(id=str(n), file=FILE % n, title="Song %d" % n, bytes=16, seconds=30, bpm=bpm, beats=bpm / 2,
                     meter=[4, 4], key="C", artist="", revision="0" * 10, do="load", session=now["session"],
                     plays=now["plays"], agree=agree, keep=[])
        number = self.tap("/stagerig/song", json.dumps(order))
        done = self.run(20, lambda: self.said[-1]["work"] is None and
                        any(row[0] == number for row in self.said[-1]["done"]))
        assert done, self.said[-1]
        return [row for row in self.said[-1]["done"] if row[0] == number][0][1]

    def clip_flags(self):
        self.live.ask("/stagerig/clips")
        self.run(.5)
        return {(row[0], row[1]): row[4] for row in self.clips[-1]["clips"]}


class SongTakes(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        folder = Path(home.name) / "Music" / "Third Hand"
        folder.mkdir(parents=True)
        for n in (1, 2):
            (folder / (FILE % n)).write_bytes(bytes(16))
        for patcher in (patch.dict(os.environ, HOME=home.name, USERPROFILE=home.name), patch("stagerig_songs.log"),
                        patch.object(tempfile, "tempdir", home.name)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.stage = Stage(self)
        self.stage.run(1.5)

    def take(self, start=0.0):
        stage = self.stage
        stage.record(start, end=start + 4.0, quiet=0.0)
        stage.until("review")
        stage.take("keep", 0, 0)
        stage.until("idle").run(2)  # Live is still for a moment after Keep.
        return stage.keys.arrangement_clips[-1]

    def notes(self):
        return json.loads(self.stage.song.data.get("stagerig_song_takes", "[]"))

    def test_mixer_follows_active_song_and_never_exposes_managed_mutes(self):
        for n in (1, 2):
            self.assertEqual(self.stage.load(n), "")
            self.stage.live.ask("/stagerig/set")
            self.stage.run(1)
            current = [row for row in self.stage.mix if row["role"] == "backing"]
            self.assertEqual(len(current), 1)
            self.assertEqual(set(current[0]["c"]), {"volume"})
            self.assertEqual(current[0]["name"], self.stage.song.tracks[-1].name)
            for row in self.stage.mix:
                if row["role"] == "private":
                    self.assertEqual(row["c"], {})

    def test_a_take_is_heard_with_its_own_song_only(self):
        stage = self.stage
        self.assertEqual(self.take().muted, False)
        self.assertEqual(self.notes(), [])  # Played before any song: it is the player's own.

        self.assertEqual(stage.load(1), "other")  # The set has music of the player. They are asked first.
        self.assertEqual(len(stage.song.tracks), 1)
        self.assertEqual(stage.load(1, "other"), "")
        ours = stage.song.tracks[-1]
        self.assertTrue(stage.keys.arm)
        self.assertFalse(ours.arm)  # Live arms a new track. Recording the song onto itself would be a mess.
        self.assertEqual(stage.clip_flags()[(stage.song.tracks.index(ours), 0.0)], 4)

        played = self.take(8.0)
        self.assertEqual([(n["track"], n["song"]) for n in self.notes()], [("Keys", FILE % 1)])
        self.assertEqual(len(ours.arrangement_clips), 1)  # Nothing was recorded onto the song.

        self.assertEqual(stage.load(2, "other"), "")
        self.assertTrue(played.muted)
        self.assertFalse(stage.keys.arrangement_clips[0].muted)  # The player's own take stays.
        self.assertEqual(stage.load(1, "other"), "")
        self.assertFalse(played.muted)

        played.notes = played.notes[1:]  # The player corrects his take. It still belongs to this song only.
        self.assertEqual(stage.load(2, "other"), "")
        self.assertTrue(played.muted)
        self.assertEqual(stage.load(1, "other"), "")
        self.assertFalse(played.muted)
        self.assertTidy()

    def test_a_filmed_take_that_the_player_corrects_still_belongs_to_its_song_only(self):
        """Live says when a note of it changes, and then its take is written down anew."""
        stage = self.stage
        self.assertEqual(stage.load(1), "")
        other = self.take()
        stage.record(8.0, end=12.0, quiet=0.0, film=(1,))
        stage.until("review")
        stage.take("keep", 0, 0)
        stage.until("idle").run(2)
        played = stage.keys.arrangement_clips[-1]
        for _ in range(3):
            played.notes = played.notes[1:]
            played.changed("notes")
            stage.run(2)
        self.assertEqual([t.get("edited") for t in json.loads(stage.song.data["stagerig_book"])], [None, 1])
        for n, off in ((2, True), (1, False)):
            self.assertEqual(stage.load(n), "")
            self.assertEqual((other.muted, played.muted), (off, off))
        self.assertTidy()

    @patch.object(test_songs_in_live, "Slot", fake_live.Slot)
    def test_a_take_in_the_session_belongs_to_the_song_that_plays_along(self):
        stage, live = self.stage, self.stage.live
        self.assertEqual(stage.load(1), "")
        ours, view = stage.song.tracks[-1], fake_live.View(live)
        view.selected_track, view.selected_scene, stage.song.view = stage.keys, stage.song.scenes[0], view
        stage.keys.clip_slots, stage.keys.index = [fake_live.Slot(live, stage.keys) for _ in stage.song.scenes], None
        live.app.view.focused_document_view, live.played = "Session", [(b + .25, .5, 60) for b in range(8)]
        stage.record(0.0, end=4.0, quiet=0.0)
        stage.until("playing").run(1)
        live.played = [(b + .25, .5, 72) for b in range(8)]
        stage.take("redo", 0)  # While it plays back, and Live says that not everything follows the Arrangement.
        stage.until("recording").until("review")
        self.assertIn(ours.arrangement_clips[0], live.heard)
        stage.take("keep", 0, 0)
        stage.until("idle").run(1)
        takes = json.loads(stage.song.data["stagerig_book"])
        self.assertEqual([(t["song"], t["view"], t.get("out", 0)) for t in takes],
                         [(FILE % 1, "session", 1), (FILE % 1, "session", 0)])
        self.assertEqual({n["song"] for n in self.notes()}, {FILE % 1})  # So the song isn't cleared away.
        self.assertEqual([[n[2] for n in s.clip.notes][:1] for s in stage.keys.clip_slots if s.clip], [[72]])
        self.assertEqual(stage.load(2), "")
        self.assertIn(ours, stage.song.tracks)
        stage.states.clear()
        number = stage.take("open", takes[0]["id"])
        stage.run(.5)
        self.assertEqual(stage.answers[number], "Play the song of this take first.")
        self.assertEqual(stage.load(1), "")
        stage.take("open", takes[0]["id"])
        stage.until("playing").until("review")
        self.assertEqual([[n[2] for n in s.clip.notes][:1] for s in stage.keys.clip_slots if s.clip], [[60]])
        self.assertTidy()

    def test_record_refuses_while_the_song_track_is_armed(self):
        stage = self.stage
        self.assertEqual(stage.load(1), "")
        ours = stage.song.tracks[-1]
        ours._arm = True
        number = stage.record(0.0, end=4.0, quiet=0.0)
        stage.run(1)
        self.assertEqual(stage.answers[number], "Disarm the song track before recording.")
        self.assertFalse(stage.song.record_mode)
        self.assertEqual(len(ours.arrangement_clips), 1)
        self.assertTidy()

    def assertTidy(self):
        self.assertEqual(self.stage.live.errors, [])
        self.assertEqual(self.stage.live.misuse, [])
        self.assertFalse(self.stage.song.record_mode)


if __name__ == "__main__":
    unittest.main()
