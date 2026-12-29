# OpenBAO

Secrets manager on `bao-1` (Proxmox VMID 111). Services read it only at deploy
time, so an outage stops playbook runs, not running services.

Only the owner can log in to `bao-1`. Unlock its key first, for a limited time:

```bash
ssh-add -t 4h ~/.ssh/bao-1
```

`AddKeysToAgent yes` in `~/.ssh/config` would keep the key unlocked until the agent
exits. Give this host its own entry above `Host *`:

```
Host bao-1
  IdentityFile ~/.ssh/bao-1
  AddKeysToAgent 4h
```

Run everything below from `ansible/`.

## Deploy or update

```bash
ansible-playbook -i inventory.yaml deploy_openbao.yaml
```

Base OS: `os_setup.yaml -e os_setup_hosts=openbao_host --limit openbao_host`. To upgrade OpenBAO, change
`openbao_version` and `openbao_image_digest` together in `roles/openbao/vars/main.yaml`.

## First login (once)

```bash
ssh -t -i ~/.ssh/bao-1 jimmy@bao-1 sudo openbao-first-login
```

Shows the offline recovery kit, then sets the admin password. Store the kit away from
`mgmt` and PBS. If interrupted, run it again.

### If first login loses the recovery key

OpenBAO shows this key only once, so a crash at the wrong moment can lose it. A new
instance holds no secrets yet, so start again. **This deletes all OpenBAO data**; never do
it on an instance that is in use.

```bash
# On bao-1
cd /etc/docker-storage/openbao && sudo docker compose down
sudo sh -c 'rm -rf data/* bootstrap/admin_password /mnt/openbao-seal/recovery-key.*'
```

Then run the deployment again and repeat the first login.

## Policies, AppRoles and snapshots

Asks for the admin password. `HOMELAB_BAO=off` is needed because this is what creates the
credentials that playbooks normally load secrets with:

```bash
HOMELAB_BAO=off ansible-playbook -i inventory.yaml deploy_openbao.yaml --tags openbao_config
```

To replace a lost or exposed Ansible credential:

1. In the UI, delete the AppRole `ansible-<user>`. This revokes the old credential.
2. On `mgmt`, delete that user's `~/.config/homelab/bao.json`.
3. Rerun the command above.

## How playbooks get secrets

`vars_plugins/openbao.py` loads every key under `homelab/ansible/` once per run, as a
variable of the same name.

- Only the three Grafana token keys are accepted from `grafana_tokens`, because agents can
  change that record. Adding another means updating `WRITABLE_KEYS` in the plugin.
- `group_vars` wins, so a leftover `!vault` value hides the one in OpenBAO.
- Ad-hoc commands need `--playbook-dir .`; `ansible-inventory` shows placeholders only.
- `HOMELAB_BAO=off` skips OpenBAO, e.g. to redeploy it while it is down.

## Changing a secret

Edit it in the UI under `homelab/ansible/<service>`, then rerun that service's playbook.
Some values need more:

| Secret | Also needed |
|---|---|
| `kanban_ui_access_token` | Delete `token.txt` in the Kanban deploy folder first; the role only writes it once |
| `kanban_ui_proxy_secret` | A full Kanban run, so the SWAG vhost and the container change together |
| `llm_shim_upstream_key` | Nothing. The upstream engine checks no key, but the value can't be empty |
| Database passwords | Change it inside the database too; the container only reads it on first start |

## OpenBAO is sealed or won't start

It unseals itself using the key on its own 1 GB disk.

1. `findmnt /mnt/openbao-seal`: if it isn't mounted, check `scsi1` is attached to VM 111.
2. `sudo docker logs openbao | grep -v '^{'`
3. If the key file is missing, recreate it from the kit. **Never generate a new one**: it
   can't open existing data.

   ```bash
   sudo sh -c 'umask 077; base64 -d > /mnt/openbao-seal/keys/unseal-<key id>.key'   # paste, Enter, Ctrl+D
   sudo chown openbao:openbao /mnt/openbao-seal/keys/unseal-<key id>.key
   sudo docker restart openbao
   ```

PBS restores never include the key disk. Add a blank 1 GB `scsi1` (`backup=0`) to the VM,
prepare it, then do step 3:

```bash
sudo mkfs.ext4 -L openbao-seal /dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi1
sudo mount /mnt/openbao-seal
sudo install -d -o openbao -g openbao -m 0500 /mnt/openbao-seal/keys
```

## Prove the backups work

```bash
ssh -t -i ~/.ssh/bao-1 jimmy@bao-1 sudo openbao-restore-drill
```

Restores the newest snapshot into a temporary in-memory copy using the seal key **you
type from the offline kit**, then deletes it. The live server isn't changed. Run it after
any seal key change, and occasionally to check the kit is still readable.

## Rebuild when OpenBAO is unavailable

The OpenBAO playbooks need four settings that live in OpenBAO itself, under
`homelab/ansible/site`. Keep a copy with the recovery kit, in a password manager you can
reach while the homelab is down, and update it if one changes:

```json
{"internal_domain": "example.home", "docker_user": "...", "timezone": "Region/City", "ntp_server": "..."}
```

To rebuild, save it on `mgmt` as `/dev/shm/openbao-bootstrap.json` (held in memory), then:

```bash
# New VM only
HOMELAB_BAO=off ansible-playbook -i inventory.yaml os_setup.yaml \
  -e os_setup_hosts=openbao_host --limit openbao_host -e @/dev/shm/openbao-bootstrap.json

HOMELAB_BAO=off ansible-playbook -i inventory.yaml deploy_openbao.yaml \
  -e @/dev/shm/openbao-bootstrap.json
rm /dev/shm/openbao-bootstrap.json
```

`HOMELAB_BAO=off` also skips DNS, because the router's API key is in OpenBAO. If the
`openbao` name is missing, run `deploy_openbao.yaml` again once secrets load normally.

## Restore a snapshot

Snapshots are taken daily at 04:15 into `/var/backups/openbao` and reach PBS with the VM.
They can only be opened with the seal key.

1. Deploy a fresh instance that uses the **same** seal key file and key ID.
2. Log in with its one-time password and force-restore:

   ```bash
   curl --cacert <ca.crt> -H "X-Vault-Token: $TOKEN" --data-binary @openbao-<date>.snap \
     https://bao-1:8200/v1/sys/storage/raft/snapshot-force
   ```

3. **Restart the container.** It reports unhealthy (HTTP 500) until then.
4. Log in with the original admin password. The one-time password no longer works.
