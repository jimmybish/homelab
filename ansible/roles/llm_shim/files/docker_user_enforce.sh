#!/bin/bash
# llm-shim DOCKER-USER enforcement (PR#40 review finding 4880427841).
# UFW INPUT rules do NOT gate Docker's published bridge port: DNAT in
# nat PREROUTING hands the packet to FORWARD, which never consults INPUT.
# This script converges the service-scoped pre-Docker forwarding filter for
# the published shim port, mirroring the proven kanban-ui pattern
# (roles/kanban_ui/files/docker_user_enforce.sh, PR#13 rounds 4-18): a
# dedicated DOCKER-USER-LLMSHIM chain (ACCEPT in-lo, ACCEPT Docker-internal
# bridge sources, ACCEPT the configured LAN CIDR, terminal DROP) plus a jump
# at the head of DOCKER-USER matching ONLY the published host tuple via
# conntrack (--ctorigdst/--ctorigdstport -- no container-IP dependency, so
# the restriction survives a Compose recreate that reassigns the container
# address), so no other container, network, or host service is affected.
#
# Allowed sources and why:
#   * -i lo: host-originated path (the role's own readiness probes; also
#     Docker's documented first rule).
#   * 172.16.0.0/12: the container hairpin path. honcho's deriver calls the
#     shim over the host LAN address, which DNATs and traverses FORWARD with
#     a Docker-internal source -- this is the service's PRIMARY consumer.
#   * $LLM_SHIM_ALLOW_CIDR (optional, vaulted LAN CIDR from the role): the
#     documented LAN clients the UFW source pin was always meant to cover.
#   * everything else: DROP.
#
# Invoked by:
#   1. the llm_shim Ansible role (deploy convergence + drift check), and
#   2. llm-shim-docker-user.service (Type=oneshot After=docker.service
#      PartOf=docker.service, and Wants=llm-shim-docker-user.service from
#      the docker.service.d drop-in so the daemon's own start pulls it in --
#      the kanban-ui r8 lesson), Docker's documented mitigation for user
#      rules lost when the daemon recreates DOCKER-USER at startup (boot,
#      and every daemon restart/upgrade re-fires the unit):
#      https://docs.docker.com/engine/network/packet-filtering-firewalls/
#
# Configuration arrives via the environment (never interpolated into shell
# syntax by the caller): LLM_SHIM_CONTAINER, LLM_SHIM_PORT,
# LLM_SHIM_HOST_IP (the published host address; required by every mode
# except --teardown), LLM_SHIM_ALLOW_CIDR (optional IPv4 CIDR of LAN
# clients). The container address is resolved from the live Docker API for
# log messages ONLY; the permanent matchers never embed it and no decision
# depends on it (PR#40 finding 4906770948).
#
# Modes:
#   --pre-lock: install the fail-closed PRE-PUBLISH lockdown BEFORE the
#     container publishes its port: a DROP at DOCKER-USER position 1
#     matching the ORIGINAL host destination/port tuple (post-DNAT packets
#     only expose the container address, so the original tuple is matched
#     via conntrack --ctorigdst/--ctorigdstport). Needs no container IP and
#     no Docker API: the role runs this ahead of the Compose build/up tasks
#     so the readiness wait and any earlier failure can never leave the
#     freshly published port reachable from non-LAN, non-Docker sources.
#     Idempotent ONLY when an exact copy is the FIRST effective rule in
#     DOCKER-USER; any other head rule forces a fresh position-1 insert. A
#     live managed jump (steady state) makes the lockdown unnecessary and
#     the run is a no-op. Survives every mid-play failure; cleared ONLY by
#     a successful converge (after the managed jump+chain verify live) or
#     --teardown.
#   enforce (default): idempotent converge; exit 0 always unless an
#     iptables operation itself fails. The ruleset is pinned to the fixed
#     published host tuple via conntrack, so it installs WITHOUT a running
#     container (PR#40 finding 4906770948): the boot-time oneshot
#     (RemainAfterExit=yes) must not exit green with the port unrestricted
#     when the container starts late -- a later container start never reruns
#     the unit, so the guard must land at boot regardless. Reconvergence is
#     FAIL-CLOSED: before the stale jump is removed, a temporary
#     service-scoped DROP matching the same original host tuple (-m comment
#     llm-shim-guard) is inserted at DOCKER-USER position 1, so the
#     published port stays DROP'd for every source THROUGHOUT the
#     delete/flush/append/insert sequence. The guard is deleted ONLY after
#     the jump+chain set verifies live; any mid-script failure exits
#     non-zero with the guard still in place (restriction stays ON).
#   --check: exit 0 when every managed rule is live IN THE EXPECTED
#     POSITION/ORDER (managed jump first in DOCKER-USER, private chain
#     exactly the ordered RULES), 42 otherwise -- including when the
#     container is absent AND the rules are not live. Container presence is
#     deliberately NOT consulted: unrestricted + container-absent is drift,
#     not health, and once enforce installs without a container the green
#     check must not depend on the container coming up.
#   --teardown: remove every jump into the chain (any destination variant),
#     any leftover llm-shim-guard DROP and any leftover llm-shim-prelock
#     DROP, then flush + unregister the chain. Designed to run via
#     ansible.builtin.script pushed from the role's files/: the absent-state
#     playbook path deletes the installed copy at /usr/local/sbin, so
#     repeatable cleanup must not depend on it. Fully rc-tolerant: missing
#     chain, no jumps, and even a missing DOCKER-USER chain exit 0 while
#     still removing any leftover rules it can find.
#
# Fault injection (TEST ONLY): LLM_SHIM_TEST_FAIL_AFTER=guard|delete|flush|
# append|insert makes the script exit 1 immediately after that stage
# completes, emulating a mid-script iptables failure so the fail-closed
# property can be proven live. Unset/empty in every production invocation.
set -uo pipefail

# The pre-lock and teardown modes never resolve the container, so they must
# not require variables only the converge path consumes. LLM_SHIM_HOST_IP is
# required by --pre-lock, enforce and --check; deliberately NOT by
# --teardown, which matches lockdowns by comment alone.
if [ "${1:-}" != "--teardown" ]; then
  : "${LLM_SHIM_HOST_IP:?LLM_SHIM_HOST_IP must be set}"
  case "$LLM_SHIM_HOST_IP" in
    (*[!0-9.]*|'') echo "invalid host ip" >&2; exit 2 ;;
  esac
fi
: "${LLM_SHIM_CONTAINER:?LLM_SHIM_CONTAINER must be set}"
: "${LLM_SHIM_PORT:?LLM_SHIM_PORT must be set}"
case "$LLM_SHIM_PORT" in (*[!0-9]*|'') echo "invalid port" >&2; exit 2 ;; esac
# Optional LAN allow CIDR: strict IPv4 CIDR (address[/prefix]) so a stray
# space, quoting artifact, or shell metacharacter is a usage error, never a
# malformed iptables argument.
LLM_SHIM_ALLOW_CIDR="${LLM_SHIM_ALLOW_CIDR:-}"
if [ -n "$LLM_SHIM_ALLOW_CIDR" ]; then
  case "$LLM_SHIM_ALLOW_CIDR" in
    (*[!0-9./]* | .* | *. | */ | */*/* | *..*)
      echo "invalid allow cidr" >&2; exit 2 ;;
  esac
  # Exactly four dot-separated numeric octets, optional /0-/32 prefix.
  addr="${LLM_SHIM_ALLOW_CIDR%%/*}"
  case "$LLM_SHIM_ALLOW_CIDR" in
    */*) prefix="${LLM_SHIM_ALLOW_CIDR#*/}" ;;
    *) prefix="32" ;;
  esac
  octets=${addr//[^.]/}
  if [ "${#octets}" -ne 3 ]; then
    echo "invalid allow cidr" >&2; exit 2
  fi
  case "$prefix" in
    (*[!0-9]* | '') echo "invalid allow cidr" >&2; exit 2 ;;
  esac
  if [ "$prefix" -gt 32 ]; then
    echo "invalid allow cidr" >&2; exit 2
  fi
  IFS=. read -r o1 o2 o3 o4 _ <<EOF
$addr
EOF
  for o in "$o1" "$o2" "$o3" "$o4"; do
    if [ -z "$o" ] || [ "$o" -gt 255 ]; then
      echo "invalid allow cidr" >&2; exit 2
    fi
  done
fi
case "${LLM_SHIM_TEST_FAIL_AFTER:-}" in
  (''|guard|delete|flush|append|insert) ;;
  (*) echo "invalid LLM_SHIM_TEST_FAIL_AFTER" >&2; exit 2 ;;
esac

# -w serialises against Docker's own concurrent rule writes (observed live
# on this host family: per-command iptables-nft calls race with the daemon
# during container bring-up). 30s covers daemon-start bursts.
ipt() { iptables -w 30 "$@"; }

CHAIN=DOCKER-USER-LLMSHIM
JUMP_COMMENT=llm-shim-jump
GUARD_COMMENT=llm-shim-guard
PRELOCK_COMMENT=llm-shim-prelock
# Each entry is "<chain> <rulespec>" (no -A/-C flag) so the same string
# serves both `ipt -A ${r}` and `ipt -C ${r}` without re-quoting. Order is
# load-bearing (verified positionally below): lo, Docker-internal bridge
# sources, optional LAN CIDR, terminal DROP.
RULES=(
  "${CHAIN} -i lo -j ACCEPT -m comment --comment llm-shim-hostpath"
  "${CHAIN} -s 172.16.0.0/12 -j ACCEPT -m comment --comment llm-shim-docker"
)
if [ -n "$LLM_SHIM_ALLOW_CIDR" ]; then
  RULES+=("${CHAIN} -s ${LLM_SHIM_ALLOW_CIDR} -j ACCEPT -m comment --comment llm-shim-lan")
fi
RULES+=("${CHAIN} -j DROP -m comment --comment llm-shim-deny")

if [ "${1:-}" = "--teardown" ]; then
  # Runs WITHOUT resolving the container IP: stale jumps (older container
  # address) must be removable after the container is already gone. Match on
  # the chain name only. Rule text from iptables -S is word-split on purpose.
  removed=0
  while read -r r; do
    [ -n "$r" ] || continue
    # shellcheck disable=SC2086  # rule spec must be separate argv words
    ipt -D DOCKER-USER ${r#-A DOCKER-USER } || true
    removed=1
  done < <(ipt -S DOCKER-USER | grep -- "-j ${CHAIN}$" || true)
  # A fail-closed guard or pre-publish lockdown surviving an aborted play
  # must not outlive the service (and must not black-hole any future
  # service reusing the port tuple).
  while read -r r; do
    [ -n "$r" ] || continue
    # shellcheck disable=SC2086  # rule spec must be separate argv words
    ipt -D DOCKER-USER ${r#-A DOCKER-USER } || true
    removed=1
  done < <(ipt -S DOCKER-USER | grep -- "--comment ${GUARD_COMMENT} " || true)
  while read -r r; do
    [ -n "$r" ] || continue
    # shellcheck disable=SC2086  # rule spec must be separate argv words
    ipt -D DOCKER-USER ${r#-A DOCKER-USER } || true
    removed=1
  done < <(ipt -S DOCKER-USER | grep -- "--comment ${PRELOCK_COMMENT} " || true)
  if ipt -n -L "${CHAIN}" >/dev/null 2>&1; then
    ipt -F "${CHAIN}" && ipt -X "${CHAIN}"
    removed=1
  fi
  if [ "$removed" = 1 ]; then
    echo "torn down ${CHAIN} (jumps + guard + prelock + chain)"
  else
    echo "no ${CHAIN} rules present"
  fi
  exit 0
fi

resolve_ip() {
  docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' \
    "$LLM_SHIM_CONTAINER" 2>/dev/null | awk '{print $1}'
}

# Pre-lock and --check modes never depend on Docker at all: the container
# may not exist yet (first deploy) or may be stopped (boot gap), and the
# managed ruleset is host-tuple pinned, so neither the lockdown nor the
# liveness verdict needs a container address (PR#40 finding 4906770948).
# The boot-race wait is for the converge path only, where a container
# starting alongside the daemon is transient and worth resolving for the
# log line; an unresolved container does NOT block installation.
PRELOCK_MODE=0
if [ "${1:-}" = "--pre-lock" ]; then
  PRELOCK_MODE=1
fi

ip=""
if [ "$PRELOCK_MODE" = 0 ] && [ "${1:-}" != "--check" ]; then
  ip=$(resolve_ip)
  if [ -z "$ip" ]; then
    # Boot-race tolerance (systemd path): the container (restart policy
    # unless-stopped) comes up alongside the daemon; give it up to 30s for
    # an accurate log line only -- an empty $ip falls through to the normal
    # converge path below, so the published tuple is never left
    # unrestricted waiting on a container that may start much later.
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      sleep 3
      ip=$(resolve_ip)
      [ -n "$ip" ] && break
    done
  fi
fi

# Shared matcher for the jump and the transient guard. Pinned to the
# ORIGINAL host destination/port via conntrack (the kanban-ui round-18
# lesson): DOCKER-USER evaluates after nat PREROUTING, so only conntrack
# exposes the pre-DNAT tuple, and the host address + published port are
# fixed by the Compose ports mapping regardless of which container address
# Docker assigns. --ctdir ORIGINAL is load-bearing, not cosmetic: conntrack
# matches the original tuple in BOTH directions, and a container->client
# REPLY packet carries the client's ephemeral port as its destination --
# when that port happens to equal the published port, a direction-blind
# --dport match would drag replies into the chain, where the source-based
# ACCEPTs never match (source is the container) and the terminal DROP kills
# the established session. ORIGINAL-only keeps replies passing. Blast radius
# is exactly one service tuple: traffic to any other published address/port,
# or any transit flow that never DNATs to this host tuple, never matches.
# Bare --ctorigdst address (no /32) so the rendered spec round-trips
# byte-identically through `iptables -S` on iptables-nft.
tuple_spec() {
  echo "-p tcp -m tcp --dport ${LLM_SHIM_PORT} -m conntrack --ctdir ORIGINAL --ctorigdst ${LLM_SHIM_HOST_IP} --ctorigdstport ${LLM_SHIM_PORT}"
}

jump_spec() {
  echo "$(tuple_spec) -m comment --comment ${JUMP_COMMENT}"
}

guard_spec() {
  echo "$(tuple_spec) -m comment --comment ${GUARD_COMMENT} -j DROP"
}

# Pre-publish lockdown: matches the ORIGINAL host destination/port. Bare
# --ctorigdst address (no /32) so the inserted spec is byte-identical to the
# `iptables -S` rendering, keeping exact-copy comparisons and deletions
# trivially exact.
prelock_spec() {
  echo "-p tcp -m tcp --dport ${LLM_SHIM_PORT} -m conntrack --ctorigdst ${LLM_SHIM_HOST_IP} --ctorigdstport ${LLM_SHIM_PORT} -m comment --comment ${PRELOCK_COMMENT} -j DROP"
}

# Canonical order-insensitive key for one rule spec: rule ORDER within the
# chain is compared strictly (that is the position property), but OPTION
# ORDER WITHIN one rule is normalised away because `iptables -S` token
# order has varied across backends; the guaranteed invariant is the
# kernel's rule-equivalence semantics. Normalisation BUNDLES each known
# single-operand option with its operand (option=operand) BEFORE sorting, so
# the sort permutes whole option/operand PAIRS, never bare tokens (the
# kanban-ui round-15 lesson: a bare token sort let a foreign jump named
# like a comment collide with the guard/jump keys). Only options our
# managed rules use are paired; any other token stays bare. set -f in the
# subshell keeps token expansion glob-safe.
norm_rule() {
  # shellcheck disable=SC2086  # $1 is deliberately word-split into tokens
  (
    set -f
    # shellcheck disable=SC2086  # word-splitting is the point of $1 here
    set -- $1
    out=()
    while [ "$#" -gt 0 ]; do
      case $1 in
        (-j | -m | -p | -s | -d | -i | -o | --comment | --dport | --sport | --ctdir | --ctorigdst | --ctorigdstport)
          # Bundle the option with its operand; a trailing option with no
          # operand encodes as "opt=" (a value no real rule can carry).
          out+=("$1=${2-}")
          shift
          [ "$#" -gt 0 ] && shift
          ;;
        (*)
          out+=("$1")
          shift
          ;;
      esac
    done
    if [ "${#out[@]}" -gt 0 ]; then
      printf '%s\n' "${out[@]}" | LC_ALL=C sort | tr '\n' ' '
    fi
  )
}

# POSITION verification, not mere existence (the kanban-ui round-8 lesson):
# `iptables -C` answers "does this rule exist", so a RETURN/ACCEPT injected
# BEFORE the managed jump -- or an extra/reordered rule in the private chain
# -- would leave existence-only checks green while foreign sources bypassed
# the restriction. This verifier compares the live `iptables -S` rendering
# against the EXPECTED ORDERED ruleset instead:
#   * DOCKER-USER: the managed jump must be the FIRST rule once exact
#     transient-guard copies and exact pre-publish lockdown copies (the only
#     shapes this script inserts, matched token-for-token) are skipped.
#     Anything evaluated ahead of it is drift.
#   * private chain: exactly the RULES entries, in RULES order.
# -P/-N header lines from -S are skipped.
managed_state_live() {
  local norm_guard norm_prelock norm_jump norm_rules=() key line i seen_jump r
  norm_guard=$(norm_rule "$(guard_spec)")
  norm_prelock=$(norm_rule "$(prelock_spec)")
  norm_jump=$(norm_rule "$(jump_spec) -j ${CHAIN}")
  for r in "${RULES[@]}"; do
    norm_rules+=("$(norm_rule "${r#"${CHAIN}" }")")
  done
  seen_jump=0
  while IFS= read -r line; do
    case "$line" in
      (-P\ *|-N\ *) continue ;;
    esac
    key=$(norm_rule "${line#-A DOCKER-USER }")
    [ "$key" = "$norm_guard" ] && continue
    [ "$key" = "$norm_prelock" ] && continue
    # First non-guard rule must BE the managed jump (position check).
    [ "$key" = "$norm_jump" ] || return 1
    seen_jump=1
    break
  done < <(ipt -S DOCKER-USER 2>/dev/null)
  # The jump must be present AND first: an empty DOCKER-USER, a missing
  # chain, or a guard-only residue (-S yields no jump line) must fail.
  [ "$seen_jump" = 1 ] || return 1
  i=0
  while IFS= read -r line; do
    case "$line" in
      (-P\ *|-N\ *) continue ;;
    esac
    [ "$i" -lt "${#norm_rules[@]}" ] || return 1  # extra rule beyond managed set
    key=$(norm_rule "${line#-A "${CHAIN}" }")
    [ "$key" = "${norm_rules[$i]}" ] || return 1
    i=$((i + 1))
  done < <(ipt -S "${CHAIN}" 2>/dev/null)
  [ "$i" -eq "${#norm_rules[@]}" ] || return 1  # missing rule(s)
  return 0
}

if [ "${1:-}" = "--check" ]; then
  managed_state_live && exit 0
  exit 42
fi

# Delete every DOCKER-USER rule carrying the given comment (guard or
# pre-publish lockdown copies). Used only on paths where the restriction is
# redundant (jump live and verified): a copy that refuses to delete must
# make the caller fail, never report convergence while legitimate sources
# stay DROP'd. Rule text from iptables -S is word-split on purpose.
sweep_comment() {
  local comment="$1" r
  while read -r r; do
    [ -n "$r" ] || continue
    # shellcheck disable=SC2086  # rule spec must be separate argv words
    ipt -D DOCKER-USER ${r#-A DOCKER-USER } || return 1
  done < <(ipt -S DOCKER-USER | grep -- "--comment ${comment} " || true)
  if ipt -S DOCKER-USER | grep -q -- "--comment ${comment} "; then
    return 1
  fi
  return 0
}

# PRE-PUBLISH LOCKDOWN: the role invokes this mode BEFORE the Compose
# build/up tasks, so the port is never published without a DROP already
# covering the original host tuple. Runs without the container being up.
# Every subsequent failure path of the play -- including a failed Compose
# readiness wait -- leaves the lockdown in place: fail-closed.
if [ "$PRELOCK_MODE" = 1 ]; then
  if managed_state_live; then
    # Steady state: the managed jump (whose chain ends in the terminal DROP
    # and pins the ORIGINAL host tuple, not a container address) already
    # restricts the tuple across a Compose recreate; installing a lockdown
    # here would make every converge play permanently non-idempotent.
    echo "pre-publish lockdown not needed; managed DOCKER-USER ruleset live"
    exit 0
  fi
  norm_want=$(norm_rule "$(prelock_spec)")
  # Idempotency is POSITIONAL: netfilter evaluates DOCKER-USER in order, so
  # only an exact copy AT the head is a no-op; any other head rule (or none)
  # re-arms a fresh position-1 DROP. Duplicate copies from repeated re-arms
  # are harmless (all are DROPs on an equal matcher) and are comment-swept
  # by every converge success path and by --teardown.
  first_rule=""
  while IFS= read -r line; do
    case "$line" in
      (-P\ *|-N\ *) continue ;;
    esac
    first_rule="${line#-A DOCKER-USER }"
    break
  done < <(ipt -S DOCKER-USER 2>/dev/null)
  if [ -n "$first_rule" ] && [ "$(norm_rule "$first_rule")" = "$norm_want" ]; then
    echo "pre-publish lockdown already installed for ${LLM_SHIM_HOST_IP}:${LLM_SHIM_PORT}"
    exit 0
  fi
  # Single xtables-locked insertion at position 1, ahead of everything, so
  # the tuple is restricted from the instant this returns until converge
  # verifies the managed set.
  # shellcheck disable=SC2046  # $(prelock_spec) is deliberately word-split into argv
  ipt -I DOCKER-USER 1 $(prelock_spec) || exit 1
  echo "pre-publish lockdown installed for ${LLM_SHIM_HOST_IP}:${LLM_SHIM_PORT}"
  exit 0
fi

# Shared suffix for enforce-mode log lines: cites the fixed published host
# tuple (what the rules actually match) and labels the container address as
# informational only.
container_note() {
  if [ -n "$ip" ]; then
    echo "container ${ip}"
  else
    echo "container absent"
  fi
}

if managed_state_live; then
  # Exact managed state already live: touch nothing (byte-stable rerun).
  # A leftover guard or pre-publish lockdown from an earlier failed run is
  # still worth clearing -- both redundantly DROP the legitimate sources
  # while the jump is live.
  sweep_comment "$GUARD_COMMENT" || {
    echo "stale guard removal did not take effect" >&2
    exit 1
  }
  sweep_comment "$PRELOCK_COMMENT" || {
    echo "stale pre-publish lockdown removal did not take effect" >&2
    exit 1
  }
  echo "DOCKER-USER-LLMSHIM already converged for ${LLM_SHIM_HOST_IP}:${LLM_SHIM_PORT} ($(container_note))"
  exit 0
fi

# Chain must exist before anything jumps to it.
ipt -n -L "${CHAIN}" >/dev/null 2>&1 || ipt -N "${CHAIN}" || exit 1

# FAIL-CLOSED RECONVERGENCE (the kanban-ui round-5/6 lessons):
# From here until the final verified guard deletion, the container tuple is
# DROP'd in DOCKER-USER no matter which step fails next. Surviving guards
# from an earlier failed run are deliberately KEPT while the fresh guard is
# inserted (stacked DROPs are harmless; the verified-success cleanup below
# and --teardown remove ALL copies by comment match). The insertion is a
# single xtables-locked operation, atomic against Docker's own writes, so
# at every instant at least one guard or the jump restricts the tuple.
# shellcheck disable=SC2046  # spec is deliberately word-split into argv
ipt -I DOCKER-USER 1 $(guard_spec) || exit 1
[ "${LLM_SHIM_TEST_FAIL_AFTER:-}" = "guard" ] && { echo "injected failure after guard" >&2; exit 1; }

# Remove every existing jump into our chain (stale IP variants included).
# The guard above already covers the tuple, so removing the jump here opens
# no exposure window; the jump is re-added below only after the chain is
# fully populated, so it never sees a partially built (fail-open) chain.
while read -r r; do
  [ -n "$r" ] || continue
  # shellcheck disable=SC2086  # rule spec must be separate argv words
  ipt -D DOCKER-USER ${r#-A DOCKER-USER } || true
done < <(ipt -S DOCKER-USER | grep -- "-j ${CHAIN}$" || true)
[ "${LLM_SHIM_TEST_FAIL_AFTER:-}" = "delete" ] && { echo "injected failure after delete" >&2; exit 1; }

# Populate the chain; -A order guarantees the terminal DROP is last.
ipt -F "${CHAIN}" || exit 1
[ "${LLM_SHIM_TEST_FAIL_AFTER:-}" = "flush" ] && { echo "injected failure after flush" >&2; exit 1; }
for r in "${RULES[@]}"; do
  # shellcheck disable=SC2086  # rule is deliberately word-split into argv
  ipt -A ${r} || exit 1
done
[ "${LLM_SHIM_TEST_FAIL_AFTER:-}" = "append" ] && { echo "injected failure after append" >&2; exit 1; }

# Managed jump at the head of DOCKER-USER (Docker guidance: user rules
# precede everything else there), added LAST so it never sees an empty chain.
# shellcheck disable=SC2046  # spec is deliberately word-split into argv
ipt -I DOCKER-USER 1 $(jump_spec) -j "${CHAIN}" || exit 1
[ "${LLM_SHIM_TEST_FAIL_AFTER:-}" = "insert" ] && { echo "injected failure after insert" >&2; exit 1; }

# Verified success is the ONLY path that may relax anything: re-check the
# full managed set against the kernel, then remove the transient guard and
# any pre-publish lockdown. If verification or removal fails, exit non-zero
# WITH both still in place -- fail-closed, the restriction stays on.
managed_state_live || exit 1
sweep_comment "$GUARD_COMMENT" || {
  echo "guard removal did not take effect" >&2
  exit 1
}
sweep_comment "$PRELOCK_COMMENT" || {
  echo "pre-publish lockdown removal did not take effect" >&2
  exit 1
}

echo "converged DOCKER-USER-LLMSHIM for ${LLM_SHIM_HOST_IP}:${LLM_SHIM_PORT} ($(container_note))"
