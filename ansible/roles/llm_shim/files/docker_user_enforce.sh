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
# Shared DOCKER-USER with kanban-ui (PR#40 finding 4906770968): both
# services co-host on hermes and their converge scripts both insert their
# managed jump at DOCKER-USER position 1, so the deploy that lands LAST
# pushes the other's jump to position 2 -- a strict "own jump is the first
# rule" check made deploying either service invalidate the other's check and
# fail the play. A peer service's rules CANNOT shadow this service's tuple:
# jump/guard/prelock match ONLY their own published port tuple (exact
# comment + chain + conntrack fields, normalised below), so rules for a
# different port are inert for these packets. managed_state_live therefore
# skips the peer's EXACT guard/prelock/jump shapes (peer contract env:
# LLM_SHIM_PEER_PREFIX / LLM_SHIM_PEER_CHAIN / LLM_SHIM_PEER_PORTS, all
# three required to arm the tolerance; without them the strict r17 rule
# stays) and requires the first rule that DOES constrain this tuple to be
# this service's jump. kanban_ui's script carries the mirror-image logic.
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
#     POSITION/ORDER (managed jump first among rules that constrain THIS
#     service's tuple -- the peer kanban-ui guard/prelock/jump and the
#     private chain are compared exactly, see managed_state_live; PR#40
#     finding 4906770968), 42 otherwise -- including when the container is
#     absent AND the rules are not live. Container presence is deliberately
#     NOT consulted: unrestricted + container-absent is drift, not health,
#     and once enforce installs without a container the green check must
#     not depend on the container coming up.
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
# The converge path resolves the container address exactly ONCE for the log
# line and never waits on it (PR#40 finding 4908217096, see below).
PRELOCK_MODE=0
if [ "${1:-}" = "--pre-lock" ]; then
  PRELOCK_MODE=1
fi

ip=""
if [ "$PRELOCK_MODE" = 0 ] && [ "${1:-}" != "--check" ]; then
  # PR#40 finding 4908217096: this used to poll up to 30s when the resolve
  # came back empty, purely to enrich the container_note log text. At boot
  # the unit runs After=docker.service with no ordering against this
  # container's own start, so those sleeps delayed installation of the
  # source-restricting host-tuple rules while Docker was already publishing
  # traffic -- a real unrestricted-source window for a log-only gain. The
  # managed ruleset is host-tuple pinned, so installation never needs $ip:
  # resolve once, and an empty $ip simply falls through to the converge
  # path below.
  ip=$(resolve_ip)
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

# Peer-service rule shapes (PR#40 finding 4906770968). LLM_SHIM_PEER_PREFIX
# (comment prefix, e.g. kanban-ui), LLM_SHIM_PEER_CHAIN (jump target, e.g.
# DOCKER-USER-KANBAN), LLM_SHIM_PEER_HOST_IP (the peer's published host
# address) and LLM_SHIM_PEER_PORTS (space-separated published ports) are
# wired by the role tasks and the systemd unit. When ALL are set, exact
# normalised copies of the peer's jump/guard/prelock rules are treated as
# inert for this service's tuple: they can only match traffic DNAT'd to the
# peer's host:port, never to this one, so their position relative to this
# service's jump is irrelevant. The shapes are matched TOKEN-FOR-TOKEN with
# the peer's own spec functions (same tuple construction incl. --ctdir
# ORIGINAL on jump/guard, absent on prelock, per roles/kanban_ui), which is
# what keeps the r15/r17 masquerade defence: a foreign rule merely NAMED
# like the peer (comment bundling in norm_rule) or with any field tweaked is
# NOT skipped and still counts as drift ahead of the jump. Unset peer
# contract -> strict own-jump-first rule unchanged.
peer_keys() {
  local prefix="$1" chain="$2" hostip="$3" p
  # shellcheck disable=SC2086  # peer port list is deliberately word-split
  # norm_rule's tr strips the FINAL newline too, so each key must be
  # re-terminated here: without the printf wrapper all shapes of one call
  # concatenate into a single unterminated line, the caller's read loop
  # stores one giant blob, and no live rule ever matches a peer shape
  # (the peer tolerance silently never engages -- caught in t_671cb3c1
  # live testing with kanban-ui's jump ahead of the shim jump).
  for p in ${LLM_SHIM_PEER_PORTS}; do
    printf '%s\n' "$(norm_rule "-p tcp -m tcp --dport ${p} -m conntrack --ctdir ORIGINAL --ctorigdst ${hostip} --ctorigdstport ${p} -m comment --comment ${prefix}-jump -j ${chain}")"
    printf '%s\n' "$(norm_rule "-p tcp -m tcp --dport ${p} -m conntrack --ctdir ORIGINAL --ctorigdst ${hostip} --ctorigdstport ${p} -m comment --comment ${prefix}-guard -j DROP")"
    printf '%s\n' "$(norm_rule "-p tcp -m tcp --dport ${p} -m conntrack --ctorigdst ${hostip} --ctorigdstport ${p} -m comment --comment ${prefix}-prelock -j DROP")"
  done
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
#     transient-guard copies, exact pre-publish lockdown copies (the only
#     shapes this script inserts, matched token-for-token), and exact
#     PEER-SERVICE rules (kanban-ui's jump/guard/prelock for its disjoint
#     tuple, PR#40 finding 4906770968 -- inert for this service's packets,
#     matched token-for-token too) are skipped. Anything else evaluated
#     ahead of the jump is drift.
#   * private chain: exactly the RULES entries, in RULES order.
# -P/-N header lines from -S are skipped.
managed_state_live() {
  local norm_guard norm_prelock norm_jump norm_rules=() peer_norm=() key line i seen_jump r
  norm_guard=$(norm_rule "$(guard_spec)")
  norm_prelock=$(norm_rule "$(prelock_spec)")
  norm_jump=$(norm_rule "$(jump_spec) -j ${CHAIN}")
  for r in "${RULES[@]}"; do
    norm_rules+=("$(norm_rule "${r#"${CHAIN}" }")")
  done
  # Peer shapes only when the FULL contract is wired (role tasks and the
  # systemd unit always provide all four; a partial contract is treated as
  # no contract so a half-configured host can never silently widen the
  # drift tolerance).
  if [ -n "${LLM_SHIM_PEER_PREFIX:-}" ] && [ -n "${LLM_SHIM_PEER_CHAIN:-}" ] \
     && [ -n "${LLM_SHIM_PEER_HOST_IP:-}" ] && [ -n "${LLM_SHIM_PEER_PORTS:-}" ]; then
    while IFS= read -r line; do
      peer_norm+=("$line")
    done < <(peer_keys "${LLM_SHIM_PEER_PREFIX}" "${LLM_SHIM_PEER_CHAIN}" "${LLM_SHIM_PEER_HOST_IP}")
  fi
  seen_jump=0
  while IFS= read -r line; do
    case "$line" in
      (-P\ *|-N\ *) continue ;;
    esac
    key=$(norm_rule "${line#-A DOCKER-USER }")
    [ "$key" = "$norm_guard" ] && continue
    [ "$key" = "$norm_prelock" ] && continue
    if [ "${#peer_norm[@]}" -gt 0 ]; then
      for r in "${peer_norm[@]}"; do
        [ "$key" = "$r" ] && continue 2
      done
    fi
    # First rule that constrains THIS tuple must BE the managed jump
    # (position check). Own transient copies and exact peer-service rules
    # (disjoint tuples, inert for these packets) are skipped above;
    # anything else ahead of the jump -- RETURN/ACCEPT, a foreign or
    # tweaked jump -- is drift: netfilter evaluates in order, and only the
    # jump's chain guarantees the terminal DROP for the published tuple.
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
  # only an exact copy AT the head of the rules that can affect THIS tuple
  # is a no-op; any other effective head rule (or none) re-arms a fresh
  # position-1 DROP. Duplicate copies from repeated re-arms are harmless
  # (all are DROPs on an equal matcher) and are comment-swept by every
  # converge success path and by --teardown.
  # PR#40 finding 4906770968: rules that are provably inert for this
  # service's tuple are transparent to the scan, exactly as in
  # managed_state_live -- the peer service's EXACT jump/guard/prelock
  # shapes (disjoint host:port tuple, token-for-token match, full peer
  # contract wired) can never match our packets wherever they sit. Own
  # guard/prelock copies are deliberately NOT transparent: a surviving
  # fail-closed guard at the head must re-arm like any foreign rule.
  first_eff=""
  found_eff=0
  peer_norm=()
  if [ -n "${LLM_SHIM_PEER_PREFIX:-}" ] && [ -n "${LLM_SHIM_PEER_CHAIN:-}" ] \
     && [ -n "${LLM_SHIM_PEER_HOST_IP:-}" ] && [ -n "${LLM_SHIM_PEER_PORTS:-}" ]; then
    while IFS= read -r line; do
      peer_norm+=("$line")
    done < <(peer_keys "${LLM_SHIM_PEER_PREFIX}" "${LLM_SHIM_PEER_CHAIN}" "${LLM_SHIM_PEER_HOST_IP}")
  fi
  while IFS= read -r line; do
    case "$line" in
      (-P\ *|-N\ *) continue ;;
    esac
    key=$(norm_rule "${line#-A DOCKER-USER }")
    if [ "${#peer_norm[@]}" -gt 0 ]; then
      for r in "${peer_norm[@]}"; do
        [ "$key" = "$r" ] && continue 2
      done
    fi
    # First rule that can affect this tuple decides it: our own lockdown
    # copy at that position (with only inert-for-us rules ahead of it)
    # already protects the tuple; anything else ahead of a copy is bypass
    # risk (r17) and re-arms.
    found_eff=1
    [ "$key" = "$norm_want" ] || first_eff="$key"
    break
  done < <(ipt -S DOCKER-USER 2>/dev/null)
  if [ "$found_eff" = 1 ] && [ -z "$first_eff" ]; then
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
