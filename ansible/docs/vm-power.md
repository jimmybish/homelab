# Proxmox VM power

From `ansible/`, preview shutdown, startup or a rolling power cycle:

```bash
ansible-playbook -i inventory.yaml shutdown_hosts.yaml --vault-password-file ~/ansible_key -e target_hosts=docker-1,proxy --check
ansible-playbook -i inventory.yaml power_on_vms.yaml --vault-password-file ~/ansible_key -e target_hosts=docker-1,proxy --check
ansible-playbook -i inventory.yaml power_cycle_vms.yaml --vault-password-file ~/ansible_key -e target_hosts=docker-1,proxy --check
```

Remove `--check` to apply. Omit `-e target_hosts=...` for an interactive
prompt. Use exact inventory names. Shutdown accepts mixed selections and
respects `--limit`: it verifies host-specific Grafana silences, shuts down
managed VMs via Proxmox first, then uses SSH for other selected hosts.
Check mode skips silence creation and previews SSH shutdown without connecting.
Startup and cycling accept only `ubuntu_qemu_guests`; use `target_hosts`,
not `--limit`. Both Proxmox nodes must be reachable for VM operations.

VMs are processed in input order. Shutdown waits up to 180 seconds and
never forces power off. A failure stops the batch; earlier changes remain.
Startup verifies Proxmox reports `running`, not application readiness.
Cycling rejects stopped VMs before starting the batch. It verifies shutdown,
starts the same VM and waits up to five minutes for Ansible connectivity
before advancing. If startup fails, check Proxmox and use `power_on_vms.yaml`
to recover a stopped VM.

## Grafana notifications

Shutdown requires active silences for every selected host. Cycling applies
the same check per VM. Each host gets two 24-hour silences: `host` matches
its inventory name and `instance` matches its short name or internal FQDN
with an optional port. Alerts without those labels are not muted. Check mode
does not write to Grafana.

Startup removes the selected VMs' power silences after all report running.
Cycling removes each VM's silences after it reconnects. If Grafana or its
proxy is offline, start both before retrying cleanup. For manual starts,
non-VM hosts or interrupted runs, expire the relevant `ansible:host-power:<name>`
entries in Grafana once the host is back, or let them expire after 24 hours.
