#!/bin/bash
# honcho DOCKER-USER enforcement (PR#45 review finding 4974410447).
# UFW INPUT rules do NOT gate Docker's published bridge port: DNAT in
# nat PREROUTING hands the packet to FORWARD, which never consults INPUT.
# This script converges the service-scoped pre-Docker forwarding filter for
# the published Honcho API port, mirroring the proven llm-shim/kanban-ui
# pattern (roles/llm_shim/files/docker_user_enforce.sh PR#40 finding
# 4880427841; roles/kanban_ui PR#13 rounds 4-18): a dedicated
# DOCKER-USER-HONCHO chain (ACCEPT in-lo, ACCEPT Docker-internal bridge
# sources, ACCEPT the configured LAN CIDRs, terminal DROP) plus a jump
# matching ONLY the published host tuple via conntrack (--ctorigdst/
# --ctorigdstport -- no container-IP dependency, so the restriction
# survives a Compose recreate that reassigns the container address), so no
# other container, network, or host service is affected.
#
# Allowed sources and why:
#   * -i lo: host-originated path (the role's own readiness probes; also
#     Docker's documented first rule).
#   * 172.16.0.0/12: the container hairpin path (other containers on the
#     host reaching the API through the published host address traverse
#     FORWARD with a Docker-internal source).
#   * $HONCHO_ALLOW_LIST (optional, ';'-separated vaulted LAN CIDRs from
#     the role -- the same list UFW pins): the documented LAN clients.
#   * everything else: DROP.
#
# MULTI-PEER contract + insertion discipline (where honcho diverges from
# its two siblings): hermes co-hosts THREE enforced published tuples on one
# DOCKER-USER chain (kanban-ui :9470, llm-shim :4000, honcho :8000). The
# sibling scripts each carry a SINGLE-peer tolerance (PR#40 finding
# 4906770968): each accepts only its one documented peer's exact shapes
# ahead of its own jump. Rewidening both siblings to a second peer would
# re-open two already-approved enforcement lanes. Instead:
#   1. This script accepts a LIST of peers (HONCHO_PEERS) and treats their
#      EXACT jump/guard/prelock shapes as inert for the honcho tuple, and
#   2. this script NEVER inserts ahead of a foreign or peer rule: transient
#      guard/prelock and the managed jump land immediately after the
#      leading run of peer-shaped rules (first_foreign_index /
#      first_effective_index), so the siblings' single-peer --check keeps
#      seeing its own jump first and deploying honcho cannot break
#      llm_shim or kanban_ui. A foreign rule that CAN affect the honcho
#      tuple (an unknown ACCEPT/RETURN) is NOT inert: it is not skipped by
#      the scan, so the honcho rule inserts at its slot - ahead of it -
#      and the restriction always shadows the bypass attempt instead of
#      being shadowed by it. managed_state_live requires the honcho jump
#      to be the first non-inert rule, so a bypass ACCEPT added AFTER
#      convergence reads as drift and the next converge re-inserts the
#      jump ahead of it. Restriction never silently weakens.
# Peer contract env (validated at startup; malformed input exits 2):
#   HONCHO_PEER_HOST_IP: the host address the peer tuples were published
#     on (both siblings bind ansible_default_ipv4.address).
#   HONCHO_PEERS: semicolon-separated "prefix,chain,ports" entries, ports
#     plus-separated (systemd Environment= values cannot carry spaces):
#     deployed pair = "llm-shim,DOCKER-USER-LLMSHIM,4000;kanban-ui,DOCKER-USER-KANBAN,9470".
#     A peer entry claiming HONCHO_PORT itself is refused (its rules would
#     NOT be inert for this tuple). A partial contract (either var empty)
#     is treated as no contract: strict own-jump-first scan, like the
#     siblings.
#
# Invoked by:
#   1. the honcho Ansible role (deploy convergence + drift check), and
#   2. honcho-docker-user.service (Type=oneshot After=docker.service
#      Requires=docker.service PartOf=docker.service, and
#      Wants=honcho-docker-user.service from the docker.service.d drop-in
#      so the daemon's own start pulls it in -- the kanban-ui r8 lesson),
#      Docker's documented mitigation for user rules lost when the daemon
#      recreates DOCKER-USER at startup (boot, and every daemon
#      restart/upgrade re-fires the unit):
#      https://docs.docker.com/engine/network/packet-filtering-firewalls/
#
# Configuration arrives via the environment (never interpolated into shell
# syntax by the caller): HONCHO_CONTAINER, HONCHO_PORT, HONCHO_HOST_IP (the
# published host address; required by every mode except --teardown),
# HONCHO_ALLOW_LIST (optional ';'-separated IPv4 CIDRs of LAN clients),
# HONCHO_PEER_HOST_IP + HONCHO_PEERS (multi-peer contract, see above). The
# container address is resolved from the live Docker API for log messages
# ONLY; the permanent matchers never embed it and no decision depends on it
# (PR#40 finding 4906770948).
#
# Modes:
#   --pre-lock: install the fail-closed PRE-PUBLISH lockdown BEFORE the
#     container publishes its port: a DROP matching the ORIGINAL host
#     destination/port tuple (post-DNAT packets only expose the container
#     address, so the original tuple is matched via conntrack
#     --ctorigdst/--ctorigdstport) at the head of the rules that can affect
#     this tuple. Needs no container IP and no Docker API: the role runs
#     this ahead of the Compose tasks so the readiness wait and any earlier
#     failure can never leave the freshly published port reachable from
#     non-LAN, non-Docker sources. Idempotent ONLY when an exact copy is
#     already the first effective rule for the tuple; any other effective
#     head rule forces a fresh insert. A live managed jump (steady state)
#     makes the lockdown unnecessary and the run is a no-op. Survives every
#     mid-play failure; cleared ONLY by a successful converge (after the
#     managed jump+chain verify live) or --teardown.
#   enforce (default): idempotent converge; exit 0 always unless an
#     iptables operation itself fails. The ruleset is pinned to the fixed
#     published host tuple via conntrack, so it installs WITHOUT a running
#     container (PR#40 finding 4906770948): the boot-time oneshot
#     (RemainAfterExit=yes) must not exit green with the port unrestricted
#     when the container starts late -- a later container start never reruns
#     the unit, so the guard must land at boot regardless. Reconvergence is
#     FAIL-CLOSED: before the stale jump is removed, a temporary
#     service-scoped DROP matching the same original host tuple (-m comment
#     honcho-guard) is inserted at the head for this tuple, so the published
#     port stays DROP'd for every source THROUGHOUT the
#     delete/flush/append/insert sequence. The guard is deleted ONLY after
#     the jump+chain set verifies live; any mid-script failure exits
#     non-zero with the guard still in place (restriction stays ON).
#   --check: exit 0 when every managed rule is live IN THE EXPECTED
#     POSITION/ORDER (managed jump first among rules that constrain THIS
#     service's tuple -- peer jump/guard/prelock shapes and own transient
#     copies are inert and skipped; the private chain is compared exactly),
#     42 otherwise -- including when the container is absent AND the rules
#     are not live. Container presence is deliberately NOT consulted:
#     unrestricted + container-absent is drift, not health, and once
#     enforce installs without a container the green check must not depend
#     on the container coming up.
#   --teardown: remove every jump into the chain (any destination variant),
#     any leftover honcho-guard DROP and any leftover honcho-prelock DROP,
#     then flush + unregister the chain. Designed to run via
#     ansible.builtin.script pushed from the role's files/: the
#     absent-state playbook path deletes the installed copy at
#     /usr/local/sbin, so repeatable cleanup must not depend on it. Fully
#     rc-tolerant: missing chain, no jumps, and even a missing DOCKER-USER
#     chain exit 0 while still removing any leftover rules it can find.
#
# Fault injection (TEST ONLY): HONCHO_TEST_FAIL_AFTER=guard|delete|flush|
# append|insert makes the script exit 1 immediately after that stage
# completes, emulating a mid-script iptables failure so the fail-closed
# property can be proven live. Unset/empty in every production invocation.
set -uo pipefail

# The pre-lock and teardown modes never resolve the container, so they must
# not require variables only the converge path consumes. HONCHO_HOST_IP is
# required by --pre-lock, enforce and --check; deliberately NOT by
# --teardown, which matches lockdowns by comment alone.
if [ "${1:-}" != "--teardown" ]; then
  : "${HONCHO_HOST_IP:?HONCHO_HOST_IP must be set}"
  case "$HONCHO_HOST_IP" in
    (*[!0-9.]*|'') echo "invalid host ip" >&2; exit 2 ;;
  esac
fi
: "${HONCHO_CONTAINER:?HONCHO_CONTAINER must be set}"
: "${HONCHO_PORT:?HONCHO_PORT must be set}"
case "$HONCHO_PORT" in (*[!0-9]*|'') echo "invalid port" >&2; exit 2 ;; esac

# strict_ipv4_cidr <text>: 0 when the argument is exactly a dotted IPv4
# address with an optional /0-/32 prefix. Anything else (whitespace,
# quoting artifacts, metacharacters) is a usage error, never a malformed
# iptables argument.
strict_ipv4_cidr() {
  local cidr="$1" addr prefix p
  local -a parts
  [ -n "$cidr" ] || return 1
  case "$cidr" in
    (*[!0-9./]* | .* | *. | */ | */*/* | *..*) return 1 ;;
  esac
  addr="${cidr%%/*}"
  case "$cidr" in
    */*) prefix="${cidr#*/}" ;;
    *) prefix="32" ;;
  esac
  case "$prefix" in
    (*[!0-9]* | '') return 1 ;;
  esac
  [ "$prefix" -le 32 ] || return 1
  IFS=. read -r -a parts <<EOF
$addr
EOF
  [ "${#parts[@]}" -eq 4 ] || return 1
  for p in "${parts[@]}"; do
    [ -n "$p" ] || return 1
    [ "$p" -le 255 ] || return 1
  done
  return 0
}

# strict_token <text>: 0 for a non-empty lowercase-initial token of
# [a-z0-9-] only (peer comment prefixes). Peer names are embedded in rule
# specs, so nothing beyond this class may ever reach them.
strict_token() {
  local t="$1"
  [ -n "$t" ] || return 1
  case "$t" in
    ([a-z]*) ;;
    (*) return 1 ;;
  esac
  [ -z "${t//[a-z0-9-]/}" ]
}

# strict_chain_token <text>: 0 for a DOCKER-USER-* chain name of
# [A-Z0-9-] only with a non-empty suffix.
strict_chain_token() {
  local t="$1"
  case "$t" in
    (DOCKER-USER-*) ;;
    (*) return 1 ;;
  esac
  [ -n "${t#DOCKER-USER-}" ] || return 1
  [ -z "${t//[A-Z0-9-]/}" ]
}

# Optional LAN allow list: ';'-separated strict IPv4 CIDRs (the systemd
# Environment= transport cannot carry spaces, so the role/unit join the
# vaulted source list with ';'). 0.0.0.0/0 is REFUSED: the whole point of
# this chain is that the published API never gains an all-source ACCEPT
# (honcho_ufw_allow_anywhere is an explicit opt-in on the UFW side and
# must not leak in here).
ALLOW_LIST="${HONCHO_ALLOW_LIST:-}"
if [ -n "$ALLOW_LIST" ]; then
  IFS=';' read -r -a _allow_items <<EOF
$ALLOW_LIST
EOF
  for a in "${_allow_items[@]}"; do
    strict_ipv4_cidr "$a" || { echo "invalid allow cidr" >&2; exit 2; }
    if [ "$a" = "0.0.0.0/0" ]; then
      echo "allow list must not be wide open" >&2
      exit 2
    fi
  done
fi

# Multi-peer contract: HONCHO_PEER_HOST_IP (strict IPv4) + HONCHO_PEERS
# ("prefix,chain,ports" entries joined by ';', ports joined by '+').
# A malformed entry is a hard usage error (exit 2): fail loudly at the
# role task rather than converge with a silently-disarmed tolerance (the
# t_671cb3c1 lesson -- a broken single-peer contract that silently never
# engaged was a live bug in the siblings; here it is loud instead).
PEER_HOST_IP="${HONCHO_PEER_HOST_IP:-}"
PEERS="${HONCHO_PEERS:-}"
if [ -n "$PEERS" ] || [ -n "$PEER_HOST_IP" ]; then
  # A partial contract is treated as NO contract by the scans below, but
  # a PRESENT value must be well-formed.
  case "$PEER_HOST_IP" in
    (*[!0-9.]*|'') echo "invalid peer host ip" >&2; exit 2 ;;
  esac
  IFS=';' read -r -a _peer_items <<EOF
$PEERS
EOF
  for e in "${_peer_items[@]}"; do
    [ -n "$e" ] || continue
    prefix="${e%%,*}"
    rest="${e#*,}"
    chain="${rest%%,*}"
    ports="${rest#*,}"
    if [ "$prefix" = "$e" ] || [ "$chain" = "$rest" ] || [ "$ports" = "$rest" ]; then
      echo "malformed peer entry" >&2; exit 2
    fi
    strict_token "$prefix" || { echo "malformed peer prefix" >&2; exit 2; }
    strict_chain_token "$chain" || { echo "malformed peer chain" >&2; exit 2; }
    IFS='+' read -r -a _ports <<EOF
$ports
EOF
    [ "${#_ports[@]}" -ge 1 ] || { echo "malformed peer ports" >&2; exit 2; }
    for pp in "${_ports[@]}"; do
      case "$pp" in (*[!0-9]*|'') echo "malformed peer port" >&2; exit 2 ;; esac
      # A peer claiming THIS service's port could not be inert for the
      # tuple (its rules would match the same packets), so its position
      # ahead of the managed jump would be a real bypass risk. The
      # tolerance only exists for provably disjoint tuples: refuse.
      if [ "$pp" = "$HONCHO_PORT" ]; then
        echo "peer port collides with enforced port" >&2
        exit 2
      fi
    done
  done
fi

case "${HONCHO_TEST_FAIL_AFTER:-}" in
  (''|guard|delete|flush|append|insert) ;;
  (*) echo "invalid HONCHO_TEST_FAIL_AFTER" >&2; exit 2 ;;
esac

# -w serialises against Docker's own concurrent rule writes (observed live
# on this host family: per-command iptables-nft calls race with the daemon
# during container bring-up). 30s covers daemon-start bursts.
ipt() { iptables -w 30 "$@"; }

CHAIN=DOCKER-USER-HONCHO
JUMP_COMMENT=honcho-jump
GUARD_COMMENT=honcho-guard
PRELOCK_COMMENT=honcho-prelock
# Each entry is "<chain> <rulespec>" (no -A/-C flag) so the same string
# serves both `ipt -A ${r}` and `ipt -C ${r}` without re-quoting. Order is
# load-bearing (verified positionally below): lo, Docker-internal bridge
# sources, optional LAN CIDRs (in allow-list order), terminal DROP.
RULES=(
  "${CHAIN} -i lo -j ACCEPT -m comment --comment honcho-hostpath"
  "${CHAIN} -s 172.16.0.0/12 -j ACCEPT -m comment --comment honcho-docker"
)
if [ -n "$ALLOW_LIST" ]; then
  IFS=';' read -r -a _allow_items <<EOF
$ALLOW_LIST
EOF
  for a in "${_allow_items[@]}"; do
    RULES+=("${CHAIN} -s ${a} -j ACCEPT -m comment --comment honcho-lan")
  done
fi
RULES+=("${CHAIN} -j DROP -m comment --comment honcho-deny")

if [ "${1:-}" = "--teardown" ]; then
  # Runs WITHOUT resolving the container IP: stale jumps (older container
  # address) must be removable after the container is already gone. Match
  # on the chain name only. Rule text from iptables -S is word-split on
  # purpose.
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
    "$HONCHO_CONTAINER" 2>/dev/null | awk '{print $1}'
}

# Pre-lock and --check modes never depend on Docker at all: the container
# may not exist yet (first deploy) or may be stopped (boot gap), and the
# managed ruleset is host-tuple pinned, so neither the lockdown nor the
# liveness verdict needs a container address (PR#40 finding 4906770948).
# The converge path resolves the container address exactly ONCE for the log
# line and never waits on it (PR#40 finding 4908217096, mirrored from
# roles/llm_shim: a polling wait delayed the source-restricting rules for
# a log-only gain).
PRELOCK_MODE=0
if [ "${1:-}" = "--pre-lock" ]; then
  PRELOCK_MODE=1
fi

ip=""
if [ "$PRELOCK_MODE" = 0 ] && [ "${1:-}" != "--check" ]; then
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
# the established session. ORIGINAL-only keeps replies passing. Blast
# radius is exactly one service tuple: traffic to any other published
# address/port, or any transit flow that never DNATs to this host tuple,
# never matches.
# Bare --ctorigdst address (no /32) so the rendered spec round-trips
# byte-identically through `iptables -S` on iptables-nft.
tuple_spec() {
  echo "-p tcp -m tcp --dport ${HONCHO_PORT} -m conntrack --ctdir ORIGINAL --ctorigdst ${HONCHO_HOST_IP} --ctorigdstport ${HONCHO_PORT}"
}

jump_spec() {
  echo "$(tuple_spec) -m comment --comment ${JUMP_COMMENT}"
}

guard_spec() {
  echo "$(tuple_spec) -m comment --comment ${GUARD_COMMENT} -j DROP"
}

# Pre-publish lockdown: matches the ORIGINAL host destination/port. Bare
# --ctorigdst address (no /32) so the inserted spec is byte-identical to
# the `iptables -S` rendering, keeping exact-copy comparisons and
# deletions trivially exact.
prelock_spec() {
  echo "-p tcp -m tcp --dport ${HONCHO_PORT} -m conntrack --ctorigdst ${HONCHO_HOST_IP} --ctorigdstport ${HONCHO_PORT} -m comment --comment ${PRELOCK_COMMENT} -j DROP"
}

# Canonical order-insensitive key for one rule spec: rule ORDER within the
# chain is compared strictly (that is the position property), but OPTION
# ORDER WITHIN one rule is normalised away because `iptables -S` token
# order has varied across backends; the guaranteed invariant is the
# kernel's rule-equivalence semantics. Normalisation BUNDLES each known
# single-operand option with its operand (option=operand) BEFORE sorting,
# so the sort permutes whole option/operand PAIRS, never bare tokens (the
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

# Peer-service rule shapes: generated from each peer's OWN construction
# (same tuple shape as the sibling spec functions: --ctdir ORIGINAL on
# jump/guard, absent on prelock), so a foreign rule merely NAMED like a
# peer, or with any field tweaked, is NOT skipped and still counts as
# drift (kanban-ui round-15/17 masquerade defence). One line per shape.
peer_keys() {
  local prefix="$1" chain="$2" ports="$3" norm p
  local -a pports
  IFS='+' read -r -a pports <<EOF
$ports
EOF
  for p in "${pports[@]}"; do
    norm=$(norm_rule "-p tcp -m tcp --dport ${p} -m conntrack --ctdir ORIGINAL --ctorigdst ${PEER_HOST_IP} --ctorigdstport ${p} -m comment --comment ${prefix}-jump -j ${chain}")
    printf '%s\n' "$norm"
    norm=$(norm_rule "-p tcp -m tcp --dport ${p} -m conntrack --ctdir ORIGINAL --ctorigdst ${PEER_HOST_IP} --ctorigdstport ${p} -m comment --comment ${prefix}-guard -j DROP")
    printf '%s\n' "$norm"
    norm=$(norm_rule "-p tcp -m tcp --dport ${p} -m conntrack --ctorigdst ${PEER_HOST_IP} --ctorigdstport ${p} -m comment --comment ${prefix}-prelock -j DROP")
    printf '%s\n' "$norm"
  done
}

# Pre-computed context (norm keys + peer shape list) shared by
# managed_state_live and first_foreign_index so both scans agree exactly.
NORM_GUARD=""
NORM_PRELOCK=""
NORM_JUMP=""
PEER_NORM=()
build_context() {
  NORM_GUARD=$(norm_rule "$(guard_spec)")
  NORM_PRELOCK=$(norm_rule "$(prelock_spec)")
  NORM_JUMP=$(norm_rule "$(jump_spec) -j ${CHAIN}")
  PEER_NORM=()
  if [ -n "${PEER_HOST_IP:-}" ] && [ -n "${PEERS:-}" ]; then
    local e prefix rest chain ports line
    IFS=';' read -r -a _peer_items <<EOF
$PEERS
EOF
    for e in "${_peer_items[@]}"; do
      [ -n "$e" ] || continue
      prefix="${e%%,*}"
      rest="${e#*,}"
      chain="${rest%%,*}"
      ports="${rest#*,}"
      while IFS= read -r line; do
        PEER_NORM+=("$line")
      done < <(peer_keys "$prefix" "$chain" "$ports")
    done
  fi
}
build_context

# is_inert_rule <normkey>: 0 when a rule is this service's own transient
# copy or an exact peer shape -- shapes that CANNOT match this service's
# packets and are therefore transparent to the position scan AND
# transparent to the insertion point.
is_inert_rule() {
  local key="$1" r
  [ "$key" = "$NORM_GUARD" ] && return 0
  [ "$key" = "$NORM_PRELOCK" ] && return 0
  for r in "${PEER_NORM[@]+"${PEER_NORM[@]}"}"; do
    [ "$key" = "$r" ] && return 0
  done
  return 1
}

# first_foreign_index: 1-based iptables insertion point for a NEW honcho
# rule: immediately after the leading run of inert (peer / own transient)
# rules, before the first foreign rule. Empty chain or all-inert chain ->
# append at the end of the inert prefix. This is what keeps honcho a
# transparent addition to the co-hosted block: the siblings' single-peer
# verifiers keep seeing their own jump as the first non-inert rule, and
# anything that actually CAN affect the honcho tuple (an unknown
# ACCEPT/RETURN) still ends up ahead of our jump in the scan, which makes
# managed_state_live report drift and the converge re-arm instead of
# falsely passing.
first_foreign_index() {
  local n=0 line key
  while IFS= read -r line; do
    case "$line" in
      (-P\ *|-N\ *) continue ;;
    esac
    n=$((n + 1))
    key=$(norm_rule "${line#-A DOCKER-USER }")
    is_inert_rule "$key" && continue
    echo "$n"
    return 0
  done < <(ipt -S DOCKER-USER 2>/dev/null)
  echo $((n + 1))
}

# first_effective_index: pre-lock scan (sibling semantics). Skips ONLY
# the exact peer shapes; this service's own surviving guard/prelock
# copies are deliberately NOT transparent -- a stale fail-closed guard at
# the head must re-arm the lockdown like any foreign rule.
first_effective_index() {
  local n=0 line key r
  while IFS= read -r line; do
    case "$line" in
      (-P\ *|-N\ *) continue ;;
    esac
    n=$((n + 1))
    key=$(norm_rule "${line#-A DOCKER-USER }")
    for r in "${PEER_NORM[@]+"${PEER_NORM[@]}"}"; do
      [ "$key" = "$r" ] && continue 2
    done
    echo "$n"
    return 0
  done < <(ipt -S DOCKER-USER 2>/dev/null)
  echo $((n + 1))
}

# POSITION verification, not mere existence (the kanban-ui round-8
# lesson): `iptables -C` answers "does this rule exist", so a
# RETURN/ACCEPT injected BEFORE the managed jump -- or an extra/reordered
# rule in the private chain -- would leave existence-only checks green
# while foreign sources bypassed the restriction. This verifier compares
# the live `iptables -S` rendering against the EXPECTED ORDERED ruleset:
#   * DOCKER-USER: the managed jump must be the FIRST rule once own exact
#     transient-guard/prelock copies and the peers' exact jump/guard/
#     prelock shapes (disjoint tuples, inert for these packets) are
#     skipped. Anything else evaluated ahead of the jump is drift.
#   * private chain: exactly the RULES entries, in RULES order.
# -P/-N header lines from -S are skipped.
managed_state_live() {
  local norm_rules=() key line i seen_jump r
  for r in "${RULES[@]}"; do
    norm_rules+=("$(norm_rule "${r#"${CHAIN}" }")")
  done
  seen_jump=0
  while IFS= read -r line; do
    case "$line" in
      (-P\ *|-N\ *) continue ;;
    esac
    key=$(norm_rule "${line#-A DOCKER-USER }")
    is_inert_rule "$key" && continue
    # First rule that constrains THIS tuple must BE the managed jump
    # (position check). Netfilter evaluates in order, and only the jump's
    # chain guarantees the terminal DROP for the published tuple.
    [ "$key" = "$NORM_JUMP" ] || return 1
    seen_jump=1
    break
  done < <(ipt -S DOCKER-USER 2>/dev/null)
  # The jump must be present AND first-effective: an empty DOCKER-USER, a
  # missing chain, or a guard-only residue (-S yields no jump line) must
  # fail.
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
# pre-publish lockdown copies). Used only on paths where the restriction
# is redundant (jump live and verified): a copy that refuses to delete
# must make the caller fail, never report convergence while legitimate
# sources stay DROP'd. Rule text from iptables -S is word-split on purpose.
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
# tasks, so the port is never published without a DROP already covering
# the original host tuple. Runs without the container being up. Every
# subsequent failure path of the play -- including a failed Compose
# readiness wait -- leaves the lockdown in place: fail-closed.
if [ "$PRELOCK_MODE" = 1 ]; then
  if managed_state_live; then
    # Steady state: the managed jump (whose chain ends in the terminal
    # DROP and pins the ORIGINAL host tuple, not a container address)
    # already restricts the tuple across a Compose recreate; installing a
    # lockdown here would make every converge play permanently
    # non-idempotent.
    echo "pre-publish lockdown not needed; managed DOCKER-USER ruleset live"
    exit 0
  fi
  # Idempotency is POSITIONAL (sibling semantics): only an exact
  # lockdown copy at the first EFFECTIVE position for THIS tuple is a
  # no-op. The scan skips ONLY exact peer shapes; this service's own
  # surviving guard/prelock copies are deliberately NOT transparent (a
  # stale fail-closed guard at the head re-arms like any foreign rule).
  # Any other effective head rule (or none) re-arms a fresh position
  # DROP. Duplicate copies from repeated re-arms are harmless (all are
  # DROPs on an equal matcher) and are comment-swept by every converge
  # success path and by --teardown.
  want_idx=$(first_effective_index)
  head_line=$(ipt -S DOCKER-USER | awk -v idx="$want_idx" '/^-P / || /^-N / {next} {n++; if (n==idx) {print; exit}}')
  if [ -n "$head_line" ] && [ "$(norm_rule "${head_line#-A DOCKER-USER }")" = "$NORM_PRELOCK" ]; then
    echo "pre-publish lockdown already installed for ${HONCHO_HOST_IP}:${HONCHO_PORT}"
    exit 0
  fi
  # Single xtables-locked insertion at the first-effective position, so
  # the tuple is restricted from the instant this returns until converge
  # verifies the managed set (any foreign ACCEPT ahead of the insertion
  # keeps failing managed_state_live -> the drift path re-arms).
  # shellcheck disable=SC2046  # $(prelock_spec) is deliberately word-split into argv
  ipt -I DOCKER-USER "$want_idx" $(prelock_spec) || exit 1
  echo "pre-publish lockdown installed for ${HONCHO_HOST_IP}:${HONCHO_PORT}"
  exit 0
fi

# Shared suffix for enforce-mode log lines: cites the fixed published host
# tuple (what the rules actually match) and labels the container address
# as informational only.
container_note() {
  if [ -n "$ip" ]; then
    echo "container ${ip}"
  else
    echo "container absent"
  fi
}

if managed_state_live; then
  # Exact managed state already live: touch nothing (byte-stable rerun).
  # A leftover guard or pre-publish lockdown from an earlier failed run
  # is still worth clearing -- both redundantly DROP the legitimate
  # sources while the jump is live.
  sweep_comment "$GUARD_COMMENT" || {
    echo "stale guard removal did not take effect" >&2
    exit 1
  }
  sweep_comment "$PRELOCK_COMMENT" || {
    echo "stale pre-publish lockdown removal did not take effect" >&2
    exit 1
  }
  echo "DOCKER-USER-HONCHO already converged for ${HONCHO_HOST_IP}:${HONCHO_PORT} ($(container_note))"
  exit 0
fi

# DRIFT AHEAD OF THE RESTRICTION = FAIL CLOSED (foreign-ACCEPT defence):
# if a non-inert, non-managed rule that can affect this tuple evaluates
# before where the managed jump lives, a partial chain edit could leave
# the jump effective-looking while that rule decides packets. Full
# delete/rebuild below always re-arms a guard at the first-effective
# position first, and any foreign ACCEPT ahead of it still fails the
# final managed_state_live check -> non-zero exit -> play fails -> the
# guard/prelock stays in place. Restriction never silently weakens.

# Chain must exist before anything jumps to it.
ipt -n -L "${CHAIN}" >/dev/null 2>&1 || ipt -N "${CHAIN}" || exit 1

# FAIL-CLOSED RECONVERGENCE (the kanban-ui round-5/6 lessons):
# From here until the final verified guard deletion, the container tuple
# is DROP'd in DOCKER-USER no matter which step fails next. Surviving
# guards from an earlier failed run are deliberately KEPT while the fresh
# guard is inserted (stacked DROPs are harmless; the verified-success
# cleanup below and --teardown remove ALL copies by comment match). The
# insertion is a single xtables-locked operation, atomic against Docker's
# own writes, so at every instant at least one guard or the jump
# restricts the tuple.
guard_idx=$(first_foreign_index)
# shellcheck disable=SC2046  # spec is deliberately word-split into argv
ipt -I DOCKER-USER "$guard_idx" $(guard_spec) || exit 1
[ "${HONCHO_TEST_FAIL_AFTER:-}" = "guard" ] && { echo "injected failure after guard" >&2; exit 1; }

# Remove every existing jump into our chain (stale IP variants included).
# The guard above already covers the tuple, so removing the jump here
# opens no exposure window; the jump is re-added below only after the
# chain is fully populated, so it never sees a partially built (fail-open)
# chain.
while read -r r; do
  [ -n "$r" ] || continue
  # shellcheck disable=SC2086  # rule spec must be separate argv words
  ipt -D DOCKER-USER ${r#-A DOCKER-USER } || true
done < <(ipt -S DOCKER-USER | grep -- "-j ${CHAIN}$" || true)
[ "${HONCHO_TEST_FAIL_AFTER:-}" = "delete" ] && { echo "injected failure after delete" >&2; exit 1; }

# Populate the chain; -A order guarantees the terminal DROP is last.
ipt -F "${CHAIN}" || exit 1
[ "${HONCHO_TEST_FAIL_AFTER:-}" = "flush" ] && { echo "injected failure after flush" >&2; exit 1; }
for r in "${RULES[@]}"; do
  # shellcheck disable=SC2086  # rule is deliberately word-split into argv
  ipt -A ${r} || exit 1
done
[ "${HONCHO_TEST_FAIL_AFTER:-}" = "append" ] && { echo "injected failure after append" >&2; exit 1; }

# Managed jump at the first-effective position for this tuple (after the
# inert peer prefix, ahead of anything foreign), added LAST so it never
# sees an empty chain.
jump_idx=$(first_foreign_index)
# shellcheck disable=SC2046  # spec is deliberately word-split into argv
ipt -I DOCKER-USER "$jump_idx" $(jump_spec) -j "${CHAIN}" || exit 1
[ "${HONCHO_TEST_FAIL_AFTER:-}" = "insert" ] && { echo "injected failure after insert" >&2; exit 1; }

# Verified success is the ONLY path that may relax anything: re-check the
# full managed set against the kernel, then remove the transient guard
# and any pre-publish lockdown. If verification or removal fails, exit
# non-zero WITH both still in place -- fail-closed, the restriction stays
# on.
managed_state_live || exit 1
sweep_comment "$GUARD_COMMENT" || {
  echo "guard removal did not take effect" >&2
  exit 1
}
sweep_comment "$PRELOCK_COMMENT" || {
  echo "pre-publish lockdown removal did not take effect" >&2
  exit 1
}

echo "converged DOCKER-USER-HONCHO for ${HONCHO_HOST_IP}:${HONCHO_PORT} ($(container_note))"
