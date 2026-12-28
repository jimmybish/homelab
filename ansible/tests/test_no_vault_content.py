"""Secrets belong in OpenBAO: fail if Ansible Vault content returns to this public repo."""
from pathlib import Path
import subprocess
import unittest


class NoVaultContentTests(unittest.TestCase):
    def test_no_tracked_file_contains_ansible_vault_data(self):
        result = subprocess.run(
            ["git", "grep", "-lE", r"^[[:space:]]*\$ANSIBLE_VAULT;|:[[:space:]]*!vault[[:space:]]*[|>]"],
            cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 1, f"Move these secrets to OpenBAO:\n{result.stdout}{result.stderr}")


if __name__ == "__main__":
    unittest.main()
