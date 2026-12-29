#!/bin/bash
# Starts immich_server again after its NAS mount failed. Docker records that failure on
# the container, but `restart: unless-stopped` never retries it.
#
# Acts only on that recorded failure, so a deliberate stop or `docker compose down` is
# left alone. The record clears on the next successful start. To keep Immich down during
# a NAS outage, stop immich-external-retry.timer as well.
set -u

state="$(docker inspect -f '{{.State.Running}} {{.State.Error}}' immich_server 2>/dev/null)" || exit 0
[[ "$state" == "false "*"failed to mount local volume"* ]] || exit 0

echo "NAS mount failed at the last start; starting immich_server again"
# A mount from an unreachable NAS can block for minutes.
if output="$(timeout 240 docker start immich_server 2>&1)"; then
  echo "immich_server started"
else
  echo "Still failing, will retry: ${output:0:300}"
fi
# The timer retries, so an unreachable NAS shouldn't leave a failed unit.
exit 0
