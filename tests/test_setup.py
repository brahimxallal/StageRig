"""AbletonOSC updates in temporary folders. Some checks need real Windows file locks."""

import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ableton_setup
import server

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import mark_exe  # noqa: E402


class UpdateTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.bundle, self.library = root / "bundle", root / "User Library"
        self.dest = self.library / "Remote Scripts" / "AbletonOSC"
        self.backups = self.library / "Third Hand Backups"
        self.write(self.bundle, "new")
        (self.library / "Remote Scripts").mkdir(parents=True)
        info = {"version": "Live 12.4", "configured": True, "directories": [str(self.dest.parent)]}
        self.live = False
        for target in (patch.object(ableton_setup, "discover", return_value=info),
                       patch.object(ableton_setup, "live_running", side_effect=lambda: self.live),
                       patch.object(ableton_setup.time, "sleep")):
            target.start()
            self.addCleanup(target.stop)

    @staticmethod
    def write(folder, text):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "__init__.py").write_text(text)
        (folder / "handler.py").write_text(text)

    def install_old(self):
        """An older script that Third Hand installed, with the log AbletonOSC writes."""
        self.write(self.dest, "old")
        (self.dest / ableton_setup._MARKER).write_text(ableton_setup._fingerprint(self.dest))
        (self.dest / "logs").mkdir()
        (self.dest / "logs" / "abletonosc.log").write_text("started")

    def assert_untouched(self):
        for name in ("__init__.py", "handler.py"):
            self.assertEqual((self.dest / name).read_text(), "old")
        self.assertEqual([p.name for p in self.dest.parent.iterdir()], ["AbletonOSC"])
        self.assertFalse(self.backups.exists() and list(self.backups.iterdir()))

    def test_current_script_is_left_alone_even_while_live_runs(self):
        self.assertEqual(ableton_setup.install(self.bundle)["status"], "installed_offline")
        self.live = True
        for force in (False, True):
            result = ableton_setup.install(self.bundle, force)
            self.assertEqual((result["ok"], result["status"]), (True, "already_installed"))
        self.assertFalse(self.backups.exists())

    def test_update_waits_for_live_then_finishes(self):
        self.install_old()
        self.live = True
        result = ableton_setup.install(self.bundle)
        self.assertEqual((result["ok"], result["status"]), (False, "live_running"))
        self.assertIn("Close Ableton Live", result["error"])
        self.assertNotIn("WinError", str(result))
        self.assert_untouched()
        self.live = False
        result = ableton_setup.install(self.bundle)
        self.assertEqual((result["ok"], result["status"]), (True, "updated"))
        self.assertEqual((self.dest / "handler.py").read_text(), "new")
        self.assertEqual((Path(result["backup"]) / "logs" / "abletonosc.log").read_text(), "started")

    def test_brief_locks_and_read_only_files(self):
        self.install_old()
        os.chmod(self.dest / "handler.py", stat.S_IREAD)
        rename, failures = Path.rename, [PermissionError(13, "busy")] * 3

        def flaky(path, target):
            if failures:
                raise failures.pop()
            return rename(path, target)

        with patch.object(Path, "rename", flaky):
            result = ableton_setup.install(self.bundle)
        self.assertEqual(result["status"], "updated")
        os.chmod(Path(result["backup"]) / "handler.py", stat.S_IREAD | stat.S_IWRITE)

    def test_lasting_lock_changes_nothing_and_explains(self):
        self.install_old()
        with patch.object(Path, "rename", side_effect=PermissionError(13, "Accès refusé")):
            result = ableton_setup.install(self.bundle)
        self.assertEqual((result["ok"], result["status"]), (False, "blocked"))
        self.assertIn("Controlled folder access", result["error"])
        self.assertNotIn("Accès", result["error"])
        self.assert_untouched()

    def test_failed_second_step_restores_the_old_script(self):
        self.install_old()
        rename = Path.rename

        def fail_new(path, target):
            if path.parent.name.startswith(".stagerig-"):
                raise PermissionError(13, "busy")
            return rename(path, target)

        with patch.object(Path, "rename", fail_new):
            self.assertEqual(ableton_setup.install(self.bundle)["status"], "blocked")
        self.assert_untouched()

    def test_repair_requested_while_live_runs_is_remembered(self):
        self.write(self.dest, "custom")
        with patch.object(server, "BUNDLED_OSC_DIR", str(self.bundle)), patch.object(server, "_repair_waiting", False):
            self.assertEqual(server.ensure_ableton_osc_installed()["status"], "custom_script")
            self.live = True
            self.assertEqual(server.ensure_ableton_osc_installed(force=True)["status"], "live_running")
            self.live = False
            self.assertEqual(server.ensure_ableton_osc_installed()["status"], "updated")
            self.assertFalse(server._repair_waiting)

    @unittest.skipUnless(sys.platform == "win32", "needs Windows file locking")
    def test_open_log_blocks_the_move_without_damage(self):
        self.install_old()
        with open(self.dest / "logs" / "abletonosc.log", "a"):
            self.assertEqual(ableton_setup.install(self.bundle)["status"], "blocked")
            self.assert_untouched()
        self.assertEqual(ableton_setup.install(self.bundle)["status"], "updated")


class MarkExeTests(unittest.TestCase):
    def test_sets_the_flag_and_keeps_the_checksum_right(self):
        program = bytearray(512)
        program[:2], program[128:132] = b"MZ", b"PE\0\0"
        struct.pack_into("<I", program, 60, 128)
        struct.pack_into("<H", program, 128 + 22, 0x0022)
        program += b"appended archive"
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ThirdHand.exe"
            path.write_bytes(program)
            mark_exe.mark(path)
            once = path.read_bytes()
            mark_exe.mark(path)
            self.assertEqual(path.read_bytes(), once)
            self.assertEqual(struct.unpack_from("<H", once, 150)[0], 0x0422)
            # Windows' own rule: add 16-bit words with carry, leave out the field, add the length.
            total = 0
            for i in range(0, len(once), 2):
                if not 216 <= i < 220:
                    total += int.from_bytes(once[i:i + 2], "little")
                    total = (total & 0xFFFF) + (total >> 16)
            self.assertEqual(struct.unpack_from("<I", once, 216)[0], total + len(once))
            path.write_bytes(b"plain text")
            with self.assertRaises(SystemExit):
                mark_exe.mark(path)


class UninstallTests(unittest.TestCase):
    def test_uninstall_takes_downloads_and_keys_and_keeps_the_players_work(self):
        script = (Path(__file__).resolve().parents[1] / "scripts" / "ThirdHand.iss").read_text(encoding="utf-8")
        section = script.split("[UninstallDelete]")[1].split("\n[")[0]
        removed = [line.split('"')[1] for line in section.splitlines() if line.startswith("Type: filesandordirs")]
        self.assertEqual(sorted(removed), [r"{app}\runtime", r"{localappdata}\StageRig\cache", r"{localappdata}\StageRig\runtime"])


@unittest.skipUnless(sys.platform == "win32", "lists Windows processes")
class ProcessTests(unittest.TestCase):
    def test_finds_live_by_its_program_name(self):
        self.assertFalse(ableton_setup.live_running())
        with tempfile.TemporaryDirectory() as folder:
            exe = Path(folder) / "Ableton Live 12 Suite.exe"
            shutil.copyfile(Path(os.environ["SystemRoot"]) / "System32" / "PING.EXE", exe)
            with subprocess.Popen([exe, "-n", "30", "127.0.0.1"], stdout=subprocess.DEVNULL) as proc:
                try:
                    self.assertTrue(ableton_setup.live_running())
                finally:
                    proc.kill()


if __name__ == "__main__":
    unittest.main()
