#!/usr/bin/env bash
# list_microcloud_environments.sh — Rich live overview of MicroCloud & Cluster Manager environments
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname "${SCRIPT_DIR}")"
TF_DIR="${LAB_AI_TERRAFORM_DIR:-${REPO_ROOT}/terraform}"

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
        | sort -V \
        || true
)

CM_VM="lab-cluster-manager"
CM_STATE_DIR="${SNAP_USER_COMMON:-${XDG_STATE_HOME:-$HOME/.local/state}/canonical-ai-lab-assistant}/cluster-manager"
CM_SETTINGS="${CM_STATE_DIR}/settings.env"
CM_STATE="$(lxc --project default list "local:^${CM_VM}$" -c s -f csv 2>/dev/null | head -n 1 || true)"

if [[ ${#WORKSPACES[@]} -eq 0 && -z "${CM_STATE}" && ! -f "${CM_SETTINGS}" ]]; then
    echo "No managed MicroCloud environments found."
    exit 0
fi

ALL_LXD_JSON="$(lxc --project default list --format json 2>/dev/null || echo '[]')"

probe_guest_signals() {
    local target_node="$1"
    lxc --project default exec "local:${target_node}" -- python3 -c '
import json, subprocess, sys

def run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=6)
    except Exception:
        return None

cl = run(["lxc", "cluster", "list", "--format", "json"])
if cl is None or cl.returncode != 0 or not cl.stdout.strip():
    print("UNINITIALIZED|-|none|no")
    sys.exit(0)
try:
    members = json.loads(cl.stdout) or []
except Exception:
    members = []
if not members:
    print("UNINITIALIZED|-|none|no")
    sys.exit(0)

online = sum(1 for m in members if str(m.get("status", "")).upper() == "ONLINE")
total = len(members)
health = f"ONLINE ({online}/{total})" if online == total else f"DEGRADED ({online}/{total})"

inst_cnt = "-"
inst = run(["lxc", "list", "--all-projects", "--format", "json"])
if inst is not None and inst.returncode == 0:
    try:
        inst_cnt = str(len(json.loads(inst.stdout) or []))
    except Exception:
        inst_cnt = "-"

dr_state = "none"
lk = run(["lxc", "cluster", "link", "list", "--format", "json"])
if lk is not None and lk.returncode == 0 and lk.stdout.strip():
    try:
        links = json.loads(lk.stdout) or []
        if links:
            used = " ".join(" ".join(l.get("used_by") or []) for l in links)
            dr_state = "replicator" if "/replicators/" in used else "linked"
    except Exception:
        pass
pr = run(["lxc", "project", "show", "dr-demo"])
if pr is not None and pr.returncode == 0:
    for line in pr.stdout.splitlines():
        if line.strip().startswith("replica_mode:"):
            role = line.split(":", 1)[1].strip().strip("\"")
            if role:
                dr_state = f"{role} ({dr_state})" if dr_state != "none" else role
            break

enrolled = "no"
cm = run(["microcloud", "cluster-manager", "show"])
if cm is not None and cm.returncode == 0 and "addresses:" in cm.stdout and "\n- " in cm.stdout:
    enrolled = "enrolled"

print(f"{health}|{inst_cnt}|{dr_state}|{enrolled}")
' </dev/null 2>/dev/null | cat || echo "UNREACHABLE|-|none|no"
}

active_count=0
summary_rows=()
detail_blocks=()

for ws in "${WORKSPACES[@]}"; do
    [[ -z "${ws}" ]] && continue
    lxd_prefix="${ws//_/-}"
    node_prefix="${lxd_prefix}-node-"

    mapfile -t NODE_ROWS < <(python3 - "${ALL_LXD_JSON}" "${node_prefix}" <<'PY'
import json, re, sys
rows_json, pfx = sys.argv[1], sys.argv[2]
def sort_key(name):
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", name)]
out = []
for inst in json.loads(rows_json):
    name = inst.get("name", "")
    if not re.fullmatch(rf"{re.escape(pfx)}\d+", name):
        continue
    status = str(inst.get("status", "UNKNOWN")).upper()
    net = (inst.get("state") or {}).get("network") or {}
    ip_map = {}
    for nic, data in net.items():
        if nic == "lo":
            continue
        for addr in data.get("addresses", []):
            if addr.get("family") == "inet" and addr.get("scope") == "global":
                ip_map.setdefault(nic, addr["address"])
    ip = ip_map.get("mgmt0") or ip_map.get("enp5s0") or (ip_map[sorted(ip_map)[0]] if ip_map else "-")
    out.append((name, status, ip))
for name, status, ip in sorted(out, key=lambda r: sort_key(r[0])):
    print(f"{name}|{status}|{ip}")
PY
    )

    nodes_count="${#NODE_ROWS[@]}"
    if [[ "${nodes_count}" -eq 0 ]]; then
        continue
    fi

    running_count=0
    first_running_node=""
    node1_ip="-"
    for nrow in "${NODE_ROWS[@]}"; do
        IFS='|' read -r n_name n_status n_ip <<< "${nrow}"
        [[ "${n_name}" == "${lxd_prefix}-node-1" ]] && node1_ip="${n_ip}"
        if [[ "${n_status}" == "RUNNING" ]]; then
            running_count=$((running_count + 1))
            [[ -z "${first_running_node}" ]] && first_running_node="${n_name}"
        fi
    done

    spec_json="$(TF_WORKSPACE="${ws}" tofu output -json deployment_spec 2>/dev/null || echo '{}')"
    read -r network_mode uplink_cidr ovn_cidr ceph_cidr node_cpu node_mem_mb ceph_gib osds local_gib < <(
        python3 - "${spec_json}" <<'PY'
import json, sys
try:
    s = json.loads(sys.argv[1]) or {}
except Exception:
    s = {}
print(
    s.get("network_mode") or "standard-2nic",
    s.get("uplink_cidr") or "-",
    s.get("ovn_underlay_cidr") or "-",
    s.get("ceph_network_cidr") or "-",
    s.get("node_cpu") or "-",
    s.get("node_memory_mb") or "-",
    s.get("ceph_disk_gib") or "-",
    s.get("ceph_disks_per_node") or "1",
    s.get("local_disk_gib") or "0",
)
PY
    )

    cluster_health="STOPPED"
    workload_count="-"
    dr_info="none"
    cm_enrolled="no"
    if [[ -n "${first_running_node}" ]]; then
        probe_line="$(probe_guest_signals "${first_running_node}")"
        IFS='|' read -r cluster_health workload_count dr_info cm_enrolled <<< "${probe_line}"
    fi

    ui_url="-"
    [[ "${node1_ip}" != "-" && "${running_count}" -gt 0 ]] && ui_url="https://${node1_ip}:8443"

    summary_rows+=("${ws}|${running_count}/${nodes_count}|${cluster_health}|${network_mode}|${dr_info}|${cm_enrolled}|${ui_url}")

    block="Environment: ${ws} (${network_mode}, ${running_count}/${nodes_count} VMs running, cluster=${cluster_health})"
    if [[ "${node_cpu}" != "-" && "${node_mem_mb}" != "-" ]]; then
        mem_gib=$(( (node_mem_mb + 1023) / 1024 ))
        block+=$'\n'"  Sizing            : ${node_cpu} vCPU / ${mem_gib} GiB RAM per node · Ceph ${osds}x${ceph_gib} GiB"
        [[ "${local_gib}" != "0" && "${local_gib}" != "-" ]] && block+=" · Local ZFS ${local_gib} GiB"
    fi
    if [[ "${uplink_cidr}" != "-" && "${uplink_cidr}" == */* ]]; then
        base="${uplink_cidr%.0/*}"
        block+=$'\n'"  OVN External Net  : gateway ${base}.1/24 (NAT) · router pool ${base}.100-${base}.200 · LB/forwards ${base}.224/27"
    fi
    if [[ "${network_mode}" == "fully-segregated-4nic" ]]; then
        block+=$'\n'"  Segregated Planes : OVN underlay ${ovn_cidr} · Ceph ${ceph_cidr}"
    fi
    if [[ "${dr_info}" != "none" || "${cm_enrolled}" == "enrolled" || "${workload_count}" != "-" ]]; then
        block+=$'\n'"  Live Signals      : workloads=${workload_count} · DR=${dr_info} · Cluster Manager=${cm_enrolled}"
    fi
    block+=$'\n'"  Nodes:"
    for nrow in "${NODE_ROWS[@]}"; do
        IFS='|' read -r n_name n_status n_ip <<< "${nrow}"
        n_ui="-"
        [[ "${n_ip}" != "-" && "${n_status}" == "RUNNING" ]] && n_ui="https://${n_ip}:8443"
        block+=$'\n'"    - ${n_name}: ${n_status}  IP=${n_ip}  UI=${n_ui}"
    done
    detail_blocks+=("${block}")
    active_count=$((active_count + 1))
done

if [[ ${active_count} -eq 0 && -z "${CM_STATE}" && ! -f "${CM_SETTINGS}" ]]; then
    echo "No active MicroCloud environments found. (All workspaces are empty.)"
    exit 0
fi

if [[ ${active_count} -gt 0 ]]; then
    printf '%-20s %-6s %-17s %-22s %-18s %-9s %s\n' \
        "Workspace" "VMs" "Cluster" "Network Mode" "DR Role" "CM" "LXD Web UI (Node 1)"
    printf '%-20s %-6s %-17s %-22s %-18s %-9s %s\n' \
        "--------------------" "------" "-----------------" "----------------------" "------------------" "---------" "--------------------------"

    for entry in "${summary_rows[@]}"; do
        IFS='|' read -r ws vms c_health net_mode dr_role cm_enr ui_url <<< "${entry}"
        printf '%-20s %-6s %-17s %-22s %-18s %-9s %s\n' \
            "${ws}" "${vms}" "${c_health}" "${net_mode}" "${dr_role}" "${cm_enr}" "${ui_url}"
    done

    echo ""
    for dblock in "${detail_blocks[@]}"; do
        echo "${dblock}"
        echo ""
    done
fi

if [[ -n "${CM_STATE}" || -f "${CM_SETTINGS}" ]]; then
    echo "Shared Demo Services — Cluster Manager:"
    printf '  %-20s %s\n' "VM State" "${CM_VM} (${CM_STATE:-MISSING_VM})"
    if [[ -f "${CM_SETTINGS}" ]]; then
        (
            # shellcheck source=/dev/null
            source "${CM_SETTINGS}"
            cm_user="${DEMO_ADMIN_USER:-admin}"
            cm_pass="${DEMO_ADMIN_PASSWORD:-${INSTRUCTOR_PASSWORD:-}}"
            printf '  %-20s %s\n' "Web UI" "https://${SUBNET_PREFIX}.220 (self-signed cert)"
            printf '  %-20s %s\n' "Demo Login" "${cm_user} / ${cm_pass}"
            printf '  %-20s %s\n' "Keycloak Admin" "http://${SUBNET_PREFIX}.210:8080/admin/ (lab-admin / ${KEYCLOAK_ADMIN_PASSWORD:-})"
        )
    fi
fi
