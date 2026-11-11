"""The tunnel script's outcome reporting, run against fake adb and logger.

`system/adb-reverse.sh` is what udev runs on every tablet plug-in. Its log
lines are the only record of whether the tunnel exists, and a hook that once
logged success unconditionally hid a missing tunnel for a whole login. These
tests pin the reporting: the tunnel is verified before it is claimed, and the
brightness step, which follows it, reports its own failure without failing
the unit.
"""

import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest

from loader import ROOT


class AdbReverseTest(unittest.TestCase):
    def setUp(self):
        # Stands in for the adb server; the script only checks that the port
        # accepts a connection before it runs any adb client.
        self.server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(self.server.close)

    def run_script(self, listed=True, shell_status=0, server=True):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tools = root / "tools"
            tools.mkdir()
            commands = {
                "adb": f'''printf 'adb %s\\n' "$*" >> "$TEST_CALLS"
case "$1 ${{2:-}}" in
  "devices "*) printf 'List of devices attached\\nfixture\\tdevice\\n' ;;
  "reverse --list") {"echo 'UsbFfs tcp:9000 tcp:9000'" if listed else "true"} ;;
  "reverse "*) ;;
  "shell "*) exit {shell_status} ;;
esac
''',
                "logger": 'printf "%s\\n" "${@: -1}" >> "$TEST_LOG"\n',
            }
            for name, source in commands.items():
                (tools / name).write_text("#!/bin/bash\n" + source)
                (tools / name).chmod(0o755)
            calls, log = root / "calls", root / "log"
            calls.touch()
            log.touch()
            port = self.server.getsockname()[1] if server else self.unused_port()
            result = subprocess.run(
                ["bash", str(ROOT / "system/adb-reverse.sh")],
                env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}",
                     "TEST_CALLS": str(calls), "TEST_LOG": str(log),
                     "TELEPROMPTER_PORT": "9000",
                     "ANDROID_ADB_SERVER_PORT": str(port)},
                capture_output=True, text=True, check=False, timeout=30,
            )
            return result, calls.read_text(), log.read_text()

    @staticmethod
    def unused_port():
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            return probe.getsockname()[1]

    def test_verified_tunnel_then_brightness(self):
        result, calls, log = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("adb reverse tcp:9000 tcp:9000", calls)
        self.assertIn("ADB reverse ready", log)
        self.assertIn("screen_brightness 255", calls)
        self.assertIn("Tablet brightness set to max", log)

    def test_brightness_failure_is_reported_but_not_fatal(self):
        result, _, log = self.run_script(shell_status=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ADB reverse ready", log)
        self.assertIn("Could not set tablet brightness", log)
        self.assertNotIn("brightness set to max", log)

    def test_unlisted_binding_fails_and_skips_brightness(self):
        result, calls, log = self.run_script(listed=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("reported success but is not listed", log)
        self.assertNotIn("ADB reverse ready", log)
        self.assertNotIn("shell", calls)

    def test_no_server_means_no_adb_client_at_all(self):
        # Any adb client would daemonize a server in the unit's cgroup.
        result, calls, log = self.run_script(server=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, "")
        self.assertIn("No adb server", log)


if __name__ == "__main__":
    unittest.main()
