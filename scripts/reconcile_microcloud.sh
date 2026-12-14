#!/usr/bin/env bash
# reconcile_microcloud.sh — Resume or repair an existing MicroCloud workspace in place
# Preserves all existing VMs, disks, and saved deployment geometry while completing
# OpenTofu reconciliation, pre-Ansible network validation, snap staging, and Ansible bootstrap.
#
# Usage:
#   reconcile_microcloud.sh --workspace=<name>
#                           --expected-state-lineage=<uuid>
#                           --expected-state-serial=<int>
#                           --expected-current-nodes=<n>
#                           --expected-target-nodes=<n>
#                           [--auto-approve]
set -euo pipefail

GREEN='\033[0;32m'
BLUE='\033[0;34m'
RED='\033[0;31m'
NC='\033[0m'

log_info()    { echo -e "${BLUE}[INFO]${NC} $1"; }
log_success() { echo -e "${GREEN}[SUCCESS]${NC} $1"; }
log_error()   { echo -e "${RED}[ERROR]${NC} $1" >&2; }

WORKSPACE=""
EXPECTED_STATE_LINEAGE=""
EXPECTED_STATE_SERIAL=""
EXPECTED_CURRENT_NODES=""
EXPECTED_TARGET_NODES=""

for arg in "$@"; do
    case "${arg}" in
        --workspace=*)              WORKSPACE="${arg#*=}" ;;
        --expected-state-lineage=*) EXPECTED_STATE_LINEAGE="${arg#*=}" ;;
        --expected-state-serial=*)  EXPECTED_STATE_SERIAL="${arg#*=}" ;;
        --expected-current-nodes=*) EXPECTED_CURRENT_NODES="${arg#*=}" ;;
        --expected-target-nodes=*)  EXPECTED_TARGET_NODES="${arg#*=}" ;;
        --auto-approve)             : ;;
        *) log_error "Unknown argument: ${arg}"; exit 1 ;;
    esac
done

if [[ -z "${WORKSPACE}" ]]; then
    log_error "Missing required --workspace=<name>"
    exit 1
fi
if [[ -z "${EXPECTED_STATE_LINEAGE}" || -z "${EXPECTED_STATE_SERIAL}" \
      || -z "${EXPECTED_CURRENT_NODES}" || -z "${EXPECTED_TARGET_NODES}" ]]; then
    log_error "Missing approval-bound Terraform state identity/count parameters"
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
TERRAFORM_DIR="${LAB_AI_TERRAFORM_DIR:-${REPO_ROOT}/terraform}"
RUNTIME_DIR="$(dirname "${TERRAFORM_DIR}")"
PLAYBOOKS_DIR="${REPO_ROOT}/playbooks"

# shellcheck source=versions_lib.sh
source "${SCRIPT_DIR}/versions_lib.sh"
load_lab_versions "${REPO_ROOT}/versions.env"
# shellcheck source=pkg_cache.sh
source "${SCRIPT_DIR}/pkg_cache.sh"
# shellcheck source=verify_network_planes.sh
source "${SCRIPT_DIR}/verify_network_planes.sh"

for tool in tofu ansible lxc flock; do
    command -v "${tool}" &>/dev/null || { log_error "${tool} not found"; exit 1; }
done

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

cd "${TERRAFORM_DIR}"
tofu init -input=false >/dev/null 2>&1

if ! tofu workspace list | tr -d '* ' | grep -qx "${WORKSPACE}"; then
    log_error "Workspace '${WORKSPACE}' not found."
    exit 1
fi
tofu workspace select "${WORKSPACE}" >/dev/null 2>&1

STATE_IDENTITY="$(tofu state pull)"
ACTUAL_STATE_LINEAGE="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["lineage"])' <<< "${STATE_IDENTITY}")"
ACTUAL_STATE_SERIAL="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["serial"])' <<< "${STATE_IDENTITY}")"
if [[ "${ACTUAL_STATE_LINEAGE}" != "${EXPECTED_STATE_LINEAGE}" \
      || "${ACTUAL_STATE_SERIAL}" != "${EXPECTED_STATE_SERIAL}" ]]; then
    log_error "Terraform state changed after approval; prepare and approve a new plan"
    exit 1
fi

DEPLOYMENT_SPEC_JSON="$(tofu output -json deployment_spec 2>/dev/null || true)"
if [[ -z "${DEPLOYMENT_SPEC_JSON}" || "${DEPLOYMENT_SPEC_JSON}" == "null" ]]; then
    log_error "Workspace '${WORKSPACE}' predates versioned deployment specs and cannot be reconciled automatically."
    exit 1
fi

spec_val() {
    python3 -c 'import json,sys; print(json.load(sys.stdin).get(sys.argv[1], ""))' \
        "$1" <<< "${DEPLOYMENT_SPEC_JSON}"
}

SPEC_USER_PREFIX="$(spec_val user_prefix)"
SPEC_UBUNTU_IMAGE="$(spec_val ubuntu_image)"
SPEC_LXD_NETWORK="$(spec_val lxd_network_name)"
SPEC_LXD_POOL="$(spec_val lxd_storage_pool)"
SPEC_SSH_PUBLIC_KEY="$(spec_val ssh_public_key)"
SPEC_NODE_COUNT="$(spec_val node_count)"
SPEC_NODE_CPU="$(spec_val node_cpu)"
SPEC_NODE_MEMORY_MB="$(spec_val node_memory_mb)"
SPEC_ROOT_DISK_GIB="$(spec_val root_disk_gib)"
SPEC_CEPH_DISK_GIB="$(spec_val ceph_disk_gib)"
SPEC_CEPH_DISKS_PER_NODE="$(spec_val ceph_disks_per_node)"
SPEC_LOCAL_DISK_GIB="$(spec_val local_disk_gib)"
SPEC_RESOURCE_NAMESPACE="$(spec_val resource_namespace)"
SPEC_NETWORK_MODE="$(spec_val network_mode)"
SPEC_UPLINK_CIDR="$(spec_val uplink_cidr)"
SPEC_OVN_UNDERLAY_CIDR="$(spec_val ovn_underlay_cidr)"
SPEC_CEPH_NETWORK_CIDR="$(spec_val ceph_network_cidr)"
[[ -z "${SPEC_NETWORK_MODE}" ]] && SPEC_NETWORK_MODE="standard-2nic"

LXD_PREFIX="${WORKSPACE//_/-}"
if [[ -z "${SPEC_SSH_PUBLIC_KEY}" ]]; then
    SPEC_SSH_PUBLIC_KEY="$(lxc config get "${LXD_PREFIX}-node-1" user.user-data 2>/dev/null \
        | awk '/^[[:space:]]*-[[:space:]]+ssh-/ {sub(/^[[:space:]]*-[[:space:]]+/, ""); print; exit}' || true)"
fi
if [[ -z "${SPEC_SSH_PUBLIC_KEY}" ]]; then
    log_error "Could not recover the existing cluster SSH public key for '${WORKSPACE}'"
    exit 1
fi

if [[ "${SPEC_NODE_COUNT}" != "${EXPECTED_TARGET_NODES}" ]]; then
    log_error "Target node count (${EXPECTED_TARGET_NODES}) does not match saved deployment_spec (${SPEC_NODE_COUNT})"
    exit 1
fi

log_info "Reconciling workspace '${WORKSPACE}' in place (${SPEC_NODE_COUNT} nodes, ${SPEC_NETWORK_MODE})..."

# Ensure any stopped VMs in this workspace are started before OpenTofu/Ansible reconciliation.
for i in $(seq 1 "${SPEC_NODE_COUNT}"); do
    node_vm="${LXD_PREFIX}-node-${i}"
    if lxc --project default info "local:${node_vm}" >/dev/null 2>&1; then
        vm_status="$(lxc --project default list "local:^${node_vm}$" -c s -f csv 2>/dev/null || true)"
        if [[ "${vm_status}" != "RUNNING" ]]; then
            log_info "Starting stopped node ${node_vm}..."
            lxc --project default start "local:${node_vm}" </dev/null
        fi
    fi
done

pkg_cache_auto_prepare "${SPEC_LXD_NETWORK}" "${SPEC_LXD_POOL}"

export TF_VAR_lxd_network_name="${SPEC_LXD_NETWORK}"
export TF_VAR_lxd_storage_pool="${SPEC_LXD_POOL}"
export TF_VAR_ssh_public_key="${SPEC_SSH_PUBLIC_KEY}"

PLAN_FILE="$(mktemp)"
trap 'rm -f "${PLAN_FILE}"' EXIT
tofu plan -input=false -parallelism=1 -out="${PLAN_FILE}" \
    -var="user_prefix=${SPEC_USER_PREFIX}" \
    -var="resource_namespace=${SPEC_RESOURCE_NAMESPACE}" \
    -var="ubuntu_image=${SPEC_UBUNTU_IMAGE}" \
    -var="microcloud_node_count=${SPEC_NODE_COUNT}" \
    -var="microcloud_node_cpu=${SPEC_NODE_CPU}" \
    -var="microcloud_node_memory_mb=${SPEC_NODE_MEMORY_MB}" \
    -var="microcloud_root_disk_size_gib=${SPEC_ROOT_DISK_GIB}" \
    -var="microcloud_ceph_disk_size_gib=${SPEC_CEPH_DISK_GIB}" \
    -var="ceph_disks_per_node=${SPEC_CEPH_DISKS_PER_NODE}" \
    -var="local_disk_size_gib=${SPEC_LOCAL_DISK_GIB}" \
    -var="microcloud_network_mode=${SPEC_NETWORK_MODE}" \
    -var="microcloud_uplink_cidr=${SPEC_UPLINK_CIDR}" \
    -var="microcloud_ovn_underlay_cidr=${SPEC_OVN_UNDERLAY_CIDR}" \
    -var="microcloud_ceph_network_cidr=${SPEC_CEPH_NETWORK_CIDR}"
tofu apply -auto-approve -parallelism=1 "${PLAN_FILE}"

verify_microcloud_network_planes \
    "${WORKSPACE}" "${SPEC_NODE_COUNT}" 1 \
    "${SPEC_NETWORK_MODE}" "${SPEC_OVN_UNDERLAY_CIDR}" "${SPEC_CEPH_NETWORK_CIDR}"

ALL_VMS=()
for i in $(seq 1 "${SPEC_NODE_COUNT}"); do
    ALL_VMS+=("${LXD_PREFIX}-node-${i}")
done
pkg_cache_stage_to_vms "${ALL_VMS[@]}"

INVENTORY_FILE="${RUNTIME_DIR}/inventory_${WORKSPACE}.yaml"
if [[ ! -f "${INVENTORY_FILE}" ]]; then
    log_error "Ansible inventory not found: ${INVENTORY_FILE}"
    exit 1
fi

log_info "Running idempotent Ansible reconciliation (microcloud.yml)..."
ansible-playbook \
    -i "${INVENTORY_FILE}" \
    -e "lxd_channel=${LXD_CHANNEL}" \
    -e "microceph_channel=${MICROCEPH_CHANNEL}" \
    -e "microovn_channel=${MICROOVN_CHANNEL}" \
    -e "microcloud_channel=${MICROCLOUD_CHANNEL}" \
    "${PLAYBOOKS_DIR}/microcloud.yml"

"${SCRIPT_DIR}/verify_cluster_health.sh" --workspace="${WORKSPACE}"
log_success "Reconciled workspace '${WORKSPACE}' (${SPEC_NODE_COUNT} nodes)."
