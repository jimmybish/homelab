"""The Immich retry must act only on a recorded NAS mount failure, never undo a deliberate stop."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "roles/immich/files/immich-external-retry.sh"
MOUNT_ERROR = "error while mounting volume '/v/_data': failed to mount local volume: no route to host"
FAKE_DOCKER = """#!/bin/bash
if [ "$1" = inspect ]; then
  [ -n "${STATE+x}" ] || exit 1
  echo "$STATE"
else
  echo "$*" >> "$CALLS"
  exit "$START_RC"
fi
"""


class ImmichRetryTests(unittest.TestCase):
    def run_script(self, state, start_rc=0):
        with tempfile.TemporaryDirectory() as tmp:
            docker, calls = Path(tmp, "docker"), Path(tmp, "calls")
            docker.write_text(FAKE_DOCKER)
            docker.chmod(0o755)
            calls.touch()
            env = {"PATH": f"{tmp}:{os.environ['PATH']}", "CALLS": str(calls), "START_RC": str(start_rc)}
            if state is not None:
                env["STATE"] = state
            result = subprocess.run(["bash", SCRIPT], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            return calls.read_text().splitlines()

    def test_leaves_other_states_alone(self):
        states = {
            "running": "true ",
            "deliberately stopped": "false ",
            "removed by compose down": None,
            "unrelated start failure": "false port is already allocated",
        }
        for name, state in states.items():
            with self.subTest(name):
                self.assertEqual(self.run_script(state), [])

    def test_starts_only_the_server_after_a_mount_failure(self):
        for start_rc in (0, 1):
            with self.subTest(start_rc=start_rc):
                self.assertEqual(self.run_script(f"false {MOUNT_ERROR}", start_rc), ["start immich_server"])


if __name__ == "__main__":
    unittest.main()
