#!/usr/bin/env python3
"""Applied-code fingerprint regression (PR#40 review finding 4908217181).

Original finding:

  "If the script copy succeeds but the later pre-lock or Compose task fails
  before flush_handlers, Ansible discards this pending restart. On the next
  run the copy is unchanged, and Compose sees the same image/configuration,
  so it leaves the existing Python process running the old code while
  reporting a successful converge. Persist a last-successfully-applied
  code/build fingerprint and retry the restart until it succeeds, retaining
  the pre-publish firewall ordering."

Round-12 review (t_04c9eba4) added two blocking refinements, both locked
here:

  F1 the two ansible.builtin.script cmd templates must render every Jinja
    value through the `quote` filter. Leg 5 reproduces the ACTUAL Ansible
    script-action rendering boundary (Jinja render -> shlex.split ->
    script-path replacement -> /bin/sh -c), with hostile apostrophe /
    metacharacter values, and asserts the shipped argv arrives intact and
    inert. (The old leg-2 helper invoked [bash, script, *args] directly and
    bypassed exactly the parsing F1 is about -- argv plumbing is still
    covered there, but rendering is now covered here.)
  F2 the live-code proof must observe the RUNNING process, not the bind
    mount. shim.py hashes its own source at import time and reports it on
    /health (code_sha). Leg 2 stubs `docker` so the discarded-handler
    state (container on the old image == old tag, mount already exposing
    new host bytes, process still importing old bytes) FAILS the check,
    and only passes after a recreate/runtime transition.

Legs:

  1. ``files/code_stamp_check.sh`` runs FOR REAL against real sha256sum:
     fingerprint = sha256 over the per-file sha256 lines of the deployed
     build inputs; the verdict is content-based (identical-mtime/size
     rewrites still flip it; missing inputs hash distinctly); a corrupt or
     absent stamp reads as stale, never as applied.
  2. ``files/code_live_check.sh`` runs FOR REAL with a stubbed ``docker``
     on PATH: the process-self-report path (exec python -c -> /health
     JSON) must equal sha256 of the deployed shim.py. Fails closed on the
     exact round-12 stale state (both images old, mount new, process old
     hash), on a process predating the fingerprint (no code_sha field),
     on image-id mismatch, on bind-mount source drift, and on an absent
     or stopped container. Passes only once a recreate transition makes
     the live process import the current bytes.
  3. Static task-graph lock on ``tasks/main.yaml`` (parsed with yaml, the
     real shipped artifact): the drift detector NOTIFIES
     "Restart LLM Shim", sits BEFORE the pre-lock and Compose tasks (it is
     read-only, so it cannot publish 4000 early), the handler flush stays
     AFTER the pre-lock task (pre-publish ordering preserved), and the
     stamp write happens ONLY after Compose + flush + the live-code check.
  4. Handler-drain simulation: feeding the pre-fix scenario (drift was
     applied to disk, play then died before flush, stamp never written)
     through the real stamp script yields llmshim_code_stale -- i.e. the
     NEXT converge re-notifies and self-heals.
  5. Rendering-boundary quoting regression (F1): the two cmd templates are
     extracted FROM tasks/main.yaml, rendered with Jinja (trim_blocks as
     Ansible's Templar does, `quote` = shlex.quote exactly as
     ansible.plugins.filter.core.quote implements it), replayed through
     the ansible.builtin.script action-plugin argv pipeline
     (plugins/action/script.py: shlex.split of raw_params, basename
     replacement, /bin/sh -c of the target command), and executed with a
     stub script that prints its received argv. Hostile folder/tag values
     containing apostrophes, spaces, command substitutions and shell
     separators must arrive as exactly the intended arguments with zero
     shell effect. A static lock additionally fails if either template
     reintroduces a Jinja expansion outside a `| quote` filter.

    python3 ansible/roles/llm_shim/tests/test_applied_code_fingerprint.py

Exit 0 = all pass. Stdlib + PyYAML + jinja2 only; no root, no Docker
daemon, no network. Synthetic paths under tempfile only.
"""
import hashlib
import os
import re
import shlex
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import jinja2
import yaml

HERE = Path(__file__).resolve().parent
ROLE = HERE.parent
STAMP_SCRIPT = ROLE / "files" / "code_stamp_check.sh"
LIVE_SCRIPT = ROLE / "files" / "code_live_check.sh"
TASKS_FILE = ROLE / "tasks" / "main.yaml"

DOCKER_IMAGE_ID = "sha256:" + "a" * 64
OLD_IMAGE_ID = "sha256:" + "b" * 64


def run(script, *args, env=None, path=None):
    """Run one shipped script for real and return the CompletedProcess."""
    e = dict(os.environ)
    if path:
        e["PATH"] = f"{path}{os.pathsep}{e['PATH']}"
    if env:
        e.update(env)
    return subprocess.run(
        ["bash", str(script), *args],
        capture_output=True,
        text=True,
        env=e,
        timeout=30,
    )


def write_docker_stub(dirpath, *, running="true", container_image=DOCKER_IMAGE_ID,
                      tagged_image=DOCKER_IMAGE_ID, mount_src="ok",
                      health_json="match", container_exists="1"):
    """Materialise a fake `docker` on PATH for code_live_check.sh.

    mount_src=ok echoes the real project folder as the /app/shim.py bind
    source. health_json is what the RUNNING process's /health replies
    through `docker exec ... python -c ...`; 'match' echoes a fingerprint
    of the real deployed file (a process that booted on current bytes).
    The sentinel variants emulate runtime states the round-12 finding
    describes:

      'stale' -> process booted on $STUB_HEALTH_HASH (old module live)
      'none'  -> endpoint answers without a code_sha field
      'dead'  -> endpoint unreachable (exec exits non-zero)
    """
    stub = Path(dirpath) / "docker"
    stub.write_text(f"""#!/bin/bash
set -u
cmd="${{1:-}}"; shift || true
case "$cmd" in
  inspect)
    fmt=""; target=""
    while [ $# -gt 0 ]; do
      case "$1" in
        -f) fmt="${{2:-}}"; shift 2 ;;
        *) target="$1"; shift ;;
      esac
    done
    if [ "{container_exists}" != "1" ]; then
      echo "error: No such object: llm-shim" >&2; exit 1
    fi
    case "$fmt" in
      *.State.Running*) echo "{running}" ;;
      *.Image*) echo "{container_image}" ;;
      *.Mounts*) [ "{mount_src}" = "ok" ] && echo "$STUB_MOUNT_FOLDER/shim.py" || echo "{mount_src}" ;;
      *.Config.Env*) echo "SHIM_PORT=4321" ;;
      *) exit 1 ;;
    esac
    ;;
  image)
    # docker image inspect -f '{{{{.Id}}}}' <ref>
    if [ -z "{tagged_image}" ]; then
      echo "error: No such image" >&2; exit 1
    fi
    echo "{tagged_image}"
    ;;
  exec)
    # docker exec llm-shim python -c "...urllib.../health..."
    case "$*" in
      *urllib*)
        HEALTH="{health_json}"
        case "$HEALTH" in
          match) printf '{{"status": "ok", "code_sha": "%s"}}\n' "$(sha256sum "$STUB_DEPLOYED" | cut -d' ' -f1)" ;;
          stale) printf '{{"status": "ok", "code_sha": "%s"}}\n' "$STUB_HEALTH_HASH" ;;
          none) printf '{{"status": "ok", "model": "m"}}\n' ;;
          dead) exit 1 ;;
        esac
        ;;
      *) exit 1 ;;
    esac
    ;;
  *) exit 1 ;;
esac
""")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)


class StampScriptTests(unittest.TestCase):
    """Leg 1: the real stamp checker against real sha256sums."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name) / "llm_shim"
        self.folder.mkdir()
        (self.folder / "shim.py").write_text("print('v1')\n")
        (self.folder / "Dockerfile").write_text("FROM x\n")
        (self.folder / "docker-compose.yaml").write_text("services: {}\n")
        self.stamp = Path(self.tmp.name) / "applied.stamp"

    def _verdict(self):
        r = run(STAMP_SCRIPT, str(self.folder), str(self.stamp))
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_absent_stamp_is_stale(self):
        self.assertTrue(self._verdict().startswith("llmshim_code_stale"))

    def test_matching_stamp_is_applied(self):
        v = self._verdict()
        fp = v.split("fp=")[1].strip()
        self.assertEqual(len(fp), 64)
        self.stamp.write_text(f"code={fp}\n")
        self.assertTrue(self._verdict().startswith("llmshim_code_applied"))

    def test_content_change_same_size_and_mtime_is_stale(self):
        # The anti-mtime requirement: byte-different, size-identical
        # content with a pinned mtime must still flip the verdict.
        v = self._verdict()
        fp = v.split("fp=")[1].strip()
        self.stamp.write_text(f"code={fp}\n")
        st = os.stat(self.folder / "shim.py")
        os.utime(self.folder / "shim.py", ns=(st.st_atime_ns, st.st_mtime_ns))
        (self.folder / "shim.py").write_text("print('v2')\n")
        os.utime(self.folder / "shim.py", ns=(st.st_atime_ns, st.st_mtime_ns))
        v2 = self._verdict()
        self.assertTrue(v2.startswith("llmshim_code_stale"))
        self.assertNotEqual(v2.split("fp=")[1], fp)

    def test_missing_input_is_stale_and_distinct(self):
        v = self._verdict()
        fp_full = v.split("fp=")[1].strip()
        (self.folder / "Dockerfile").unlink()
        (self.folder / "shim.py").write_text("print('v2')\n")
        v2 = self._verdict()
        fp_missing = v2.split("fp=")[1].strip()
        # Re-creating with the ORIGINAL bytes returns to the original fp:
        # the hash is content-addressed, not path-state-addressed.
        (self.folder / "Dockerfile").write_text("FROM x\n")
        (self.folder / "shim.py").write_text("print('v1')\n")
        v3 = self._verdict()
        self.assertEqual(v3.split("fp=")[1].strip(), fp_full)
        self.assertNotEqual(fp_missing, fp_full)

    def test_corrupt_stamp_is_stale_not_applied(self):
        self.stamp.write_text("code=deadbeef\nnot-a-code-line\n")
        self.assertTrue(self._verdict().startswith("llmshim_code_stale"))

    def test_stamp_ignores_unrelated_lines(self):
        v = self._verdict()
        fp = v.split("fp=")[1].strip()
        self.stamp.write_text(f"# header\ncode={fp}\n")
        self.assertTrue(self._verdict().startswith("llmshim_code_applied"))

    def test_usage_error_exit_2(self):
        r = run(STAMP_SCRIPT, str(self.folder))
        self.assertEqual(r.returncode, 2)


class LiveCheckScriptTests(unittest.TestCase):
    """Leg 2: the real live-evidence checker against a stubbed docker.

    Round-12 F2: the evidence source is the RUNNING process's /health
    self-report (a boot-time immutable fact, LOADED_CODE_SHA in shim.py),
    not a re-hash of the bind mount (which always shows current host
    bytes). These cases pin that the discarded-handler state cannot pass.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name) / "llm_shim"
        self.folder.mkdir()
        self.shim = self.folder / "shim.py"
        self.shim.write_text("print('v1')\n")
        self.stubdir = Path(self.tmp.name) / "bin"
        self.stubdir.mkdir()
        self.env = {"STUB_DEPLOYED": str(self.shim), "STUB_MOUNT_FOLDER": str(self.folder)}

    def _run(self, **kw):
        write_docker_stub(self.stubdir, **kw)
        r = run(LIVE_SCRIPT, str(self.folder), "llm-shim:1",
                env=self.env, path=str(self.stubdir))
        return r

    def test_all_evidence_matches_passes(self):
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("live-check ok", r.stdout)

    def test_discarded_handler_state_fails_until_recreate(self):
        # EXACTLY the round-12 finding 2 state, end to end:
        #  - converge N stamped the old code, container booted on it;
        #  - converge N+1 copied NEW shim.py, the play died before
        #    flush_handlers so the Restart LLM Shim handler was discarded;
        #  - the tag never moved, so container image == current tagged
        #    image (BOTH OLD: image equality alone would pass);
        #  - the read-only bind mount already exposes the NEW host bytes
        #    (a mount re-hash would pass);
        #  - the running uvicorn still imported the OLD module.
        old_hash = hashlib.sha256(self.shim.read_bytes()).hexdigest()
        self.shim.write_text("print('new-code-after-failed-flush')\n")
        self.env["STUB_HEALTH_HASH"] = old_hash
        r = self._run(container_image=OLD_IMAGE_ID, tagged_image=OLD_IMAGE_ID,
                      health_json="stale")
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn("stale module", r.stdout)
        # A re-run keeps failing until a recreate/runtime transition takes
        # the process onto the current bytes.
        r2 = self._run(container_image=OLD_IMAGE_ID, tagged_image=OLD_IMAGE_ID,
                       health_json="stale")
        self.assertNotEqual(r2.returncode, 0)
        # Transition: handler fires on the next converge, rebuild +
        # recreate gives a fresh process importing the deployed bytes.
        # (build: always rewrites the image id even under the same tag,
        # so the image check reflects the rebuild too.)
        r3 = self._run(container_image=DOCKER_IMAGE_ID, tagged_image=DOCKER_IMAGE_ID)
        self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
        self.assertIn("live-check ok", r3.stdout)

    def test_process_without_fingerprint_fails_closed(self):
        # A process older than the code_sha feature cannot vouch for its
        # loaded bytes: absence of the field is a hard fail, not a skip.
        r = self._run(health_json="none")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no code_sha", r.stdout)

    def test_unreachable_health_fails_closed(self):
        r = self._run(health_json="dead")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("/health unreachable", r.stdout)

    def test_stale_container_image_fails_closed(self):
        # Container still on the pre-rebuild image (handler never ran).
        r = self._run(container_image=OLD_IMAGE_ID)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("did not recreate", r.stdout)

    def test_mount_source_drift_fails_closed(self):
        r = self._run(mount_src="/somewhere/else/shim.py")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("mount source", r.stdout)

    def test_absent_container_fails_closed(self):
        r = self._run(container_exists="0")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("absent", r.stdout)

    def test_stopped_container_fails_closed(self):
        r = self._run(running="false")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not running", r.stdout)

    def test_missing_tagged_image_fails_closed(self):
        r = self._run(tagged_image="")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not present", r.stdout)

    def test_usage_error_exit_2(self):
        write_docker_stub(self.stubdir)
        r = run(LIVE_SCRIPT, str(self.folder), path=str(self.stubdir))
        self.assertEqual(r.returncode, 2)


def _task_list():
    return yaml.safe_load(TASKS_FILE.read_text())


def _task_index(tasks, needle):
    for i, t in enumerate(tasks):
        if needle in (t.get("name") or ""):
            return i
    raise AssertionError(f"task {needle!r} not found in tasks/main.yaml")


class RoleGraphLockTests(unittest.TestCase):
    """Leg 3: static locks on the shipped task graph (ordering contract)."""

    @classmethod
    def setUpClass(cls):
        cls.tasks = _task_list()

    def test_drift_detector_notifies_restart_handler(self):
        i = _task_index(self.tasks, "Detect unapplied llm_shim code")
        t = self.tasks[i]
        self.assertIn("notify", t)
        self.assertIn("Restart LLM Shim", t["notify"] if isinstance(t["notify"], list) else [t["notify"]])
        self.assertIn("llmshim_code_stale", str(t.get("changed_when", "")))
        self.assertIn("rc != 0", str(t.get("failed_when", "")))

    def test_drift_detector_reads_only_and_precedes_publish(self):
        # Detector is BEFORE: pre-lock lockdown, Compose converge, and the
        # handler flush. It is an ansible.builtin.script hash read, so it
        # cannot publish anything; the only recreate/build paths are the
        # flush-driven handler and the Compose task, both post-pre-lock.
        i_detect = _task_index(self.tasks, "Detect unapplied llm_shim code")
        i_prelock = _task_index(self.tasks, "Install the pre-publish DOCKER-USER lockdown")
        i_compose = _task_index(self.tasks, "Run llm_shim Docker Compose project")
        i_flush = _task_index(self.tasks, "Apply pending llm_shim restart")
        self.assertLess(i_detect, i_prelock)
        self.assertLess(i_prelock, i_compose)
        self.assertLess(i_compose, i_flush)
        mod = self.tasks[i_detect].get("ansible.builtin.script") or self.tasks[i_detect].get("script")
        self.assertIsNotNone(mod, "detector must be the read-only script module")
        self.assertIn("code_stamp_check.sh", str(mod))

    def test_live_code_check_runs_after_flush_and_before_stamp(self):
        i_flush = _task_index(self.tasks, "Apply pending llm_shim restart")
        i_live = _task_index(self.tasks, "Verify the live container runs the deployed code")
        i_stamp = _task_index(self.tasks, "Record the successfully-applied code fingerprint stamp")
        self.assertLess(i_flush, i_live, "live check must see post-handler state")
        self.assertLess(i_live, i_stamp, "stamp only after the live-code proof")

    def test_stamp_written_after_all_health_gates(self):
        i_stamp = _task_index(self.tasks, "Record the successfully-applied code fingerprint stamp")
        i_health = _task_index(self.tasks, "Wait for the unauthenticated /health endpoint")
        i_401 = _task_index(self.tasks, "Assert the data plane rejects anonymous requests")
        self.assertLess(i_health, i_stamp)
        self.assertLess(i_401, i_stamp)
        # and it is content-idempotent: a copy of a derived fingerprint
        t = self.tasks[i_stamp]
        self.assertIn("llm_shim_code_fp", yaml.dump(t))
        self.assertIn("ansible.builtin.copy", t)

    def test_firewall_verify_still_gates_play_end(self):
        # The playbook-level failure semantics relied on by the contract:
        # the DOCKER-USER verify runs after the stamp; if it fails the
        # stamp (already correct for CODE) stays, firewall drift is caught
        # every run by the converge/--check chain, and the next run
        # re-verifies. Lock that the chain still exists in order.
        i_stamp = _task_index(self.tasks, "Record the successfully-applied code fingerprint stamp")
        i_converge = _task_index(self.tasks, "Converge the DOCKER-USER llm-shim ruleset now")
        i_verify = _task_index(self.tasks, "Verify the DOCKER-USER llm-shim ruleset is live")
        self.assertLess(i_stamp, i_converge)
        self.assertLess(i_converge, i_verify)


# --------------------------------------------------------------------------
# Leg 5: the Ansible script-command rendering boundary (round-12 F1).
# --------------------------------------------------------------------------

# Every Jinja expansion in a script cmd must sit inside a `| quote`
# filter. Locks the shape so a future edit cannot reintroduce the
# hand-written single-quote pattern the finding is about.
_JINJA_EXPR = re.compile(r"\{\{.*?\}\}", re.DOTALL)


def _cmd_of(task_name, script_name):
    tasks = _task_list()
    i = _task_index(tasks, task_name)
    mod = tasks[i].get("ansible.builtin.script") or tasks[i].get("script")
    cmd = mod["cmd"]
    assert script_name in cmd, f"{script_name} not in {task_name} cmd"
    return cmd


def _render_ansible(cmd_template, variables):
    """Render exactly the way the shipped tasks are rendered.

    Ansible's Templar builds a Jinja environment with trim_blocks=True
    (ansible.template.AnsibleEnvironment defaults) and the `quote` filter
    is ansible.plugins.filter.core.quote == shlex.quote(to_text(x)) --
    reproduced here so this test runs on the stock interpreter.
    """
    env = jinja2.Environment(trim_blocks=True, autoescape=False)  # nosec: template is our own repo content
    env.filters["quote"] = lambda v: shlex.quote("" if v is None else str(v))
    return env.from_string(cmd_template).render(**variables)


def _script_action_argv(raw_params, tmpdir):
    """Replay ansible.builtin's script ACTION-plugin argument pipeline.

    plugins/action/script.run(): the templated cmd string is shlex.split,
    parts[0] (the script name) is replaced with the transferred tmp path,
    and the result runs through the remote shell (wrap_for_exec =
    `/bin/sh -c '<cmd>'`). A stub script at the tmp path prints its
    received argv, one per line; we return that argv list plus the exit
    status of the whole shell command.
    """
    parts = shlex.split(raw_params.strip())
    tmp_src = os.path.join(tmpdir, os.path.basename(parts[0]))
    Path(tmp_src).write_text('#!/bin/bash\nprintf \'%s\\n\' "$@"\n')
    os.chmod(tmp_src, 0o755)
    target_command = raw_params.strip().replace(parts[0], tmp_src)
    r = subprocess.run(["/bin/sh", "-c", target_command],
                       capture_output=True, text=True, timeout=30)
    return r, target_command


HOSTILE_VARS = {
    # folder path with apostrophes, spaces and an injection attempt.
    "llm_shim_folder": "/srv/Docker Storage/O'Brien; touch /tmp/$(echo PWNED).llm_shim",
    "llm_shim_code_stamp_path": "/srv/Docker Storage/O'Brien; touch /tmp/$(echo PWNED).llm_shim/applied-code.stamp",
    "llm_shim_image_tag": "1'$(touch /tmp/LLM_SHIM_QUOTE_PWNED)'",
}
PWNED = Path("/tmp/LLM_SHIM_QUOTE_PWNED")


class ScriptRenderingBoundaryTests(unittest.TestCase):
    """Leg 5: metacharacters through the REAL command-rendering boundary."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        if PWNED.exists():
            PWNED.unlink()

    def tearDown(self):
        if PWNED.exists():
            PWNED.unlink()

    def test_stamp_cmd_template_is_fully_quoted(self):
        cmd = _cmd_of("Detect unapplied llm_shim code", "code_stamp_check.sh")
        for expr in _JINJA_EXPR.findall(cmd):
            self.assertRegex(
                expr, r"\|\s*quote\s*\}\}$",
                f"Jinja expansion in script cmd lacks the quote filter: {expr}")

    def test_live_cmd_template_is_fully_quoted(self):
        cmd = _cmd_of("Verify the live container runs the deployed code", "code_live_check.sh")
        for expr in _JINJA_EXPR.findall(cmd):
            self.assertRegex(
                expr, r"\|\s*quote\s*\}\}$",
                f"Jinja expansion in script cmd lacks the quote filter: {expr}")

    def test_stamp_cmd_argv_survives_hostile_values(self):
        cmd = _cmd_of("Detect unapplied llm_shim code", "code_stamp_check.sh")
        rendered = _render_ansible(cmd, HOSTILE_VARS)
        r, target = _script_action_argv(rendered, self.tmp.name)
        self.assertEqual(r.returncode, 0, r.stderr)
        # The stub prints its received arguments ($@ -- the script path
        # itself was substituted by the action plugin and is not an arg).
        argv = r.stdout.splitlines()
        self.assertEqual(
            argv,
            [HOSTILE_VARS["llm_shim_folder"],
             HOSTILE_VARS["llm_shim_code_stamp_path"]],
            f"argv mangled through the rendering boundary: {argv!r} (cmd: {target!r})")
        self.assertFalse(PWNED.exists(), "injected command executed through cmd template")

    def test_live_cmd_argv_survives_hostile_values(self):
        cmd = _cmd_of("Verify the live container runs the deployed code", "code_live_check.sh")
        rendered = _render_ansible(cmd, HOSTILE_VARS)
        r, target = _script_action_argv(rendered, self.tmp.name)
        self.assertEqual(r.returncode, 0, r.stderr)
        argv = r.stdout.splitlines()
        self.assertEqual(
            argv,
            [HOSTILE_VARS["llm_shim_folder"],
             "llm-shim:" + HOSTILE_VARS["llm_shim_image_tag"]],
            f"argv mangled through the rendering boundary: {argv!r} (cmd: {target!r})")
        self.assertFalse(PWNED.exists(), "injected command executed through cmd template")

    def test_legacy_hand_quoted_shape_would_fail_this_lock(self):
        # Meta-test: the round-11 shape ("'{{ x }}'") is rejected by the
        # static quote lock AND cannot survive the rendering boundary with
        # an apostrophe in the value -- proving these tests actually
        # exercise the defect rather than always passing.
        legacy = "code_stamp_check.sh '{{ llm_shim_folder }}' '{{ llm_shim_code_stamp_path }}'"
        with self.assertRaises(AssertionError):
            for expr in _JINJA_EXPR.findall(legacy):
                if not re.search(r"\|\s*quote\s*\}\}$", expr):
                    raise AssertionError("legacy unquoted expansion")
        vars_ = {"llm_shim_folder": "/srv/O'Brien/llm_shim",
                 "llm_shim_code_stamp_path": "/srv/O'Brien/llm_shim/applied-code.stamp"}
        rendered = _render_ansible(legacy, vars_)
        # Either the apostrophe breaks tokenisation outright (unbalanced
        # quote -> the action plugin's shlex.split raises), or it silently
        # corrupts the argv. Both are failures the quote filter prevents.
        try:
            r, _ = _script_action_argv(rendered, self.tmp.name)
        except ValueError:
            return  # shlex.split refused the mangled line: defect proven
        self.assertNotEqual(r.stdout.splitlines()[0], vars_["llm_shim_folder"])


class HandlerDiscardScenarioTests(unittest.TestCase):
    """Leg 4: the finding's exact scenario through the real script."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name) / "llm_shim"
        self.folder.mkdir()
        (self.folder / "shim.py").write_text("print('old')\n")
        (self.folder / "Dockerfile").write_text("FROM x\n")
        (self.folder / "docker-compose.yaml").write_text("services: {}\n")
        self.stamp = Path(self.tmp.name) / "applied.stamp"

    def _verdict(self):
        r = run(STAMP_SCRIPT, str(self.folder), str(self.stamp))
        self.assertEqual(r.returncode, 0)
        return r.stdout.split("fp=")[0].strip()

    def test_midplay_failure_self_heals_next_converge(self):
        # Converge N: first-ever run, NO stamp yet -> the detector reports
        # stale, the handler fires (costing one deliberate recreate on a
        # healthy first deploy), and after full success the stamp lands.
        self.assertEqual(self._verdict(), "llmshim_code_stale")
        r = run(STAMP_SCRIPT, str(self.folder), str(self.stamp))
        self.stamp.write_text("code=" + r.stdout.split("fp=")[1].strip() + "\n")
        self.assertEqual(self._verdict(), "llmshim_code_applied")
        # Converge N+1: copy lands NEW code (Ansible would notify restart),
        # then pre-lock or Compose FAILS -> play dies -> handler discarded,
        # stamp task never reached.
        (self.folder / "shim.py").write_text("print('new')\n")
        self.assertEqual(self._verdict(), "llmshim_code_stale")
        # Converge N+2 (the self-heal): drift detected -> changed -> the
        # notify re-arms the restart handler in THIS converge. Only after a
        # full success does the stamp advance.
        self.assertEqual(self._verdict(), "llmshim_code_stale")
        r = run(STAMP_SCRIPT, str(self.folder), str(self.stamp))
        self.stamp.write_text("code=" + r.stdout.split("fp=")[1].strip() + "\n")
        self.assertEqual(self._verdict(), "llmshim_code_applied")


if __name__ == "__main__":
    unittest.main(verbosity=2)
