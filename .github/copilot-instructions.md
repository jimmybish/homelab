This is a homelab infrastructure-as-code repository managed with Ansible. It deploys and configures Docker-based services across Proxmox VMs and LXC containers.

## Key Facts

- All Ansible work lives under `ansible/` — playbooks, roles, inventory, and group_vars
- Services are deployed as Docker containers via Ansible roles
- Secrets live in OpenBAO and load automatically in playbooks (see `ansible/docs/openbao.md`). Never put them in `group_vars`
- No `ansible.cfg` exists — **always** pass `-i inventory.yaml` when running playbooks
- Standard run command: `ansible-playbook -i inventory.yaml <playbook>.yaml`
- Reverse proxy is SWAG with two instances: `swag_internal` (LAN) and `swag_external` (internet)
- DNS is managed via OPNsense API
- Homepage dashboard aggregates all services
- Proxmox hosts the VMs and LXC containers

## Working Style

- Keep answers short, factual, and actionable
- Read existing code before suggesting changes
- Use Context7 to look up documentation when unsure about module parameters, APIs, or syntax
- Use skills from `.github/skills/` when performing tasks that match their descriptions
- **When creating a new service role**, follow `ansible/docs/new-service-runbook.md` step-by-step — read it at the start and use it as the task list throughout. Do not skip phases or reorder steps.
- **When creating a new MCP server**, follow the `mcp-server-creation` skill end-to-end. MCP servers wrap service APIs as tools for Copilot agents — source lives in `mcp-server-<name>/` at repo root, deployed via Ansible roles under `ansible/roles/mcp_<name>/`.

## Git Workflow

- Before making any file change, inspect the current branch and worktree, then create and switch to a dedicated branch for the task.
- Never begin edits on `main` or another shared/base branch. If unrelated worktree changes already exist, preserve them and ask for guidance when they cannot be safely carried onto the task branch.
- Keep the completed changes on the local task branch. Do not push, synchronize the branch to a remote, or open a pull request unless the user explicitly requests it; the user owns those steps by default.
- Do not commit unless the user explicitly requests a commit.

## Change Logging

After any task that modifies files, runs commands on remote hosts, or changes configuration, **always** use the `change-logging` skill to record the change. This is mandatory — never skip it when changes have been made. Read the skill for the full format and file location conventions.

## Alert Response

When reacting to a Grafana alert or troubleshooting a service outage, **check `ansible/docs/known-issues.md` first**. It contains quick-fix runbooks for recurring problems. If the alert matches a known issue, follow the documented fix before investigating further.

## Agent Delegation

Treat each agent as a subject matter expert. When a task involves their domain, delegate the work to them or consult them for advice before proceeding.

| Agent | Domain | When to invoke |
|-------|--------|---------------|
| `ansible_admin` | Ansible playbooks, roles, inventory, Docker deployments, automation | Writing/editing playbooks, creating roles, troubleshooting Ansible, managing containers |
| `proxmox_admin` | Proxmox VE, VMs, LXC containers, cluster resources | Creating/managing VMs or containers, adjusting resources, Proxmox troubleshooting |
| `grafana_admin` | Grafana, Prometheus, Loki, alerting, observability | Querying dashboards, exploring metrics/logs, checking alerts, managing incidents |
| `home_assistant_admin` | Home Assistant, smart home devices, automations | Checking device state, calling services, creating automations, managing dashboards, **any SSH access to the HAOS VM** |
| `virtuajimmy` | Discord messaging, chat-formatted homelab Q&A | Answering questions destined for Discord, posting status updates in chat rooms |

- **Delegate** when the task is clearly within an agent's domain — let them handle it end-to-end
- **Consult** when you need domain expertise to inform a broader task — ask the agent for advice, then continue
- **Improve** when a task hits issues or requires workarounds — update the relevant `.github/agents/*.agent.md` or `.github/skills/*/SKILL.md` with the learning so future runs are smoother
- **Never SSH into hosts directly** when an agent owns that host — the agent has the credentials and knows the correct access method. Delegate to the agent instead.
