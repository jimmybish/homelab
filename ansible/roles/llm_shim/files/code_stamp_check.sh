#!/bin/bash
# llm_shim applied-code fingerprint check (PR#40 finding 4908217181).
#
# Computes a content fingerprint (sha256) over the sha256 lines of the
# deployed build inputs -- shim.py, Dockerfile, docker-compose.yaml in the
# compose project folder -- and compares it against the stamp written by
# the last FULLY successful converge. Prints exactly one verdict token:
#
#   llmshim_code_applied  stamp matches the deployed inputs (no-op)
#   llmshim_code_stale    stamp missing, unreadable, or from different
#                         inputs: the caller notifies the restart handler
#                         so THIS converge re-applies, and the stamp is
#                         only rewritten after the restart + live checks
#                         pass. A play that fails between copy and
#                         flush_handlers therefore leaves the stamp
#                         untouched -> the NEXT converge re-detects the
#                         drift (self-heal), which is the whole point.
#
# Content-addressed only (never mtime/size), so re-copying identical bytes
# cannot fake a change and any real byte change (file edit, re-rendered
# compose with new vaulted values, port/env change) flips the fingerprint.
# A missing file hashes to the literal 'missing' line, not an empty digest,
# so a deleted build input reads as stale, exactly like a changed one.
#
# Usage: code_stamp_check.sh <project-folder> <stamp-path>
# Exit codes: 0 = verdict printed; 2 = usage error (caller fails closed).
set -u

folder="${1:-}"
stamp_path="${2:-}"
if [ -z "$folder" ] || [ -z "$stamp_path" ]; then
  echo "usage: code_stamp_check.sh <project-folder> <stamp-path>" >&2
  exit 2
fi

fp=$(
  {
    for f in shim.py Dockerfile docker-compose.yaml; do
      if [ -f "$folder/$f" ]; then
        printf '%s  %s\n' "$(sha256sum "$folder/$f" | cut -d' ' -f1)" "$f"
      else
        printf 'missing  %s\n' "$f"
      fi
    done
  } | sha256sum | cut -d' ' -f1
)

stamp=''
if [ -f "$stamp_path" ]; then
  # Last valid code= line wins; a corrupt stamp simply reads as stale.
  stamp=$(sed -n 's/^code=\([0-9a-f]\{64\}\)$/\1/p' "$stamp_path" | tail -n 1)
fi

if [ -n "$stamp" ] && [ "$stamp" = "$fp" ]; then
  echo "llmshim_code_applied fp=$fp"
else
  echo "llmshim_code_stale fp=$fp"
fi
