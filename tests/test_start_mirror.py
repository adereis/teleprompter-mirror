"""The launcher sets up only the ADB tunnel, and never claims a tunnel it lacks.

The tablet's video goes over the network, so `start-mirror.sh` has one job
before starting the server: `adb reverse` for the configured port. These tests
run it against fake commands on PATH and check what it called.
"""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from loader import ROOT


class LauncherTest(unittest.TestCase):
    def run_launcher(self, devices="fixture-device\tdevice", reverse_status=0):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("bin", "lib", "tools"):
                (root / name).mkdir()
            shutil.copyfile(ROOT / "bin/start-mirror.sh", root / "bin/start-mirror.sh")
            shutil.copyfile(ROOT / "lib/config.sh", root / "lib/config.sh")
            commands = {
                "adb": f'''case "$1" in
  devices) printf 'List of devices attached\\n%s\\n' "{devices}" ;;
  reverse) exit {reverse_status} ;;
esac
''',
                # Present so a regression that calls them is recorded, not run.
                "nmcli": "exit 0\n",
                "firewall-cmd": "exit 0\n",
                "sudo": "exit 0\n",
            }
            for name, source in commands.items():
                tool = root / "tools" / name
                tool.write_text('#!/bin/bash\nprintf "%s %s\\n" "${0##*/}" "$*" >> "$TEST_CALLS"\n'
                                + source)
                tool.chmod(0o755)
            calls = root / "calls.log"
            calls.touch()
            result = subprocess.run(
                ["bash", str(root / "bin/start-mirror.sh"), "reconnect"],
                env={**os.environ, "PATH": f"{root / 'tools'}:{os.environ['PATH']}",
                     "XDG_CONFIG_HOME": str(root), "TEST_CALLS": str(calls),
                     "TELEPROMPTER_PORT": "9000"},
                capture_output=True, text=True, check=False,
            )
            return result, calls.read_text()

    def test_reverses_the_configured_port(self):
        result, calls = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("adb reverse tcp:9000 tcp:9000", calls)
        self.assertIn("Tunnel restored", result.stdout)

    def test_leaves_routing_and_firewall_alone(self):
        # Those changes existed only for USB tethering, which carried no video.
        _, calls = self.run_launcher()
        for tool in ("nmcli", "firewall-cmd", "sudo"):
            self.assertNotIn(tool, calls)

    def test_no_device_fails_without_reversing(self):
        result, calls = self.run_launcher(devices="")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("adb reverse", calls)
        self.assertNotIn("Tunnel restored", result.stdout)

    def test_unauthorized_tablet_is_not_a_device(self):
        # A tablet still showing the "Allow USB debugging?" prompt.
        result, calls = self.run_launcher(devices="fixture-device\tunauthorized")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("adb reverse", calls)

    def test_failed_reverse_is_not_reported_as_restored(self):
        result, _ = self.run_launcher(reverse_status=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Tunnel restored", result.stdout)


if __name__ == "__main__":
    unittest.main()
