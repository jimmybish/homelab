#!/bin/bash
# llm_shim live-code evidence check (PR#40 finding 4908217181, round-12
# remediation for review t_04c9eba4).
#
# Read-only proof that the RUNNING llm-shim process is executing the code
# the folder holds right now. The round-12 finding: the previous shape
# hashed /app/shim.py THROUGH the read-only bind mount (which always shows
# the NEW host bytes) and compared the container image to the CURRENT tag
# (unchanged, both old, exactly when the restart handler was discarded).
# That combination passed while uvicorn still ran the OLD imported module.
# This version observes an immutable runtime fact instead: the shim
# computes sha256 of its own source file at module IMPORT time
# (LOADED_CODE_SHA in shim.py) and reports it on /health, so the value
# reflects the bytes the live interpreter actually loaded at boot.
#
# Checks:
#   1. container exists and is Running;
#   2. the container's image id equals the CURRENT tagged image id (the
#      rebuild+recreate took -- kept from round 11: necessary, but on its
#      own passable when the handler is discarded and the tag still points
#      at the old image);
#   3. the read-only bind mount source is still the deployed shim.py (mount
#      drift would decouple the process's self-report from the deploy);
#   4. the RUNNING process's self-reported code_sha equals sha256 of the
#      deployed shim.py. In the discarded-handler state the bind mount
#      already shows NEW host bytes while the old process still reports
#      the OLD hash -> FAIL, until a recreate gives the process a fresh
#      import of the new bytes. Re-deploying the OLD bytes again also
#      heals (report matches again), which is correct: the running code
#      then IS the deployed code.
#
# Exit codes: 0 = live process provably runs the deployed code; non-zero =
# mismatch or absent container (fail closed: the caller must not stamp a
# converge whose running code it cannot confirm). Prints one line of
# evidence; no secrets (hashes and mount path only).
#
# Usage: code_live_check.sh <project-folder> <image-ref>
set -u

folder="${1:-}"
image_ref="${2:-}"
if [ -z "$folder" ] || [ -z "$image_ref" ]; then
  echo "usage: code_live_check.sh <project-folder> <image-ref>" >&2
  exit 2
fi

state=$(docker inspect -f '{{.State.Running}}' llm-shim 2>/dev/null) || {
  echo "live-check FAIL container llm-shim absent (rc=$?)"
  exit 1
}
if [ "$state" != "true" ]; then
  echo "live-check FAIL container llm-shim not running (state=${state:-unknown})"
  exit 1
fi

container_image=$(docker inspect -f '{{.Image}}' llm-shim 2>/dev/null)
tagged_image=$(docker image inspect -f '{{.Id}}' "$image_ref" 2>/dev/null)
if [ -z "$tagged_image" ]; then
  echo "live-check FAIL tagged image $image_ref not present"
  exit 1
fi
if [ "$container_image" != "$tagged_image" ]; then
  echo "live-check FAIL container image $container_image != tagged $tagged_image (restart handler did not recreate)"
  exit 1
fi

mount_src=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/app/shim.py"}}{{.Source}}{{end}}{{end}}' llm-shim 2>/dev/null)
if [ "$mount_src" != "$folder/shim.py" ]; then
  echo "live-check FAIL /app/shim.py mount source '${mount_src:-none}' != $folder/shim.py"
  exit 1
fi

deployed_hash=$(sha256sum "$folder/shim.py" 2>/dev/null | cut -d' ' -f1)
if [ -z "$deployed_hash" ]; then
  echo "live-check FAIL deployed shim.py unreadable"
  exit 1
fi

# The process self-report: ask the RUNNING uvicorn what code it imported.
# Port resolved from the container env (SHIM_PORT), no hard dependency on
# 4000. urllib inside the container hits the open (unauthenticated)
# /health endpoint, mirroring the compose healthcheck style.
shim_port=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' llm-shim 2>/dev/null | sed -n 's/^SHIM_PORT=//p' | tail -n 1)
if [ -z "$shim_port" ]; then
  shim_port=4000
fi
health_resp=$(docker exec llm-shim python3 -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:${shim_port}/health',timeout=5).read().decode())" 2>/dev/null)
if [ -z "$health_resp" ]; then
  echo "live-check FAIL /health unreachable inside container"
  exit 1
fi
live_hash=$(printf '%s' "$health_resp" | sed -n 's/.*"code_sha"[[:space:]]*:[[:space:]]*"\([0-9a-f]\{64\}\)".*/\1/p')
if [ -z "$live_hash" ]; then
  echo "live-check FAIL /health reports no code_sha (process predates the boot-fingerprint code: runtime not proven)"
  exit 1
fi
if [ "$live_hash" != "$deployed_hash" ]; then
  echo "live-check FAIL running process loaded $live_hash != deployed $deployed_hash (stale module: recreate did not take)"
  exit 1
fi

echo "live-check ok image=$tagged_image code_sha=$live_hash"
