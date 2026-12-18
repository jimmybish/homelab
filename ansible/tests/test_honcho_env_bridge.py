"""Regression tests for roles/hermes/files/honcho_env_bridge.py.

Review r2 finding 3 (fix card t_438d42fe): a crafted package symlink must
never be copied, read through, or chowned out of tree.

Review r3 finding (fix card t_bcf7d7cb): the guards must hold against a
TOCTOU swap that happens AFTER a pathname check and BEFORE the traversal/
open, not just against a pre-poisoned tree. Two properties are proven:

  1. Descriptor-relative copy: every child operation resolves against an
     already-opened O_DIRECTORY|O_NOFOLLOW fd, and final-component opens
     carry O_NOFOLLOW, so a swapped symlink fails closed (ELOOP) at the fd
     the code already trusts - never at a re-resolved pathname.
  2. No privilege boundary: the bridge performs NO ownership change at all
     (asserted by spying on every chown family member), runs as the owning
     unprivileged user, and the deployed script is root-owned read-only, so
     there is no root-mediated read/write/chown escape to race into.

The between-check races are deterministic: the library calls an injectable
`race_hook(name)` in every window between the guard/scandir/fstatat and the
child open, and these tests poison the tree from inside that window.

Run: python3 -m unittest discover -s ansible/tests -p test_honcho_env_bridge.py -v
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
BRIDGE = os.path.normpath(
    os.path.join(HERE, "..", "roles", "hermes", "files", "honcho_env_bridge.py"))

import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location("honcho_env_bridge", BRIDGE)
heb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(heb)


class TempHome(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="honcho-bridge-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.site = os.path.join(
            self.home, ".hermes", "installs", "gen1",
            "environments", "a" * 32, "venv", "lib", "python3.14", "site-packages")
        self.live = os.path.join(
            self.home, ".hermes", "installs", "gen0",
            "environments", "b" * 32, "venv", "lib", "python3.14", "site-packages")
        os.makedirs(self.site)
        os.makedirs(self.live)
        self.hermes_home = os.path.join(self.home, ".hermes")
        facts = os.path.join(self.hermes_home, "installs", "gen1", "facts.json")
        os.makedirs(os.path.dirname(facts), exist_ok=True)
        # facts.json carries the env path three levels above site-packages
        # (venv/lib/python3.x/site-packages -> venv).
        env_path = os.path.dirname(os.path.dirname(os.path.dirname(self.site)))
        with open(facts, "w") as fh:
            json.dump({"packages": {"venv": {"environment": env_path}}}, fh)

    def make_pkg(self, base=None):
        base = base or self.site
        pkg = os.path.join(base, "honcho")
        os.makedirs(os.path.join(pkg, "sub"), exist_ok=True)
        with open(os.path.join(pkg, "__init__.py"), "w") as fh:
            fh.write("# honcho\n")
        with open(os.path.join(pkg, "sub", "mod.py"), "w") as fh:
            fh.write("x = 1\n")
        return pkg

    def copy_at(self, src, dst):
        """Copy src -> dst through the descriptor-relative path only."""
        sfd = heb.open_dir(src, "src")
        os.mkdir(dst)
        dfd = heb.open_dir(dst, "dst")
        try:
            heb.copy_tree_at(sfd, dfd)
        finally:
            os.close(sfd)
            os.close(dfd)

    def _run_main(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = heb.main(["honcho_env_bridge.py", self.hermes_home])
        return rc, buf.getvalue()


class WithinTests(unittest.TestCase):
    def test_within_semantics(self):
        self.assertTrue(heb.within("/a/b", "/a"))
        self.assertTrue(heb.within("/a", "/a"))
        self.assertFalse(heb.within("/ab", "/a"))
        self.assertFalse(heb.within("/etc", "/a"))


class ValidateTreeTests(TempHome):
    def test_clean_tree_passes(self):
        pkg = self.make_pkg()
        heb.validate_tree(pkg, "source honcho")  # no raise

    def test_package_symlink_to_out_of_tree_file_is_refused(self):
        pkg = self.make_pkg()
        victim = os.path.join(self.tmp, "victim")
        with open(victim, "w") as fh:
            fh.write("secret\n")
        os.symlink(victim, os.path.join(pkg, "evil.py"))
        with self.assertRaises(heb.BridgeRefused):
            heb.validate_tree(pkg, "source honcho")

    def test_escaped_dir_symlink_is_refused(self):
        pkg = self.make_pkg()
        os.symlink(self.tmp, os.path.join(pkg, "sub", "up"))
        with self.assertRaises(heb.BridgeRefused):
            heb.validate_tree(pkg, "source honcho")

    def test_special_file_is_refused(self):
        pkg = self.make_pkg()
        os.mkfifo(os.path.join(pkg, "pipe"))
        with self.assertRaises(heb.BridgeRefused):
            heb.validate_tree(pkg, "source honcho")


class CopyTreeAtTests(TempHome):
    def test_copies_regular_files_only(self):
        pkg = self.make_pkg()
        dst = os.path.join(self.live, "honcho")
        self.copy_at(pkg, dst)
        with open(os.path.join(dst, "sub", "mod.py")) as fh:
            self.assertEqual(fh.read(), "x = 1\n")
        self.assertTrue(os.path.isdir(os.path.join(dst, "sub")))

    def test_pre_poisoned_source_symlink_is_refused(self):
        pkg = self.make_pkg()
        victim = os.path.join(self.tmp, "victim")
        with open(victim, "w") as fh:
            fh.write("secret\n")
        os.symlink(victim, os.path.join(pkg, "evil.py"))
        dst = os.path.join(self.live, "honcho")
        with self.assertRaises(heb.BridgeRefused):
            self.copy_at(pkg, dst)

    def test_source_subdir_swapped_after_guard_is_refused_not_traversed(self):
        """r3 race: sub is a real dir at fstatat time; the owner swaps it
        to a symlink inside the race window, before the child open.
        open_dir_at must fail closed on the trusted source fd."""
        pkg = self.make_pkg()
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(os.path.join(outside, "sub"))
        with open(os.path.join(outside, "sub", "canary.txt"), "w") as fh:
            fh.write("do-not-read-me\n")
        dst = os.path.join(self.live, "honcho")

        def swap(name):
            if name != "sub":
                return
            real = os.path.join(pkg, "sub")
            shutil.rmtree(real)
            os.symlink(os.path.join(outside, "sub"), real)

        with mock.patch.object(heb, "race_hook", swap):
            with self.assertRaises(heb.BridgeRefused):
                self.copy_at(pkg, dst)
        # Nothing traversed through the swapped link; the outside tree is
        # untouched and the destination holds no escaped copy.
        self.assertEqual(os.listdir(os.path.join(outside, "sub")), ["canary.txt"])
        self.assertFalse(os.path.exists(os.path.join(dst, "sub", "canary.txt")))

    def test_source_file_swapped_after_guard_cannot_be_read_through(self):
        """r3 race on a regular entry: swap mod.py to an out-of-tree secret
        inside the race window. The final-component O_NOFOLLOW source open
        must refuse; the secret must never be copied."""
        pkg = self.make_pkg()
        secret = os.path.join(self.tmp, "secret.py")
        with open(secret, "w") as fh:
            fh.write("TOP-SECRET\n")
        dst = os.path.join(self.live, "honcho")

        def swap(name):
            if name != "mod.py":
                return
            real = os.path.join(pkg, "sub", "mod.py")
            os.remove(real)
            os.symlink(secret, real)

        with mock.patch.object(heb, "race_hook", swap):
            with self.assertRaises(heb.BridgeRefused):
                self.copy_at(pkg, dst)
        self.assertFalse(os.path.exists(os.path.join(dst, "sub", "mod.py")))
        with open(secret) as fh:
            self.assertEqual(fh.read(), "TOP-SECRET\n")  # not read/modified

    def test_destination_ancestor_swapped_before_open_is_refused_not_written_through(self):
        """r3 race on the destination: the dst sub dir becomes a symlink to
        an out-of-tree directory inside the race window. The dirfd-relative
        O_NOFOLLOW opens must refuse; nothing lands outside dst."""
        pkg = self.make_pkg()
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(os.path.join(outside, "sub"))
        dst = os.path.join(self.live, "honcho")
        os.mkdir(dst)
        os.mkdir(os.path.join(dst, "sub"))

        def swap(name):
            if name != "sub":
                return
            real = os.path.join(dst, "sub")
            os.rmdir(real)
            os.symlink(os.path.join(outside, "sub"), real)

        sfd = heb.open_dir(pkg, "src")
        dfd = heb.open_dir(dst, "dst")
        try:
            with mock.patch.object(heb, "race_hook", swap):
                with self.assertRaises(heb.BridgeRefused):
                    heb.copy_tree_at(sfd, dfd)
        finally:
            os.close(sfd)
            os.close(dfd)
        self.assertEqual(os.listdir(os.path.join(outside, "sub")), [])
        # The only thing in dst is the pre-swap legitimate copy plus the
        # poisoned link itself; no honcho payload landed in the outside tree.
        self.assertFalse(os.path.exists(os.path.join(outside, "sub", "mod.py")))
        self.assertFalse(os.path.exists(os.path.join(outside, "sub", "__init__.py")))

    def test_no_ownership_change_is_ever_attempted(self):
        """r3: the privilege boundary is gone - the copy path performs no
        chown/lchown/fchown/fchownat anywhere."""
        pkg = self.make_pkg()
        dst = os.path.join(self.live, "honcho")
        boom = AssertionError("ownership change attempted")
        os.mkdir(dst)
        sfd = heb.open_dir(pkg, "src")
        dfd = heb.open_dir(dst, "dst")
        try:
            with contextlib.ExitStack() as stack:
                for fname in ("chown", "lchown", "fchown", "fchownat"):
                    if hasattr(os, fname):
                        stack.enter_context(mock.patch.object(os, fname, side_effect=boom))
                heb.copy_tree_at(sfd, dfd)
        finally:
            os.close(sfd)
            os.close(dfd)
        self.assertTrue(os.path.isfile(os.path.join(dst, "sub", "mod.py")))


class OpenDirTests(TempHome):
    def test_open_dir_refuses_symlink_root(self):
        target = os.path.join(self.tmp, "real")
        os.makedirs(target)
        link = os.path.join(self.tmp, "link")
        os.symlink(target, link)
        with self.assertRaises(heb.BridgeRefused):
            heb.open_dir(link, "tree")

    def test_open_dir_refuses_non_directory(self):
        f = os.path.join(self.tmp, "file")
        with open(f, "w") as fh:
            fh.write("x")
        with self.assertRaises(heb.BridgeRefused):
            heb.open_dir(f, "tree")

    def test_open_dir_at_refuses_swapped_child(self):
        root = os.path.join(self.tmp, "root")
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(os.path.join(root, "child"))
        os.makedirs(outside)
        fd = heb.open_dir(root, "root")
        try:
            os.rmdir(os.path.join(root, "child"))
            os.symlink(outside, os.path.join(root, "child"))
            with self.assertRaises(heb.BridgeRefused):
                heb.open_dir_at(fd, "child", "child")
        finally:
            os.close(fd)


class MainE2ETests(TempHome):
    def test_no_gateway_pid_skips(self):
        rc, out = self._run_main()
        self.assertEqual(rc, 0)
        self.assertIn('"action": "skip"', out)

    def test_symlinked_source_package_ends_in_error_refusal(self):
        pkg = self.make_pkg()
        os.symlink("/etc/shadow", os.path.join(pkg, "evil.py"))
        # Pretend the live gateway's site-packages is the empty live tree.
        with mock.patch.object(heb, "live_site", return_value=(self.live, None)):
            rc, out = self._run_main()
        self.assertEqual(rc, 1)
        self.assertIn("refused", out)
        self.assertFalse(os.path.exists(os.path.join(self.live, "honcho")))

    def test_escaped_selected_site_is_refused(self):
        # facts.json is unprivileged content; pointing it OUTSIDE installs/
        # (attacker-controlled) must be rejected before any use.
        facts = os.path.join(self.hermes_home, "installs", "gen1", "facts.json")
        escape_base = os.path.join(self.tmp, "escape")
        esc_site = os.path.join(escape_base, "venv", "lib", "python3.14", "site-packages")
        self.make_pkg(esc_site)
        with open(facts, "w") as fh:
            json.dump({"packages": {"venv": {"environment": os.path.join(escape_base, "venv")}}}, fh)
        with mock.patch.object(heb, "live_site", return_value=(self.live, None)):
            self.assertRaises(heb.BridgeRefused, heb.selected_site, self.hermes_home)

    def test_happy_path_bridges_clean_tree(self):
        pkg = self.make_pkg()
        with mock.patch.object(heb, "live_site", return_value=(self.live, None)):
            rc, out = self._run_main()
        self.assertEqual(rc, 0)
        self.assertIn('"action": "bridged"', out)
        self.assertTrue(os.path.isfile(os.path.join(self.live, "honcho", "sub", "mod.py")))
        # Idempotent second run -> noop.
        with mock.patch.object(heb, "live_site", return_value=(self.live, None)):
            rc, out = self._run_main()
        self.assertEqual(rc, 0)
        self.assertIn('"action": "noop"', out)
        self.assertTrue(os.path.isdir(pkg))

    def test_source_root_swapped_after_validate_is_refused(self):
        """r3 race: the source package is validated as a clean tree, the
        owner then repoints its PATHNAME at an outside tree inside the
        race window, before open_dir resolves it. open_dir's
        O_DIRECTORY|O_NOFOLLOW must refuse and the outside tree must never
        be traversed into the live env."""
        self.make_pkg()
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(os.path.join(outside, "honcho"))
        with open(os.path.join(outside, "honcho", "evil.py"), "w") as fh:
            fh.write("evil\n")
        src_root = os.path.join(self.site, "honcho")

        def swap(label):
            if label != "root:honcho":
                return
            os.rename(src_root, src_root + ".moved")
            os.symlink(os.path.join(outside, "honcho"), src_root)

        with mock.patch.object(heb, "live_site", return_value=(self.live, None)), \
             mock.patch.object(heb, "race_hook", swap):
            rc, out = self._run_main()
        self.assertEqual(rc, 1)
        self.assertIn("refused", out)
        self.assertFalse(os.path.exists(os.path.join(self.live, "honcho", "evil.py")))
        self.assertEqual(sorted(os.listdir(os.path.join(outside, "honcho"))), ["evil.py"])

    def test_destination_root_swapped_after_mkdir_is_refused(self):
        """r3 race: main() creates the staging root dir, the owner
        swaps that name to a symlink at an outside tree inside the race
        window, before open_dir_at resolves it. The dirfd-relative
        O_NOFOLLOW open must refuse; nothing may land in the outside tree.
        (Review 4974410349 moved the mkdir target from honcho/ to the
        staging name; the guard under test is the same.)"""
        self.make_pkg()
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        link = os.path.join(self.live, heb.STAGE_PREFIX + "honcho.%d" % os.getpid())

        def swap_two_phase(label):
            if label == "dstroot:honcho":
                os.rmdir(link)
                os.symlink(outside, link)

        with mock.patch.object(heb, "live_site", return_value=(self.live, None)), \
             mock.patch.object(heb, "race_hook", swap_two_phase):
            rc, out = self._run_main()
        self.assertEqual(rc, 1)
        self.assertIn("refused", out)
        self.assertTrue(os.path.islink(link))
        self.assertEqual(os.listdir(outside), [])  # no write escaped via the link
        self.assertFalse(os.path.exists(os.path.join(self.live, "honcho")))

    def test_no_chown_family_call_during_full_run(self):
        """r3: end-to-end, a bridged copy attempts no ownership change
        (bridge runs as the tree owner; root is never involved)."""
        self.make_pkg()
        boom = AssertionError("ownership change attempted")

        def guard():
            return [mock.patch.object(os, n, side_effect=boom) for n in
                    ("chown", "lchown", "fchown", "fchownat") if hasattr(os, n)]

        with mock.patch.object(heb, "live_site", return_value=(self.live, None)):
            with contextlib.ExitStack() as stack:
                for ctx in guard():
                    stack.enter_context(ctx)
                rc, out = self._run_main()
        self.assertEqual(rc, 0)
        self.assertIn('"action": "bridged"', out)


class CompletenessTests(TempHome):
    """PR#45 review 4974410349: an interrupted SDK copy must never be
    mistaken for a completed installation by a later deploy."""

    def test_honcho_complete_requires_marker(self):
        fd = heb.open_dir(self.live, "live")
        try:
            self.assertFalse(heb.honcho_complete(fd))
            os.mkdir(os.path.join(self.live, "honcho"))
            # A bare (or partial) honcho dir is NOT complete.
            self.assertFalse(heb.honcho_complete(fd))
            with open(os.path.join(self.live, "honcho", "sub.py"), "w") as fh:
                fh.write("partial\n")
            self.assertFalse(heb.honcho_complete(fd))
            # Marker present but honcho replaced by a symlink: not complete.
            with open(os.path.join(self.live, "honcho", heb.MARKER_NAME), "w"):
                pass
            self.assertTrue(heb.honcho_complete(fd))
            os.rename(os.path.join(self.live, "honcho"),
                      os.path.join(self.tmp, "honcho-moved"))
            os.symlink(os.path.join(self.tmp, "honcho-moved"),
                       os.path.join(self.live, "honcho"))
            self.assertFalse(heb.honcho_complete(fd))
        finally:
            os.close(fd)

    def test_partial_tree_from_interrupted_legacy_run_is_repaired(self):
        """A legacy interrupted copy left honcho/ half-written; a later
        deploy must NOT noop on it - it re-copies and publishes in full."""
        self.make_pkg()
        partial = os.path.join(self.live, "honcho")
        os.makedirs(partial)
        with open(os.path.join(partial, "__init__.py"), "w") as fh:
            fh.write("# truncated legacy copy\n")
        # no sub/ - the tree is visibly incomplete
        with mock.patch.object(heb, "live_site", return_value=(self.live, None)):
            rc, out = self._run_main()
        self.assertEqual(rc, 0)
        self.assertIn('"action": "bridged"', out)
        self.assertTrue(os.path.isfile(os.path.join(partial, "sub", "mod.py")))
        with open(os.path.join(partial, "sub", "mod.py")) as fh:
            self.assertEqual(fh.read(), "x = 1\n")
        # Third property: a run interrupted AFTER the publish completes the
        # repair - the noop now holds.
        with mock.patch.object(heb, "live_site", return_value=(self.live, None)):
            rc, out = self._run_main()
        self.assertEqual(rc, 0)
        self.assertIn('"action": "noop"', out)

    def test_interruption_during_copy_never_touches_visible_package(self):
        """Kill the process mid-copy (inside copy_tree_at, on the first
        root entry). The visible honcho/ must not exist at all (the copy
        was staged), the stale stage dir is reclaimed by the next run, and
        that run completes the install."""
        self.make_pkg()

        class Interrupted(Exception):
            pass

        with mock.patch.object(heb, "live_site", return_value=(self.live, None)), \
             mock.patch.object(heb, "copy_tree_at", side_effect=Interrupted("SIGKILL sim")):
            with self.assertRaises(Interrupted):
                self._run_main()
        self.assertFalse(os.path.exists(os.path.join(self.live, "honcho")))
        stages = [n for n in os.listdir(self.live) if n.startswith(heb.STAGE_PREFIX)]
        self.assertEqual(len(stages), 1)  # partial copy parked under a stage name
        # Next deploy: reclaims the stage, re-copies from scratch.
        with mock.patch.object(heb, "live_site", return_value=(self.live, None)):
            rc, out = self._run_main()
        self.assertEqual(rc, 0)
        self.assertIn('"action": "bridged"', out)
        self.assertIn('"action": "repaired"', out)  # stale stage dir reclaimed
        self.assertTrue(os.path.isfile(os.path.join(self.live, "honcho", "sub", "mod.py")))

    def test_publish_crash_window_is_reclaimed_and_republished(self):
        """A crash between the rename-aside and the rename-in leaves the
        old tree parked at .honcho-partial.honcho plus a stale stage dir.
        The next run reclaims both and republishes honcho/ in full - the
        visible name is never left holding partial content."""
        self.make_pkg()
        old = os.path.join(self.live, "honcho")
        os.makedirs(old)
        with open(os.path.join(old, "old.py"), "w") as fh:
            fh.write("old\n")
        os.makedirs(os.path.join(self.live, heb.aside_name_for("honcho")))
        with open(os.path.join(self.live, heb.aside_name_for("honcho"), "dead.py"), "w") as fh:
            fh.write("dead\n")
        with mock.patch.object(heb, "live_site", return_value=(self.live, None)):
            rc, out = self._run_main()
        self.assertEqual(rc, 0)
        self.assertIn('"action": "bridged"', out)
        # New complete tree in place; aside + its dead content reclaimed.
        self.assertTrue(os.path.isfile(os.path.join(old, "sub", "mod.py")))
        self.assertFalse(os.path.exists(os.path.join(old, "old.py")))
        self.assertFalse(os.path.exists(os.path.join(self.live, heb.aside_name_for("honcho"))))

    def test_repair_when_source_tree_carries_a_stale_marker(self):
        """Live-host condition behind the failed=1 seen in the first
        post-deploy converge: the gateway restarted onto the committed
        generation, so the selected source trees legitimately carry a
        marker written by an earlier bridge. A completion-triggered
        re-bridge (live honcho partial) must overwrite the copied-in
        marker in the stage, not collide with O_EXCL."""
        self.make_pkg()
        with open(os.path.join(self.site, "honcho", heb.MARKER_NAME), "w") as fh:
            fh.write("stale pid 1\n")
        # live has a partial honcho (no marker): completion check fails.
        partial = os.path.join(self.live, "honcho")
        os.makedirs(partial)
        with open(os.path.join(partial, "__init__.py"), "w") as fh:
            fh.write("# truncated\n")
        with mock.patch.object(heb, "live_site", return_value=(self.live, None)):
            rc, out = self._run_main()
        self.assertEqual(rc, 0)
        self.assertIn('"action": "bridged"', out)
        with open(os.path.join(partial, heb.MARKER_NAME)) as fh:
            self.assertIn("pid", fh.read())  # overwritten, not left stale
        with open(os.path.join(partial, "sub", "mod.py")) as fh:
            self.assertEqual(fh.read(), "x = 1\n")


if __name__ == "__main__":
    unittest.main()
