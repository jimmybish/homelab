"""Load deploy secrets from OpenBAO as ordinary Ansible variables."""
from __future__ import annotations

DOCUMENTATION = """
name: openbao
short_description: Load deploy secrets from OpenBAO
description:
  - Reads every secret under one KV v2 folder, once per run, into the C(all) group.
  - Each key becomes a variable of the same name. Values are never templated.
  - Variables in C(group_vars) take precedence, so remove a variable there once migrated.
  - ad-hoc C(ansible) and C(ansible-console) need C(--playbook-dir .) to load this plugin.
options: {}
notes:
  - Credentials come from C(~/.config/homelab/bao.json), written by the openbao role.
    Set C(HOMELAB_BAO_CONFIG) to use another file.
  - Set C(HOMELAB_BAO=off) to skip OpenBAO, for example to redeploy it while it is down.
"""

import json
import os
import re
import sys
from urllib.error import HTTPError, URLError

from ansible.errors import AnsibleError
from ansible.inventory.group import Group
from ansible.module_utils.urls import open_url
from ansible.plugins.vars import BaseVarsPlugin
from ansible.utils.display import Display
from ansible.utils.unsafe_proxy import wrap_var

CONFIG_KEYS = ("address", "ca_path", "mount", "path", "role_id", "secret_id")
# The Ansible AppRole can change these records, so accept only the keys it is meant to
# change. Otherwise its holder could add ansible_* connection settings to other users' runs.
WRITABLE_KEYS = {
    "grafana_tokens": ("grafana_api_token", "grafana_thinking_api_token", "hermes_plexibot_grafana_api_token"),
}
SKIP_HINT = "See docs/openbao.md, or set HOMELAB_BAO=off to run without it."

# Cached in the main process before workers fork, so each run loads once.
_secrets = None


class _Client:
    def __init__(self, config):
        self.config = config
        self.token = None

    def request(self, method, path, data=None, missing_ok=False):
        headers = {"X-Vault-Token": self.token} if self.token else {}
        try:
            response = open_url(
                f"{self.config['address']}/v1/{path}",
                method=method,
                data=json.dumps(data) if data is not None else None,
                headers=headers,
                ca_path=self.config["ca_path"] or None,
                timeout=10,
            )
            body = response.read()
        except HTTPError as error:
            if error.code == 404 and missing_ok:
                return None
            reason = {400: "login rejected", 403: "permission denied", 503: "it is sealed"}.get(
                error.code, "unexpected response"
            )
            raise AnsibleError(f"OpenBAO: {reason} (HTTP {error.code} on {path}). {SKIP_HINT}") from None
        except (URLError, OSError) as error:
            raise AnsibleError(
                f"OpenBAO: cannot reach {self.config['address']} ({error}). {SKIP_HINT}"
            ) from None
        return json.loads(body) if body else {}


def _read_config():
    path = os.path.expanduser(os.environ.get("HOMELAB_BAO_CONFIG", "~/.config/homelab/bao.json"))
    try:
        with open(path, encoding="utf-8") as handle:
            config = json.load(handle)
    except (OSError, ValueError) as error:
        raise AnsibleError(f"OpenBAO: cannot read credentials from {path} ({type(error).__name__}). {SKIP_HINT}") from None
    missing = [key for key in CONFIG_KEYS if key not in config]
    if missing:
        raise AnsibleError(f"OpenBAO: {path} is missing {', '.join(missing)}. {SKIP_HINT}")
    return config


def _load():
    config = _read_config()
    client = _Client(config)
    login = client.request(
        "POST", "auth/approle/login", {key: config[key] for key in ("role_id", "secret_id")}
    )
    client.token = login["auth"]["client_token"]
    mount, folder = config["mount"], config["path"]
    try:
        listing = client.request("GET", f"{mount}/metadata/{folder}/?list=true", missing_ok=True)
        names = [name for name in (listing or {"data": {"keys": []}})["data"]["keys"] if not name.endswith("/")]
        secrets, origin = {}, {}
        for name in sorted(names):
            # Missing means every version was deleted.
            entry = client.request("GET", f"{mount}/data/{folder}/{name}", missing_ok=True)
            for key, value in ((entry or {}).get("data", {}).get("data") or {}).items():
                if name in WRITABLE_KEYS and (key not in WRITABLE_KEYS[name] or not isinstance(value, str)):
                    Display().warning(f"OpenBAO: ignoring unexpected key '{key}' in {folder}/{name}.")
                    continue
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                    raise AnsibleError(f"OpenBAO: '{key}' in {folder}/{name} is not a valid variable name.")
                if key in secrets:
                    raise AnsibleError(f"OpenBAO: '{key}' is defined in both {origin[key]} and {name}.")
                secrets[key], origin[key] = value, name
    finally:
        try:
            client.request("POST", "auth/token/revoke-self", {})
        except AnsibleError:
            Display().vvv("OpenBAO: could not revoke the token; it expires by itself.")
    # ansible-inventory prints every variable.
    if "ansible.cli.inventory" in sys.modules:
        return dict.fromkeys(secrets, "<from OpenBAO>")
    return wrap_var(secrets)


class VarsModule(BaseVarsPlugin):
    is_stateless = True

    def get_vars(self, loader, path, entities, cache=True):
        global _secrets
        super().get_vars(loader, path, entities)
        entities = entities if isinstance(entities, list) else [entities]
        if not any(isinstance(entity, Group) and entity.name == "all" for entity in entities):
            return {}
        if os.environ.get("HOMELAB_BAO", "").lower() == "off":
            return {}
        if _secrets is None:
            _secrets = _load()
        return _secrets
