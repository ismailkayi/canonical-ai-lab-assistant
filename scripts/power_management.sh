#!/usr/bin/env bash
# power_management.sh — Start or stop MicroCloud test/demo environments without destroying them
# Usage: power_management.sh --workspace=<ws|all> --action=<start|stop> [--auto-approve]
set -euo pipefail

WORKSPACE=""
ACTION=""

for arg in "$@"; do
    case "${arg}" in
        --workspace=*) WORKSPACE="${arg#*=}" ;;
        --action=*)    ACTION="${arg#*=}" ;;
        --auto-approve) : ;;
        *) echo "[ERROR] Unknown argument: ${arg}" >&2; exit 1 ;;
    esac
done

if [[ -z "${WORKSPACE}" || -z "${ACTION}" ]]; then
    echo "[ERROR] Usage: $0 --workspace=<workspace|all> --action=<start|stop>" >&2
    exit 1
fi
if [[ "${ACTION}" != "start" && "${ACTION}" != "stop" ]]; then
    echo "[ERROR] --action must be 'start' or 'stop' (got '${ACTION}')" >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname "${SCRIPT_DIR}")"
TF_DIR="${LAB_AI_TERRAFORM_DIR:-${REPO_ROOT}/terraform}"

for tool in tofu lxc; do
    command -v "${tool}" >/dev/null 2>&1 || { echo "[ERROR] ${tool} not found" >&2; exit 1; }
done

power_instance_action() {
    local act="$1" inst="$2" state="$3"
    if [[ "${act}" == "start" ]]; then
        if [[ "${state}" == "RUNNING" ]]; then
            echo "[INFO] ${inst} is already RUNNING."
            return 0
        fi
        echo "[INFO] Starting ${inst}..."
        lxc --project default start "local:${inst}" </dev/null
    else
        if [[ "${state}" == "STOPPED" ]]; then
            echo "[INFO] ${inst} is already STOPPED."
            return 0
        fi
        echo "[INFO] Stopping ${inst}..."
        lxc --project default stop --timeout 60 "local:${inst}" </dev/null 2>/dev/null \
            || lxc --project default stop --force "local:${inst}" </dev/null
    fi
}

apply_workspace_power() {
    local ws="$1"
    local prefix="${ws//_/-}-node-"
    local inst="" state="" count=0

    while IFS=, read -r inst state; do
        [[ -n "${inst}" ]] || continue
        [[ "${inst}" =~ ^${prefix}[0-9]+$ ]] || continue
        count=$((count + 1))
        power_instance_action "${ACTION}" "${inst}" "${state}"
    done < <(lxc --project default list "local:^${prefix}" -c ns -f csv 2>/dev/null || true)

    if (( count == 0 )); then
        echo "[WARN] No LXD nodes found for workspace '${ws}'."
        return 1
    fi
    echo "[SUCCESS] ${ws}: ${ACTION} completed across ${count} node(s)."
}

cd "${TF_DIR}"
tofu init -input=false >/dev/null 2>&1 || true

mapfile -t ALL_WORKSPACES < <(
    tofu workspace list 2>/dev/null \
        | sed 's/*//g' \
        | awk '{$1=$1;print}' \
        | grep -v '^default$' \
        | grep -v '^$' \
        || true
)

if [[ "${WORKSPACE}" == "all" ]]; then
    if (( ${#ALL_WORKSPACES[@]} == 0 )); then
        echo "[INFO] No managed MicroCloud workspaces found."
        exit 0
    fi
    applied=0
    for ws in "${ALL_WORKSPACES[@]}"; do
        prefix="${ws//_/-}-node-"
        if lxc --project default list "local:^${prefix}" -c n -f csv 2>/dev/null | grep -Eq "^${prefix}[0-9]+$"; then
            apply_workspace_power "${ws}"
            applied=$((applied + 1))
        fi
    done
    if (( applied == 0 )); then
        echo "[INFO] No active MicroCloud environments with VMs found."
    fi
    exit 0
fi

if [[ "${WORKSPACE}" == "cluster-manager" ]]; then
    CM_VM="lab-cluster-manager"
    if ! lxc --project default info "local:${CM_VM}" >/dev/null 2>&1; then
        echo "[ERROR] Cluster Manager VM '${CM_VM}' is not installed." >&2
        exit 1
    fi
    cm_state="$(lxc --project default list "local:^${CM_VM}$" -c s -f csv 2>/dev/null | head -n 1 || true)"
    power_instance_action "${ACTION}" "${CM_VM}" "${cm_state}"
    echo "[SUCCESS] Cluster Manager (${CM_VM}): ${ACTION} completed."
    exit 0
fi

if ! printf '%s\n' "${ALL_WORKSPACES[@]}" | grep -Fxq "${WORKSPACE}"; then
    echo "[ERROR] Workspace '${WORKSPACE}' not found." >&2
    exit 1
fi

apply_workspace_power "${WORKSPACE}"
