import io
import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import wave

from studio import CoverStudio, _settings, youtube_link


URL = "https://www.youtube.com/watch?v=abc_123-XYZ"


class StudioTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.studio = CoverStudio(self.root)
        self.studio.output = self.root / "Music"

    def test_canonical_links(self):
        self.assertEqual(youtube_link(URL + "&list=ignored&t=1m30s"), (URL, 90))
        self.assertEqual(youtube_link("https://youtu.be/abc_123-XYZ#t=7"), (URL, 7))
        self.assertEqual(youtube_link("https://m.youtube.com/shorts/abc_123-XYZ?start=12"), (URL, 12))

    def test_no_arbitrary_inputs(self):
        for url in ("file:///test", "https://youtube.com@localhost/watch?v=abc_123-XYZ",
                    "https://youtu.be.evil/abc_123-XYZ", URL + "x", URL + "&t=20m", URL + "&t=--exec"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                youtube_link(url)
        for bad in ({"mute": ["--help"]}, {"downbeat": float("nan")}, {"sections": 1}, {"factor": True},
                    {"bpm": -2}, {"pitch": 13}, {"pitch": "1.0"}):
            with self.subTest(params=bad), self.assertRaises(ValueError):
                _settings(dict(url=URL, **bad))

    def test_install_requires_local_pc_and_verified_package(self):
        with patch("studio.urllib.request.urlopen", return_value=io.BytesIO(b"corrupt")) as request:
            self.assertFalse(self.studio.perform({"action": "studio_enable"})["ok"])
            self.assertFalse(self.studio.perform({"action": "studio_prepare", "url": URL})["ok"])
            request.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "verification failed"):
                self.studio._install(self.root)
        self.assertFalse(self.studio.tools.exists())
        self.assertIsNone(self.studio.result_path())

    def test_one_job_and_cancellation(self):
        started = threading.Event()

        def wait_for_cancel(*args):
            started.set()
            self.studio.cancel.wait(2)
            self.studio._check()

        self.studio.state["enabled"] = True
        request = {"action": "studio_prepare", "url": URL}
        with patch.object(self.studio, "_prepare", side_effect=wait_for_cancel):
            self.assertTrue(self.studio.perform(request)["ok"])
            self.assertTrue(started.wait(2))
            self.assertFalse(self.studio.perform(request)["ok"])
            self.assertTrue(self.studio.perform({"action": "studio_cancel"})["ok"])
            for _ in range(100):
                if not self.studio.status()["busy"]:
                    break
                time.sleep(0.01)
        self.assertEqual(self.studio.status()["phase"], "cancelled")
        self.assertIsNone(self.studio.result_path())

    def test_search_needs_submit_and_returns_bounded_canonical_links(self):
        def fake_yt(folder, args, *options):
            self.assertEqual(args[-2:], ["--", "ytsearch5:--cover jazz"])
            self.assertIn("--simulate", args)
            rows = [{"title": "Live", "id": "abc_123-XYZ", "duration": 10, "live_status": "is_live"},
                    {"title": "Invalid", "id": "file:///foo", "duration": 10},
                    {"title": "Long", "id": "abc_123-XYZ", "duration": 999},
                    {"title": "Bad", "id": "abc_123-XYZ", "duration": "bad"}]
            rows.extend({"title": f"Track {n}", "id": f"abc_12{n}-XYZ", "duration": 72,
                         "url": "https://other.invalid"} for n in range(7))
            (folder / "results.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")

        with patch.object(self.studio, "_run", side_effect=fake_yt) as run:
            self.assertFalse(self.studio.perform({"action": "studio_search", "query": "search"})["ok"])
            self.studio.state["enabled"] = True
            for bad in ("", "  ", "x" * 121, "bad\nquery", URL, None):
                self.assertFalse(self.studio.perform({"action": "studio_search", "query": bad})["ok"])
            self.assertEqual(self.studio.status()["results"], [])
            run.assert_not_called()
            self.assertTrue(self.studio.perform({"action": "studio_search", "query": "--cover jazz"})["ok"])
            for _ in range(100):
                if not self.studio.status()["busy"]:
                    break
                time.sleep(0.01)
        run.assert_called_once()
        results = self.studio.status()["results"]
        self.assertEqual(len(results), 5)
        self.assertEqual(results[3], {"title": "Track 3", "url": URL})

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is optional")
    def test_bar_two_render(self):
        with wave.open(str(self.root / "track.wav"), "wb") as audio:
            audio.setparams((2, 2, 44100, 0, "NONE", ""))
            audio.writeframes(bytes(4 * 11025) + b"\xff\x3f" * 2 + bytes(4 * 44100))
        run = self.studio._run

        def installed_ffmpeg(folder, args, *options):
            run(folder, [shutil.which("ffmpeg"), *args[1:]], *options)

        with patch.object(self.studio, "_run", side_effect=installed_ffmpeg):
            for factor in (0.5, 1, 2):
                result = self.studio._render(self.root, 0, [], factor, 120, 0.25)
                self.assertEqual(result["bpm"], factor * 120)
                self.assertEqual(result["sections"], [])
                with wave.open(str(self.studio.output / result["file"]), "rb") as aligned:
                    count_in = round(44100 * 240 / result["bpm"])
                    self.assertEqual(aligned.readframes(count_in), bytes(count_in * 4))
                    self.assertEqual(aligned.readframes(1), b"\xff\x3f" * 2)

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "Optional Studio analysis dependency")
    def test_section_proposals_follow_the_downbeat_and_count_in(self):
        import numpy as np
        from scripts.studio_audio import suggest_sections

        source = str(self.root / "track.wav")
        sample = np.arange(44100 * 2) / 44100

        def write_song(notes):
            with wave.open(source, "wb") as audio:
                audio.setparams((2, 2, 44100, 0, "NONE", ""))
                audio.writeframes(bytes(4 * 11025))
                for hz in notes:
                    tone = np.sin(2 * np.pi * hz * sample) * 16000
                    audio.writeframes(tone.astype("<i2").repeat(2).tobytes())

        write_song([220] * 8 + [880] * 4 + [220] * 4)
        self.assertEqual(suggest_sections(source, 120, 0.25), [
            {"name": "Section A", "time": 4},
            {"name": "Section B", "time": 36},
            {"name": "Section A", "time": 52},
        ])
        write_song([220] * 12)
        self.assertEqual(suggest_sections(source, 120, 0.25), [])
        write_song([220] * 3 + [880] * 3)
        self.assertEqual(suggest_sections(source, 120, 0.25), [])
