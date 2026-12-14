#!/usr/bin/env bash
# cleanup_microcloud.sh — MicroCloud environment teardown via OpenTofu
# Destroys all resources (VMs, networks, volumes) for a given workspace.
set -euo pipefail

# -----------------------------------------------------------------------
# Colors & helpers
# -----------------------------------------------------------------------
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
RED='\033[0;31m'
NC='\033[0m'

log_info()    { echo -e "${BLUE}[INFO]${NC} $1"; }
log_success() { echo -e "${GREEN}[SUCCESS]${NC} $1"; }
log_warn()    { echo -e "${YELLOW}[WARN]${NC} $1"; }
log_error()   { echo -e "${RED}[ERROR]${NC} $1" >&2; }

print_divider() { printf '%s\n' "------------------------------------------------------------"; }
print_section() { echo ""; print_divider; echo "$1"; print_divider; }

# -----------------------------------------------------------------------
# Defaults
# -----------------------------------------------------------------------
WORKSPACE=""
INCLUDE_CLUSTER_MANAGER="false"
EXPECTED_STATE_LINEAGE=""
EXPECTED_STATE_SERIAL=""
EXPECTED_CURRENT_NODES=""
EXPECTED_TARGET_NODES=""

# -----------------------------------------------------------------------
# Argument parsing
# -----------------------------------------------------------------------
for arg in "$@"; do
    case "${arg}" in
        --workspace=*)  WORKSPACE="${arg#*=}" ;;
        --include-cluster-manager=*) INCLUDE_CLUSTER_MANAGER="${arg#*=}" ;;
        --auto-approve) : ;;
        --expected-state-lineage=*) EXPECTED_STATE_LINEAGE="${arg#*=}" ;;
        --expected-state-serial=*) EXPECTED_STATE_SERIAL="${arg#*=}" ;;
        --expected-current-nodes=*) EXPECTED_CURRENT_NODES="${arg#*=}" ;;
        --expected-target-nodes=*) EXPECTED_TARGET_NODES="${arg#*=}" ;;
        *) log_error "Unknown argument: ${arg}"; exit 1 ;;
    esac
done

if [[ -z "${WORKSPACE}" ]]; then
    log_error "Missing required --workspace parameter"
    exit 1
fi
if [[ "${WORKSPACE}" != "all" ]] && ([[ -z "${EXPECTED_STATE_LINEAGE}" || -z "${EXPECTED_STATE_SERIAL}" \
      || -z "${EXPECTED_CURRENT_NODES}" || -z "${EXPECTED_TARGET_NODES}" ]]); then
    log_error "Missing approval-bound Terraform state identity/count parameters"
    exit 1
fi

command -v flock >/dev/null 2>&1 || { log_error "flock not found"; exit 1; }
LOCK_ROOT="${SNAP_USER_COMMON:-${XDG_RUNTIME_DIR:-${TMPDIR:-/tmp}}}"
mkdir -p "${LOCK_ROOT}"
TERRAFORM_LOCK_FILE="${LOCK_ROOT}/canonical-ai-lab-assistant-terraform-${UID}.lock"
if [[ -n "${LAB_AI_TERRAFORM_LOCK_FD:-}" \
      && -e "/proc/$$/fd/${LAB_AI_TERRAFORM_LOCK_FD}" ]]; then
    log_info "Using inherited infrastructure operation lock"
else
    exec 9>"${TERRAFORM_LOCK_FILE}"
    log_info "Waiting for exclusive infrastructure operation lock..."
    flock -x 9
fi
if [[ "${WORKSPACE}" != "all" && "${EXPECTED_TARGET_NODES}" != "0" ]]; then
    log_error "Cleanup approval must target zero nodes"
    exit 1
fi

# -----------------------------------------------------------------------
# Locate terraform directory
# -----------------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname "${SCRIPT_DIR}")"
TF_DIR="${LAB_AI_TERRAFORM_DIR:-${REPO_ROOT}/terraform}"
RUNTIME_DIR="$(dirname "${TF_DIR}")"

if [[ ! -d "${TF_DIR}" ]]; then
    log_error "Terraform directory not found: ${TF_DIR}"
    exit 1
fi

cleanup_owned_workspace_orphans() {
    local ws="$1"
    local pool="${2:-default}"
    command -v lxc >/dev/null 2>&1 || return 0
    lxc --project default info >/dev/null 2>&1 || return 0

    local item="" owner=""
    while IFS= read -r item; do
        [[ -n "${item}" ]] || continue
        owner="$(lxc --project default config get "local:${item}" user.canonical-ai-lab-assistant.owner 2>/dev/null || true)"
        if [[ "${owner}" == "${ws}" ]]; then
            log_warn "Removing residual owned instance: ${item}"
            lxc --project default delete -f "local:${item}" >/dev/null 2>&1 || true
        fi
    done < <(lxc --project default list --format csv -c n 2>/dev/null || true)

    while IFS= read -r item; do
        [[ -n "${item}" ]] || continue
        owner="$(lxc --project default storage volume get "${pool}" "${item}" user.canonical-ai-lab-assistant.owner 2>/dev/null || true)"
        if [[ "${owner}" == "${ws}" ]]; then
            log_warn "Removing residual owned storage volume: ${pool}/${item}"
            lxc --project default storage volume delete "${pool}" "${item}" >/dev/null 2>&1 || true
        fi
    done < <(lxc --project default storage volume list "${pool}" --format csv 2>/dev/null | awk -F',' '$1 == "custom" {print $2}' || true)

    while IFS= read -r item; do
        [[ -n "${item}" ]] || continue
        owner="$(lxc --project default network get "${item}" user.canonical-ai-lab-assistant.owner 2>/dev/null || true)"
        if [[ "${owner}" == "${ws}" ]]; then
            log_warn "Removing residual owned network: ${item}"
            lxc --project default network delete "${item}" >/dev/null 2>&1 || true
        fi
    done < <(lxc --project default network list --format csv -c n 2>/dev/null || true)

    while IFS= read -r item; do
        [[ -n "${item}" ]] || continue
        owner="$(lxc --project default profile get "${item}" user.canonical-ai-lab-assistant.owner 2>/dev/null || true)"
        if [[ "${owner}" == "${ws}" ]]; then
            log_warn "Removing residual owned profile: ${item}"
            lxc --project default profile delete "${item}" >/dev/null 2>&1 || true
        fi
    done < <(lxc --project default profile list --format csv -c n 2>/dev/null || true)
}

destroy_single_workspace() {
    local ws="$1"
    local exp_lineage="${2:-}"
    local exp_serial="${3:-}"
    local exp_nodes="${4:-}"

    print_section "MicroCloud Cleanup — workspace: ${ws}"

    local ssh_key="${HOME}/.ssh/id_rsa.pub"
    [[ -f "${ssh_key}" ]] || ssh_key="${HOME}/.ssh/id_rsa_lab.pub"
    local ssh_public_key="ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQC placeholder"
    [[ -f "${ssh_key}" ]] && ssh_public_key="$(cat "${ssh_key}")"

    local lxd_network="lxdbr0"
    local lxd_storage="default"
    local resource_namespace=""
    local uplink_cidr=""

    cd "${TF_DIR}"
    tofu init -upgrade -input=false > /dev/null 2>&1 || true

    log_info "Selecting workspace: ${ws}"
    tofu workspace select "${ws}" 2>/dev/null || {
        log_warn "Workspace '${ws}' not found. Listing available workspaces:"
        tofu workspace list
        log_error "Please specify a valid workspace."
        return 1
    }

    local state_identity actual_lineage actual_serial current_nodes
    state_identity="$(tofu state pull)"
    actual_lineage="$(python3 -c 'import json,sys; print(json.load(sys.stdin).get("lineage", ""))' <<< "${state_identity}")"
    actual_serial="$(python3 -c 'import json,sys; print(json.load(sys.stdin).get("serial", ""))' <<< "${state_identity}")"
    current_nodes="$(tofu output -json node_names 2>/dev/null \
        | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))' 2>/dev/null || echo "0")"

    if [[ -n "${exp_lineage}" ]]; then
        if [[ "${actual_lineage}" != "${exp_lineage}" \
              || "${actual_serial}" != "${exp_serial}" \
              || "${current_nodes}" != "${exp_nodes}" ]]; then
            log_error "Terraform state identity or node count changed after approval"
            return 1
        fi
    fi

    local spec_json=""
    spec_json="$(tofu output -json deployment_spec 2>/dev/null || true)"
    if [[ -n "${spec_json}" && "${spec_json}" != "null" ]]; then
        spec_val() {
            python3 -c 'import json,sys; print(json.load(sys.stdin).get(sys.argv[1], ""))' \
                "$1" <<< "${spec_json}"
        }
        local SPEC_SSH_PUBLIC_KEY SPEC_LXD_NETWORK SPEC_LXD_STORAGE
        SPEC_SSH_PUBLIC_KEY="$(spec_val ssh_public_key)"
        SPEC_LXD_NETWORK="$(spec_val lxd_network_name)"
        SPEC_LXD_STORAGE="$(spec_val lxd_storage_pool)"
        resource_namespace="$(spec_val resource_namespace)"
        uplink_cidr="$(spec_val uplink_cidr)"

        [[ -n "${SPEC_SSH_PUBLIC_KEY}" ]] && ssh_public_key="${SPEC_SSH_PUBLIC_KEY}"
        [[ -n "${SPEC_LXD_NETWORK}" ]] && lxd_network="${SPEC_LXD_NETWORK}"
        [[ -n "${SPEC_LXD_STORAGE}" ]] && lxd_storage="${SPEC_LXD_STORAGE}"
    fi

    if [[ -z "${resource_namespace}" ]]; then
        resource_namespace="$(printf '%s' "${ws}" | sha256sum | cut -c1-8)"
        log_warn "Deployment predates resource namespaces; using a destroy-only fallback"
    fi

    local state_entries=""
    state_entries="$(tofu state list 2>/dev/null | tr -d '[:space:]' || true)"
    if [[ -n "${state_entries}" ]]; then
        log_info "Running tofu destroy..."
        local PLAN_FILE
        PLAN_FILE="$(mktemp)"
        tofu plan -destroy -input=false -out="${PLAN_FILE}" \
            -var="ssh_public_key=${ssh_public_key}" \
            -var="resource_namespace=${resource_namespace}" \
            -var="microcloud_uplink_cidr=${uplink_cidr}" \
            -var="lxd_network_name=${lxd_network}" \
            -var="lxd_storage_pool=${lxd_storage}"
        if ! tofu apply -auto-approve "${PLAN_FILE}"; then
            rm -f "${PLAN_FILE}"
            log_error "Terraform destroy failed for '${ws}'"
            return 1
        fi
        rm -f "${PLAN_FILE}"
    fi

    cleanup_owned_workspace_orphans "${ws}" "${lxd_storage}"

    log_info "Removing Terraform workspace: ${ws}"
    tofu workspace select default 2>/dev/null || true
    tofu workspace delete "${ws}" 2>/dev/null || {
        log_error "Could not delete workspace '${ws}' after destroying resources"
        return 1
    }

    local inv_file="${RUNTIME_DIR}/inventory_${ws}.yaml"
    if [[ -f "${inv_file}" ]]; then
        log_info "Removing inventory file: ${inv_file}"
        rm -f "${inv_file}"
    fi
    log_success "All resources for workspace '${ws}' have been destroyed."
}

if [[ "${WORKSPACE}" == "all" ]]; then
    print_section "MicroCloud Cleanup — ALL environments"
    cd "${TF_DIR}"
    tofu init -upgrade -input=false > /dev/null 2>&1 || true
    mapfile -t ALL_WORKSPACES < <(
        tofu workspace list 2>/dev/null \
            | sed 's/*//g' \
            | awk '{$1=$1;print}' \
            | grep -v '^default$' \
            | grep -v '^$' \
            || true
    )
    for ws_item in "${ALL_WORKSPACES[@]}"; do
        destroy_single_workspace "${ws_item}"
    done
    rm -f -- "${SNAP_USER_COMMON:-${XDG_STATE_HOME:-$HOME/.local/state}/canonical-ai-lab-assistant}/dr-demo/walkthrough.txt"
    if [[ "${INCLUDE_CLUSTER_MANAGER}" == "true" ]]; then
        log_info "Removing Cluster Manager demo service..."
        bash "${SCRIPT_DIR}/cluster_manager.sh" --action=destroy --auto-approve
    fi
    print_section "Cleanup Complete"
    log_success "Destroyed ${#ALL_WORKSPACES[@]} MicroCloud workspace(s)."
    exit 0
fi

destroy_single_workspace "${WORKSPACE}" "${EXPECTED_STATE_LINEAGE}" "${EXPECTED_STATE_SERIAL}" "${EXPECTED_CURRENT_NODES}"

# -----------------------------------------------------------------------
# Final summary
# -----------------------------------------------------------------------
print_section "Cleanup Complete"
log_info "The environment is now clean and ready for new deployments."
