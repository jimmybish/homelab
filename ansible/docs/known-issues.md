# Known Issues

Quick-reference runbook for recurring issues. When responding to an alert or troubleshooting a service, check here first before deep-diving.

---

## cAdvisor missing after maintenance

**Confirmed 2026-11-11 (Australia/Sydney):** docker-1, docker-2, proxy, Hermes,
and Sparky had no cAdvisor container or cached image. Prometheus's three
configured cAdvisor targets (docker-1, docker-2, proxy) returned connection
refused, `up=0`, and Grafana `cadvisor-down-1` was firing. Alloy only collects
Docker logs and host metrics here; it does not recreate or scrape cAdvisor.

**Cause:** the 2026-11-10 stop-all maintenance left standalone cAdvisor
containers stopped. The updater's host-global `docker_prune: containers: true`
deleted them, although its task name misleadingly said "for each project".
Compose-only discovery/start cannot recreate non-Compose exporters. Subsequent
image cleanup also removed their unused image; Docker journals on all five
hosts retained the same `gcr.io/cadvisor/cadvisor` digest.

**Restoration / source of truth:** after approved scope unification on
2026-11-11, `cadvisor_hosts` manages both deployment and scraping for docker-1,
docker-2, proxy, Hermes, Sparky, and Nova; immich-1 was added 2026-12-30. The obsolete three-host scrape-only
group was removed after confirming it had no unrelated consumers. The Docker role pins the recovered
v0.55.1 image digest
`sha256:3de2bd5203120b866d74a9b283b2ffb8ec382fbf9dc321814700c6ea6f44ec57`,
retaining port 8089, read-only host mounts, existing UFW rules, and
`unless-stopped` without adding privileged mode.

From `ansible/`, deploy **only** tagged exporter tasks:

```bash
ansible-playbook -i inventory.yaml os_setup.yaml --vault-password-file ~/ansible_key --tags cadvisor --limit cadvisor_hosts
```

Check `--list-tasks` first: only cAdvisor firewall/Compose/migration/metrics tasks should
be selected (other plays may gather facts). Do not use the blanket updater or
an untagged OS/service deployment to restore exporters. A manual stop is not
reversed by `unless-stopped`; use this role to restore the desired started state.

**Compose migration (2026-11-11):** the Docker role now manages
`/etc/docker-storage/cadvisor/docker-compose.yaml` with explicit project
`cadvisor` and unchanged container name/image digest/runtime semantics. The
updater discovers this exact `.yaml` manifest and can recreate missing cAdvisor;
it is a registry service, not a local-only image. The digest remains pinned.
See [migration and rollback](docker-container-updates.md#cadvisor-compose-migration-2026-11-11).
Do not restore the former ongoing standalone `docker_container: state: started`
task alongside Compose.

**Prometheus config-only reload:** use `deploy_grafana.yaml --tags
prometheus_config --limit grafana_host` with the normal inventory/vault flags;
see [the narrow runbook](docker-container-updates.md#prometheus-configuration-only).
Atomic host-file replacement leaves Prometheus's single-file bind on an
unlinked inode. BusyBox `cp` fails with `File exists` on that mount; the handler
uses guarded, truncating `dd` from the directory bind, validates the exact reload
path with promtool, and sends SIGHUP. Stale-bind detection makes a rerun recover
an interrupted publication even when the host file is already current. No
container restart, alert silence, or unrelated stack deployment is required.

**Verification:** inspect running/healthy state, stable restart count and
restart policy; inspect actual startup errors and Docker factory registration.
Require `/metrics` to include version and named-container `container_last_seen`
samples, not merely HTTP 200 or root-cgroup metrics. Check from *inside the
Prometheus container*, not just localhost on the exporter. For docker-1, use its
actual configured scrape IP (`192.168.0.5:8089`), not its FQDN: container DNS for
the collector's own hostname is not the host scrape address. Check the live
`/api/v1/targets` scrape URLs/errors, then `up{job="cadvisor"}` and the Grafana
rule after the 15-second scrape / one-minute alert evaluation cycles.
Hermes/Sparky have no configured `up` series; probe their endpoints directly
from the collector rather than claiming they are monitored.

**Prevention:** the updater no longer performs host-global stopped-container
pruning in any mode; focused regression tests reject it. Image-policy,
discovery, failure cleanup, and check-mode behavior are unchanged. No broad
image/volume garbage collection replaces the removed operation.

---

## Sparky "Node Exporter Scrape Failing" (formerly "Host Down")

**Alert:** `Node Exporter Scrape Failing` (Grafana, uid `host-down-1`, severity: critical) and `Sparky Unreachable (No Logs)` (uid `sparky-unreachable-1`, severity: critical)
**Symptoms:** Repeated flapping firing/resolving of the scrape-failure alert for `sparky.jimmynrose.id.au:9100` / `job=node_exporter`, often many times per hour, while Sparky remains reachable over SSH and its Docker workloads keep running.

**Root cause:** Alloy on Sparky embeds `prometheus.exporter.unix` and self-scrapes it, then relabels the result to look like an external `<host>:9100` target — there is no actual listener being probed. Under Sparky's vLLM workload (which by design uses most of the host's memory), Alloy's own process periodically stalls long enough that it can't service its internal scrape request before the timeout, producing `up=0` with zero samples. Successful scrapes complete in ~35ms; failed ones return nothing after exactly the configured `scrape_timeout` — that bimodal pattern is the signature of this issue (as opposed to a real network/host outage, which produces sustained connection failures, not alternating fast/timeout results).

**A Discord-linked "fix" that did NOT work:** an earlier response diagnosed this as a missing `node_exporter` systemd unit/package and installed the Ubuntu `prometheus-node-exporter` apt package standalone. This did not help, because Alloy was never scraping that package — it was always scraping its own embedded exporter. Prometheus/Grafana evidence (raw `scrape_duration_seconds`, `node_exporter_build_info` build tags) directly disproved that diagnosis: alerts kept firing identically after the package install. Don't repeat this fix — check the actual Alloy config (`ansible/roles/alloy/templates/alloy_config.alloy.j2`) and `alloy_node_exporter_mode` before assuming a missing package.

### Fix (already applied for Sparky)

Sparky is configured (via `ansible/group_vars/spark/vars.yaml` → `alloy_node_exporter_mode: "standalone"`) to run the Ubuntu `prometheus-node-exporter` package as its own systemd service, with Alloy scraping it over loopback (`127.0.0.1:9100`) instead of running the exporter embedded in its own process. This means a stalled/busy Alloy process can no longer block metrics collection. The `job`/`instance` relabeling is unchanged, so the alert rule and dashboards required no changes.

If this recurs on Sparky (or starts on another host), redeploy with:
```
ansible-playbook -i inventory.yaml os_setup.yaml --vault-password-file ~/ansible_key --limit <host>
```
after setting `alloy_node_exporter_mode: "standalone"` in that host's `group_vars`.

### Alert design — two separate signals

Because a scrape failure doesn't necessarily mean the host is down, this alert space is split into two rules:

- **`Node Exporter Scrape Failing`** (`host-down-1`) — fires when Prometheus can't scrape any non-cAdvisor job/instance. This can mean the host is unreachable, *or* that the exporter/agent on that host is too busy to respond in time. Treat it as "metrics collection is broken here", not "the host is down".
- **`Sparky Unreachable (No Logs)`** (`sparky-unreachable-1`) — Loki-based, fires only if Sparky sends zero log lines (journal or Docker) in 5 minutes (`absent_over_time({host="sparky"}[5m])`). Log shipping kept working throughout every occurrence of the scrape-failure issue, so this is a much stronger true host-down signal for Sparky specifically. It's intentionally scoped to Sparky only (the one host that has shown this failure mode) rather than generalized fleet-wide.

**Triage:** if `Node Exporter Scrape Failing` fires for Sparky but `Sparky Unreachable (No Logs)` stays Normal, the host is alive and it's a scrape/agent issue, not an outage.

---

## Spark Hosts Power Off Under GPU Load (No Logs)

**Alert:** `cAdvisor` down for `sparky.jimmynrose.id.au:8089` is usually first, because Prometheus scrapes it directly. Node Exporter goes stale instead of reporting `up=0`.
**Symptoms:** A Spark host (MSI MS-C931, NVIDIA GB10) disappears mid-inference and stays off until it is power-cycled by hand. The journal stops mid-stream with no shutdown, panic, Xid, OOM or thermal message, and `/sys/fs/pstore` is empty.

**Occurrences:** Sparky, 2026-12-22 04:57:21 and 2026-12-26 02:12:31 AEDT. Memory, swap and load were normal both times. The last SoC temperatures were 93°C and 97°C, which Sparky also reaches on days without a failure (the critical trip is 104.8°C). Nova ran the same workload, hotter, without failing.

**Root cause:** Not proven. The symptoms match GB10 power-offs reported by other owners, where a protection circuit cuts power on a current or temperature transient faster than Linux can log it. See [DGX-Spark-Hard-Poweroff-Fix](https://github.com/tonyd2wild/DGX-Spark-Hard-Poweroff-Fix) and [NVIDIA forum 385262](https://forums.developer.nvidia.com/t/dgx-spark-log-less-hard-power-off-under-load-thermal-sensor-fault-firmware-up-to-date-matches-rmad-case-377365/385262).

### Confirm it

Check when the *other* Spark host lost its direct ConnectX-7 links. If they dropped at the moment the logs stopped and stayed down until the host was started again, it lost power rather than hung:

```
ssh nova 'journalctl -k --since "<date>" | grep -E "mlx5_core.*Link (up|down)"'
```

### Mitigation (applied to Sparky and Nova 2026-12-26)

The `spark` role installs `gb10-gpu-clock-cap.service`, which locks the GPU clock to 300-2200 MHz at boot (stock is about 2400 MHz). Change `spark_gpu_clock_max_mhz` to adjust it, then deploy only the cap:

```
ansible-playbook -i inventory.yaml deploy_spark.yaml --vault-password-file ~/ansible_key --tags spark_gpu_clock
```

Check it with `systemctl status gb10-gpu-clock-cap` and `nvidia-smi --query-gpu=clocks.gr --format=csv`. To remove it from a host, run `sudo systemctl disable --now gb10-gpu-clock-cap`, which also restores stock clocks.

**After NVIDIA package updates**, reboot the host or rerun the command above: the upgrade stops `nvidia-persistenced` without starting it again, which also drops the cap.

### If it happens again with the cap active

1. Lower `spark_gpu_clock_max_mhz` (for example to 2000).
2. Update the EC and SoC firmware with `fwupdmgr` in a planned window, then unplug the host fully before starting it. On 2026-12-26 Sparky was on EC 10700 / SoC 10800 and Nova on 10800 / 10900, with 11000 / 11100 available.
3. Raise a warranty claim with MSI.

---

## N8N Discord Trigger Reconnect Loop

**Alert:** `N8N Discord Trigger Reconnect Loop` (Grafana, severity: warning)
**Symptoms:** Discord bot (VirtuaJimmy / Plexibot) stops responding — no 👀 reaction, no replies. Loki shows repeated `removing trigger node` → `Connected to IPC server` log lines from the `n8n` container.
**Root cause:** The Discord trigger community node (`n8n-nodes-discord-trigger`) uses IPC to communicate between the bot process and N8N trigger nodes. Rapid workflow updates (e.g. multiple playbook runs) or activation/deactivation cycles cause the IPC state to desynchronize — the bot receives Discord messages but the trigger node's listener is no longer registered to process them.

### Fix

1. Restart the N8N container:
   ```
   ssh docker-2 'docker restart n8n'
   ```
2. Wait ~15 seconds for bots to reconnect, then verify in logs:
   ```
   ssh docker-2 'docker logs --tail 20 n8n 2>&1 | grep -E "ready and listening|Activated workflow"'
   ```
   Expected: both bots report "ready and listening for messages" and all workflows show "Activated".
3. Test by tagging @VirtuaJimmy in the Alerts channel — expect a 👀 reaction within a few seconds.

### Prevention

- Avoid running `deploy_n8n.yaml` repeatedly in quick succession — each run triggers a workflow deactivate/reactivate cycle.
- The `active: true` flag on the "Discord VirtuaJimmy" workflow entry (added 2026-04-22) ensures the workflow is always re-activated after deployment.

---

## Immich Won't Start: `bind source path does not exist`

If the path is `/srv/immich-media/.immich-media-mounted`, the iSCSI library volume is not mounted on `immich-1`. This is a deliberate guard against writing uploads to the root disk.

Restore the mount (`sudo mount /srv/immich-media`), then run `docker compose start` in `/etc/docker-storage/immich-stack`. The `immich-external-retry` timer does not cover this; it only handles the NFS photo share.

---

## Container Down (During Deployment)

**Alert:** `Container Down` (Grafana, severity: critical)
**Symptoms:** Alert fires for a specific container on a host, but a `deploy_*.yaml` playbook was recently run against that host.
**Root cause:** Ansible playbooks restart containers during deployment (docker-compose up). The `container_last_seen` metric goes stale during the restart window, triggering the alert after the 2-minute `for` duration.

### Triage

1. **Check if a playbook was recently run.** If the alert fires within minutes of a deployment, it's almost certainly transient — wait 2-3 minutes for the container to come back and the alert to auto-resolve.
2. **If no recent deployment**, SSH to the host and check:
   ```
   ssh <host> 'docker ps -a --filter name=<container>'
   ```
   - If the container is restarting (status `Restarting`), check for crash loops:
     ```
     ssh <host> 'docker logs --tail 50 <container> 2>&1'
     ```
   - If the container is stopped/exited, try restarting it:
     ```
     ssh <host> 'cd /opt/docker/<service> && docker compose up -d'
     ```
3. **If the container won't start**, check disk space (`df -h`) and Docker daemon health (`systemctl status docker`).

### Host-to-service reference

| Host | Services |
|------|----------|
| `docker-1` | Sonarr, Radarr, Lidarr, Prowlarr, SABnzbd, qBittorrent, Grafana |
| `docker-2` | Homepage, Paperless, N8N, Maintainerr, Tracearr, JellyPlex-Watched |
| `proxy` | SWAG (internal + external), Overseerr, Seerr |
| `jellyfin-lxc` | Plex, Jellyfin |

---

## Proxmox-2 rpool Uncorrectable I/O Failure

**Symptoms:** The first sign is that **all hosts on proxmox-2 stop sending metrics to Grafana**. Shortly after that, Proxmox-2 becomes completely unresponsive. The console shows a hung ZFS task stack (`zio_wait`, `zvol_write_task`, `dmu_tx_hold_write_by_dnode`) followed by repeated messages like `WARNING: Pool 'rpool' has encountered an uncorrectable I/O failure and has been suspended.` The node usually needs a hard power cycle before it responds again.

**Status:** This is a real storage-path failure, not a benign reboot or a thermal pad issue. The 990 Pro temperature trace showed the NVMe was not hot when metrics stopped, and the Asus NUC 12 Pro chassis has identical built-in thermal pads on Proxmox-1 and Proxmox-2.

### NVMe Baseline for Both Proxmox Nodes (2026-10-21)

User-provided `smartctl -i /dev/nvme0n1` output confirms that both nodes were running firmware **`4B2QJXD7`** at the capture times below. These are pre-update readings; no firmware update was performed as part of recording them. The shared model and firmware do not establish that both nodes' failures have the same root cause.

| Field | proxmox-1 | proxmox-2 |
|-------|-----------|-----------|
| Capture time (AEDT, UTC+11) | 2026-10-21 10:57:07 | 2026-10-21 10:58:05 |
| Model number | Samsung SSD 990 PRO 2TB | Samsung SSD 990 PRO 2TB |
| Serial number | `S7DNNU0Y674859F` | `S7DNNU0Y674865L` |
| Firmware version | `4B2QJXD7` | `4B2QJXD7` |
| Namespace 1 utilization at capture | 740,095,266,816 bytes (740 GB) | 1,182,099,603,456 bytes (1.18 TB) |
| Namespace 1 IEEE EUI-64 | `002538 4651a40dcb` | `002538 4651a40dd1` |

Additional fields were identical on both drives:

| Field | Value |
|-------|-------|
| PCI vendor/subsystem ID | `0x144d` |
| IEEE OUI identifier | `0x002538` |
| Total NVM capacity | 2,000,398,934,016 bytes (2.00 TB) |
| Unallocated NVM capacity | 0 bytes |
| Controller ID | 1 |
| NVMe version | 2.0 |
| Number of namespaces | 1 |
| Namespace 1 size/capacity | 2,000,398,934,016 bytes (2.00 TB) |
| Namespace 1 formatted LBA size | 512 bytes |

### NVMe Firmware Tracking

The baseline above is historical. Current firmware per node:

| Node | Drive serial | Firmware | Updated | Verified |
|------|--------------|----------|---------|----------|
| proxmox-1 | `S7DNNU0Y674859F` | **`8B2QJXD7`** (Samsung, Dec 2025: "To improve read-operation stability") | 2026-11-08, from `4B2QJXD7` | Prometheus `node_nvme_info{firmware_revision="8B2QJXD7"}` from 15:17 AEDT; host rebooted 15:15:20 AEDT (last pre-update sample 14:24 AEDT) |
| proxmox-2 | `S7DNNU0Y674865L` | `4B2QJXD7` (Samsung, Dec 2024) | Not yet updated | Prometheus `node_nvme_info` on 2026-11-08 |

Check current values at any time with `node_nvme_info{instance=~"proxmox-[12].*"}` in Prometheus or `smartctl -i /dev/nvme0n1` on the node.

**Why proxmox-1 was updated:** proxmox-1 hung during the 04:00 PBS backup on 2026-10-18 (~05:46 AEDT) and 2026-10-21 (~05:54 AEDT). Loki retained kernel `nvme nvme0: I/O tag … timeout` READ/WRITE/FLUSH aborts and a controller reset just before logging stopped, each time while an LXC on `local-zfs` was being uploaded. Backups on 2026-10-19 and 2026-10-20 completed. The backup task status `Error: unexpected status` is a consequence of the hang, not its cause.

**What to watch:** while proxmox-2 stays on `4B2QJXD7`, the two nodes give a direct comparison. If proxmox-1 completes nightly backups with no NVMe timeouts and proxmox-2 still has storage hangs, that supports firmware as a factor. If proxmox-1 hangs again with NVMe timeouts on `8B2QJXD7`, firmware alone is not the fix. Note that nightly backups also succeeded on some nights before the update, so a few clean nights is not conclusive.

**Updating a drive:** Samsung's ISO cannot be written with Etcher/DD for these NUCs. Its El Torito and MBR boot records are BIOS-only, and NUC 12 Pro firmware is UEFI-only with no CSM. Format the USB as GPT + FAT32 and copy the ISO contents onto it (it contains `\EFI\BOOT\BOOTX64.EFI`), or use Rufus with the ISO selected (GPT, UEFI non-CSM, FAT32, ISO Image mode). Boot it from the F10 menu. Disable Secure Boot temporarily if it is rejected.

### Ruled Out

- **Thermal pad differences**: Both NUCs use the same chassis and built-in thermal pads.
- **NVMe overheating**: The temperature graph for Proxmox-2 was only around the mid-40s to low-60s °C when metrics stopped, well below throttle territory.
- **A simple deployment restart**: The node is fully hung and stops serving metrics before the hard power-off.
- **ZFS replication deadlock as the primary explanation**: The console evidence points to an uncorrectable I/O suspension on `rpool`, not just a stuck replication job.

### Yet To Be Implemented

- **Disable NVMe APST / power-state management** by setting `nvme_core.default_ps_max_latency_us=0` on the Proxmox boot cmdline. Verified 2026-11-08 (read-only):
  - **proxmox-2: done.** In both the running and configured cmdline; `/sys/module/nvme_core/parameters/default_ps_max_latency_us` = `0`. Applied by the `proxmox` role on 2026-06-14 (backup `/etc/kernel/cmdline.82807.2026-06-14@13:39:13~`), active since the 2026-07-29 reboot. Boots via systemd-boot.
  - **proxmox-1: done, verified after reboot at 2026-11-08 15:43:20 AEDT.** The running cmdline includes `nvme_core.default_ps_max_latency_us=0` and `/sys/module/nvme_core/parameters/default_ps_max_latency_us` reads `0`. Kernel 6.17.13-2-pve, NVMe firmware `8B2QJXD7`, `rpool` ONLINE. Before this it had sysfs value `100000`: proxmox-1 boots via **GRUB** on its ESP (`09C0-9F7F`), and GRUB ignores `/etc/kernel/cmdline`, so the role's original task never applied. The `proxmox` role now also deploys `/etc/default/grub.d/zz-nvme-apst.cfg`, which appends the parameter to `GRUB_CMDLINE_LINUX` (normal and recovery entries), then runs `proxmox-boot-tool refresh` (`update-grub` in GRUB mode). Applied with `deploy_proxmox.yaml --tags nvme_apst` on 2026-11-08; rerunning with that tag prints each node's APST state.
  - `nvme-cli` is not installed on either node, so the APST feature (`nvme get-feature /dev/nvme0 -f 0x0c -H`) has not been read from the controller itself.
  - Because proxmox-1 changed firmware and APST together (APST disabled from 2026-11-08 15:43), the two nodes now have the same APST state but different firmware. A stable proxmox-1 from here on can't be attributed to firmware or APST alone, since both changed on the same day.
- **Update Samsung 990 Pro firmware** on both nodes to the newest available release. proxmox-1 is done (`8B2QJXD7`, 2026-11-08); proxmox-2 is still on `4B2QJXD7`. See NVMe Firmware Tracking above.
- **Enable persistent journaling** so the last boot's kernel and ZFS messages survive a hard reset.
- **Enable crash capture** with `kdump` or equivalent so a future hang/panic can be inspected.
- **Add storage-path alerting** for NVMe media errors, I/O timeouts, and repeated ZFS suspend events.

### Data Collection Checklist

When the issue is active, collect the following before power-cycling if possible. The metric blackout itself is the earliest signal, so note the exact time Grafana stopped receiving samples from proxmox-2:

1. `zpool status -v rpool` and `zpool events -v`
2. `smartctl -a /dev/nvme0n1` and `nvme smart-log /dev/nvme0`
3. `dmesg | grep -E 'error|fail|nvme|zfs|I/O|timeout|hung'`
4. `journalctl -b -1 -p err --no-pager` if persistent journaling is enabled
5. Grafana/Prometheus temperature graphs for both Proxmox nodes
6. The exact console text showing the first `rpool` suspend message and the hung-task stack

### Next Steps

1. Keep NVMe temperature alerting in place for early warning. As of 2026-10-23 it evaluates only the **Composite** sensor (hwmon `temp1`, which Samsung's 0-70°C operating spec is measured against): `NVMe Drive Temperature High` warns above 70°C for 10 minutes and recovers below 65°C; `NVMe Drive Temperature Critical` fires when the composite reaches the drive-reported warning threshold (~82°C) or the drive asserts its SMART temperature alarm. The previous 68°C rule alerted on the hottest of all sensors, so daily backup-load peaks on Sensor 2 caused firing/recovery noise.
2. Apply the NVMe APST change and firmware update before the next heavy write window. Firmware is updated on proxmox-1 only; decide whether to update proxmox-2 now or keep it on `4B2QJXD7` for a while as a comparison.
3. Capture the commands above during the next failure so we can confirm whether the trigger is power-state handling, firmware, or another NVMe path issue.

---

## High Error Rate in Logs

**Alert:** `High Error Rate in Logs` (Grafana, severity: warning)
**Symptoms:** Alert fires with labels `host` and `container_name` identifying the source. The alert query already filters out known noise (Loki internals, Grafana provisioning loggers, `context canceled`).

### Triage

1. **Identify the source** from the alert labels: `host` and `container_name`.
2. **Query Loki for the actual error lines** — the alert only counts errors, not the content. Use the `grafana_admin` agent or query directly:
   ```logql
   {container_name="<container>", host="<host>"} | logfmt | level=~"(?i)error|fatal|panic"
   ```
3. **Common false positives:**
   - **Loki/Grafana self-feedback**: The alert query excludes most internal Loki noise, but new internal callers may slip through. If the errors are from `loki` or `grafana` containers and reference internal Go packages (`caller=*.go`), consider adding an exclusion to the alert query in `provisioning_alertrules.yaml.j2`.
   - **Transient network errors**: Brief DNS or connectivity blips can cause error spikes across multiple containers. If errors cluster around the same timestamp and resolve quickly, no action needed.
   - **Container startup errors**: Some services log errors during initialization (e.g. waiting for a database). If the container just restarted, wait a minute and check if errors stop.
4. **If errors are persistent and real**, check the specific service:
   - Look for config changes, failed updates, or resource exhaustion.
   - Check `docker logs --tail 100 <container>` on the host for full context.
   - Restart the container if the errors suggest a stuck state.

---

## WireGuard (wg-easy) Handshake Fails on Mobile Carriers

**Alert / Symptom:** WireGuard client on iOS/Android connects fine from home Wi-Fi but from cellular data (LTE/5G) it loops handshake timeouts. Pings and browsing over the tunnel all fail. `docker exec wg-easy wg show wg0` shows the peer with no `endpoint`, no `latest handshake`, and no `transfer` counters. `tcpdump -i wg0` inside the container shows zero packets.

### Root Cause

Australian mobile carriers (Telstra confirmed, likely others) run their LTE/5G APN as **IPv6-only with 464XLAT/NAT64**. The phone wraps the WireGuard endpoint's IPv4 address into an IPv6 address using the carrier's PLAT prefix (e.g. `2001:8004::/32` for Telstra), sends the UDP packet over v6, and the carrier's PLAT gateway translates it back to v4 at the edge.

The PLAT gateway silently drops UDP traffic on non-standard ports. WireGuard's default **UDP 51820 is blocked**. Only well-known UDP ports (`53`, `443`, `500`, `4500`) survive translation.

### Fix

Move the client-facing WireGuard port to **UDP 4500** (IPsec NAT-T port, always allowed by carrier PLATs) while keeping the container's internal listen port at 51820.

**pfSense NAT Port Forward:**
- Interface: WAN
- Protocol: UDP
- Destination: WAN address
- Destination port: `4500`
- Redirect target IP: proxy host (e.g. `192.168.0.200`)
- Redirect target port: **`51820`** (translate external 4500 → internal 51820)
- Description: `wg-easy WireGuard (carrier-friendly)`

**wg-easy admin UI:**
- WireGuard Host: `vpn.<domain>` (unchanged)
- WireGuard Port: `4500` — this only changes the `Endpoint =` line in generated client configs. The container keeps `ListenPort = 51820` internally.

**iOS client:** Delete the old tunnel, download the new profile from wg-easy (endpoint should read `:4500`), scan the QR code, connect. Handshake completes within seconds.

### Verification

- On pfSense (via API): `firewall/states` should show a UDP flow to `<proxy>:4500` with `bytes_out > 0` (bidirectional traffic)
- On the proxy host: `docker exec wg-easy wg show wg0` shows peer with recent `latest handshake` and non-zero `transfer`
- Inside the container: `tcpdump -i wg0` shows client traffic when you use apps on the phone

### Notes

- The **existing role does not automate this**. The pfSense NAT rule and the wg-easy UI port setting are manual steps. If we ever add multi-carrier VPN support, bake `wg_easy_client_port: 4500` into the role and drive both the container's `WG_PORT` and a shared NAT task.
- Home Wi-Fi over IPv4 works on either port, so home users won't notice — this only bites when a client uses cellular data.
- Also check DNS: iOS on carrier IPv6 will refuse to use a bare IPv4 DNS server if `Allowed IPs` is a split tunnel. Use full tunnel (`0.0.0.0/0, ::/0`) plus `DNS = 192.168.0.1` in the client config.
