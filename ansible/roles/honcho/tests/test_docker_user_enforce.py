#!/usr/bin/env python3
"""DOCKER-USER converger regression for honcho (PR#45 finding 4974410447).

UFW's source-pinned INPUT rule does NOT restrict the Docker-published
bridge port (DNAT hands the packet to FORWARD), so a service-scoped
DOCKER-USER chain is the real restriction on the Honcho API port. This
test locks the shipped files/docker_user_enforce.sh behaviour with the
co-hosted multi-peer twist:

  * hermes runs THREE enforced tuples on one DOCKER-USER chain:
    kanban-ui :9470, llm-shim :4000, honcho :8000. The siblings' reviewed
    single-peer verifier scripts must stay green with honcho's rules
    present, so honcho NEVER inserts ahead of a foreign/peer rule: its
    jump, guard and prelock land immediately after the leading run of
    peer shapes.
  * honcho's own --check accepts the two siblings' EXACT jump/guard/
    prelock shapes ahead of its jump (inert for the :8000 tuple) and
    requires its jump to be first among the rules that can constrain the
    tuple.

Harness (stdlib only, no root, no Docker, no host netfilter): the real
script runs as a subprocess with iptables/docker shimmed on PATH by
generated fakes. The fake keeps an ordered per-chain store of
kernel-equivalent rule keys and evaluates a packet model for THREE probes
-- foreign source (must never reach :8000 once enforced), LAN allow
source, and the sibling shim container hairpinning through the host
tuple. Same fixture conventions as roles/kanban_ui/tests and
roles/llm_shim/tests (RFC 5737 documentation space only).

python3 ansible/roles/honcho/tests/test_docker_user_enforce.py
Exit 0 = all pass.
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "files" / "docker_user_enforce.sh"

CONTAINER = "honcho-api"
HOST_IP = "192.0.2.20"          # published host address
PORT = "8000"
CIDR = "192.0.2.0/24"           # vaulted LAN allow (fixture)
CIDR2 = "192.0.3.7/32"          # second allow entry (multi-source posture)
BAD_SRC = "203.0.113.66"        # foreign LAN-routable source: must be blocked
GOOD_SRC = "192.0.2.50"         # inside CIDR
CHAIN = "DOCKER-USER-HONCHO"
JUMP_COMMENT = "honcho-jump"
GUARD_COMMENT = "honcho-guard"
PRELOCK_COMMENT = "honcho-prelock"

# Exact sibling shapes on the SAME host tuple address (both siblings bind
# the host primary IPv4; fixture HOST_IP doubles for all three).
TUPLE_P = lambda p: (f"-p tcp -m tcp --dport {p} -m conntrack --ctdir ORIGINAL "
                     f"--ctorigdst {HOST_IP} --ctorigdstport {p}")
PEER_SHIM_JUMP = f"{TUPLE_P(4000)} -m comment --comment llm-shim-jump -j DOCKER-USER-LLMSHIM"
PEER_KANBAN_JUMP = (f"{TUPLE_P(9470)} -m comment --comment kanban-ui-jump "
                    f"-j DOCKER-USER-KANBAN")
PEERS_ENV = "llm-shim,DOCKER-USER-LLMSHIM,4000;kanban-ui,DOCKER-USER-KANBAN,9470"

TUPLE = f"-p tcp -m tcp --dport {PORT} -m conntrack --ctdir ORIGINAL --ctorigdst {HOST_IP} --ctorigdstport {PORT}"
JUMP_RULE = f"{TUPLE} -m comment --comment {JUMP_COMMENT} -j {CHAIN}"
GUARD_RULE = f"{TUPLE} -m comment --comment {GUARD_COMMENT} -j DROP"
PRELOCK_RULE = (f"-p tcp -m tcp --dport {PORT} -m conntrack --ctorigdst {HOST_IP} "
                f"--ctorigdstport {PORT} -m comment --comment {PRELOCK_COMMENT} -j DROP")


def chain_rules(allow_two=True):
    rs = [
        "-i lo -j ACCEPT -m comment --comment honcho-hostpath",
        "-s 172.16.0.0/12 -j ACCEPT -m comment --comment honcho-docker",
    ]
    if allow_two:
        rs.append(f"-s {CIDR} -j ACCEPT -m comment --comment honcho-lan")
        rs.append(f"-s {CIDR2} -j ACCEPT -m comment --comment honcho-lan")
    else:
        rs.append(f"-s {CIDR} -j ACCEPT -m comment --comment honcho-lan")
    rs.append("-j DROP -m comment --comment honcho-deny")
    return rs


def canon(spec_tokens):
    toks = list(spec_tokens)
    if "-j" in toks:
        i = toks.index("-j")
        target = toks[i + 1:i + 2]
        toks = toks[:i] + toks[i + 2:] + ["-j"] + target
    return " ".join(toks)


FAKE_IPTABLES = r'''#!/usr/bin/env python3
"""Ordered per-chain stateful iptables stand-in (same semantics as
roles/kanban_ui/tests/test_pre_publish_lockdown.py's fake)."""
import json
import os
import sys

STATE = os.environ["FAKE_IPT_STATE"]


def canon(spec_tokens):
    toks = list(spec_tokens)
    if "-j" in toks:
        i = toks.index("-j")
        target = toks[i + 1:i + 2]
        toks = toks[:i] + toks[i + 2:] + ["-j"] + target
    return " ".join(toks)


def load():
    with open(STATE) as fh:
        return json.load(fh)


def commit(state):
    with open(STATE, "w") as fh:
        json.dump(state, fh)


argv = sys.argv[1:]
if argv[:1] == ["-w"]:
    argv = argv[2:]
joined = " ".join(argv)

if argv[:2] == ["-n", "-L"]:
    sys.exit(0 if argv[2] in load()["chains"] else 1)

op = argv[0]
if op == "-N":
    s = load()
    s["chains"].setdefault(argv[1], [])
    commit(s)
elif op == "-F":
    s = load()
    if argv[1] not in s["chains"]:
        sys.exit(1)
    s["chains"][argv[1]] = []
    commit(s)
elif op == "-X":
    s = load()
    if argv[1] not in s["chains"]:
        sys.exit(1)
    del s["chains"][argv[1]]
    commit(s)
elif op == "-A":
    s = load()
    if argv[1] not in s["chains"]:
        sys.exit(1)
    s["chains"][argv[1]].append(canon(argv[2:]))
    commit(s)
elif op == "-I":
    s = load()
    chain = (
        s["chains"].setdefault(argv[1], [])
        if argv[1] == "DOCKER-USER"
        else s["chains"].get(argv[1])
    )
    if chain is None:
        sys.exit(1)
    chain.insert(int(argv[2]) - 1, canon(argv[3:]))
    commit(s)
elif op == "-C":
    s = load()
    sys.exit(0 if canon(argv[2:]) in s["chains"].get(argv[1], []) else 1)
elif op == "-D":
    s = load()
    rules = s["chains"].get(argv[1], [])
    key = canon(argv[2:])
    if key not in rules:
        sys.exit(1)
    rules.remove(key)
    commit(s)
elif op == "-S":
    s = load()
    if argv[1] not in s["chains"]:
        sys.stderr.write("chain %s does not exist\n" % argv[1])
        sys.exit(1)
    if argv[1] == "DOCKER-USER":
        print("-P %s ACCEPT" % argv[1])
    else:
        print("-N %s" % argv[1])
    for r in s["chains"][argv[1]]:
        print("-A %s %s" % (argv[1], r))
else:
    sys.stderr.write("fake iptables: unsupported argv: %s\n" % joined)
    sys.exit(2)
sys.exit(0)
'''

FAKE_DOCKER = r'''#!/usr/bin/env python3
import os
import sys

if sys.argv[1:2] == ["inspect"]:
    ip = os.environ.get("FAKE_DOCKER_IP", "")
    print((ip + " ") if ip else "")
    sys.exit(0)
sys.exit(1)
'''

FAKE_SLEEP = "#!/bin/sh\nexec /bin/sleep 0.01\n"


class Converger:
    def __init__(self, rules=None, container_ip="192.0.2.7", allow=CIDR,
                 peers=PEERS_ENV, peer_ip=HOST_IP):
        self.dir = Path(tempfile.mkdtemp(prefix="honcho-du-"))
        bindir = self.dir / "bin"
        bindir.mkdir()
        (bindir / "iptables").write_text(FAKE_IPTABLES)
        (bindir / "iptables").chmod(0o755)
        (bindir / "docker").write_text(FAKE_DOCKER)
        (bindir / "docker").chmod(0o755)
        (bindir / "sleep").write_text(FAKE_SLEEP)
        (bindir / "sleep").chmod(0o755)
        self.script = self.dir / "enforce.sh"
        self.script.write_text(SCRIPT.read_text())
        self.script.chmod(0o755)
        self.state_file = self.dir / "state.json"
        seeded = {name: [canon(r.split()) for r in rs] for name, rs in (rules or {}).items()}
        self.state_file.write_text(json.dumps({"chains": seeded}))
        self.env = dict(
            os.environ,
            PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}",
            FAKE_IPT_STATE=str(self.state_file),
            FAKE_DOCKER_IP=container_ip,
            HONCHO_CONTAINER=CONTAINER,
            HONCHO_PORT=PORT,
            HONCHO_HOST_IP=HOST_IP,
            HONCHO_ALLOW_LIST=allow,
            HONCHO_PEER_HOST_IP=peer_ip,
            HONCHO_PEERS=peers,
        )
        self.env.pop("HONCHO_TEST_FAIL_AFTER", None)

    def run(self, *args, fail_after=None):
        env = dict(self.env)
        if fail_after:
            env["HONCHO_TEST_FAIL_AFTER"] = fail_after
        return subprocess.run(
            [str(self.script), *args], env=env, capture_output=True, text=True, timeout=120
        )

    def state(self):
        return json.loads(self.state_file.read_text())

    def du(self):
        return self.state()["chains"].get("DOCKER-USER", [])

    def chain(self):
        return self.state()["chains"].get(CHAIN, [])


# ---------------------------------------------------------------- packet model
def net_match(rule, probe):
    toks = rule.split()

    def after(flag):
        return toks[toks.index(flag) + 1] if flag in toks else None

    if after("-i") == "lo":
        return False
    if "-s" in toks:
        src_net = after("-s")
        if "/" not in src_net:
            src_net += "/32"
        net_addr, bits = src_net.split("/")
        bits = int(bits)
        ip_int = ipv4(probe["src"])
        net_int = ipv4(net_addr)
        mask = (0xFFFFFFFF << (32 - bits)) & 0xFFFFFFFF if bits else 0
        if (ip_int & mask) != (net_int & mask):
            return False
    if "--dport" in toks and after("--dport") != probe["port"]:
        return False
    if "--ctorigdst" in toks:
        if after("--ctorigdst") != probe["origdst"]:
            return False
        if after("--ctorigdstport") != probe["port"]:
            return False
    return True


def ipv4(s):
    a, b, c, d = (int(x) for x in s.split("."))
    return (a << 24) | (b << 16) | (c << 8) | d


def verdict(state, probe):
    """Follow DOCKER-USER (with recursion into honcho/private chains and
    peer chains modelled as ACCEPT-on-return, i.e. a peer jump is inert for
    our tuple unless its own match hits -- modelled by net_match) and
    return 'DROP' or 'ACCEPT' (Docker's post-DOCKER-USER blanket ACCEPT)."""
    for rule in state["chains"].get("DOCKER-USER", []):
        if not net_match(rule, probe):
            continue
        toks = rule.split()
        target = toks[-2:]
        if target == ["-j", "DROP"]:
            return "DROP"
        if target == ["-j", "ACCEPT"]:
            return "ACCEPT"
        if target == ["-j", CHAIN]:
            for cr in state["chains"].get(CHAIN, []):
                if not net_match(cr, probe):
                    continue
                ct = cr.split()[-2:]
                if ct == ["-j", "DROP"]:
                    return "DROP"
                if ct == ["-j", "ACCEPT"]:
                    return "ACCEPT"
            return "ACCEPT"  # chain falls through
        return "ACCEPT"  # first-match non-terminal: falls through
    return "ACCEPT"  # no rule matched: nat DOCKER ACCEPT


def probe(src, port=PORT, origdst=HOST_IP):
    return {"src": src, "port": port, "origdst": origdst}


def converged_rules(allow_two=False):
    return {"DOCKER-USER": [PEER_SHIM_JUMP, PEER_KANBAN_JUMP, JUMP_RULE],
            CHAIN: chain_rules(allow_two)}


class TestPremise(unittest.TestCase):
    def test_no_rules_exposes_port(self):
        # The pre-fix live posture: UFW INPUT pin loaded, DOCKER-USER has
        # only the siblings' rules -> foreign source reaches :8000.
        c = Converger(rules={"DOCKER-USER": [PEER_SHIM_JUMP, PEER_KANBAN_JUMP]})
        self.assertEqual(verdict(c.state(), probe(BAD_SRC)), "ACCEPT")


class TestPreLock(unittest.TestCase):
    def test_prelock_installs_without_container(self):
        c = Converger(rules={"DOCKER-USER": [PEER_SHIM_JUMP, PEER_KANBAN_JUMP]},
                      container_ip="")
        r = c.run("--pre-lock")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("lockdown installed", r.stdout)
        # Transparent addition: the honcho lockdown lands AFTER the two
        # sibling jumps (they match disjoint tuples; honcho never pushes a
        # sibling jump out of position, so their single-peer --check stays
        # green).
        self.assertEqual(c.du()[:2], [canon(PEER_SHIM_JUMP.split()), canon(PEER_KANBAN_JUMP.split())])
        self.assertEqual(c.du()[2], canon(PRELOCK_RULE.split()))
        self.assertEqual(verdict(c.state(), probe(BAD_SRC)), "DROP")

    def test_prelock_idempotent(self):
        c = Converger(rules={"DOCKER-USER": [PEER_SHIM_JUMP, PEER_KANBAN_JUMP]},
                      container_ip="")
        self.assertEqual(c.run("--pre-lock").returncode, 0)
        r = c.run("--pre-lock")
        self.assertIn("already installed", r.stdout)
        self.assertEqual(len([x for x in c.du() if PRELOCK_COMMENT in x]), 1)

    def test_prelock_noop_when_converged(self):
        c = Converger(rules=converged_rules())
        r = c.run("--pre-lock")
        self.assertIn("not needed", r.stdout)

    def test_prelock_rearms_behind_surviving_foreign(self):
        # A foreign ACCEPT for our tuple at the head: pre-lock must insert
        # at the first EFFECTIVE position (position 1, ahead of the
        # foreign rule), so the lockdown protects the tuple immediately.
        foreign = f"{TUPLE} -j ACCEPT"
        c = Converger(rules={"DOCKER-USER": [foreign]})
        r = c.run("--pre-lock")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(c.du()[0], canon(PRELOCK_RULE.split()))
        self.assertEqual(verdict(c.state(), probe(BAD_SRC)), "DROP")
        # Steady state not reached (--check fails) so the play keeps
        # enforcing instead of reporting a lockdown as health.
        self.assertEqual(c.run("--check").returncode, 42)


class TestConverge(unittest.TestCase):
    def test_converge_transparent_to_siblings(self):
        c = Converger(rules={"DOCKER-USER": [PEER_SHIM_JUMP, PEER_KANBAN_JUMP]})
        r = c.run()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("converged", r.stdout)
        self.assertEqual(
            c.du(),
            [canon(PEER_SHIM_JUMP.split()), canon(PEER_KANBAN_JUMP.split()), canon(JUMP_RULE.split())],
        )
        self.assertEqual([canon(x.split()) for x in c.chain()],
                         [canon(x.split()) for x in chain_rules(allow_two=False)])

    def test_check_green_and_rerun_noop(self):
        c = Converger(rules={"DOCKER-USER": [PEER_SHIM_JUMP, PEER_KANBAN_JUMP]})
        c.run()
        self.assertEqual(c.run("--check").returncode, 0)
        r = c.run()
        self.assertIn("already converged", r.stdout)
        self.assertEqual(c.run("--check").returncode, 0)

    def test_allow_list_multi_and_empty(self):
        c = Converger(rules={}, allow=f"{CIDR};{CIDR2}")
        c.run()
        self.assertEqual(c.run("--check").returncode, 0)
        self.assertEqual(len([x for x in c.chain() if "honcho-lan" in x]), 2)
        c2 = Converger(rules={}, allow="")
        c2.run()
        self.assertEqual(c2.run("--check").returncode, 0)
        self.assertEqual(len([x for x in c2.chain() if "honcho-lan" in x]), 0)

    def test_wide_open_allow_refused(self):
        c = Converger(rules={}, allow="0.0.0.0/0")
        r = c.run()
        self.assertEqual(r.returncode, 2)

    def test_peer_port_collision_refused(self):
        c = Converger(rules={}, peers="llm-shim,DOCKER-USER-LLMSHIM,8000")
        r = c.run("--pre-lock")
        self.assertEqual(r.returncode, 2)
        self.assertIn("collides", r.stderr)

    def test_malformed_peer_refused(self):
        for bad in ("llm-shim,DOCKER-USER-LLMSHIM", "llm-shim,RANDOM,4000",
                    "llm;shim,DOCKER-USER-LLMSHIM,4000", "llm-shim,DOCKER-USER-LLMSHIM,4o00"):
            c = Converger(rules={}, peers=bad)
            r = c.run("--pre-lock")
            self.assertEqual(r.returncode, 2, f"accepted malformed peer {bad!r}: {r.stdout}{r.stderr}")

    def test_no_peer_contract_strict_scan(self):
        # Partial/absent peer contract = no tolerance: a sibling jump ahead
        # is drift and enforce rebuilds honcho's jump first (position 1).
        c = Converger(rules={"DOCKER-USER": [PEER_SHIM_JUMP]}, peers="")
        r = c.run()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(c.du()[0], canon(JUMP_RULE.split()))

    def test_fail_closed_after_guard(self):
        c = Converger(rules={"DOCKER-USER": [PEER_SHIM_JUMP, PEER_KANBAN_JUMP]})
        r = c.run(fail_after="guard")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(verdict(c.state(), probe(BAD_SRC)), "DROP")
        self.assertEqual(verdict(c.state(), probe(GOOD_SRC)), "DROP")

    def test_foreign_accept_gets_shadowed_by_restriction(self):
        # A foreign ACCEPT for OUR tuple at the head: honcho's jump/guard
        # insert ahead of it (first_foreign_index skips only inert peer
        # shapes), so the restriction always wins evaluation for this
        # tuple - the bypass rule is shadowed, never honoured. Converge
        # succeeds because the jump is genuinely first-effective.
        foreign = f"{TUPLE} -j ACCEPT"
        c = Converger(rules={"DOCKER-USER": [foreign]})
        r = c.run()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(c.du()[0], canon(JUMP_RULE.split()))
        self.assertEqual(verdict(c.state(), probe(BAD_SRC)), "DROP")
        self.assertEqual(verdict(c.state(), probe(GOOD_SRC)), "ACCEPT")
        self.assertEqual(c.run("--check").returncode, 0)

    def test_reordered_peer_still_drift(self):
        # A tweaked peer rule (port swapped) masquerading under the peer
        # comment must NOT be skipped -> honcho jump can't be first-effective.
        fake = PEER_SHIM_JUMP.replace("--dport 4000", "--dport 4444").replace("--ctorigdstport 4000", "--ctorigdstport 4444")
        c = Converger(rules={"DOCKER-USER": [fake, PEER_KANBAN_JUMP, JUMP_RULE], CHAIN: chain_rules()})
        self.assertEqual(c.run("--check").returncode, 42)

    def test_chain_order_drift_detected(self):
        rules = converged_rules()
        rules[CHAIN] = list(reversed(rules[CHAIN]))
        c = Converger(rules=rules)
        self.assertEqual(c.run("--check").returncode, 42)


class TestTeardown(unittest.TestCase):
    def test_teardown_removes_everything_and_is_idempotent(self):
        c = Converger(rules={"DOCKER-USER": [PEER_SHIM_JUMP, PEER_KANBAN_JUMP]})
        c.run("--pre-lock")
        c.run()
        r = c.run("--teardown")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("torn down", r.stdout)
        self.assertEqual(
            [x for x in c.du() if "honcho" in x], []
        )
        self.assertNotIn(CHAIN, c.state()["chains"])
        r = c.run("--teardown")
        self.assertEqual(r.returncode, 0)
        self.assertIn("no", r.stdout)
        # Sibling rules untouched by honcho teardown.
        self.assertEqual(len(c.du()), 2)

    def test_teardown_survives_missing_chain(self):
        c = Converger(rules={})
        r = c.run("--teardown")
        self.assertEqual(r.returncode, 0, r.stderr)


class TestContainerIndependence(unittest.TestCase):
    def test_rules_install_without_running_container(self):
        # Boot-gap posture: unit fires with honcho-api absent; the
        # host-tuple ruleset must still converge and verify.
        c = Converger(rules={}, container_ip="")
        self.assertEqual(c.run().returncode, 0)
        self.assertEqual(c.run("--check").returncode, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
