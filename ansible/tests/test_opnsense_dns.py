"""Run the shared DNS tasks against a mock OPNsense Unbound API."""
import base64
import http.server
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest


TASKS = Path(__file__).resolve().parents[1] / "tasks"
SECRET = "do-not-print-this-secret"
PLAY = """
- hosts: app-1
  gather_facts: false
  vars:
    _dns_configure: true
    ansible_default_ipv4: {address: 192.0.2.10}
  tasks:
    - ansible.builtin.include_tasks: %(tasks)s/opnsense_dns_ensure_host_override.yaml
      when: ensure | default(true) | bool
    - ansible.builtin.include_tasks: %(tasks)s/opnsense_dns_create_alias.yaml
      vars:
        _dns_alias_host: "{{ item }}"
        _dns_alias_descr: "{{ item }} service"
        _dns_is_proxied: "{{ proxied | default(true) }}"
      loop: [web, api]
"""


class OpnsenseDnsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="opnsense-dns-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.hosts = {"p": self.row("proxy", server="192.0.2.1"), "a": self.row("app-1", server="192.0.2.10")}
        self.aliases = {"x": self.row("unrelated", host="p")}
        self.writes = []
        self.reject = set()
        self.apply()
        test = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"] or 0)) or "{}")
                expected = "Basic " + base64.b64encode(f"key:{SECRET}".encode()).decode()
                if self.headers["Authorization"] != expected:
                    self.send_response(401)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(test.answer(self.path.removeprefix("/api/unbound/"), body)).encode())

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.variables = {
            "internal_domain": "lan.test", "opnsense_api_url": f"http://127.0.0.1:{server.server_port}/api",
            "mcp_opnsense_api_key": "key", "mcp_opnsense_api_secret": SECRET,
        }

    @staticmethod
    def row(hostname, domain="lan.test", **extra):
        return {"hostname": hostname, "domain": domain, "enabled": "1", "rr": "A", **extra}

    def apply(self):
        """Serve the saved records. Until this runs, changes are saved but don't resolve."""
        hosts = {key: row for key, row in self.hosts.items() if row["enabled"] == "1"}
        rows = [(row, row["server"]) for row in hosts.values()]
        rows += [(row, hosts[row["host"]]["server"]) for row in self.aliases.values()
                 if row["enabled"] == "1" and row["host"] in hosts]
        self.served = [{"name": f"{row['hostname']}.{row['domain']}.", "rrtype": "A", "value": address}
                       for row, address in rows]

    def answer(self, path, body):
        """Like OPNsense, report failures in the body of an HTTP 200."""
        action = path.split("/")[1]
        table = self.hosts if "override" in path else self.aliases
        if action.startswith("search"):
            return {"rows": [{"uuid": key, **value} for key, value in table.items()]}
        if action == "listlocaldata":
            return {"status": "ok", "data": self.served}
        self.writes.append(action)
        if action in self.reject:
            return {"result": "failed", "status": "failed", "validations": {"host": "mock says no"}}
        if action.startswith("add"):
            uuid = f"new{len(self.writes)}"
            table[uuid] = next(iter(body.values()))
            return {"result": "saved", "uuid": uuid}
        if action.startswith("del"):
            return {"result": "deleted" if table.pop(path.rsplit("/", 1)[1], None) else "not found"}
        self.apply()
        return {"status": "ok"}

    def run_play(self, *arguments, **variables):
        self.writes.clear()
        (self.root / "play.yaml").write_text(PLAY % {"tasks": TASKS})
        (self.root / "inventory.yaml").write_text(json.dumps({
            "all": {"hosts": {"app-1": {"ansible_connection": "local"}}},
            "proxy_host": {"hosts": {"proxy": {}}},
        }))
        result = subprocess.run(
            ["ansible-playbook", "-i", "inventory.yaml", "play.yaml",
             "-e", json.dumps({**self.variables, **variables}), *arguments],
            cwd=self.root, text=True, capture_output=True, timeout=120, env={
                **os.environ, "ANSIBLE_HOME": str(self.root / "home"), "ANSIBLE_NOCOLOR": "1",
                "ANSIBLE_LOCAL_TEMP": str(self.root / "tmp"), "ANSIBLE_REMOTE_TEMP": str(self.root / "tmp"),
            },
        )
        output = " ".join((result.stdout + result.stderr).split())
        self.assertNotIn(SECRET, output)
        return result.returncode, output

    def parents(self, name):
        return [row["host"] for row in self.aliases.values() if row["hostname"] == name and row["domain"] == "lan.test"]

    def test_creates_missing_records_once(self):
        del self.hosts["a"]
        code, output = self.run_play(proxied=False)
        self.assertEqual(code, 0, output)
        uuid, host = next((k, v) for k, v in self.hosts.items() if v["hostname"] == "app-1")
        self.assertEqual((host["server"], host["rr"], host["enabled"]), ("192.0.2.10", "A", "1"))
        self.assertEqual((self.parents("web"), self.parents("api")), ([uuid], [uuid]))
        code, output = self.run_play(proxied=False)
        self.assertEqual(code, 0, output)
        self.assertEqual(self.writes, [])
        self.assertIn("changed=0", output)

    def test_moves_an_alias_and_leaves_others_alone(self):
        self.aliases["old"] = self.row("web", host="a")
        self.aliases["other"] = self.row("web", domain="elsewhere.test", host="a")
        self.apply()
        code, output = self.run_play()
        self.assertEqual(code, 0, output)
        self.assertEqual(self.parents("web"), ["p"])
        self.assertLess(self.writes.index("add_host_alias"), self.writes.index("del_host_alias"))
        self.assertIn("other", self.aliases)
        self.assertIn("x", self.aliases)

    def test_missing_parent_never_removes_an_alias(self):
        del self.hosts["p"]
        self.aliases["old"] = self.row("web", host="a")
        code, output = self.run_play()
        self.assertNotEqual(code, 0)
        self.assertIn("proxy has no enabled DNS record", output)
        self.assertEqual(self.writes, [])

    def test_disabled_records_do_not_count_and_are_kept(self):
        self.aliases["old"] = self.row("web", host="a")
        self.aliases["off"] = {**self.row("web", host="p"), "enabled": "0"}
        code, output = self.run_play()
        self.assertEqual(code, 0, output)
        self.assertNotIn("old", self.aliases)
        self.assertEqual(self.aliases["off"]["enabled"], "0")
        self.assertEqual([row["enabled"] for row in self.aliases.values()
                          if row["hostname"] == "web" and row["host"] == "p"], ["0", "1"])

        self.hosts["p"]["enabled"] = "0"
        self.aliases["old"] = self.row("web", host="a")
        code, output = self.run_play()
        self.assertNotEqual(code, 0)
        self.assertIn("proxy has no enabled DNS record", output)
        self.assertEqual(self.writes, [])

    def test_failed_apply_is_retried(self):
        def web():
            return sorted(row["value"] for row in self.served if row["name"] == "web.lan.test.")

        moves = {
            "new host and alias": (False, {}, "192.0.2.10"),
            "moved alias": (True, {"old": "a"}, "192.0.2.1"),
            "duplicate alias": (True, {"old": "a", "good": "p"}, "192.0.2.1"),
        }
        for name, (proxied, aliases, address) in moves.items():
            with self.subTest(name):
                self.hosts.pop("a", None)
                if proxied:
                    self.hosts["a"] = self.row("app-1", server="192.0.2.10")
                self.aliases = {key: self.row("web", host=host) for key, host in aliases.items()}
                self.apply()
                self.reject = {"reconfigure"}
                self.assertNotEqual(self.run_play(proxied=proxied)[0], 0)
                self.assertNotEqual(web(), [address])

                self.assertNotEqual(self.run_play(proxied=proxied)[0], 0)
                self.assertEqual(self.writes, ["reconfigure"])
                self.reject = set()
                code, output = self.run_play("--check", proxied=proxied)
                self.assertEqual((code, self.writes), (0, []), output)
                self.assertIn("Would apply saved changes to", output)

                code, output = self.run_play(proxied=proxied)
                self.assertEqual(code, 0, output)
                self.assertEqual(web(), [address])
                self.assertEqual(self.run_play(proxied=proxied)[0], 0)
                self.assertEqual(self.writes, [])

    def test_rejected_changes_stop_the_run_and_keep_the_old_alias(self):
        self.aliases["old"] = self.row("web", host="a")
        self.reject = {"add_host_alias"}
        code, output = self.run_play()
        self.assertNotEqual(code, 0)
        self.assertIn("mock says no", output)
        self.assertEqual(self.parents("web"), ["a"])
        self.reject = {"reconfigure"}
        self.assertNotEqual(self.run_play()[0], 0)

    def test_bad_credentials_are_reported_without_changes(self):
        code, output = self.run_play(mcp_opnsense_api_key="wrong")
        self.assertNotEqual(code, 0)
        self.assertIn("Could not read DNS records from OPNsense (HTTP 401 and 401)", output)
        self.assertEqual(self.writes, [])

    def test_dedicated_key_replaces_the_mcp_key(self):
        code, output = self.run_play(
            opnsense_api_key="key", opnsense_api_secret=SECRET, mcp_opnsense_api_key="wrong",
        )
        self.assertEqual(code, 0, output)

    def test_check_mode_previews_without_writing(self):
        del self.hosts["a"]
        self.aliases["old"] = self.row("web", host="a")
        code, output = self.run_play("--check")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.writes, [])
        self.assertIn("Would create a DNS record for app-1", output)
        self.assertIn("Would point web at proxy and remove 1 old alias(es)", output)


if __name__ == "__main__":
    unittest.main()
