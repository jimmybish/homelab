# Frigate

NVR on `nvr` (VMID 106, proxmox-2). Deploy from `ansible/`:

```bash
ansible-playbook -i inventory.yaml deploy_frigate.yaml
```

## Camera logins

Stored in OpenBAO under `homelab/ansible/frigate`, one pair per camera, numbered by the
last octet of its address (11, 12 and 13):

- `frigate_camera_<n>_user`: letters, digits, `_` or `-` only
- `frigate_camera_<n>_password`: no whitespace, including a trailing line break

Camera names in `roles/frigate/vars/main.yaml` use lowercase letters, digits and `_` only.

After changing one, rerun the playbook. It recreates the container with the new login.

## Configuration

The role writes `config.yml` once. After that the Frigate UI owns it, so zones and masks
survive redeployment. `-e frigate_config_force=true` overwrites it from the template and
keeps a backup beside it.

## GPU missing or decoder crashing

**Symptoms:** `/dev/dri/renderD128` is missing on `nvr`, Frigate will not start, or its log repeats `Ffmpeg process crashed unexpectedly`.

### Background

`nvr` (VMID 106, proxmox-2) receives an **SR-IOV virtual function** (`00:02.3`), not the whole iGPU. Stock Ubuntu i915 cannot drive it and logs `Device is non-operational; MMIO access returns 0xFFFFFFFF!`. The `frigate` role therefore pins a kernel and the `i915-sriov-dkms` driver together, with a small patch for kernel APIs Ubuntu backported. Never pass `00:02.0` to a VM; upstream warns that it crashes every other virtual function.

### Fix

1. **Wrong kernel:** `uname -r` must match `frigate_kernel_version`. If a newer kernel was installed, purge it so GRUB boots the pinned one, then rerun `deploy_frigate.yaml --tags frigate_gpu`. Kernel 6.8.0-151 is reported to hang at boot with this driver ([issue 522](https://github.com/strongtz/i915-sriov-dkms/issues/522)).
2. **Driver:** `modinfo -n i915` must be under `updates/dkms`, and `dmesg | grep i915` must show `Running in SR-IOV VF mode`.
3. **`Failed to sync surface`:** the config is using `preset-vaapi`, which crashes every 20-60 seconds on this GPU. Use `preset-intel-qsv-h264` and keep every camera's detect stream on H.264.
4. **`bind source path does not exist: /srv/frigate-media/.frigate-media-mounted`:** the QNAP iSCSI volume is not mounted. This is a deliberate guard against recording to the root disk. Restore the mount (`sudo mount /srv/frigate-media`), then run `docker compose start` in `/etc/docker-storage/frigate`.

### Upgrading

The driver release that supports kernel 6.8 is unmaintained, and `nvr` gets no kernel security updates while pinned. The long-term fix is to rebuild `nvr` on a release whose kernel the current driver supports, then update the pins and drop the patch.
