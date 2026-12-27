"""Run real Ansible commands against a mock OpenBAO server."""
import http.server
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest


ANSIBLE = Path(__file__).resolve().parents[1]
PLUGIN = ANSIBLE / "vars_plugins/openbao.py"
SECRET_ID = "do-not-print-this-secret-id"
PLAY = """
- hosts: all
  gather_facts: false
  tasks:
    - ansible.builtin.assert:
        that: [url == 'https://app.lan.test', shared == 'from group_vars']
    - ansible.builtin.copy:
        content: "{{ braces }}"
        dest: "{{ playbook_dir }}/out-{{ inventory_hostname }}"
- hosts: localhost
  gather_facts: false
  tasks:
    - ansible.builtin.assert:
        that: domain == 'lan.test'
"""

ROTATE_PLAY = """
- hosts: h0
  gather_facts: false
  tasks:
    - ansible.builtin.include_tasks: openbao_patch_secret.yaml
      vars:
        _openbao_patch_secret: grafana_tokens
        _openbao_patch_key: grafana_api_token
        _openbao_patch_value: new-token
    - ansible.builtin.assert:
        that: grafana_api_token == 'new-token'
- hosts: h1:localhost
  gather_facts: false
  tasks:
    - ansible.builtin.assert:
        that: [grafana_api_token == 'new-token', grafana_thinking_api_token == 'unchanged']
"""


class OpenBaoVarsPluginTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="openbao-vars-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.requests = []
        self.sealed = False
        self.store_writes = True
        self.secrets = {
            "app": {"braces": "a {{ 1 + 1 }} b\n", "shared": "from OpenBAO"},
            "network": {"domain": "lan.test"},
        }
        test = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def reply(self, code, body=None):
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                if body is not None:
                    self.wfile.write(json.dumps(body).encode())

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                test.requests.append(self.path)
                if test.sealed:
                    self.reply(503, {"errors": ["Vault is sealed"]})
                elif self.path.endswith("/login"):
                    accepted = data == {"role_id": "role", "secret_id": SECRET_ID}
                    self.reply(200 if accepted else 400, {"auth": {"client_token": "token"}})
                else:
                    self.reply(204)

            def do_PATCH(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                test.requests.append(self.path)
                if test.store_writes:
                    test.secrets[self.path.rsplit("/", 1)[1]].update(data["data"])
                self.reply(200, {})

            def do_GET(self):
                test.requests.append(self.path)
                name = self.path.rsplit("/", 1)[1]
                if self.headers["X-Vault-Token"] != "token":
                    self.reply(403, {})
                elif self.path == "/v1/kv/metadata/ansible/?list=true":
                    self.reply(200, {"data": {"keys": [*test.secrets, "folder/"]}})
                else:
                    self.reply(200, {"data": {"data": test.secrets[name]}})

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

        self.config = {
            "address": f"http://127.0.0.1:{self.server.server_port}", "ca_path": "",
            "mount": "kv", "path": "ansible", "role_id": "role", "secret_id": SECRET_ID,
        }
        (self.root / "vars_plugins").mkdir()
        shutil.copy(PLUGIN, self.root / "vars_plugins")
        (self.root / "group_vars").mkdir()
        (self.root / "group_vars/all.yaml").write_text(
            'shared: from group_vars\nurl: "https://app.{{ domain }}"\n'
        )
        (self.root / "inventory.yaml").write_text(json.dumps(
            {"all": {"hosts": {f"h{i}": {"ansible_connection": "local"} for i in range(6)}}}
        ))
        (self.root / "play.yaml").write_text(PLAY)

    def run_ansible(self, command, *arguments, **environment):
        (self.root / "bao.json").write_text(json.dumps(self.config))
        self.requests.clear()
        result = subprocess.run(
            [command, "-i", "inventory.yaml", *arguments], cwd=self.root, text=True,
            capture_output=True, timeout=120, env={
                **os.environ, "ANSIBLE_HOME": str(self.root / "home"),
                "ANSIBLE_LOCAL_TEMP": str(self.root / "tmp"), "ANSIBLE_REMOTE_TEMP": str(self.root / "tmp"),
                "ANSIBLE_NOCOLOR": "1", "HOMELAB_BAO_CONFIG": str(self.root / "bao.json"), **environment,
            },
        )
        output = " ".join((result.stdout + result.stderr).split())
        self.assertNotIn(SECRET_ID, output)
        # A plugin that fails to import only warns, then every secret is undefined.
        self.assertNotIn("Skipping plugin", output)
        return result.returncode, output

    def test_loads_once_for_all_hosts_and_never_templates_values(self):
        code, output = self.run_ansible("ansible-playbook", "play.yaml")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.requests.count("/v1/auth/approle/login"), 1)
        self.assertEqual(self.requests[-1], "/v1/auth/token/revoke-self")
        for index in range(6):
            self.assertEqual((self.root / f"out-h{index}").read_text(), "a {{ 1 + 1 }} b\n")

    def test_inventory_output_hides_values(self):
        code, output = self.run_ansible("ansible-inventory", "--host", "h0", "--playbook-dir", ".")
        self.assertEqual(code, 0, output)
        self.assertIn('"domain": "<from OpenBAO>"', output)
        self.assertNotIn("lan.test", output)

    def test_unusable_server_stops_the_run_with_the_reason(self):
        self.sealed = True
        code, output = self.run_ansible("ansible-playbook", "play.yaml")
        self.assertNotEqual(code, 0)
        self.assertIn("it is sealed", output)
        self.config["address"] = "http://127.0.0.1:1"
        code, output = self.run_ansible("ansible-playbook", "play.yaml")
        self.assertNotEqual(code, 0)
        self.assertIn("cannot reach", output)

    def test_missing_credentials_stop_the_run(self):
        code, output = self.run_ansible("ansible-playbook", "play.yaml", HOMELAB_BAO_CONFIG="/nonexistent")
        self.assertNotEqual(code, 0)
        self.assertIn("cannot read credentials", output)

    def test_duplicate_names_are_refused(self):
        self.secrets["network"]["shared"] = "again"
        code, output = self.run_ansible("ansible-playbook", "play.yaml")
        self.assertNotEqual(code, 0)
        self.assertIn("'shared' is defined in both app and network", output)

    def test_agent_writable_record_cannot_inject_other_variables(self):
        self.secrets["grafana_tokens"] = {
            "grafana_api_token": "token-value", "ansible_ssh_common_args": "-o ProxyCommand=evil", "domain": "evil.test",
        }
        code, output = self.run_ansible("ansible-inventory", "--host", "h0", "--playbook-dir", ".")
        self.assertEqual(code, 0, output)
        self.assertIn("grafana_api_token", output)
        self.assertNotIn('"ansible_ssh_common_args"', output)
        self.assertIn("ignoring unexpected key 'ansible_ssh_common_args'", output)
        code, output = self.run_ansible("ansible-playbook", "play.yaml")
        self.assertEqual(code, 0, output)

    def test_rotated_token_reaches_every_host_in_the_same_run(self):
        self.secrets["grafana_tokens"] = {"grafana_api_token": "old-token", "grafana_thinking_api_token": "unchanged"}
        shutil.copy(ANSIBLE / "tasks/openbao_patch_secret.yaml", self.root)
        (self.root / "rotate.yaml").write_text(ROTATE_PLAY)
        self.config["ca_path"] = "/etc/ssl/certs/ca-certificates.crt"
        code, output = self.run_ansible("ansible-playbook", "rotate.yaml")
        self.assertEqual(code, 0, output)
        self.assertNotIn("new-token", output)

        self.secrets["grafana_tokens"]["grafana_api_token"] = "old-token"
        self.store_writes = False
        code, output = self.run_ansible("ansible-playbook", "rotate.yaml")
        self.assertNotEqual(code, 0)
        self.assertIn("could not be stored", output)

    def test_syntax_check_and_off_switch_need_no_server(self):
        self.assertEqual(self.run_ansible("ansible-playbook", "play.yaml", "--syntax-check")[0], 0)
        self.assertEqual(self.requests, [])
        self.run_ansible("ansible-playbook", "play.yaml", HOMELAB_BAO="off")
        self.assertEqual(self.requests, [])


if __name__ == "__main__":
    unittest.main()
