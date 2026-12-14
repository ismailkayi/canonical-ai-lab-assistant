"""
Tool definitions for the MicroCloud AI agent.

These tools are what the LLM can call. The orchestrator executes them.
"""

import re
from typing import Any


def get_tool_definitions() -> dict[str, Any]:
    """Return the full tool catalog used by the AI assistant."""
    resource_properties = {
        "node_cpu": {"type": "integer", "minimum": 1},
        "node_memory_mb": {"type": "integer", "minimum": 1024},
        "root_disk_gib": {"type": "integer", "minimum": 20},
        "ceph_disk_gib": {"type": "integer", "minimum": 10},
        "ceph_disks_per_node": {
            "type": "integer",
            "minimum": 1,
            "maximum": 8,
            "description": (
                "Virtual Ceph OSD disks per node, default 1. Multiple OSDs are useful "
                "for learning; they share the host pool and do not guarantee higher physical IOPS."
            ),
            "default": 1,
        },
        "local_disk_gib": {
            "type": "integer",
            "minimum": 0,
            "description": "Local ZFS disk per node in GiB: 0 disables it; otherwise use >= 10.",
            "default": 0,
        },
        "dataset_size_gib": {
            "type": "integer",
            "minimum": 1,
            "description": (
                "Optional expected Ceph dataset size in GiB. Automatic disk sizing accounts "
                "for three replicas and 20% Ceph free-space headroom."
            ),
        },
    }
    return {
        "tools": [
            {
                "name": "prep_host",
                "description": (
                    "Prepare the Ubuntu host for local lab deployments. "
                    "Installs LXD, OpenTofu, Ansible, and base prerequisites."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": [],
                },
            },
            {
                "name": "install_inference_snap",
                "description": "Install or switch the Canonical inference snap used by this assistant.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "engine": {
                            "type": "string",
                            "description": (
                                "Snap name (default: qwen3-5; also supports qwen3, gemma4, etc.)."
                            ),
                            "default": "qwen3-5",
                        },
                        "model": {
                            "type": "string",
                            "description": (
                                "Optional model variant to select (e.g. qwen3-5: qwen3.5-4b ~2.9GB "
                                "for CPU/small hosts, qwen3.5-9b ~5.7GB for GPU/workstations; "
                                "gemma4: gemma4-e2b ~2.9GB, gemma4-e4b ~5.0GB)."
                            ),
                        },
                    },
                    "required": [],
                },
            },
            {
                "name": "inspect_host_environment",
                "description": (
                    "Inspect host capabilities before proposing topology: CPU, RAM, disks, "
                    "LXD networks, and storage pools. Always call this before sizing/deploy."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": [],
                },
            },
            {
                "name": "get_documentation",
                "description": (
                    "Fetch official MicroCloud/LXD/MicroCeph documentation. "
                    "Use when uncertain or when user asks technical why/how questions."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "topic": {
                            "type": "string",
                            "description": "Topic key (e.g. microcloud, microcloud-networking, microceph)",
                        },
                        "url": {
                            "type": "string",
                            "description": "Direct URL override (optional)",
                        },
                    },
                    "required": ["topic"],
                },
            },
            {
                "name": "propose_custom_topology",
                "description": (
                    "Design topology from scratch based on workload + host capacity. "
                    "Must include reasoning, trade-offs, and an alternative."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "scenario": {
                            "type": "string",
                            "enum": ["custom"],
                            "default": "custom",
                        },
                        "node_count": {"type": "integer", "minimum": 3, "maximum": 50},
                        "node_cpu": {"type": "integer", "minimum": 1},
                        "node_ram_gb": {"type": "integer", "minimum": 1},
                        "root_disk_gb": {"type": "integer", "minimum": 20},
                        "ceph_disk_gb": {"type": "integer", "minimum": 10},
                        "ceph_disks_per_node": resource_properties["ceph_disks_per_node"],
                        "local_disk_gib": resource_properties["local_disk_gib"],
                        "dataset_size_gib": resource_properties["dataset_size_gib"],
                        "network_mode": {
                            "type": "string",
                            "enum": ["standard-2nic", "fully-segregated-4nic"],
                            "description": (
                                "Proposed network layout. Use fully-segregated-4nic "
                                "when the user requests distinct OVN and Ceph planes."
                            ),
                            "default": "standard-2nic",
                        },
                        "reasoning": {"type": "string"},
                        "trade_offs": {"type": "string"},
                        "alternative": {"type": "string"},
                    },
                    "required": [
                        "node_count",
                        "node_cpu",
                        "node_ram_gb",
                        "ceph_disk_gb",
                        "reasoning",
                    ],
                },
            },
            {
                "name": "get_sizing_recommendation",
                "description": (
                    "Return exact host-aware per-node resources, full storage totals, and "
                    "remaining budgets. Choose a workload intent and explain trade-offs; "
                    "the deterministic layer calculates and displays all numbers. Preserve "
                    "explicit user resources and include all OSDs/local disks."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "scenario": {"type": "string", "enum": ["custom"], "default": "custom"},
                        "nodes": {"type": "integer", "minimum": 3, "maximum": 50},
                        "workload_description": {"type": "string"},
                        "tier": {
                            "type": "string",
                            "enum": [
                                "minimal",
                                "small",
                                "medium",
                                "large",
                                "conservative",
                                "balanced",
                                "performance",
                            ],
                            "description": "Workload intent, not a promise of fixed resource values.",
                        },
                        **resource_properties,
                        "reasoning": {"type": "string"},
                        "trade_offs": {"type": "string"},
                        "alternative": {"type": "string"},
                    },
                    "required": [],
                },
            },
            {
                "name": "deploy_microcloud",
                "description": (
                    "Deploy a full MicroCloud lab cluster. Runs OpenTofu (creates VMs, "
                    "network, storage) then Ansible (installs snaps, initializes cluster). "
                    "Both phases always execute together. Call this as soon as the requested "
                    "plan is complete; the orchestrator validates it, displays the exact "
                    "resolved plan, and obtains approval before anything executes. Do not ask "
                    "for an informal confirmation first."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "scenario": {
                            "type": "string",
                            "enum": ["custom"],
                            "default": "custom",
                        },
                        "user_prefix": {
                            "type": "string",
                            "pattern": "^[A-Za-z0-9][A-Za-z0-9-]{0,31}$",
                            "description": "Short word prefix for resource naming, e.g. 'lab' or 'alice'. Do NOT include 'microcloud' — the system appends that automatically. Default: 'lab'.",
                            "default": "lab",
                        },
                        "nodes": {
                            "type": "integer",
                            "minimum": 3,
                            "maximum": 50,
                            "default": 3,
                        },
                        "sizing_tier": {
                            "type": "string",
                            "enum": [
                                "minimal",
                                "small",
                                "medium",
                                "large",
                                "conservative",
                                "balanced",
                                "performance",
                                "custom",
                            ],
                        },
                        **resource_properties,
                        "workload_description": {
                            "type": "string",
                            "description": "Lab purpose used to choose intent when sizing_tier is omitted.",
                        },
                        "network_mode": {
                            "type": "string",
                            "enum": ["standard-2nic", "fully-segregated-4nic"],
                            "description": (
                                "Network plane layout. standard-2nic keeps management/cluster "
                                "traffic together plus an IP-free OVN uplink. "
                                "fully-segregated-4nic adds dedicated static-IP OVN underlay "
                                "and Ceph public/internal planes. Use it when explicitly "
                                "requested or when teaching network segregation."
                            ),
                            "default": "standard-2nic",
                        },
                        "uplink_cidr": {
                            "type": "string",
                            "pattern": r"^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+$",
                            "description": (
                                "Optional advanced override for the per-lab OVN uplink "
                                "NAT subnet (/24). Omit normally; the system selects a "
                                "collision-free subnet from 172.30.0.0/16 automatically."
                            ),
                        },
                        "ovn_underlay_cidr": {
                            "type": "string",
                            "pattern": r"^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+$",
                            "description": (
                                "Optional advanced override for the dedicated OVN Geneve "
                                "underlay IPv4 subnet. The system selects a non-overlapping "
                                "/24 when omitted."
                            ),
                        },
                        "ceph_network_cidr": {
                            "type": "string",
                            "pattern": r"^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+$",
                            "description": (
                                "Optional advanced override for the dedicated Ceph public "
                                "and internal IPv4 subnet. The system selects a "
                                "non-overlapping /24 when omitted."
                            ),
                        },
                    },
                    "required": ["nodes"],
                },
            },
            {
                "name": "delete_environment",
                "description": (
                    "Destroy a deployed MicroCloud environment (or 'all' environments) and "
                    "clean up all associated VMs, networks, storage volumes, and owned orphans."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "workspace": {
                            "type": "string",
                            "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$",
                            "description": (
                                "Workspace/environment to delete (e.g. 'lab_microcloud'), "
                                "or 'all' to destroy all MicroCloud environments."
                            ),
                        },
                        "include_cluster_manager": {
                            "type": "boolean",
                            "description": (
                                "When workspace='all', also remove the shared Cluster Manager "
                                "demo VM and bridge if installed."
                            ),
                            "default": False,
                        },
                    },
                    "required": ["workspace"],
                },
            },
            {
                "name": "list_environments",
                "description": (
                    "List managed MicroCloud environments and Cluster Manager status with "
                    "per-node IPs, LXD Web UI URLs, OVN gateway/LB ranges, live cluster health, "
                    "DR role, and Cluster Manager login/enrollment details."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": [],
                },
            },
            {
                "name": "reconcile_environment",
                "description": (
                    "Resume or repair an existing MicroCloud environment in place without "
                    "deleting VMs or data. Use when a deployment was interrupted mid-run or "
                    "when Ansible/OVN/cluster configuration needs idempotent reconciliation."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "workspace": {
                            "type": "string",
                            "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$",
                            "description": "Workspace/environment name to repair or resume (e.g. lab_microcloud).",
                        },
                    },
                    "required": ["workspace"],
                },
            },
            {
                "name": "rebuild_environment",
                "description": (
                    "Cleanly destroy and recreate an existing MicroCloud environment with a "
                    "new topology. Use when shrinking node count (downscaling), changing "
                    "between standard-2nic and fully-segregated-4nic, resizing per-node CPU/RAM/disks, "
                    "or resetting a test cluster from scratch under the same name."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "workspace": {
                            "type": "string",
                            "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$",
                            "description": "Existing workspace/environment name to rebuild (e.g. lab_microcloud).",
                        },
                        "nodes": {
                            "type": "integer",
                            "minimum": 3,
                            "maximum": 50,
                            "default": 3,
                        },
                        "sizing_tier": {
                            "type": "string",
                            "enum": [
                                "minimal",
                                "small",
                                "medium",
                                "large",
                                "conservative",
                                "balanced",
                                "performance",
                                "custom",
                            ],
                        },
                        **resource_properties,
                        "workload_description": {
                            "type": "string",
                            "description": "Lab purpose used to choose intent when sizing_tier is omitted.",
                        },
                        "network_mode": {
                            "type": "string",
                            "enum": ["standard-2nic", "fully-segregated-4nic"],
                            "default": "standard-2nic",
                        },
                        "uplink_cidr": {
                            "type": "string",
                            "pattern": r"^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+$",
                        },
                        "ovn_underlay_cidr": {
                            "type": "string",
                            "pattern": r"^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+$",
                        },
                        "ceph_network_cidr": {
                            "type": "string",
                            "pattern": r"^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+$",
                        },
                    },
                    "required": ["workspace", "nodes"],
                },
            },
            {
                "name": "scale_environment",
                "description": (
                    "Safely expand an existing MicroCloud environment to a larger target "
                    "node count by delegating to the live add-member workflow. Existing "
                    "node and disk geometry is preserved. Downscale is not supported."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "workspace": {
                            "type": "string",
                            "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$",
                            "description": "Workspace/environment name to scale (e.g. lab_microcloud)",
                        },
                        "target_nodes": {
                            "type": "integer",
                            "minimum": 3,
                            "maximum": 50,
                            "description": "Desired larger total node count (3-50)",
                        },
                    },
                    "required": ["workspace", "target_nodes"],
                },
            },
            {
                "name": "add_cluster_node",
                "description": (
                    "Add one or more new nodes to an existing MicroCloud cluster. "
                    "Provisions new VMs via OpenTofu, installs snaps, then uses 'microcloud add' "
                    "to expand the live cluster. New nodes inherit the exact CPU, RAM, disk, "
                    "image, network, and storage-pool geometry stored by the deployment."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "workspace": {
                            "type": "string",
                            "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$",
                            "description": "Workspace/environment name to expand (e.g. lab_microcloud)",
                        },
                        "add_nodes": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 47,
                            "description": "Number of nodes to add (default: 1)",
                            "default": 1,
                        },
                    },
                    "required": ["workspace"],
                },
            },
            {
                "name": "verify_cluster_health",
                "description": (
                    "Verify the health of all services in a deployed MicroCloud cluster "
                    "(MicroCloud, LXD, MicroCeph, MicroOVN). Use after deployment or when "
                    "the user asks about cluster status or health."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "workspace": {
                            "type": "string",
                            "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$",
                            "description": "Workspace/environment name to check (e.g. lab_microcloud)",
                        },
                    },
                    "required": ["workspace"],
                },
            },
            {
                "name": "run_preflight_check",
                "description": (
                    "Run a read-only readiness check on the host: KVM/nested virtualization, "
                    "LXD storage and NAT defaults, host CPU/RAM/disk, Docker/UFW bridge "
                    "forwarding conflicts, and outbound reachability to Ubuntu/Snap Store. "
                    "Use before first deployment or when troubleshooting connectivity/setup."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "skip_network": {
                            "type": "boolean",
                            "description": "Skip outbound internet endpoint probes when true.",
                            "default": False,
                        },
                    },
                    "required": [],
                },
            },
            {
                "name": "manage_environment_power",
                "description": (
                    "Start or stop an existing MicroCloud test/demo environment (or 'all' "
                    "environments, or 'cluster-manager') without deleting its data or state. "
                    "Useful for freeing RAM temporarily and resuming demos later."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "workspace": {
                            "type": "string",
                            "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$",
                            "description": (
                                "Target workspace (e.g. 'lab_microcloud'), 'all' for all "
                                "MicroCloud environments, or 'cluster-manager'."
                            ),
                        },
                        "action": {
                            "type": "string",
                            "enum": ["start", "stop"],
                            "description": "Power operation to perform.",
                        },
                    },
                    "required": ["workspace", "action"],
                },
            },
            {
                "name": "manage_dr_demo",
                "description": (
                    "Manage a turnkey 2-Site MicroCloud Disaster Recovery (DR) demo "
                    "(sitea_microcloud leader -> siteb_microcloud standby with live LXD "
                    "cluster link, sample container/VM workloads, Ceph volume replication, "
                    "and optional Cluster Manager enrollment). Supports deploy, status, "
                    "non-destructive reset after failover demos, and destroy."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["deploy", "reset", "status", "destroy"],
                            "description": (
                                "deploy creates/resumes both sites + replication; "
                                "reset restores Site A as leader after a failover test; "
                                "status inspects current site roles; destroy removes both sites."
                            ),
                        },
                        "with_cluster_manager": {
                            "type": "boolean",
                            "description": (
                                "When deploying, also deploy the demo Cluster Manager service "
                                "and enroll both DR sites automatically."
                            ),
                            "default": False,
                        },
                    },
                    "required": ["action"],
                },
            },
            {
                "name": "manage_cluster_manager",
                "description": (
                    "Manage the shared MicroCloud Cluster Manager demo service (Keycloak OIDC "
                    "+ Cluster Manager UI in a dedicated VM) and automatically enroll "
                    "deployed MicroCloud clusters into it."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["deploy", "enroll", "status", "destroy"],
                            "description": (
                                "deploy installs/resumes Cluster Manager; enroll registers an "
                                "existing MicroCloud workspace (or 'all'); status shows URL and "
                                "demo credentials; destroy removes Cluster Manager."
                            ),
                        },
                        "workspace": {
                            "type": "string",
                            "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$",
                            "description": (
                                "Required when action='enroll': workspace name (e.g. "
                                "'lab_microcloud') or 'all' to enroll all active clusters."
                            ),
                        },
                    },
                    "required": ["action"],
                },
            },
            {
                "name": "manage_package_cache",
                "description": (
                    "Check, pre-warm, disable, or purge the host-side download cache (Ubuntu VM "
                    "base images, apt-cacher-ng proxy with 0.3s fallback, and MicroCloud 3 snaps) "
                    "to make test and demo deployments much faster."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["status", "warm", "disable", "purge"],
                            "description": (
                                "status inspects cache; warm downloads images/snaps & starts APT "
                                "cache; disable removes APT cache container; purge removes both "
                                "APT cache container and cached snap blobs to reclaim disk space."
                            ),
                        },
                    },
                    "required": ["action"],
                },
            },
        ]
    }


def get_tool_by_name(name: str) -> dict[str, Any] | None:
    """Return a tool definition by name, or None if not found."""
    for tool in get_tool_definitions()["tools"]:
        if isinstance(tool, dict) and tool.get("name") == name:
            return tool
    return None


def validate_tool_parameters(tool_name: str, parameters: dict[str, Any]) -> tuple[bool, str]:
    """Validate required fields, types, enums, ranges, and unknown properties."""
    tool = get_tool_by_name(tool_name)
    if not tool:
        return False, f"Unknown tool: '{tool_name}'"

    if not isinstance(parameters, dict):
        return False, "Tool parameters must be an object"

    schema = tool["parameters"]
    properties = schema.get("properties", {})
    unknown = sorted(set(parameters) - set(properties))
    if unknown:
        return False, f"Unsupported parameter(s): {', '.join(unknown)}"

    required = schema.get("required", [])
    for param in required:
        if param not in parameters:
            return False, f"Missing required parameter: '{param}'"

    for name, value in parameters.items():
        if value is None:
            continue
        field = properties[name]
        expected_type = field.get("type")
        if expected_type == "integer" and (not isinstance(value, int) or isinstance(value, bool)):
            return False, f"Parameter '{name}' must be an integer"
        if expected_type == "string" and not isinstance(value, str):
            return False, f"Parameter '{name}' must be a string"
        if expected_type == "boolean" and not isinstance(value, bool):
            return False, f"Parameter '{name}' must be a boolean"

        if "enum" in field and value not in field["enum"]:
            allowed = ", ".join(str(item) for item in field["enum"])
            return False, f"Parameter '{name}' must be one of: {allowed}"
        if "minimum" in field and value < field["minimum"]:
            return False, f"Parameter '{name}' must be >= {field['minimum']}"
        if "maximum" in field and value > field["maximum"]:
            return False, f"Parameter '{name}' must be <= {field['maximum']}"
        if "pattern" in field and not re.fullmatch(field["pattern"], value):
            return False, f"Parameter '{name}' has an invalid format"

    local_disk = parameters.get("local_disk_gib")
    if isinstance(local_disk, int) and 0 < local_disk < 10:
        return False, "Parameter 'local_disk_gib' must be 0 or >= 10"

    if tool_name in {"deploy_microcloud", "rebuild_environment"} and parameters.get("sizing_tier") == "custom":
        required_custom = {
            "node_cpu",
            "node_memory_mb",
            "root_disk_gib",
            "ceph_disk_gib",
        }
        missing = sorted(required_custom - set(parameters))
        if missing:
            return False, (
                "Parameter 'sizing_tier=custom' requires explicit values for: " + ", ".join(missing)
            )

    if tool_name == "manage_cluster_manager" and parameters.get("action") == "enroll":
        if not str(parameters.get("workspace", "")).strip():
            return False, "Parameter 'workspace' is required when manage_cluster_manager action='enroll'"

    return True, ""
