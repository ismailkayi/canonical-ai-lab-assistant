#!/usr/bin/env bash
# list_microcloud_environments.sh — list managed MicroCloud environments
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname "${SCRIPT_DIR}")"
TF_DIR="${REPO_ROOT}/terraform"

if [[ ! -d "${TF_DIR}" ]]; then
    echo "Terraform directory not found: ${TF_DIR}"
    exit 1
fi

if ! command -v tofu >/dev/null 2>&1; then
    echo "OpenTofu (tofu) not found"
    exit 1
fi

if ! command -v lxc >/dev/null 2>&1; then
    echo "lxc not found"
    exit 1
fi

cd "${TF_DIR}"
tofu init -input=false >/dev/null 2>&1 || true

mapfile -t WORKSPACES < <(
    tofu workspace list 2>/dev/null \
        | sed 's/*//g' \
        | awk '{$1=$1;print}' \
        | grep -v '^default$' \
        | grep -v '^$' \
        || true
)

if [[ ${#WORKSPACES[@]} -eq 0 ]]; then
    echo "No managed MicroCloud environments found."
    exit 0
fi

# Check if any workspace has nodes; count active workspaces.
active_count=0
results=()

for ws in "${WORKSPACES[@]}"; do
    [[ -z "${ws}" ]] && continue
    prefix="${ws//_/-}-node-"
    nodes=$( (lxc list --format csv -c n 2>/dev/null | grep -E "^${prefix}[0-9]+$" || true) | wc -l | tr -d ' ')
    running=$(lxc list --format csv -c ns 2>/dev/null | awk -F',' -v pfx="${prefix}" '$1 ~ ("^" pfx "[0-9]+$") && $2 == "RUNNING" {c++} END {print c+0}')
    network_mode=$(
        TF_WORKSPACE="${ws}" tofu output -json deployment_spec 2>/dev/null \
            | python3 -c 'import json,sys; print(json.load(sys.stdin).get("network_mode", "standard-2nic"))' \
            2>/dev/null || echo "standard-2nic"
    )

    # Skip workspaces with zero nodes (destroyed but workspace not yet deleted)
    if [[ "${nodes}" -eq 0 ]]; then
        continue
    fi

    node1="${ws//_/-}-node-1"
    node1_ip="$(lxc list "local:^${node1}$" --format json 2>/dev/null | python3 -c '
import json, sys
try:
    rows = json.load(sys.stdin)
    if rows:
        net = (rows[0].get("state") or {}).get("network") or {}
        for iface, data in net.items():
            if iface == "lo":
                continue
            for addr in data.get("addresses", []):
                if addr.get("family") == "inet" and addr.get("scope") == "global":
                    print(addr["address"])
                    sys.exit(0)
except Exception:
    pass
print("-")
' 2>/dev/null || echo "-")"
    ui_url="-"
    [[ "${node1_ip}" != "-" && "${running}" -gt 0 ]] && ui_url="https://${node1_ip}:8443"

    results+=("${ws}|${nodes}|${running}/${nodes}|${network_mode}|${ui_url}")
    active_count=$((active_count + 1))
done

CM_VM="lab-cluster-manager"
CM_STATE="$(lxc --project default list "local:^${CM_VM}$" -c s -f csv 2>/dev/null | head -n 1 || true)"

if [[ ${active_count} -eq 0 && -z "${CM_STATE}" ]]; then
    echo "No active MicroCloud environments found. (All workspaces are empty.)"
    exit 0
fi

if [[ ${active_count} -gt 0 ]]; then
    printf '%-24s %-7s %-10s %-23s %s\n' "Workspace" "Nodes" "Up" "Network Mode" "LXD Web UI (Node 1)"
    printf '%-24s %-7s %-10s %-23s %s\n' "------------------------" "-------" "----------" "-----------------------" "------------------------------"

    for entry in "${results[@]}"; do
        IFS='|' read -r ws nodes running network_mode ui_url <<< "${entry}"
        printf '%-24s %-7s %-10s %-23s %s\n' "${ws}" "${nodes}" "${running}" "${network_mode}" "${ui_url}"
    done
fi

if [[ -n "${CM_STATE}" ]]; then
    echo ""
    echo "Shared Demo Services:"
    printf '  %-22s %s\n' "Cluster Manager" "${CM_VM} (${CM_STATE})"
fi
