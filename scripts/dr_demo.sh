#!/usr/bin/env bash
# dr_demo.sh — Non-interactive 2-Site MicroCloud Disaster Recovery (DR) Demo lifecycle
# Usage:
#   dr_demo.sh --action=deploy|reset|status|destroy
#              [--with-cluster-manager=true|false]
#              [--node-cpu=<n>] [--node-memory-mb=<mb>]
#              [--root-disk-gib=<gib>] [--ceph-disk-gib=<gib>]
#              [--storage-pool=<pool>] [--auto-approve]
set -euo pipefail

DR_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DR_REPO_ROOT="$(cd "${DR_SCRIPT_DIR}/.." && pwd)"
DR_TF_DIR="${LAB_AI_TERRAFORM_DIR:-${DR_REPO_ROOT}/terraform}"
# shellcheck source=versions_lib.sh
source "${DR_SCRIPT_DIR}/versions_lib.sh"
load_lab_versions "${DR_REPO_ROOT}/versions.env"
# shellcheck source=pkg_cache.sh
source "${DR_SCRIPT_DIR}/pkg_cache.sh"
# shellcheck source=cluster_manager.sh
source "${DR_SCRIPT_DIR}/cluster_manager.sh"

DR_DEMO_STATE_DIR="${SNAP_USER_COMMON:-${XDG_STATE_HOME:-$HOME/.local/state}/canonical-ai-lab-assistant}/dr-demo"
DR_DEMO_GUIDE="${DR_DEMO_STATE_DIR}/walkthrough.txt"
DR_SITE_A_PREFIX="sitea"
DR_SITE_B_PREFIX="siteb"
DR_SITE_A_WS="sitea_microcloud"
DR_SITE_B_WS="siteb_microcloud"
DR_PROJECT="dr-demo"

dr_log_info()    { echo "[INFO] $1"; }
dr_log_warn()    { echo "[WARN] $1"; }
dr_log_error()   { echo "[ERROR] $1" >&2; }
dr_log_success() { echo "[SUCCESS] $1"; }

dr_workspace_has_resources() {
    local ws="$1"
    (
        cd "${DR_TF_DIR}"
        tofu workspace list 2>/dev/null | tr -d '* ' | grep -Fxq "${ws}" || exit 1
        TF_WORKSPACE="${ws}" tofu state list 2>/dev/null | grep -q '[^[:space:]]'
    )
}

dr_demo_installed() {
    dr_workspace_has_resources "${DR_SITE_A_WS}" && dr_workspace_has_resources "${DR_SITE_B_WS}"
}

dr_demo_exec() {
    local node="$1"
    shift
    lxc --project default exec "local:${node}" -- "$@" </dev/null 2>&1 | cat
    return "${PIPESTATUS[0]}"
}

dr_demo_run() {
    local node="$1" out="" rc=0
    shift
    out="$(dr_demo_exec "${node}" "$@")" || rc=$?
    if (( rc != 0 )); then
        dr_log_warn "DR command failed on ${node} (rc=${rc}): $*"
        [[ -n "${out}" ]] && printf '%s\n' "${out}" >&2
        return "${rc}"
    fi
    return 0
}

dr_node_primary_ip() {
    local node="$1"
    lxc --project default exec "local:${node}" -- sh -c \
        "ip -4 route get 1.1.1.1 | awk '{for(i=1;i<=NF;i++) if(\$i==\"src\"){print \$(i+1);exit}}'" \
        2>/dev/null | tr -d '[:space:]' || true
}

dr_ensure_site_running() {
    local ws="$1" lxd_prefix="${1//_/-}-" inst="" state="" _
    while IFS=, read -r inst state; do
        [[ -n "${inst}" ]] || continue
        if [[ "${state}" != "RUNNING" ]]; then
            dr_log_info "Starting ${inst}..."
            lxc --project default start "local:${inst}" </dev/null || return 1
        fi
    done < <(lxc --project default list "local:^${lxd_prefix}" -c ns -f csv 2>/dev/null || true)

    local node1="${lxd_prefix}node-1"
    for _ in {1..36}; do
        if dr_demo_exec "${node1}" lxc cluster list >/dev/null 2>&1; then
            return 0
        fi
        sleep 5
    done
    dr_log_error "Timed out waiting for LXD cluster readiness on ${node1}."
    return 1
}

dr_configure_replication() {
    local reset_clean="${1:-0}"
    local node_a="${DR_SITE_A_WS//_/-}-node-1"
    local node_b="${DR_SITE_B_WS//_/-}-node-1"
    local tok="" link_tok="" a_mode="" b_mode=""

    dr_log_info "Configuring 2-Site MicroCloud DR replication (${DR_SITE_A_PREFIX} -> ${DR_SITE_B_PREFIX})..."
    dr_ensure_site_running "${DR_SITE_A_WS}" || return 1
    dr_ensure_site_running "${DR_SITE_B_WS}" || return 1

    if ! dr_demo_exec "${node_a}" bash -c "lxc remote list --format csv | cut -d, -f1 | grep -qx site-b" >/dev/null 2>&1; then
        dr_log_info "Adding mutual LXD remote 'site-b' on ${node_a}..."
        tok="$(dr_demo_exec "${node_b}" lxc config trust add --name "dr-${DR_SITE_A_PREFIX}-$(date +%s)" | awk 'NF {last=$0} END {print last}')" || return 1
        dr_demo_run "${node_a}" lxc remote add site-b "${tok}" || return 1
    fi
    if ! dr_demo_exec "${node_b}" bash -c "lxc remote list --format csv | cut -d, -f1 | grep -qx site-a" >/dev/null 2>&1; then
        dr_log_info "Adding mutual LXD remote 'site-a' on ${node_b}..."
        tok="$(dr_demo_exec "${node_a}" lxc config trust add --name "dr-${DR_SITE_B_PREFIX}-$(date +%s)" | awk 'NF {last=$0} END {print last}')" || return 1
        dr_demo_run "${node_b}" lxc remote add site-a "${tok}" || return 1
    fi

    dr_demo_run "${node_a}" bash -c "lxc auth group show dr-link >/dev/null 2>&1 || lxc auth group create dr-link" || return 1
    dr_demo_run "${node_b}" bash -c "lxc auth group show dr-link >/dev/null 2>&1 || lxc auth group create dr-link" || return 1

    if ! dr_demo_exec "${node_a}" bash -c "lxc cluster link list --format csv | cut -d, -f1 | grep -qx site-b" >/dev/null 2>&1; then
        dr_log_info "Creating bidirectional cluster link between ${DR_SITE_A_PREFIX} and ${DR_SITE_B_PREFIX}..."
        link_tok="$(dr_demo_exec "${node_a}" lxc cluster link create site-b --auth-group dr-link | awk 'NF {last=$0} END {print last}')" || return 1
        dr_demo_run "${node_b}" lxc cluster link create site-a --token "${link_tok}" --auth-group dr-link || return 1
    fi

    local proj_setup_script='
set -euo pipefail
proj="$1"; peer="$2"
if ! lxc project show "$proj" >/dev/null 2>&1; then
    lxc project create "$proj" -c features.storage.volumes=true -c "replica.cluster=${peer}" </dev/null
else
    lxc project set "$proj" features.storage.volumes=true </dev/null
    lxc project set "$proj" "replica.cluster=${peer}" </dev/null
fi
lxc profile show default --project "$proj" | grep -q "root:" || \
    lxc profile device add default root disk path=/ pool=remote --project "$proj"
lxc profile show default --project "$proj" | grep -q "eth0:" || \
    lxc profile device add default eth0 nic network=default --project "$proj"
lxc auth group permission add dr-link project "$proj" operator 2>/dev/null || true
lxc auth group permission add dr-link project "$proj" can_edit 2>/dev/null || true
'
    dr_demo_run "${node_a}" bash -c "${proj_setup_script}" _ "${DR_PROJECT}" "site-b" || return 1
    dr_demo_run "${node_b}" bash -c "${proj_setup_script}" _ "${DR_PROJECT}" "site-a" || return 1

    dr_demo_run "${node_a}" bash -c "lxc replicator show to-site-b --project '${DR_PROJECT}' >/dev/null 2>&1 || lxc replicator create to-site-b cluster=site-b --project '${DR_PROJECT}' </dev/null" || return 1

    a_mode="$(dr_demo_exec "${node_a}" lxc project show "${DR_PROJECT}" 2>/dev/null | awk -F': *' '/^replica_mode:/ {print $2; exit}')"
    a_mode="${a_mode//[[:space:]\"]/}"
    b_mode="$(dr_demo_exec "${node_b}" lxc project show "${DR_PROJECT}" 2>/dev/null | awk -F': *' '/^replica_mode:/ {print $2; exit}')"
    b_mode="${b_mode//[[:space:]\"]/}"

    if [[ "${b_mode}" == "leader" ]]; then
        dr_log_info "Site B is currently leader from an earlier failover; failing back cleanly to Site A..."
        dr_demo_exec "${node_a}" bash -c "lxc stop --all --force --project '${DR_PROJECT}' >/dev/null 2>&1 || true" >/dev/null
        [[ "${a_mode}" == "leader" ]] && dr_demo_run "${node_a}" lxc project demote-replica "${DR_PROJECT}"
        dr_demo_exec "${node_b}" bash -c "lxc stop --all --force --project '${DR_PROJECT}' >/dev/null 2>&1 || true" >/dev/null
        dr_demo_exec "${node_a}" lxc replicator run to-site-b --restore --project "${DR_PROJECT}" >/dev/null || true
        dr_demo_run "${node_b}" lxc project demote-replica "${DR_PROJECT}" || return 1
        dr_demo_run "${node_a}" lxc project promote-replica "${DR_PROJECT}" || return 1
    else
        [[ "${b_mode}" == "standby" ]] || dr_demo_run "${node_b}" lxc project demote-replica "${DR_PROJECT}" || return 1
        [[ "${a_mode}" == "leader" ]]  || dr_demo_run "${node_a}" lxc project promote-replica "${DR_PROJECT}" || return 1
    fi

    if (( reset_clean == 1 )); then
        local purge_extra_script='
set -euo pipefail
proj="$1"
for inst in $(lxc list --format csv -c n --project "$proj"); do
    [[ "$inst" == "dr-app" || "$inst" == "dr-vm" || -z "$inst" ]] && continue
    lxc delete --force "$inst" --project "$proj" </dev/null
done
'
        dr_demo_run "${node_a}" bash -c "${purge_extra_script}" _ "${DR_PROJECT}" || return 1
        dr_demo_run "${node_b}" bash -c "${purge_extra_script}" _ "${DR_PROJECT}" || return 1
    fi

    dr_log_info "Provisioning sample DR workloads (dr-app + Ceph volume appdata + dr-vm) on ${DR_SITE_A_PREFIX}..."
    local workload_script='
set -euo pipefail
proj="$1"; img="$2"
lxc storage volume show remote appdata --project "$proj" >/dev/null 2>&1 || \
    lxc storage volume create remote appdata --project "$proj" </dev/null
if ! lxc info dr-app --project "$proj" >/dev/null 2>&1; then
    lxc launch "$img" dr-app --project "$proj" </dev/null
elif [[ "$(lxc list ^dr-app$ -c s -f csv --project "$proj")" != "RUNNING" ]]; then
    lxc start dr-app --project "$proj" </dev/null
fi
lxc config device show dr-app --project "$proj" | grep -q "appdata:" || \
    lxc config device add dr-app appdata disk pool=remote source=appdata path=/data --project "$proj"
for _ in {1..30}; do
    lxc exec dr-app --project "$proj" -- true </dev/null >/dev/null 2>&1 && break
    sleep 2
done
lxc exec dr-app --project "$proj" -- bash -c '\''
if ! systemctl is-active --quiet dr-ts.service; then
    systemd-run --unit=dr-ts sh -c "while true; do date -Is >> /data/ts.log; sleep 5; done" >/dev/null 2>&1 || true
fi
'\'' </dev/null

if [[ -e /dev/kvm ]]; then
    if ! lxc info dr-vm --project "$proj" >/dev/null 2>&1; then
        lxc launch "$img" dr-vm --vm -c limits.cpu=1 -c limits.memory=1GiB --project "$proj" </dev/null
    elif [[ "$(lxc list ^dr-vm$ -c s -f csv --project "$proj")" != "RUNNING" ]]; then
        lxc start dr-vm --project "$proj" </dev/null
    fi
    for _ in {1..36}; do
        lxc exec dr-vm --project "$proj" -- true </dev/null >/dev/null 2>&1 && break
        sleep 2
    done
fi
'
    dr_demo_run "${node_a}" bash -c "${workload_script}" _ "${DR_PROJECT}" "${UBUNTU_IMAGE:?}" || return 1

    dr_log_info "Running replication sync (to-site-b)..."
    dr_demo_run "${node_a}" lxc replicator set to-site-b 'schedule=*/5 * * * *' --project "${DR_PROJECT}" || return 1
    dr_demo_run "${node_a}" lxc replicator run to-site-b --project "${DR_PROJECT}" || return 1
    dr_log_success "2-Site DR replication is active: ${DR_SITE_A_PREFIX} (leader) -> ${DR_SITE_B_PREFIX} (standby)."
}

dr_write_walkthrough() {
    local with_cm="${1:-false}" ip_a="" ip_b="" cm_url=""
    ip_a="$(dr_node_primary_ip "${DR_SITE_A_WS//_/-}-node-1")"
    ip_b="$(dr_node_primary_ip "${DR_SITE_B_WS//_/-}-node-1")"
    [[ -n "${ip_a}" ]] || ip_a="<sitea-node1-ip>"
    [[ -n "${ip_b}" ]] || ip_b="<siteb-node1-ip>"
    if [[ -f "${CM_SETTINGS}" ]]; then
        cm_url="$(
            # shellcheck source=/dev/null
            source "${CM_SETTINGS}"
            echo "https://${SUBNET_PREFIX}.220"
        )"
    fi

    umask 077
    mkdir -p "${DR_DEMO_STATE_DIR}"
    chmod 700 "${DR_DEMO_STATE_DIR}"
    cat > "${DR_DEMO_GUIDE}" <<EOF
2-Site MicroCloud DR Demo — Live Walkthrough
==========================================================
Primary site (leader)    : ${DR_SITE_A_WS}  (UI: https://${ip_a}:8443, project: ${DR_PROJECT})
Secondary site (standby) : ${DR_SITE_B_WS}  (UI: https://${ip_b}:8443, project: ${DR_PROJECT})
EOF
    if [[ "${with_cm}" == "true" && -n "${cm_url}" ]]; then
        echo "Cluster Manager UI       : ${cm_url}  (both sites enrolled)" >> "${DR_DEMO_GUIDE}"
    fi
    cat >> "${DR_DEMO_GUIDE}" <<EOF

1. Inspect steady state on Site A:
   lxc exec local:${DR_SITE_A_WS//_/-}-node-1 -- bash
   lxc cluster link list
   lxc replicator info to-site-b --project ${DR_PROJECT}
   lxc list --project ${DR_PROJECT}
   lxc list site-b: --project ${DR_PROJECT}

2. Planned zero-data-loss switchover (Site A -> Site B):
   lxc stop --all --project ${DR_PROJECT}
   lxc replicator run to-site-b --project ${DR_PROJECT}
   lxc project demote-replica ${DR_PROJECT}
   lxc project promote-replica site-b:${DR_PROJECT}
   lxc start --all site-b: --project ${DR_PROJECT}
   lxc exec site-b:dr-app --project ${DR_PROJECT} -- tail -n 3 /data/ts.log

3. Reset demo back to initial state at any time:
   Ask the AI assistant: "reset the DR demo"
EOF
    chmod 600 "${DR_DEMO_GUIDE}"
    cat "${DR_DEMO_GUIDE}"
}

dr_status() {
    if ! dr_demo_installed; then
        echo "2-Site MicroCloud DR Demo: NOT INSTALLED"
        return 0
    fi
    local node_a="${DR_SITE_A_WS//_/-}-node-1"
    local node_b="${DR_SITE_B_WS//_/-}-node-1"
    local ip_a ip_b a_mode b_mode
    ip_a="$(dr_node_primary_ip "${node_a}")"
    ip_b="$(dr_node_primary_ip "${node_b}")"
    a_mode="$(dr_demo_exec "${node_a}" lxc project show "${DR_PROJECT}" 2>/dev/null | awk -F': *' '/^replica_mode:/ {print $2; exit}' | tr -d '[:space:]"' || true)"
    b_mode="$(dr_demo_exec "${node_b}" lxc project show "${DR_PROJECT}" 2>/dev/null | awk -F': *' '/^replica_mode:/ {print $2; exit}' | tr -d '[:space:]"' || true)"
    echo "2-Site MicroCloud DR Demo: INSTALLED"
    echo "  Site A (${DR_SITE_A_WS}): role=${a_mode:-unknown}, UI=https://${ip_a:-N/A}:8443"
    echo "  Site B (${DR_SITE_B_WS}): role=${b_mode:-unknown}, UI=https://${ip_b:-N/A}:8443"
    [[ -f "${DR_DEMO_GUIDE}" ]] && echo "  Walkthrough guide: ${DR_DEMO_GUIDE}"
}

dr_destroy_one_site() {
    local ws="$1"
    dr_workspace_has_resources "${ws}" || return 0
    local state_json lineage serial current_nodes
    state_json="$(cd "${DR_TF_DIR}" && TF_WORKSPACE="${ws}" tofu state pull)"
    lineage="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["lineage"])' <<< "${state_json}")"
    serial="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["serial"])' <<< "${state_json}")"
    current_nodes="$(cd "${DR_TF_DIR}" && TF_WORKSPACE="${ws}" tofu output -json node_names 2>/dev/null | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))' 2>/dev/null || echo 3)"
    bash "${DR_SCRIPT_DIR}/cleanup_microcloud.sh" \
        "--workspace=${ws}" \
        "--expected-state-lineage=${lineage}" \
        "--expected-state-serial=${serial}" \
        "--expected-current-nodes=${current_nodes}" \
        "--expected-target-nodes=0" \
        "--auto-approve"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    ACTION=""
    WITH_CM="false"
    NODE_CPU=""
    NODE_MEMORY_MB=""
    ROOT_DISK_GIB=""
    CEPH_DISK_GIB=""
    STORAGE_POOL=""

    for arg in "$@"; do
        case "${arg}" in
            --action=*)               ACTION="${arg#*=}" ;;
            --with-cluster-manager=*) WITH_CM="${arg#*=}" ;;
            --node-cpu=*)             NODE_CPU="${arg#*=}" ;;
            --node-memory-mb=*)       NODE_MEMORY_MB="${arg#*=}" ;;
            --root-disk-gib=*)        ROOT_DISK_GIB="${arg#*=}" ;;
            --ceph-disk-gib=*)        CEPH_DISK_GIB="${arg#*=}" ;;
            --storage-pool=*)         STORAGE_POOL="${arg#*=}" ;;
            --auto-approve)           : ;;
            *) dr_log_error "Unknown argument: ${arg}"; exit 1 ;;
        esac
    done

    case "${ACTION}" in
        deploy)
            # Multi-cluster DR demo (6 VMs total): automatically enable host APT & snap cache
            # unless explicitly disabled, so Site B reuses local blobs without re-downloading.
            export PKG_CACHE_AUTO_APT="${PKG_CACHE_AUTO_APT:-1}"
            export PKG_CACHE_AUTO_SNAPS="${PKG_CACHE_AUTO_SNAPS:-1}"

            if [[ "${WITH_CM}" == "true" ]]; then
                dr_log_info "Ensuring Cluster Manager demo service is deployed..."
                cm_deploy
            fi
            for site_prefix in "${DR_SITE_A_PREFIX}" "${DR_SITE_B_PREFIX}"; do
                ws="${site_prefix}_microcloud"
                if dr_workspace_has_resources "${ws}"; then
                    node1="${ws//_/-}-node-1"
                    if dr_demo_exec "${node1}" bash -c "lxc cluster list --format json | grep -q ONLINE" >/dev/null 2>&1; then
                        dr_log_info "Site '${ws}' is already healthy; reusing existing cluster."
                    else
                        dr_log_info "Site '${ws}' exists but is incomplete or stopped; reconciling in place..."
                        state_json="$(cd "${DR_TF_DIR}" && TF_WORKSPACE="${ws}" tofu state pull)"
                        lineage="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["lineage"])' <<< "${state_json}")"
                        serial="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["serial"])' <<< "${state_json}")"
                        current_nodes="$(cd "${DR_TF_DIR}" && TF_WORKSPACE="${ws}" tofu output -json node_names 2>/dev/null | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))' 2>/dev/null || echo 3)"
                        bash "${DR_SCRIPT_DIR}/reconcile_microcloud.sh" \
                            "--workspace=${ws}" \
                            "--expected-state-lineage=${lineage}" \
                            "--expected-state-serial=${serial}" \
                            "--expected-current-nodes=${current_nodes}" \
                            "--expected-target-nodes=${current_nodes}" \
                            "--auto-approve"
                    fi
                    continue
                fi
                deploy_args=(
                    "--user-prefix=${site_prefix}"
                    "--nodes=3"
                    "--auto-approve"
                )
                [[ -n "${NODE_CPU}" ]]       && deploy_args+=("--node-cpu=${NODE_CPU}")
                [[ -n "${NODE_MEMORY_MB}" ]] && deploy_args+=("--node-memory-mb=${NODE_MEMORY_MB}")
                [[ -n "${ROOT_DISK_GIB}" ]]  && deploy_args+=("--root-disk-gib=${ROOT_DISK_GIB}")
                [[ -n "${CEPH_DISK_GIB}" ]]  && deploy_args+=("--ceph-disk-gib=${CEPH_DISK_GIB}")
                [[ -n "${STORAGE_POOL}" ]]   && deploy_args+=("--storage-pool=${STORAGE_POOL}")
                bash "${DR_SCRIPT_DIR}/deploy_microcloud.sh" "${deploy_args[@]}"
            done
            dr_configure_replication 0
            if [[ "${WITH_CM}" == "true" ]]; then
                cm_enroll_workspace "${DR_SITE_A_WS}" "${DR_SITE_A_PREFIX}"
                cm_enroll_workspace "${DR_SITE_B_WS}" "${DR_SITE_B_PREFIX}"
            fi
            dr_write_walkthrough "${WITH_CM}"
            ;;
        reset)
            if ! dr_demo_installed; then
                dr_log_error "2-Site DR demo is not installed yet. Deploy it first."
                exit 1
            fi
            dr_configure_replication 1
            dr_status
            ;;
        status)
            dr_status
            ;;
        destroy)
            dr_destroy_one_site "${DR_SITE_A_WS}"
            dr_destroy_one_site "${DR_SITE_B_WS}"
            rm -f -- "${DR_DEMO_GUIDE}"
            dr_log_success "2-Site MicroCloud DR demo destroyed."
            ;;
        *)
            dr_log_error "Usage: $0 --action=deploy|reset|status|destroy"
            exit 1
            ;;
    esac
fi
