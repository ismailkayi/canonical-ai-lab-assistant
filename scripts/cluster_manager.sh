#!/usr/bin/env bash
# cluster_manager.sh — Non-interactive demo MicroCloud Cluster Manager lifecycle
# Usage:
#   cluster_manager.sh --action=deploy|enroll|status|destroy [--workspace=<ws|all>] [--auto-approve]
set -euo pipefail

CM_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CM_REPO_ROOT="$(cd "${CM_SCRIPT_DIR}/.." && pwd)"
# shellcheck source=versions_lib.sh
source "${CM_SCRIPT_DIR}/versions_lib.sh"

CM_VM="lab-cluster-manager"
CM_NETWORK="lab-cmbr0"
CM_STATE_DIR="${SNAP_USER_COMMON:-${XDG_STATE_HOME:-$HOME/.local/state}/canonical-ai-lab-assistant}/cluster-manager"
CM_SETTINGS="${CM_STATE_DIR}/settings.env"
CM_ACCESS_TXT="${CM_STATE_DIR}/demo-access.txt"
CM_GUEST_SCRIPT="${CM_SCRIPT_DIR}/cluster_manager_guest.sh"

cm_log_info()    { echo "[INFO] $1"; }
cm_log_warn()    { echo "[WARN] $1"; }
cm_log_error()   { echo "[ERROR] $1" >&2; }
cm_log_success() { echo "[SUCCESS] $1"; }

cm_lxc() { lxc --project default "$@" </dev/null; }

cm_pick_subnet_prefix() {
    local routes networks
    routes="$(ip -j -4 route show table all)" || return 1
    networks="$(lxc network list local: --all-projects --format json)" || return 1
    python3 - "${routes}" "${networks}" <<'PY'
import ipaddress, json, sys
used = []
for route in json.loads(sys.argv[1]):
    if route.get("dst", "default") != "default":
        try:
            used.append(ipaddress.ip_network(route["dst"], strict=False))
        except ValueError:
            pass
for network in json.loads(sys.argv[2]):
    config = network.get("config") or {}
    for key in ("ipv4.address", "ipv4.routes", "user.canonical-ai-lab-assistant.cidr", "user.lab-automation.cidr"):
        for value in config.get(key, "").split(","):
            try:
                used.append(ipaddress.ip_network(value.strip(), strict=False))
            except ValueError:
                pass
for third in range(256):
    candidate = ipaddress.ip_network(f"172.31.{third}.0/24")
    if not any(candidate.overlaps(net) for net in used if net.version == 4):
        print(f"172.31.{third}")
        break
else:
    sys.exit("No free 172.31.X.0/24 subnet found")
PY
}

cm_random_password() {
    python3 -c 'import secrets, string; a = string.ascii_letters + string.digits; print("".join(secrets.choice(a) for _ in range(20)))'
}

cm_prepare_settings() {
    mkdir -p "${CM_STATE_DIR}"
    chmod 700 "${CM_STATE_DIR}"
    if [[ -f "${CM_SETTINGS}" ]]; then
        return 0
    fi
    local subnet
    subnet="$(cm_pick_subnet_prefix)" || { cm_log_error "Could not choose a free 172.31.X.0/24 service subnet."; return 1; }
    (
        umask 077
        cat > "${CM_SETTINGS}" <<EOF
PROFILE=demo
SUBNET_PREFIX=${subnet}
DEMO_ADMIN_USER=admin
DEMO_ADMIN_PASSWORD=$(cm_random_password)
KEYCLOAK_ADMIN_PASSWORD=$(cm_random_password)
OIDC_CLIENT_SECRET=$(cm_random_password)
EOF
    )
}

cm_detect_storage_pool() {
    if cm_lxc storage show default >/dev/null 2>&1; then
        echo "default"
    else
        cm_lxc storage list --format csv 2>/dev/null | awk -F',' 'NR==1 {print $1}'
    fi
}

cm_check_ownership() {
    local target="$1" kind="$2"
    local owner1="" owner2=""
    if [[ "${kind}" == "vm" ]]; then
        owner1="$(cm_lxc config get "local:${target}" user.canonical-ai-lab-assistant.component 2>/dev/null || true)"
        owner2="$(cm_lxc config get "local:${target}" user.lab-automation.component 2>/dev/null || true)"
    else
        owner1="$(cm_lxc network get "local:${target}" user.canonical-ai-lab-assistant.component 2>/dev/null || true)"
        owner2="$(cm_lxc network get "local:${target}" user.lab-automation.component 2>/dev/null || true)"
    fi
    [[ "${owner1}" == "cluster-manager" || "${owner2}" == "cluster-manager" ]]
}

cm_ensure_infrastructure() {
    local pool=""
    # shellcheck source=/dev/null
    source "${CM_SETTINGS}"
    if ! cm_lxc network show "local:${CM_NETWORK}" >/dev/null 2>&1; then
        cm_log_info "Creating bridge ${CM_NETWORK} (${SUBNET_PREFIX}.0/24)..."
        cm_lxc network create "local:${CM_NETWORK}" \
            ipv4.address="${SUBNET_PREFIX}.1/24" ipv4.nat=true ipv6.address=none \
            ipv4.dhcp.ranges="${SUBNET_PREFIX}.10-${SUBNET_PREFIX}.99" \
            user.canonical-ai-lab-assistant.component=cluster-manager || return 1
    elif [[ "$(cm_lxc network get "local:${CM_NETWORK}" ipv4.address)" != "${SUBNET_PREFIX}.1/24" ]]; then
        cm_log_error "Bridge ${CM_NETWORK} already exists with a different subnet; refusing to modify it."
        return 1
    fi

    if ! cm_lxc info "local:${CM_VM}" >/dev/null 2>&1; then
        pool="$(cm_detect_storage_pool)"
        local -a storage_args=()
        [[ -n "${pool}" ]] && storage_args=(--storage "${pool}")
        cm_log_info "Creating VM ${CM_VM} (6 vCPU, 12 GiB RAM, 80 GiB disk)..."
        cm_lxc launch "${CM_VM_IMAGE:?}" "local:${CM_VM}" --vm --network "${CM_NETWORK}" \
            "${storage_args[@]}" -c limits.cpu=6 -c limits.memory=12GiB -d root,size=80GiB \
            -c user.canonical-ai-lab-assistant.component=cluster-manager || return 1
    else
        cm_check_ownership "${CM_VM}" "vm" || {
            cm_log_error "${CM_VM} exists but is not owned by Cluster Manager automation."
            return 1
        }
        if [[ "$(cm_lxc list "local:^${CM_VM}$" -c s -f csv)" != "RUNNING" ]]; then
            cm_lxc start "local:${CM_VM}" || return 1
        fi
    fi

    cm_log_info "Waiting for ${CM_VM} LXD VM agent..."
    local _
    for _ in $(seq 1 60); do
        cm_lxc exec "local:${CM_VM}" -- true >/dev/null 2>&1 && return 0
        sleep 5
    done
    cm_log_error "VM agent on ${CM_VM} did not become ready within 5 minutes."
    return 1
}

cm_write_access_file() {
    # shellcheck source=/dev/null
    source "${CM_SETTINGS}"
    local manager="https://${SUBNET_PREFIX}.220"
    local keycloak="http://${SUBNET_PREFIX}.210:8080"
    local login_user="${DEMO_ADMIN_USER:-${INSTRUCTOR_PASSWORD:+instructor}}"
    login_user="${login_user:-admin}"
    local login_pass="${DEMO_ADMIN_PASSWORD:-${INSTRUCTOR_PASSWORD:-}}"
    (
        umask 077
        cat > "${CM_ACCESS_TXT}" <<EOF
Cluster Manager Demo Access
  Web UI            : ${manager}  (accept self-signed certificate)
  Demo Login        : ${login_user} / ${login_pass}
  Connector Endpoint: ${SUBNET_PREFIX}.220:9100
  Keycloak Admin    : ${keycloak}/admin/  (lab-admin / ${KEYCLOAK_ADMIN_PASSWORD})
EOF
    )
}

cm_status() {
    local vm_state=""
    vm_state="$(cm_lxc list "local:^${CM_VM}$" -c s -f csv 2>/dev/null | head -n 1 || true)"
    if [[ ! -f "${CM_SETTINGS}" && -z "${vm_state}" ]]; then
        echo "Cluster Manager status: NOT INSTALLED"
        return 0
    fi
    echo "Cluster Manager status: ${vm_state:-MISSING_VM}"
    if [[ -f "${CM_ACCESS_TXT}" ]]; then
        cat "${CM_ACCESS_TXT}"
    elif [[ -f "${CM_STATE_DIR}/instructor-access.txt" ]]; then
        cat "${CM_STATE_DIR}/instructor-access.txt"
    else
        echo "  Setup state: incomplete (run deploy again to resume)"
    fi
}

cm_deploy() {
    local -a versions=()
    version_env_args versions CM_
    cm_prepare_settings
    cm_ensure_infrastructure
    cm_lxc file push "${CM_SETTINGS}" "local:${CM_VM}/root/cluster-manager.env" --mode 0600
    cm_lxc file push "${CM_GUEST_SCRIPT}" "local:${CM_VM}/root/cluster-manager-setup.sh" --mode 0700

    cm_log_info "Configuring Cluster Manager inside ${CM_VM} (logs saved to ${CM_STATE_DIR}/setup.log)..."
    cm_lxc exec "local:${CM_VM}" "${versions[@]}" -- bash /root/cluster-manager-setup.sh 2>&1 \
        | tee -a "${CM_STATE_DIR}/setup.log"
    if (( PIPESTATUS[0] != 0 )); then
        cm_log_error "Cluster Manager setup failed inside ${CM_VM}."
        return 1
    fi
    cm_write_access_file
    cm_log_success "Cluster Manager demo service is ready."
    cm_status
}

cm_generate_join_token() {
    local cluster_name="$1" raw=""
    raw="$(cm_lxc exec "local:${CM_VM}" -- juju run -m lab-cm:cluster-manager \
        microcloud-cluster-manager-k8s/leader enroll-cluster "cluster=${cluster_name}" --format json 2>/dev/null | cat)" || return 1
    python3 - "${raw}" <<'PY'
import json, re, sys
data = json.loads(sys.argv[1])
def walk(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("token", "join-token", "join_token") and isinstance(v, str) and v.strip():
                return v.strip()
            found = walk(v)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = walk(item)
            if found:
                return found
    elif isinstance(obj, str):
        m = re.search(r"join\s+([A-Za-z0-9+/=_-]{24,})", obj)
        if m:
            return m.group(1)
    return ""
tok = walk(data)
if not tok:
    sys.exit(1)
print(tok)
PY
}

cm_enroll_workspace() {
    local ws_name="$1" cluster_label="${2:-}"
    local node1="${ws_name//_/-}-node-1" manager_ip="" current_cm="" token=""

    if [[ ! -f "${CM_SETTINGS}" ]]; then
        cm_log_error "Cluster Manager is not installed yet. Deploy it first."
        return 1
    fi
    manager_ip="$(
        # shellcheck source=/dev/null
        source "${CM_SETTINGS}"
        echo "${SUBNET_PREFIX}.220"
    )"
    [[ -n "${cluster_label}" ]] || cluster_label="${ws_name%_microcloud}"

    if ! cm_lxc info "local:${node1}" >/dev/null 2>&1; then
        cm_log_error "MicroCloud node '${node1}' not found for workspace '${ws_name}'."
        return 1
    fi

    current_cm="$(cm_lxc exec "local:${node1}" -- microcloud cluster-manager show 2>/dev/null | cat || true)"
    if [[ "${current_cm}" == *"${manager_ip}"* ]]; then
        cm_log_info "${ws_name} is already enrolled in Cluster Manager (${manager_ip})."
        return 0
    fi

    cm_log_info "Generating Cluster Manager join token for '${cluster_label}'..."
    if ! token="$(cm_generate_join_token "${cluster_label}")" || [[ -z "${token}" ]]; then
        cm_log_error "Could not generate enrollment token for '${cluster_label}'."
        return 1
    fi

    cm_log_info "Enrolling ${ws_name} (${node1}) into Cluster Manager..."
    cm_lxc exec "local:${node1}" -- microcloud cluster-manager join "${token}" 2>&1 | cat
    if (( PIPESTATUS[0] != 0 )); then
        cm_log_error "Failed to enroll ${ws_name} into Cluster Manager."
        return 1
    fi
    cm_log_success "Enrolled ${ws_name} as '${cluster_label}' in Cluster Manager (https://${manager_ip})."
}

cm_enroll_target() {
    local target="${1:-}"
    if [[ -z "${target}" ]]; then
        cm_log_error "--workspace=<workspace|all> is required for enroll."
        return 1
    fi
    if [[ "${target}" == "all" ]]; then
        local tf_dir="${LAB_AI_TERRAFORM_DIR:-${CM_REPO_ROOT}/terraform}"
        local ws="" count=0
        while IFS= read -r ws; do
            [[ -z "${ws}" || "${ws}" == "default" ]] && continue
            if cm_lxc info "local:${ws//_/-}-node-1" >/dev/null 2>&1; then
                cm_enroll_workspace "${ws}"
                count=$((count + 1))
            fi
        done < <(cd "${tf_dir}" && tofu workspace list 2>/dev/null | sed 's/*//g' | awk '{$1=$1;print}')
        if (( count == 0 )); then
            cm_log_warn "No active MicroCloud environments found to enroll."
        fi
        return 0
    fi
    cm_enroll_workspace "${target}"
}

cm_destroy() {
    if cm_lxc info "local:${CM_VM}" >/dev/null 2>&1; then
        cm_check_ownership "${CM_VM}" "vm" || {
            cm_log_error "${CM_VM} is not owned by Cluster Manager automation; refusing to delete."
            return 1
        }
        cm_log_info "Deleting VM ${CM_VM}..."
        cm_lxc delete --force "local:${CM_VM}"
    fi
    if cm_lxc network show "local:${CM_NETWORK}" >/dev/null 2>&1; then
        cm_check_ownership "${CM_NETWORK}" "net" || {
            cm_log_error "${CM_NETWORK} is not owned by Cluster Manager automation; refusing to delete."
            return 1
        }
        cm_log_info "Deleting bridge ${CM_NETWORK}..."
        cm_lxc network delete "local:${CM_NETWORK}"
    fi
    rm -f -- "${CM_SETTINGS}" "${CM_ACCESS_TXT}" "${CM_STATE_DIR}/setup.log" "${CM_STATE_DIR}/instructor-access.txt" "${CM_STATE_DIR}/participant-access.csv"
    cm_log_success "Cluster Manager demo service removed."
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    load_lab_versions "${CM_REPO_ROOT}/versions.env"
    ACTION=""
    WORKSPACE=""
    for arg in "$@"; do
        case "${arg}" in
            --action=*)    ACTION="${arg#*=}" ;;
            --workspace=*) WORKSPACE="${arg#*=}" ;;
            --auto-approve) : ;;
            *) cm_log_error "Unknown argument: ${arg}"; exit 1 ;;
        esac
    done
    case "${ACTION}" in
        deploy)  cm_deploy ;;
        enroll)  cm_enroll_target "${WORKSPACE}" ;;
        status)  cm_status ;;
        destroy) cm_destroy ;;
        *) cm_log_error "Usage: $0 --action=deploy|enroll|status|destroy [--workspace=<ws|all>]"; exit 1 ;;
    esac
fi
