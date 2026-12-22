import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from chords import chord
from song import rank
from studio import CoverStudio
from stagerig_bridge import _import_wav


class SongTests(unittest.TestCase):
    def test_rank(self):
        entries = [
            dict(id=str(i) * 11, title="Song " + name, duration=220, channel="Artist")
            for i, name in enumerate(
                ("live concert", "guitar cover", "sped up", "loop", "official audio")
            )
        ]
        entries[-1]["channel"] = "Artist - Topic"
        entries[3]["duration"] = 3600
        self.assertEqual(rank("Artist Song", entries)[0]["video_id"], "4" * 11)
        self.assertIn("live", rank("Song live", entries)[0]["title"])
        self.assertFalse(rank("Song", [dict(entries[1], id="../bad")]))

    def test_spelling(self):
        for tonic, symbols in [
            (10, ["Bb", "Eb", "Gm7", "F/A"]),
            (0, ["C", "F", "Am7", "G/B"]),
        ]:
            result = [chord(x, dict(tonic_pc=tonic, mode="major")) for x in symbols]
            self.assertEqual([x["symbol"] for x in result], symbols)
            self.assertEqual([x["nashville"] for x in result], ["1", "4", "6m7", "5/7"])

    def test_bridge_validation(self):
        for name in (
            "../StageRig-123456789012.wav",
            "StageRig-file.wav",
            "C:/song.wav",
        ):
            with self.assertRaises(ValueError):
                _import_wav(None, None, [name, 120, 4, 4, "Song"])

    def test_offline_replay_and_edits(self):
        with tempfile.TemporaryDirectory() as folder:
            studio = CoverStudio(folder)
            studio.output = Path(folder)
            studio.state["enabled"] = True
            vid = "d" * 11
            audio = "StageRig-aaaaaaaaaaaa.wav"
            (studio.output / audio).touch()
            chart = dict(
                title="Song",
                artist="Artist",
                audio_file=audio,
                video_id=vid,
                sections=[],
                count_in_beats=4,
                tier="fast",
                bpm=120,
                key=dict(tonic_pc=10, mode="major"),
                chords=[dict(beat_start=4, beat_end=8)],
            )
            with patch.object(
                studio.songs,
                "call",
                side_effect=[[dict(id=vid, title="Song", duration=200)], chart],
            ) as call:
                for i in range(2):
                    start = time.monotonic()
                    studio.perform(
                        dict(action="studio_instant", query="Song")
                    )
                    while studio.status()["busy"] and time.monotonic() - start < 1:
                        time.sleep(0.005)
                    self.assertTrue(studio.status()["ready"])
                    if i == 0:
                        studio.perform(
                            dict(
                                action="studio_edit_chord",
                                symbol="Ebmaj7",
                                beat_start=4,
                            )
                        )
                    else:
                        self.assertLess(time.monotonic() - start, 0.3)
                        self.assertEqual(
                            studio.status()["chart"]["chords"][0]["symbol"], "Ebmaj7"
                        )
                self.assertEqual(call.call_count, 2)

    def test_probe_crash_timeout_and_sticky_cpu(self):
        import os
        import subprocess
        from studio_device import probe_device

        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(os.environ, STAGERIG_FORCE_CPU="0"),
        ):
            tools = Path(folder) / "Bühne 音楽 Café"
            tools.mkdir()
            with patch("studio_device.subprocess.run") as run:
                run.return_value.returncode = -1073741819
                self.assertEqual(probe_device(tools)["provider"], "cpu")
                self.assertEqual(probe_device(tools)["provider"], "cpu")
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.kwargs["timeout"], 5)
                run.side_effect = subprocess.TimeoutExpired("probe", 5)
                self.assertIn("five seconds", probe_device(tools, True)["reason"])
                run.side_effect = None
                run.return_value.returncode = 0
                self.assertEqual(probe_device(tools, True)["provider"], "dml")
                with patch.dict(os.environ, STAGERIG_FORCE_CPU="1"):
                    self.assertEqual(probe_device(tools)["provider"], "cpu")
                self.assertEqual(run.call_count, 3)

    def test_low_disk(self):
        from types import SimpleNamespace

        with (
            tempfile.TemporaryDirectory() as folder,
            patch(
                "studio_device.shutil.disk_usage", return_value=SimpleNamespace(free=1)
            ),
        ):
            studio = CoverStudio(folder)
            with self.assertRaisesRegex(RuntimeError, "1 GB"):
                studio._install(Path(folder))
            studio.state["enabled"] = True
            studio.perform(
                dict(action="studio_instant", query="https://youtu.be/abcdefghijk")
            )
            for _ in range(200):
                if not studio.status()["busy"]:
                    break
                time.sleep(0.005)
            self.assertIn("250 MB", studio.status()["message"])

    def test_daemon_retries_once_after_gpu_crash(self):
        import os
        from studio_device import device

        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(os.environ, STAGERIG_FORCE_CPU="0"),
        ):
            studio = CoverStudio(folder)
            studio.tools.mkdir(parents=True)
            songs = studio.songs
            songs.gpu = True
            with (
                patch.object(songs, "_start") as start,
                patch.object(songs, "_exchange", side_effect=[EOFError(), True]),
            ):
                self.assertTrue(songs.call(op="prepare"))
                self.assertEqual(start.call_count, 2)
                self.assertEqual(device(studio.tools)["provider"], "cpu")
            songs.gpu = False
            with (
                patch.object(songs, "_start") as start,
                patch.object(songs, "_exchange", side_effect=EOFError()),
            ):
                with self.assertRaisesRegex(RuntimeError, "twice"):
                    songs.call(op="ping")
                self.assertEqual(start.call_count, 2)
            studio.is_playing = lambda: True
            with (
                patch.object(songs, "_start"),
                patch.object(songs, "_exchange") as exchange,
            ):
                with self.assertRaisesRegex(RuntimeError, "Stop Live"):
                    songs.call(op="refine", manual=True)
                exchange.assert_not_called()

    def test_old_live_no_clip_or_meter_properties(self):
        from types import SimpleNamespace
        from stagerig_bridge import _new_clip

        song = SimpleNamespace(
            tempo=100,
            is_playing=False,
            record_mode=False,
            session_record=False,
            tracks=[object()],
            current_song_time=1.0,
        )
        self.assertEqual(
            _new_clip(song, Path("song.wav"), 0, 120, (4, 4, "Song")), (0,)
        )
        self.assertEqual(song.tempo, 120)
        self.assertEqual(len(song.tracks), 1)
        song.tracks = [SimpleNamespace(create_audio_clip=lambda *args: None)]
        song.create_audio_track = lambda i: song.tracks.append(
            SimpleNamespace(
                create_audio_clip=lambda *args: None, arrangement_clips=[object()]
            )
        )
        self.assertEqual(
            _new_clip(song, Path("song.wav"), 0, 124, (4, 4, "Song")), (1,)
        )
        self.assertFalse(hasattr(song, "signature_numerator"))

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
        for name in ("/stagerig/import", "/stagerig/import_v2"):
            self.assertIsNone(handlers[name]([]))
            osc._remote_addr = ("127.0.0.1", 8000)
            result = handlers[name](["StageRig-aaaaaaaaaaaa.wav", "C:/private/path"])
            self.assertNotIn("private", str(result))
            osc._remote_addr = ("192.0.2.1", 8000)
