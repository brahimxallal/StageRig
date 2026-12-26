"""What the server passes on to the songs, and what it takes from them."""

import math
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import server
import studio
from jobs import JobStore
from studio_device import save_device


class Songs:
    """Stands in for song.Songs and remembers what the server did with it."""

    seq = rev = 0

    def __init__(self):
        self.calls, self.packets, self.working, self.fail = [], [], False, None
        self.live = self
        for name in ("poll", "sync", "reset", "forget", "close"):
            setattr(self, name, lambda name=name: self.did(name))

    def did(self, name):
        self.calls.append(name)
        if self.fail:
            raise self.fail

    def busy(self):
        return self.working

    def receive(self, address, args):
        self.packets.append((address, list(args)))
        if self.fail:
            raise self.fail
        return address == "/stagerig/stat_song"

    def now(self, role="control"):
        return {"seq": self.seq, "active": None, "studio": {"state": "ready", "provider": "CPU"}}


class WiringTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        # The server as it runs beside Live, without its ports, its files and its threads.
        for target in (patch.object(server, "DEMO", False), patch.object(server, "obs"), patch.object(server, "socket"),
                       patch.object(server, "ensure_ableton_osc_installed", return_value={}),
                       patch.object(server.ableton_setup, "live_program", return_value=None),
                       patch.object(server.RigController, "_load_data"), patch.object(server, "Songs"),
                       patch.object(server.time, "monotonic", lambda: self.now),
                       patch.object(server.threading, "Thread")):
            target.start()
            self.addCleanup(target.stop)
        self.rig = rig = server.RigController()
        rig.send_osc, rig._retry_load = Mock(), Mock()
        self.songs = Songs()
        rig.use_songs(self.songs)
        self.tick = 0

    def seconds(self, count):
        for _ in range(count):
            self.now += 1
            self.tick += 1
            self.rig._heartbeat(self.tick)

    def test_the_new_script_arrives_as_soon_as_live_is_closed(self):
        """Somebody who is asked to close Live and open it again may take only a few seconds for that."""
        waiting, done = {"ok": False, "status": "live_running", "path": ""}, {"ok": True, "status": "updated", "path": ""}
        for wait in range(1, 16):  # Whatever the count of the seconds says.
            self.rig.osc_install, self.rig.connected = waiting, True
            self.rig.last_rx_mono = self.now
            with patch.object(server.ableton_setup, "live_running", return_value=True) as live, \
                    patch.object(server, "ensure_ableton_osc_installed", return_value=done) as install:
                self.seconds(wait)
                install.assert_not_called()
                live.return_value = False
                self.seconds(1)
                install.assert_called_once()
                self.assertEqual(self.rig.osc_install, done)
                live.reset_mock()
                self.seconds(3)
                live.assert_not_called()  # Windows is asked for its programs only while something waits.

    def test_a_position_moves_the_clock_and_the_songs_hear_it(self):
        rig = self.rig
        rig._receive("/stagerig/position", [8.5, 96.04, 1])
        self.assertEqual((rig.performance.song_time, rig.tempo, rig.is_playing), (8.5, 96.0, True))
        self.assertIn(("/stagerig/position", [8.5, 96.04, 1]), self.songs.packets)
        snapshot = rig.get_snapshot()
        self.assertEqual((snapshot["song_time"], snapshot["tempo"], snapshot["is_playing"]), (8.5, 96.0, True))
        self.assertNotIn("song", snapshot)  # Songs have their own event. The state stays small.

    def test_a_broken_position_changes_nothing_but_live_is_there(self):
        rig = self.rig
        for args in ([math.nan, 120.0, 1], [1.0, math.inf, 1], ["1", 120.0, 1], [1.0, 120.0], [1.0, 120.0, True], []):
            rig._receive("/stagerig/position", args)
        self.assertEqual((rig.performance.song_time, rig.tempo, rig.is_playing), (0.0, 120.0, False))
        self.assertNotIn("/stagerig/position", [address for address, _ in self.songs.packets])
        self.assertTrue(rig.connected)

    def test_songs_hear_every_packet_and_keep_their_own(self):
        rig = self.rig
        rig._receive("/live/song/get/tempo", [98.0])
        rig._receive("/stagerig/stat_song", [1, "{}"])
        self.assertEqual([address for address, _ in self.songs.packets], ["/live/song/get/tempo", "/stagerig/stat_song"])
        self.assertEqual(rig.tempo, 98.0)

    def test_songs_in_trouble_stop_nothing_else(self):
        rig, self.songs.fail = self.rig, ValueError("cut")
        rig._receive("/live/song/get/tempo", [98.0])
        self.assertEqual(rig.tempo, 98.0)
        rig.performance.poll = Mock(return_value=False)
        self.seconds(1)
        rig.performance.poll.assert_called_once()
        self.assertEqual(server.obs.record_error.call_args_list[-1].args[0], "songs-poll")
        rig.tell_songs("forget")  # Unpairing a phone and Quit go on as well.
        with patch.object(server, "rig", rig), patch.object(server.os, "_exit") as leave:
            server.quit_now()
        leave.assert_called_once_with(0)

    def test_songs_are_asked_with_live_and_tick_once_a_second(self):
        rig = self.rig
        rig._receive("/live/song/get/track_names", ["Keys"])
        self.assertIn("sync", self.songs.calls)
        self.songs.calls.clear()
        self.seconds(3)
        self.assertEqual(self.songs.calls, ["poll"] * 3)

    def test_a_long_recording_may_keep_live_silent_for_a_minute(self):
        rig = self.rig
        rig._receive("/live/test", [])
        self.songs.working = True
        self.seconds(57)
        self.assertTrue(rig.connected)
        self.assertNotIn("reset", self.songs.calls)
        self.seconds(6)
        self.assertFalse(rig.connected)
        self.assertEqual(self.songs.calls.count("reset"), 1)

    def test_without_a_song_at_work_ten_seconds_of_silence_are_a_lost_connection(self):
        rig = self.rig
        rig._receive("/live/test", [])
        self.seconds(12)
        self.assertFalse(rig.connected)
        self.assertEqual(self.songs.calls.count("reset"), 1)

    def test_health_names_the_add_on_and_the_processor(self):
        self.songs.library = Mock(trouble="")
        self.assertEqual(self.rig.health()["songs"], {"addon": "ready", "processor": "CPU", "library": "ok"})

    def test_quit_ends_the_songs_first(self):
        with patch.object(server, "rig", self.rig), patch.object(server.os, "_exit") as leave:
            server.quit_now()
        self.assertEqual(self.songs.calls, ["close"])
        leave.assert_called_once_with(0)


class OwnSongsTests(unittest.TestCase):
    """The songs as the server starts them, in a folder of their own."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.pc = {"windows": 26100, "gpus": []}
        for target in (patch.object(server, "DEMO", False), patch.object(server, "obs"), patch.object(server, "socket"),
                       patch.object(server, "ensure_ableton_osc_installed", return_value={}),
                       patch.object(server.ableton_setup, "live_program", return_value=None),
                       patch.object(server.RigController, "_load_data"), patch.object(server, "jobs", JobStore()),
                       patch.object(server, "hardware", SimpleNamespace(look=lambda: self.pc)),
                       patch.dict(os.environ, LOCALAPPDATA=folder.name, HOME=folder.name, USERPROFILE=folder.name),
                       patch.object(studio, "WINDOWS", True), patch.object(server.threading, "Thread")):
            target.start()
            self.addCleanup(target.stop)
        self.songs = server.RigController().songs
        self.addCleanup(self.songs.close)

    def test_a_song_on_its_way_is_a_job_of_the_server(self):
        """The number in the answer to a tap is one that /api/jobs and /api/health know."""
        self.songs.library.open()
        self.songs.library.setting("online", True)
        number = self.songs.do({"do": "grab", "text": "Alpha"})["job"]
        self.assertEqual([(job["id"], job["title"]) for job in server.jobs.active()], [(number, "Alpha")])

    def test_another_graphics_card_is_tried_again(self):
        self.songs.studio.tools.mkdir(parents=True)
        save_device(self.songs.studio.tools, "cpu", "test", self.songs.studio._parts())
        self.assertTrue(self.songs.studio.processor()["tested"])
        self.pc["gpus"] = [{"name": "Another card", "driver": "1"}]
        self.assertFalse(self.songs.studio.processor()["tested"])


if __name__ == "__main__":
    unittest.main()
