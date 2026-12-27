#!/usr/bin/env bash
# Onboards a new host: adds it to existing inventory.yaml groups, bootstraps
# the virtuajimmy agent user via the host's original build credentials, then
# runs os_setup.yaml against it. The agent user can be skipped for hosts agents
# must not log in to; Ansible then connects as the build user instead.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ANSIBLE_DIR="$(cd "$SCRIPT_DIR/ansible" && pwd)"
INVENTORY_FILE="$ANSIBLE_DIR/inventory.yaml"

read -rp "Hostname or IP: " HOST
[[ -z "$HOST" ]] && { echo "Hostname/IP is required." >&2; exit 1; }

read -rp "Build user (existing SSH account on the host): " BUILD_USER
[[ -z "$BUILD_USER" ]] && { echo "User is required." >&2; exit 1; }

read -rp "Path to private key for that user: " KEY_PATH
[[ -z "$KEY_PATH" ]] && { echo "Key path is required." >&2; exit 1; }
KEY_PATH="${KEY_PATH/#\~/$HOME}"
[[ -f "$KEY_PATH" ]] || { echo "Key file not found: $KEY_PATH" >&2; exit 1; }
chmod 600 "$KEY_PATH"

read -rp "Role(s) to add under in inventory.yaml (space/comma separated) [ubuntu]: " ROLES_INPUT
ROLES_INPUT="${ROLES_INPUT:-ubuntu}"
IFS=', ' read -ra ROLES <<< "$ROLES_INPUT"

mapfile -t VALID_GROUPS < <(grep -E '^[A-Za-z0-9_]+:$' "$INVENTORY_FILE" | sed 's/:$//')
for role in "${ROLES[@]}"; do
  if ! printf '%s\n' "${VALID_GROUPS[@]}" | grep -qx "$role"; then
    echo "ERROR: group '$role' does not exist in inventory.yaml. This script only adds to existing groups." >&2
    echo "Valid groups: ${VALID_GROUPS[*]}" >&2
    exit 1
  fi
done

read -rp "Create the AI agent user (virtuajimmy, passwordless sudo) on this host? [Y/n] " AGENT_INPUT
case "${AGENT_INPUT:-y}" in
  [Yy]|[Yy][Ee][Ss]) CREATE_AGENT=true ;;
  [Nn]|[Nn][Oo]) CREATE_AGENT=false ;;
  *) echo "Answer y or n." >&2; exit 1 ;;
esac

if [[ "$CREATE_AGENT" == false ]]; then
  for role in "${ROLES[@]}"; do
    if [[ "$role" == "ubuntu" || "$role" == "debian" ]]; then
      echo "ERROR: hosts in '$role' are managed as virtuajimmy. Use a dedicated group to skip the agent user." >&2
      exit 1
    fi
  done

  # These settings must outlive this run: without them, the next playbook would connect
  # as virtuajimmy again and recreate the account.
  for setting in 'os_configure_manage_agent_user: *false' 'ansible_user:' 'ansible_ssh_private_key_file:'; do
    found=false
    for role in "${ROLES[@]}"; do
      if grep -rqsE "^${setting}" "$ANSIBLE_DIR/group_vars/$role" "$ANSIBLE_DIR/group_vars/$role.yaml"; then
        found=true
      fi
    done
    if [[ "$found" == false ]]; then
      echo "ERROR: group_vars for ${ROLES[*]} must set '${setting/ \*/ }' to skip the agent user." >&2
      echo "See ansible/group_vars/openbao_host/vars.yaml for an example." >&2
      exit 1
    fi
  done
fi

echo
echo "Host:  $HOST"
echo "User:  $BUILD_USER"
echo "Key:   $KEY_PATH"
echo "Roles: ${ROLES[*]}"
echo "Agent: $CREATE_AGENT"
read -rp "Proceed with inventory update + os_setup run? [y/N] " CONFIRM
[[ "$CONFIRM" =~ ^[Yy]$ ]] || { echo "Aborted."; exit 0; }

# Insert the host under each requested group's existing "hosts:" block, preserving file formatting.
for role in "${ROLES[@]}"; do
  python3 - "$INVENTORY_FILE" "$role" "$HOST" << 'PYEOF'
import re
import sys

inventory_path, group, host = sys.argv[1], sys.argv[2], sys.argv[3]

with open(inventory_path) as f:
    lines = f.readlines()

group_header = f"{group}:\n"
start = next((i for i, line in enumerate(lines) if line == group_header), None)
if start is None:
    print(f"ERROR: group '{group}' not found", file=sys.stderr)
    sys.exit(1)

end = len(lines)
for i in range(start + 1, len(lines)):
    stripped = lines[i].rstrip("\n")
    if stripped and not stripped.startswith(" ") and not stripped.startswith("#"):
        end = i
        break

hosts_idx = next((i for i in range(start + 1, end) if re.match(r'^\s{2}hosts:\s*$', lines[i])), None)
if hosts_idx is None:
    print(f"ERROR: no 'hosts:' key found under group '{group}'", file=sys.stderr)
    sys.exit(1)

host_pattern = re.compile(rf'^\s*{re.escape(host)}:\s*$')
if any(host_pattern.match(lines[i]) for i in range(hosts_idx + 1, end)):
    print(f"SKIP: '{host}' already present under group '{group}'")
    sys.exit(0)

indent = "    "
for i in range(hosts_idx + 1, end):
    m = re.match(r'^(\s+)\S', lines[i])
    if m:
        indent = m.group(1)
        break

lines.insert(hosts_idx + 1, f"{indent}{host}:\n")
with open(inventory_path, "w") as f:
    f.writelines(lines)
print(f"ADDED: '{host}' under group '{group}'")
PYEOF
done

cd "$ANSIBLE_DIR"

if [[ "$CREATE_AGENT" == false ]]; then
  SETUP_HOSTS="$(IFS=:; echo "${ROLES[*]}")"
  BUILD_VARS=(-e ansible_user="$BUILD_USER" -e ansible_ssh_private_key_file="$KEY_PATH")

  echo
  echo "==> Verifying $BUILD_USER connectivity"
  ansible "$HOST" -i inventory.yaml --playbook-dir . -m ping "${BUILD_VARS[@]}"

  echo
  echo "==> Running os_setup.yaml on $HOST as $BUILD_USER (no agent user)"
  ansible-playbook -i inventory.yaml os_setup.yaml \
    --limit "$HOST" \
    --ask-become-pass \
    "${BUILD_VARS[@]}" \
    -e os_setup_hosts="$SETUP_HOSTS" \
    -e os_configure_manage_agent_user=false

  echo
  echo "Onboarding complete for $HOST (agent user not created)."
  exit 0
fi

echo
echo "==> Bootstrapping virtuajimmy agent user on $HOST"
ansible-playbook -i inventory.yaml os_setup.yaml \
  --limit "$HOST" \
  --tags agent_user \
  --ask-become-pass \
  -e ansible_user="$BUILD_USER" \
  -e ansible_ssh_private_key_file="$KEY_PATH"

echo
echo "==> Verifying agent user connectivity"
ansible "$HOST" -i inventory.yaml --playbook-dir . -m ping

echo
echo "==> Running os_setup.yaml on $HOST"
ansible-playbook -i inventory.yaml os_setup.yaml \
  --limit "$HOST"

echo
echo "Onboarding complete for $HOST."
