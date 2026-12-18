#!/usr/bin/env python3
"""Bridge the honcho SDK into the dependency environment the RUNNING gateway
already activated (fix card t_0d641077, AC6).

Hermes activates a plugin dependency generation at process boot
(hermes_cli/plugins_loader.py: a gateway running when `hermes plugins enable`
committed a new generation keeps the old one). The honcho provider imports
`honcho` lazily per turn, so a gateway that booted before `hermes plugins
install --yes-deps` logged honcho-ai can never import it, and every hass/
discord turn writes zero messages to Honcho. Restarting the gateway from the
deploy is forbidden here (its cgroup hosts the kanban dispatcher and the
worker pool, per the scope guard in honcho_wiring.yaml).

honcho-ai is a pure-python wheel, so copying the package into the
site-packages directory the live process has ALREADY activated makes the
lazy import succeed on the next turn without touching the process. This is
additive-only and self-limiting: it no-ops once the live env carries the SDK
(any restart activates the committed generation, which always has it).

TRUST BOUNDARY (review r2 finding 3, review r3 hardening):
  - The helper runs as the owning Hermes user (honcho_wiring.yaml
    become_user), never as root. Every tree it touches belongs to that same
    user, so there is no privilege boundary an attacker could race across:
    a symlink swap could only retarget the owner's own readable/writable
    files. There is no ownership fix-up anywhere: files created by the copy
    already carry the owning user's uid/gid, so root never touches the tree
    and no ownership change can escape.
  - The script itself is root-owned 0444 under /usr/local/lib, so the
    unprivileged user cannot edit the code that validates its trees.
  - Confinement: the selected generation is confined to
    <hermes_home>/installs and the live target to <hermes_home> after full
    symlink resolution.
  - The copy is descriptor-relative from end. Each tree root is opened ONCE
    (O_DIRECTORY|O_NOFOLLOW) and every child operation is openat/fstatat/
    mkdirat-style against that already-opened fd. After the root fd exists,
    NO intermediate pathname is re-resolved, so a swap between any check
    and any traversal/open can only fail the atomic final-component
    O_NOFOLLOW open of the fd the code already trusts - it cannot retarget
    a read, write, or ownership operation into or out of another tree.
    Symlinks and special files are refused wherever they are found.
A refused tree exits 1: a crafted package symlink is a security event, not
a skip, and the deploy must fail loudly.

COMPLETENESS (PR#45 review 4974410349): the honcho/ presence check used to
short-circuit on ANY existing directory, and copy_tree_at wrote the package
straight into honcho/, so a run interrupted mid-copy left a partial tree
that every later deploy treated as complete - the gateway then had an SDK
that silently failed to import. Now each package is copied into a private
staging directory inside the live site-packages and renamed into place only
after the FULL copy succeeds, so the visible name is all-or-nothing. A
pre-existing partial honcho tree (no __init__.py at its root) is renamed
aside to .honcho-partial and re-copied; stale staging directories from
interrupted runs are removed.

Usage: honcho_env_bridge.py <hermes_home>
argv-safe: one validated path argument, no shell. stdout is a single JSON
record with no secrets. Exit 0 on skip/noop/bridged; 1 when the committed
generation itself lacks the SDK (install genuinely broken) or a containment
check refuses a crafted tree.
"""
from __future__ import annotations

import glob
import grp
import json
import os
import pwd
import re
import stat
import sys
from errno import ELOOP

ENV_RE = re.compile(r"(/[^ \t\r\n]*environments/[0-9a-f]+/venv/lib/(python3[^/ ]*)/site-packages)")

# PR#45 review 4974410349: marker for an in-flight staged install (a temp
# directory inside live site-packages, renamed into place only after the
# FULL copy succeeds) and for a partial honcho tree left behind by an
# interrupted legacy copy. Neither may ever import as a usable package:
# the "." prefix makes Python's path finder skip them entirely.
STAGE_PREFIX = ".honcho-stage-"
PARTIAL_RENAME = ".honcho-partial"
# Completion marker: written into the staging tree only AFTER the full copy
# succeeded, then published by atomic rename. Its presence inside honcho/
# is the truthful "installation complete" signal (regular file, created
# O_EXCL by this helper; a hostile same-user pre-creation could fake it, but
# the threat model already assumes the owner controls the tree - the marker
# removes the ACCIDENTAL partial-is-complete failure the reviewer flagged).
MARKER_NAME = ".honcho-bridge-complete"

O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)


class BridgeRefused(Exception):
    """A containment or symlink check rejected the tree."""


def race_hook(label: str) -> None:
    """Deterministic TOCTOU window marker (no-op in production).

    Called at every point between a pathname/fd check and the subsequent
    open, so the regression suite can poison the tree from inside the
    window instead of pre-poisoning it (review r3: static poisoning only
    proves the guard, not the between-check safety)."""


def emit(action: str, **fields) -> None:
    print(json.dumps({"action": action, **fields}))


def within(real_path: str, real_root: str) -> bool:
    return real_path == real_root or real_path.startswith(real_root + os.sep)


def live_site(hermes_home: str):
    try:
        raw = open(os.path.join(hermes_home, "gateway.pid")).read().strip()
        pid = raw
        if raw.startswith("{"):  # modern gateway.pid is a JSON record
            pid = str(json.loads(raw).get("pid", ""))
        if not pid.isdigit():
            return None, "bad-pid"
        maps_path = "/proc/%s/maps" % pid
        if not os.path.exists(maps_path):
            return None, "no-gateway-process"
        # Read the file FIRST, then match: searching line-by-line could split
        # a mapped path containing a space across lines and hand ENV_RE a
        # path fragment that never existed in the map.
        with open(maps_path, errors="replace") as fh:
            content = fh.read()
        m = ENV_RE.search(content)
        if m:
            return m.group(1), None
    except OSError:
        return None, "no-pid-file"
    return None, "live-env-not-in-maps"


def selected_site(hermes_home: str):
    """site-packages of a committed generation that carries the honcho SDK.

    facts.json is unprivileged-user content, so the resolved site path is
    confined to realpath(<hermes_home>/installs) before use.
    """
    installs = os.path.realpath(os.path.join(hermes_home, "installs"))
    candidates = []
    for facts in glob.glob(os.path.join(hermes_home, "installs", "*", "facts.json")):
        try:
            with open(facts) as fh:
                env = json.load(fh).get("packages", {}).get("venv", {}).get("environment")
        except (OSError, ValueError):
            continue
        if not env:
            continue
        # facts.json may store the env path with or without the trailing
        # /venv (selected_venv() returns .../<id>/venv), so try both.
        for base in (env, os.path.join(env, "venv")):
            for site in glob.glob(os.path.join(base, "lib", "python3*", "site-packages")):
                real_site = os.path.realpath(site)
                if not within(real_site, installs):
                    raise BridgeRefused("selected site-packages escapes installs containment")
                if not os.path.islink(site):
                    candidates.append(real_site)
    for site in candidates:
        if os.path.isdir(os.path.join(site, "honcho")):
            return site, None
    if candidates:
        return None, "selected-env-missing-sdk"
    return None, "no-committed-generation"


def validate_tree(root: str, what: str) -> None:
    """Policy check: reject symlinks, escapes, and special files inside a
    package tree. This is a fast pre-flight on the pathname; the actual
    safety guarantee comes from copy_tree_at, which never re-resolves a
    pathname and applies the same refusals from the opened directory
    descriptors."""
    real_root = os.path.realpath(root)
    if os.path.islink(root):
        raise BridgeRefused("%s is a symlink" % what)
    for dirpath, dirnames, filenames in os.walk(root):
        for name in list(dirnames) + filenames:
            p = os.path.join(dirpath, name)
            if os.path.islink(p):
                raise BridgeRefused("symlink inside %s: %s" % (what, p))
            if not within(os.path.realpath(p), real_root):
                raise BridgeRefused("escape outside %s: %s" % (what, p))
            st = os.lstat(p)
            if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                raise BridgeRefused("special file inside %s: %s" % (what, p))


def open_dir(path: str, what: str) -> int:
    """Open a tree root from a pathname without following a final symlink.

    The returned fd is the only handle later code uses for this tree, so no
    component of `path` is ever resolved again after this call."""
    try:
        fd = os.open(path, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
    except OSError as exc:
        raise BridgeRefused("%s cannot be opened as a real directory: %s (%s)"
                            % (what, path, exc.strerror)) from exc
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode):
        os.close(fd)
        raise BridgeRefused("%s is not a directory: %s" % (what, path))
    return fd


def open_dir_at(dirfd: int, name: str, what: str) -> int:
    """openat-style child directory open: resolves `name` relative to the
    trusted dirfd only, and O_NOFOLLOW refuses a link swapped in after any
    earlier listing/stat of the same name."""
    try:
        fd = os.open(name, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=dirfd)
    except OSError as exc:
        raise BridgeRefused("%s cannot be opened as a real directory: %s (%s)"
                            % (what, name, exc.strerror)) from exc
    return fd


def has_completion_marker(dirfd: int) -> bool:
    """True only when the tree carries the marker this helper writes after a
    FULL copy succeeded (regular file; a symlink marker does not count)."""
    try:
        st = os.stat(MARKER_NAME, dir_fd=dirfd, follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def honcho_complete(live_fd: int) -> bool:
    """Truthful completion check for the honcho package (review 4974410349).

    A bare honcho/ directory is NOT proof of a usable SDK: an interrupted
    legacy copy leaves a partial tree. Only a real directory (not a symlink)
    carrying the marker written after a full copy counts as complete."""
    try:
        st = os.stat("honcho", dir_fd=live_fd, follow_symlinks=False)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        return False
    fd = os.open("honcho", os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=live_fd)
    try:
        return has_completion_marker(fd)
    finally:
        os.close(fd)


def aside_name_for(final_name: str) -> str:
    """Dot-prefixed, per-package name a superseded tree is renamed to just
    before the staged copy takes its place. Deleted immediately after the
    publish rename; reclaimed on the next run if a crash left it behind."""
    return "%s.%s" % (PARTIAL_RENAME, final_name)


def clear_partial_asides(live_fd: int) -> list:
    """Remove the helper's own dot-prefixed leftovers before staging.

    Stale .honcho-stage-* dirs (copy interrupted after the mkdir, before the
    publish rename) and .honcho-partial.* asides (publish interrupted
    between the rename-aside and the rename-in - the visible name was then
    briefly empty, so the aside is dead weight once the new tree is in
    place) are reclaimed here. Only names matching this helper's own
    prefixes are touched, and only regular files / real dirs (contents of
    dirs the helper itself wrote, so the fd-relative wipe is safe)."""
    removed = []
    with os.scandir(live_fd) as it:
        names = sorted(e.name for e in it)
    for name in names:
        if not (name.startswith(STAGE_PREFIX) or name.startswith(PARTIAL_RENAME + ".")):
            continue
        try:
            st = os.stat(name, dir_fd=live_fd, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not (
                stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
            # Never follows a symlink and never deletes specials; a foreign
            # object at our old name is reported, and the copy fails loudly
            # when the mkdir/rename later collides with it.
            raise BridgeRefused("cannot reclaim %s: not a plain dir/file" % name)
        if stat.S_ISDIR(st.st_mode):
            rmtree_at(live_fd, name)
        else:
            os.unlink(name, dir_fd=live_fd)
        removed.append(name)
    return removed


def rmtree_at(dirfd: int, name: str) -> None:
    """Remove a plain directory tree relative to dirfd without ever
    re-resolving a pathname or following a symlink at any level."""
    def _rm_children(fd: int) -> None:
        with os.scandir(fd) as it:
            entries = sorted((e.name for e in it))
        for child in entries:
            st = os.stat(child, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(st.st_mode):
                cfd = os.open(child, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW,
                              dir_fd=fd)
                try:
                    _rm_children(cfd)
                finally:
                    os.close(cfd)
                os.rmdir(child, dir_fd=fd)
            else:
                os.unlink(child, dir_fd=fd)

    fd = os.open(name, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=dirfd)
    try:
        _rm_children(fd)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=dirfd)


def publish_staged(live_fd: int, stage_name: str, final_name: str) -> None:
    """Atomically move a fully-copied, marker-bearing staging tree onto the
    visible package name.

    The superseded tree is renamed aside ONLY after the stage copy is
    complete, and the stage rename-in happens before the aside is deleted,
    so at no instant is the visible name holding content that was written
    partially. A crash in the two-rename window leaves the aside (.honcho-
    partial.<name>); the next run reclaims it in clear_partial_asides."""
    aside = aside_name_for(final_name)
    try:
        os.stat(aside, dir_fd=live_fd, follow_symlinks=False)
        raise BridgeRefused("cannot publish %s: %s still present" % (final_name, aside))
    except FileNotFoundError:
        pass
    swapped = False
    try:
        os.rename(final_name, aside, src_dir_fd=live_fd, dst_dir_fd=live_fd)
        swapped = True
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise BridgeRefused("cannot move superseded %s aside (%s)"
                            % (final_name, exc.strerror)) from exc
    if swapped:
        # A crafted symlink or plain file squatting at the visible package
        # name is a security event (same rule as the source-tree refusals),
        # not something to hide by moving it: put it back and fail loudly.
        st_aside = os.stat(aside, dir_fd=live_fd, follow_symlinks=False)
        if not stat.S_ISDIR(st_aside.st_mode):
            os.rename(aside, final_name, src_dir_fd=live_fd, dst_dir_fd=live_fd)
            raise BridgeRefused("refusing to replace non-directory %s" % final_name)
    try:
        os.rename(stage_name, final_name, src_dir_fd=live_fd, dst_dir_fd=live_fd)
    except OSError as exc:
        if swapped:
            os.rename(aside, final_name, src_dir_fd=live_fd, dst_dir_fd=live_fd)
        raise BridgeRefused("cannot publish staged %s (%s)" % (final_name, exc.strerror)) from exc
    if swapped:
        rmtree_at(live_fd, aside)


def copy_tree_at(src_fd: int, dst_fd: int) -> None:
    """Recursive descriptor-relative copy (openat-style end to end).

    Every child operation (stat, open, mkdir) resolves ONLY against a
    dirfd already opened with O_DIRECTORY|O_NOFOLLOW, and every final
    component open carries O_NOFOLLOW. An entry swapped to a symlink at any
    instant between the parent's listing and the child's open therefore
    fails that open (ELOOP) instead of being read or written through; no
    intermediate pathname is re-resolved after validation, and no ownership
    change is attempted (the process is the same user that owns both
    trees)."""
    with os.scandir(src_fd) as it:
        entries = sorted((e.name for e in it))
    for name in entries:
        try:
            st = os.stat(name, dir_fd=src_fd, follow_symlinks=False)
        except OSError:
            # Entry vanished between scandir and fstatat; nothing to copy.
            continue
        mode = st.st_mode
        if stat.S_ISLNK(mode):
            raise BridgeRefused("symlink in source tree: %s" % name)
        # TOCTOU window: the listing/fstatat is done; any swap from here
        # until the child opens below can only be met by the atomic
        # final-component O_NOFOLLOW open on the trusted dirfd.
        race_hook(name)
        if stat.S_ISDIR(mode):
            child_src = open_dir_at(src_fd, name, "source subdir")
            try:
                try:
                    os.mkdir(name, mode=stat.S_IMODE(mode), dir_fd=dst_fd)
                except FileExistsError:
                    pass  # merged into an existing dest dir opened below
                except OSError as exc:
                    raise BridgeRefused("cannot create destination dir %s (%s)"
                                        % (name, exc.strerror)) from exc
                child_dst = open_dir_at(dst_fd, name, "destination subdir")
                try:
                    copy_tree_at(child_src, child_dst)
                finally:
                    os.close(child_dst)
            finally:
                os.close(child_src)
        elif stat.S_ISREG(mode):
            try:
                sfd = os.open(name, os.O_RDONLY | O_NOFOLLOW, dir_fd=src_fd)
            except OSError as exc:
                if exc.errno == ELOOP:
                    raise BridgeRefused("source entry swapped to a symlink: %s" % name) from exc
                # A vanished/unreadable regular entry still passed the
                # fstatat checks; skip it like the previous copytree path
                # did. Only link swaps and specials are refused outright.
                continue
            with os.fdopen(sfd, "rb") as fh:
                data = fh.read()
            try:
                dfd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | O_NOFOLLOW,
                              stat.S_IMODE(mode), dir_fd=dst_fd)
            except OSError as exc:
                if exc.errno == ELOOP:
                    raise BridgeRefused("destination entry swapped to a symlink: %s" % name) from exc
                raise
            with os.fdopen(dfd, "wb") as out:
                out.write(data)
            # No ownership fix-up: the process runs as the owning user, so
            # the copy already carries the uid/gid the live tree expects.
        else:
            raise BridgeRefused("special file in source tree: %s" % name)


def main(argv):
    if len(argv) != 2 or not os.path.isabs(argv[1]):
        emit("error", reason="usage: honcho_env_bridge.py <absolute hermes_home>")
        return 1
    hermes_home = argv[1].rstrip("/")
    if os.path.islink(hermes_home):
        emit("error", reason="hermes_home is a symlink")
        return 1
    home_real = os.path.realpath(hermes_home)
    try:
        live, err = live_site(hermes_home)
        if live is None:
            emit("skip", reason=err)
            return 0
        live_dir = os.path.realpath(live)
        if os.path.islink(live) or not within(live_dir, home_real):
            raise BridgeRefused("live site-packages escapes hermes_home containment")
        sel, err = selected_site(hermes_home)
        if sel is None:
            if err == "selected-env-missing-sdk":
                emit("error", reason=err)
                return 1
            emit("skip", reason=err)
            return 0
        live_fd = open_dir(live_dir, "live site-packages")
        try:
            # Reclaim our own leftovers (interrupted stage dirs, crash
            # asides) BEFORE deciding anything, so a noop pass still
            # garbage-collects the debris of a killed earlier run.
            cleared = clear_partial_asides(live_fd)
            if honcho_complete(live_fd):
                # Only a tree THIS helper published in full (marker present)
                # counts as complete. A partial honcho/ from an interrupted
                # legacy copy falls through and is replaced below.
                if cleared:
                    emit("repaired", live=live, reclaimed=cleared)
                emit("noop", live=live)
                return 0
            st = os.fstat(live_fd)
            copied = []
            for name in sorted(os.listdir(sel)):
                if name == "honcho" or name.startswith("honcho_ai-"):
                    src = os.path.join(sel, name)
                    validate_tree(src, "source %s" % name)
                    race_hook("root:" + name)  # window between guard and open
                    # From here on the trees move by fd only: the src root
                    # and the dst root are each resolved exactly once, so a
                    # later swap of any pathname cannot retarget a read,
                    # write, or ownership change outside these fds.
                    src_fd = open_dir(src, "source %s" % name)
                    # Review 4974410349: copy into a private staging name
                    # and publish by rename ONLY after the full copy plus
                    # the completion marker succeed, so an interrupted run
                    # can never leave the visible package half-written.
                    stage_name = "%s%s.%d" % (STAGE_PREFIX, name, os.getpid())
                    try:
                        try:
                            os.mkdir(stage_name, mode=0o755, dir_fd=live_fd)
                        except FileExistsError:
                            raise BridgeRefused(
                                "staging name already exists: %s" % stage_name)
                        except OSError as exc:
                            raise BridgeRefused("cannot create staging root %s (%s)"
                                                % (stage_name, exc.strerror)) from exc
                        race_hook("dstroot:" + name)  # window between mkdir and open
                        stage_fd = open_dir_at(live_fd, stage_name, "staging root")
                        try:
                            copy_tree_at(src_fd, stage_fd)
                            # O_TRUNC (not O_EXCL): when the selected
                            # generation IS the live one (gateway already
                            # activated the committed env), the source tree
                            # legitimately carries a marker from a previous
                            # bridge; the stage copy overwrites it with the
                            # current pid line. A fresh stage tree gets it
                            # created normally.
                            with os.fdopen(os.open(MARKER_NAME, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                                                   0o644, dir_fd=stage_fd), "w") as fh:
                                fh.write("bridged by honcho_env_bridge.py pid %d\n" % os.getpid())
                        finally:
                            os.close(stage_fd)
                        publish_staged(live_fd, stage_name, name)
                    finally:
                        os.close(src_fd)
                    # Defensive: only a successfully published stage tree
                    # carried its marker out of publish_staged.
                    fd_check = open_dir_at(live_fd, name, "published root")
                    try:
                        if not has_completion_marker(fd_check):
                            raise BridgeRefused("published %s lacks completion marker" % name)
                    finally:
                        os.close(fd_check)
                    copied.append(name)
            if cleared:
                emit("repaired", live=live, reclaimed=cleared)
        finally:
            os.close(live_fd)
    except BridgeRefused as exc:
        emit("error", reason="refused: %s" % exc)
        return 1
    try:
        owner = pwd.getpwuid(st.st_uid).pw_name
        group = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        owner, group = str(st.st_uid), str(st.st_gid)
    emit("bridged", live=live, selected=sel, copied=copied, owner=owner, group=group)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
