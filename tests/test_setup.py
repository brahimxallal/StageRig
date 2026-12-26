"""AbletonOSC updates in temporary folders. Some checks need real Windows file locks."""

import hashlib
import io
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import ableton_setup
import osc_bundle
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
        self.info = info = {"version": "Live 12.4", "configured": True, "directories": [str(self.dest.parent)], "others": []}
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

    def test_the_copy_of_version_1_counts_as_ours(self):
        """It has no mark yet."""
        self.write(self.dest, "old")
        with patch.object(ableton_setup, "_V1_FINGERPRINT", ableton_setup._fingerprint(self.dest)):
            self.assertEqual(ableton_setup.install(self.bundle)["status"], "updated")

    @unittest.skipIf(sys.platform == "win32", "needs the right to make links")
    def test_a_script_that_is_linked_from_elsewhere_stays(self):
        self.write(self.library / "Own", "old")
        self.dest.symlink_to(self.library / "Own", target_is_directory=True)
        for force in (False, True):
            self.assertEqual(ableton_setup.install(self.bundle, force)["status"], "linked_script")
        self.assertEqual((self.library / "Own" / "handler.py").read_text(), "old")

    def test_half_a_copy_never_takes_the_place_of_a_whole_one(self):
        self.install_old()
        copy = shutil.copytree

        def half(source, target, **more):
            copy(source, target, **more)
            (target / "handler.py").write_text("n")
        with patch.object(shutil, "copytree", half):
            self.assertEqual(ableton_setup.install(self.bundle)["status"], "bundle_invalid")
        self.assert_untouched()

    def test_the_answer_says_which_script_belongs_to_this_app(self):
        """The script in Live reads the same mark, so both know whether Live still runs an older one."""
        self.install_old()
        new = ableton_setup._fingerprint(self.bundle)
        self.live = True
        self.assertEqual(ableton_setup.install(self.bundle)["fingerprint"], new)
        self.live = False
        for status in ("updated", "already_installed"):
            result = ableton_setup.install(self.bundle)
            self.assertEqual((result["status"], result["fingerprint"]), (status, new))
        self.assertEqual((self.dest / ableton_setup._MARKER).read_text(), new)

    def test_every_live_gets_the_script(self):
        """Live 11 and Live 13 on one PC can have a User Library each."""
        old, own, gone = [self.library.with_name(name) for name in ("Old Library", "Own Library", "On a drive")]
        for library in (old, own):
            self.write(library / "Remote Scripts" / "AbletonOSC", "old")
        (old / "Remote Scripts" / "AbletonOSC" / ableton_setup._MARKER).write_text(
            ableton_setup._fingerprint(old / "Remote Scripts" / "AbletonOSC"))
        self.info["others"] = [str(library / "Remote Scripts") for library in (old, own, gone)]

        def script(library):
            return (library / "Remote Scripts" / "AbletonOSC" / "handler.py").read_text()
        self.live = True
        result = ableton_setup.install(self.bundle)  # The script is new here. Only the older one has to wait.
        self.assertEqual((result["status"], result["others"]), ("installed_offline", ["live_running", "custom_script", "library_offline"]))
        self.assertEqual((script(self.library), script(old), script(own)), ("new", "old", "old"))
        self.live = False
        for force in (False, True):  # What the player allows is meant for the Live that he uses.
            result = ableton_setup.install(self.bundle, force)
            self.assertEqual((result["status"], result["others"][1:]), ("already_installed", ["custom_script", "library_offline"]))
            self.assertEqual((script(self.library), script(old), script(own)), ("new", "new", "old"))
        self.assertFalse(gone.exists())

    def test_a_full_disk_is_said(self):
        with patch.object(shutil, "copytree", side_effect=OSError(28, "No space left on device")):
            result = ableton_setup.install(self.bundle)
        self.assertEqual((result["ok"], result["status"]), (False, "io_error"))
        self.assertIn("Check free disk space", result["error"])

    def test_trouble_with_another_live_is_no_trouble_here(self):
        self.info["others"] = [str(self.library.with_name("Other") / "Remote Scripts")]
        self.library.with_name("Other").mkdir()
        copy = shutil.copytree

        def full(source, target, **more):
            if "Other" in str(target):
                raise OSError(28, "No space left on device")
            return copy(source, target, **more)
        with patch.object(shutil, "copytree", full):
            result = ableton_setup.install(self.bundle)
        self.assertEqual((result["status"], result["others"]), ("installed_offline", ["io_error"]))


class FindTests(unittest.TestCase):
    """Where Live keeps its User Library. The files look like those of Live 11 and 12."""

    CONFIG = """<?xml version="1.0" encoding="UTF-8"?>
<Ableton MajorVersion="5" MinorVersion="12.0_12402" Creator="Ableton Live 12.4.5">
\t<ContentLibrary>
\t\t<UserLibrary>
\t\t\t<LibraryProject Id="0">
\t\t\t\t<ProjectLocation />
\t\t\t\t<ProjectName Value="{name}" />
\t\t\t\t<ProjectPath Value="{path}" />
\t\t\t</LibraryProject>
\t\t</UserLibrary>
\t\t<SpliceDownloadFolderModeMember Value="UserLibrary" />
\t</ContentLibrary>
</Ableton>"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.time = 1_700_000_000
        self.live_program = patch.object(ableton_setup, "live_program", return_value=None)
        for target in (patch.object(Path, "home", return_value=self.home), self.live_program,
                       patch.object(ableton_setup, "_documents", return_value=self.home / "Documents"),
                       patch.dict(os.environ, APPDATA=str(self.home / "AppData"))):
            target.start()
            self.addCleanup(target.stop)
        os.environ.pop("OneDrive", None)

    def live(self, version, parent, name="User Library", there=True):
        """A Live that was started once and closed last of all so far."""
        base = self.home / "Library" / "Preferences" if sys.platform == "darwin" else self.home / "AppData"
        config = base / "Ableton" / version / "Preferences" / "Library.cfg"
        config.parent.mkdir(parents=True)
        config.write_text(self.CONFIG.format(name=name, path=self.home / parent), encoding="utf-8")
        self.time += 60
        os.utime(config, (self.time, self.time))
        if there:
            (self.home / parent / name).mkdir(parents=True, exist_ok=True)
        return config

    def scripts(self, *place):
        return str(self.home.joinpath(*place, "Remote Scripts"))

    def test_the_usual_place_without_any_live(self):
        found = ableton_setup.discover()
        self.assertEqual((found["configured"], found["version"], found["others"]), (False, "", []))
        usual = "Music" if sys.platform == "darwin" else "Documents"
        self.assertIn(self.scripts(usual, "Ableton", "User Library"), found["directories"])

    def test_live_11_12_and_13_share_one_library(self):
        for version in ("Live 11.3.43", "Live 12.3.1", "Live 13.0b7"):
            self.live(version, "Documents/Ableton")
        found = ableton_setup.discover()
        self.assertEqual((found["configured"], found["version"], found["others"]), (True, "Live 13.0b7", []))
        self.assertEqual(found["directories"][0], self.scripts("Documents", "Ableton", "User Library"))

    def test_a_library_that_was_moved(self):
        self.live("Live 12.4.5", "Studio &amp; Co", "Meine Bibliothek ü", there=False)
        found = ableton_setup.discover()
        self.assertEqual(found["directories"][0], self.scripts("Studio & Co", "Meine Bibliothek ü"))

    def test_the_live_that_was_used_last_comes_first(self):
        self.live("Live 12.3.1", "New")
        self.live("Live 11.3.43", "Old")
        self.live("Live 10.1.43", "Older", there=False)
        os.utime(self.home / "New", None)
        found = ableton_setup.discover()
        self.assertEqual(found["version"], "Live 10.1.43")
        self.assertEqual(found["directories"][0], self.scripts("Older", "User Library"))
        self.assertEqual(found["others"], [self.scripts("Old", "User Library"), self.scripts("New", "User Library")])

    def test_the_newest_program_is_the_one_to_open(self):
        def newest(*names):
            for name in names:
                exe = self.home / "Ableton" / name.replace("Ableton ", "") / "Program" / (name + ".exe")
                exe.parent.mkdir(parents=True)
                exe.touch()
            return ableton_setup.live_program().stem
        self.live_program.stop()
        with patch.object(sys, "platform", "win32"), patch.dict(os.environ, PROGRAMDATA=str(self.home), ProgramFiles=""):
            self.assertIsNone(ableton_setup.live_program())
            self.assertEqual(newest("Ableton Live 13 Beta"), "Ableton Live 13 Beta")
            self.assertEqual(newest("Ableton Live 9 Lite", "Ableton Live 11 Trial"), "Ableton Live 11 Trial")
            self.assertEqual(newest("Ableton Live 12 Suite", "Ableton Live 12 Suite Beta", "Ableton Live 12 Helper"), "Ableton Live 12 Suite")

    def test_files_that_say_nothing_useful(self):
        for number, text in enumerate(("", "<Ableton", "<Ableton><UserLibrary/></Ableton>",
                                       self.CONFIG.format(name="User Library", path=""),
                                       self.CONFIG.replace('<ProjectPath Value="{path}" />', "").format(name="User Library"),
                                       self.CONFIG.replace('<ProjectName Value="{name}" />', "").format(path=self.home / "Studio"),
                                       self.CONFIG.format(name="User Library", path="Ableton"),
                                       self.CONFIG.format(name="", path=self.home / "Studio"),
                                       self.CONFIG.format(name="../..", path=self.home / "Studio"))):
            self.live(f"Live 12.0.{number}", "Studio").write_text(text, encoding="utf-8")
        found = ableton_setup.discover()
        self.assertEqual((found["configured"], found["others"]), (False, []))


class BundleTests(unittest.TestCase):
    """What Third Hand changes in the AbletonOSC that it brings along."""

    def build(self, **files):
        """A stand-in for the archive, with the lines that are changed in it."""
        parts = {"__init__.py": "def create_instance(c_instance):\n    return Manager(c_instance)\n",
                 "abletonosc/osc_server.py": "class OSCServer:\n    def __init__(self, local_addr=('0.0.0.0', OSC_LISTEN_PORT)):\n        pass\n",
                 "manager.py": 'class Manager:\n    def __init__(self):\n        self.log_level = "info"\n', **files}
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            for name, text in parts.items():
                archive.writestr(f"AbletonOSC-{osc_bundle.COMMIT}/{name}", text)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        with patch.object(osc_bundle, "ARCHIVE_SHA256", hashlib.sha256(data.getvalue()).hexdigest()), \
                patch.object(osc_bundle.urllib.request, "urlopen", return_value=io.BytesIO(data.getvalue())):
            osc_bundle.prepare_bundle(Path(folder.name) / "AbletonOSC")
        return Path(folder.name) / "AbletonOSC"

    def test_it_listens_only_on_this_pc_and_writes_no_line_for_every_message(self):
        bundle = self.build()
        self.assertIn("('127.0.0.1', OSC_LISTEN_PORT)", (bundle / "abletonosc" / "osc_server.py").read_text(encoding="utf-8"))
        self.assertIn('self.log_level = "warning"', (bundle / "manager.py").read_text(encoding="utf-8"))
        self.assertIn("attach(manager)", (bundle / "__init__.py").read_text(encoding="utf-8"))
        self.assertTrue(all((bundle / part).is_file() for part in osc_bundle.PARTS))

    def test_an_abletonosc_that_looks_different_is_refused(self):
        for name in ("abletonosc/osc_server.py", "manager.py", "__init__.py"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "Unexpected AbletonOSC"):
                self.build(**{name: "# Something else\n"})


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
