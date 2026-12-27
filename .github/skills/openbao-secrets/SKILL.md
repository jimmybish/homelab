---
name: openbao-secrets
description: 'Use when: a service needs a new secret, changing or rotating a stored secret, referencing secrets in roles or templates, or troubleshooting playbooks that cannot load secrets from OpenBAO. Replaces Ansible Vault.'
---

# Secrets in OpenBAO

Secrets and private values (domains, IDs, API keys, passwords) live in OpenBAO under
`homelab/ansible/<service>`. Every playbook loads them automatically as ordinary
variables, named after each key. Operations and recovery: `ansible/docs/openbao.md`.

## Using a secret

Reference it like any variable, e.g. `{{ paperless_db_password }}`. No lookup or extra flag.

- Set `no_log: true` and `diff: false` on any task that renders a secret.
- Files containing secrets must not be world-readable: `0640` or tighter.
- For MCP servers and other images you build, mount secrets as files instead of
  environment variables. See `ansible/tasks/mcp_secret_files.yaml`.

## Adding or changing a secret

Agents can read secrets but not write them. Ask the owner, giving them:

1. **Path:** `homelab/ansible/<service>`
2. **Key:** the variable name, unique across all services, e.g. `<service>_db_password`
3. **Value:** where to get it, or a command to generate it, e.g. `openssl rand -hex 32`

The owner adds it in the OpenBAO UI. If the path exists, they must add the key to it as a
new version, not replace the other keys. Rerun the service's playbook afterwards.

The one exception is `grafana_tokens`: the grafana role mints those and stores them with
`ansible/tasks/openbao_patch_secret.yaml`.

## Rules

- Never put a secret in the repo, encrypted or not. This repo is public.
- Never define a secret in `group_vars`: it would silently override OpenBAO.
- Never print a secret. `ansible-inventory` is safe because it shows placeholders, but
  `debug` is not.
- Values are used literally. Jinja inside a secret is not evaluated.

## If secrets don't load

| Message | Cause |
|---|---|
| `cannot reach` or `it is sealed` | OpenBAO is down. Tell the owner; only they can log in to its host |
| `cannot read credentials` | This user has no `~/.config/homelab/bao.json` |
| `login rejected` | The credential was revoked, or this isn't running on `mgmt` |
| `'x' is undefined` | Key missing from OpenBAO. For ad-hoc `ansible`, add `--playbook-dir .` |

Don't work around it by adding the value elsewhere.
