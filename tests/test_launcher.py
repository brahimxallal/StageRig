import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import osc_bundle
import stagerig_app as app


class LauncherTests(unittest.TestCase):
    @patch("stagerig_app.http.client.HTTPConnection")
    def test_reuse_only_same_app_version_and_mode(self, connection):
        response = connection.return_value.getresponse.return_value
        response.status = 200
        health = {"app": "StageRig", "version": app.server.VERSION, "release": app.server.RELEASE, "demo": False}
        response.read.return_value = json.dumps(health).encode()
        self.assertTrue(app.matching_server(8765, False))
        with self.assertRaisesRegex(RuntimeError, "mode"):
            app.matching_server(8765, True)
        for other in (dict(health, release="2.0.0 beta 2"), {}, None):
            response.read.return_value = json.dumps(other).encode()
            with self.assertRaises(RuntimeError):
                app.matching_server(8765, False)

        old = {"osc_install": {}, "osc_connected": False, "frozen_exe": True, "sse_clients": 0}
        response.read.return_value = json.dumps(old).encode()
        with self.assertRaisesRegex(RuntimeError, "Quit server"):
            app.matching_server(8765, False)
        connection.return_value.connect.side_effect = ConnectionRefusedError()
        self.assertFalse(app.matching_server(8765, False))

    def test_demo_skips_firewall_and_uses_separate_port(self):
        with (
            patch("sys.argv", ["StageRig.exe", "--demo", "--background"]),
            patch.object(app, "matching_server", return_value=False),
            patch.object(app.server, "DEMO", False),
            patch.object(app.server, "run_server") as run,
            patch.object(app.server, "check_firewall_ok") as firewall,
        ):
            app.main()
            self.assertTrue(app.server.DEMO)
            run.assert_called_once_with(8766)
            firewall.assert_not_called()


class BundleTests(unittest.TestCase):
    @patch("osc_bundle.urllib.request.urlopen")
    def test_rejects_corrupt_download_before_writing(self, fetch):
        fetch.return_value = io.BytesIO(b"corrupt archive")
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "AbletonOSC"
            with self.assertRaisesRegex(ValueError, "verification"):
                osc_bundle.prepare_bundle(dest)
            self.assertFalse(dest.exists())

    @patch("osc_bundle.urllib.request.urlopen")
    def test_bridge_and_upstream_license_are_packaged(self, fetch):
        data = io.BytesIO()
        prefix = f"AbletonOSC-{osc_bundle.COMMIT}/"
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr(prefix + "__init__.py", "def create_instance(c_instance):\n    return Manager(c_instance)\n")
            archive.writestr(prefix + "LICENSE.md", "test license")
        fetch.return_value = io.BytesIO(data.getvalue())
        sha = hashlib.sha256(data.getvalue()).hexdigest()
        with tempfile.TemporaryDirectory() as tmp, patch.object(osc_bundle, "ARCHIVE_SHA256", sha):
            dest = Path(tmp) / "AbletonOSC"
            osc_bundle.prepare_bundle(dest)
            self.assertIn("attach(manager)", (dest / "__init__.py").read_text())
            for part in osc_bundle.PARTS:
                self.assertTrue((dest / part).is_file(), part)
            self.assertTrue((dest / "LICENSE.md").is_file())
