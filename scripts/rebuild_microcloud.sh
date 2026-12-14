#!/usr/bin/env bash
# rebuild_microcloud.sh — Cleanly destroy an existing MicroCloud workspace and
# redeploy it with a new topology (supports downscaling, resizing, or switching 2-NIC <-> 4-NIC).
#
# Usage:
#   rebuild_microcloud.sh --workspace=<name>
#                         --expected-state-lineage=<uuid>
#                         --expected-state-serial=<int>
#                         --expected-current-nodes=<n>
#                         --expected-target-nodes=<n>
#                         --nodes=<n> [--user-prefix=<prefix>]
#                         [--node-cpu=<n>] [--node-memory-mb=<mb>]
#                         [--root-disk-gib=<gib>] [--ceph-disk-gib=<gib>]
#                         [--ceph-disks-per-node=<n>] [--local-disk-gib=<gib>]
#                         [--storage-pool=<pool>] [--network-mode=...]
#                         [--uplink-cidr=...] [--ovn-underlay-cidr=...]
#                         [--ceph-network-cidr=...] [--resource-namespace=...]
#                         [--auto-approve]
set -euo pipefail

BLUE='\033[0;34m'
GREEN='\033[0;32m'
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
DEPLOY_ARGS=()

for arg in "$@"; do
    case "${arg}" in
        --workspace=*)              WORKSPACE="${arg#*=}" ;;
        --expected-state-lineage=*) EXPECTED_STATE_LINEAGE="${arg#*=}" ;;
        --expected-state-serial=*)  EXPECTED_STATE_SERIAL="${arg#*=}" ;;
        --expected-current-nodes=*) EXPECTED_CURRENT_NODES="${arg#*=}" ;;
        --expected-target-nodes=*)  EXPECTED_TARGET_NODES="${arg#*=}" ;;
        --auto-approve)             DEPLOY_ARGS+=("--auto-approve") ;;
        --scenario=*|--nodes=*|--sizing-tier=*|--node-cpu=*|--node-memory-mb=*|\
        --root-disk-gib=*|--ceph-disk-gib=*|--ceph-disks-per-node=*|--local-disk-gib=*|\
        --storage-pool=*|--network-mode=*|--uplink-cidr=*|--ovn-underlay-cidr=*|\
        --ceph-network-cidr=*|--resource-namespace=*|--user-prefix=*|--ssh-key=*)
            DEPLOY_ARGS+=("${arg}")
            ;;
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
    export LAB_AI_TERRAFORM_LOCK_FD=9
fi

log_info "[PHASE 1/2] Tearing down existing workspace '${WORKSPACE}' before rebuild..."
bash "${SCRIPT_DIR}/cleanup_microcloud.sh" \
    "--workspace=${WORKSPACE}" \
    "--expected-state-lineage=${EXPECTED_STATE_LINEAGE}" \
    "--expected-state-serial=${EXPECTED_STATE_SERIAL}" \
    "--expected-current-nodes=${EXPECTED_CURRENT_NODES}" \
    "--expected-target-nodes=0" \
    "--auto-approve"

log_info "[PHASE 2/2] Deploying rebuilt workspace '${WORKSPACE}'..."
bash "${SCRIPT_DIR}/deploy_microcloud.sh" "${DEPLOY_ARGS[@]}"

log_success "Rebuild complete — workspace: ${WORKSPACE}"
