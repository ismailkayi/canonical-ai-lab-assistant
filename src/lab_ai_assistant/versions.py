"""Central product version reader backed by versions.env."""

from __future__ import annotations

import os
import re
from pathlib import Path

_LINE_PATTERN = re.compile(r"^([A-Z][A-Z0-9_]*)=([A-Za-z0-9._/:@,+~-]+)$")
_VALUE_PATTERN = re.compile(r"^[A-Za-z0-9._/:@,+~-]+$")

DEFAULT_VERSIONS: dict[str, str] = {
    "HOST_LXD_CHANNEL": "6/stable",
    "HOST_OPENTOFU_CHANNEL": "latest/stable",
    "PKG_CACHE_IMAGE": "ubuntu:24.04",
    "PKG_CACHE_SNAPD_CHANNEL": "latest/stable",
    "PKG_CACHE_CORE24_CHANNEL": "latest/stable",
    "PKG_CACHE_CORE26_CHANNEL": "latest/stable",
    "UBUNTU_IMAGE": "ubuntu:24.04",
    "LXD_CHANNEL": "6/stable",
    "MICROCEPH_CHANNEL": "tentacle/stable",
    "MICROOVN_CHANNEL": "26.03/stable",
    "MICROCLOUD_CHANNEL": "3/stable",
    "CM_VM_IMAGE": "ubuntu:24.04",
    "CM_K8S_CHANNEL": "1.35-classic/stable",
    "CM_JUJU_CHANNEL": "3.6/stable",
    "CM_POSTGRESQL_CHANNEL": "14/stable",
    "CM_CERTIFICATES_CHANNEL": "1/stable",
    "CM_TRAEFIK_CHANNEL": "latest/stable",
    "CM_CLUSTER_MANAGER_CHANNEL": "latest/stable",
    "CM_KEYCLOAK_IMAGE": "quay.io/keycloak/keycloak:26.8.1",
}


def load_versions(versions_file: Path | None = None) -> dict[str, str]:
    """Load versions.env with safe shell-environment overrides."""
    resolved = dict(DEFAULT_VERSIONS)
    if versions_file is not None and versions_file.is_file():
        for lineno, raw_line in enumerate(
            versions_file.read_text(encoding="utf-8").splitlines(),
            start=1,
        ):
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            match = _LINE_PATTERN.match(stripped)
            if match is None:
                raise ValueError(
                    f"{versions_file}:{lineno}: expected KEY=value (uppercase key; no spaces or quotes)"
                )
            key, value = match.groups()
            resolved[key] = value

    for key in list(resolved):
        override = os.getenv(key)
        if override:
            if not _VALUE_PATTERN.match(override):
                raise ValueError(f"Environment override for {key} has an unsupported format")
            resolved[key] = override

    return resolved
