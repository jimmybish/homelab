#!/bin/bash
# Immich external-library startup retry (PR #27 post-merge Copilot
# re-review, kanban card t_639a1e3c).
#
# Why this exists: immich_server mounts the docker-local NFS driver volume
# photos-external (QNAP :/Photos, ro/soft). dockerd mounts the export when
# the container is STARTED; if the NAS export is unreachable or rejected at
# that moment the start fails with "failed to mount local volume", the
# container stays in "created", and restart: unless-stopped NEVER retries
# the failed start (verified live on docker-1 with a throwaway compose
# project: State.Status=created, ExitCode=128, RestartCount=0 indefinitely).
# Only a fresh "docker compose up -d" retries the mount, so something
# outside Docker has to keep asking.
#
# What this does: ExecStart of immich-external-retry.service (Type=oneshot),
# fired by immich-external-retry.timer. It is a silent no-op while the stack
# is healthy (container running AND /photos-external present in the
# container's own /proc/self/mountinfo). When immich_server is stuck
# (created/exited/dead/absent) or running without the mountinfo entry (a
# stale view), it re-runs "docker compose up -d" for the project. While the
# NAS is down the compose start keeps failing; that is logged and swallowed
# with exit 0 on purpose: the timer retries every interval until the export
# returns, and a down NAS must not surface as a failed systemd unit.
#
# Managed by Ansible (roles/immich); do not edit on the host.
set -u

STACK_DIR="${IMMICH_STACK_DIR:?immich stack directory not provided}"
CONTAINER="${IMMICH_CONTAINER:-immich_server}"
MOUNT_POINT="/photos-external"
# A start attempt can block on an unreachable NFS export until the soft
# mount gives up (timeo=600,retrans=2), so bound the compose call.
COMPOSE_TIMEOUT="${IMMICH_RETRY_COMPOSE_TIMEOUT:-240}"

# Plain stdout only: systemd forwards oneshot stdout to the journal (so the
# timer ticks are triageable with journalctl -u) and the Ansible deploy-time
# task captures the same lines for its changed_when.
log() {
  printf 'immich-external-retry: %s\n' "$*"
}

container_status() {
  docker inspect -f '{{.State.Status}}' "$CONTAINER" 2>/dev/null || echo absent
}

mount_visible() {
  # Field 5 of /proc/self/mountinfo is the mount point. cat runs inside the
  # container (coreutils present in the server image, same probe the
  # round-15 detect/repair used); awk/grep run on the host.
  docker exec "$CONTAINER" cat /proc/self/mountinfo 2>/dev/null \
    | awk '{print $5}' | grep -Fxq "$MOUNT_POINT"
}

# Boot race: the timer's OnBootSec can fire before dockerd is ready.
for _ in $(seq 1 12); do
  docker info >/dev/null 2>&1 && break
  sleep 5
done
if ! docker info >/dev/null 2>&1; then
  log "docker daemon not ready after 60s; leaving the stack untouched"
  exit 0
fi

STATUS="$(container_status)"
if [ "$STATUS" = "running" ] && mount_visible; then
  # Steady state: running with the external library visible. Silent success
  # so every timer tick is touch-free and idempotent.
  exit 0
fi

if [ ! -f "$STACK_DIR/docker-compose.yaml" ]; then
  log "missing compose file in $STACK_DIR; leaving the stack untouched"
  exit 0
fi

if [ "$STATUS" = "running" ]; then
  ACTION="running without $MOUNT_POINT mountinfo entry (stale view)"
else
  ACTION="status=$STATUS"
fi

log "retrying startup ($ACTION): docker compose up -d in $STACK_DIR"
cd "$STACK_DIR" || exit 0
OUT="$(timeout "$COMPOSE_TIMEOUT" docker compose up -d 2>&1)"
RC=$?
if [ "$RC" -ne 0 ]; then
  # Almost certainly the NAS export is still unavailable (mount.nfs error).
  # Swallowed on purpose; the timer retries. Log the first line of output
  # for journal triage.
  log "compose up exited rc=$RC: $(printf '%s' "$OUT" | head -c 300); will retry on next tick"
  exit 0
fi

STATUS="$(container_status)"
if [ "$STATUS" = "running" ] && mount_visible; then
  log "recovered: $CONTAINER running with $MOUNT_POINT mounted"
else
  log "compose up succeeded but $CONTAINER not converged (status=$STATUS); will retry on next tick"
fi
exit 0
