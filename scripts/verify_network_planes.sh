#!/usr/bin/env bash
# verify_network_planes.sh — Pre-Ansible MicroCloud VM network plane validator
# Sourced by deploy_microcloud.sh, add_cluster_node.sh, and reconcile_microcloud.sh
# or executed directly:
#   verify_network_planes.sh --workspace=<name> --nodes=<n> [--start-node=<n>]
#                            [--network-mode=standard-2nic|fully-segregated-4nic]
#                            [--ovn-underlay-cidr=<cidr>] [--ceph-network-cidr=<cidr>]
set -euo pipefail

netplane_log_info()    { echo "[INFO] $1"; }
netplane_log_error()   { echo "[ERROR] $1" >&2; }
netplane_log_success() { echo "[SUCCESS] $1"; }

netplane_cidr_host_address() {
    local cidr="$1"
    local offset="$2"
    python3 - "${cidr}" "${offset}" <<'PY'
import ipaddress, sys
print(ipaddress.ip_network(sys.argv[1], strict=True)[int(sys.argv[2])])
PY
}

netplane_guest_iface_for_device() {
    local node="$1"
    local dev="$2"
    local mac=""
    mac="$(lxc --project default config get "local:${node}" "volatile.${dev}.hwaddr" 2>/dev/null | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]' || true)"
    if [[ -z "${mac}" ]]; then
        mac="$(lxc --project default config device get "local:${node}" "${dev}" hwaddr 2>/dev/null | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]' || true)"
    fi
    [[ -n "${mac}" ]] || return 1
    lxc --project default exec "local:${node}" -- python3 -c '
import os, sys
target = sys.argv[1].lower()
for iface in sorted(os.listdir("/sys/class/net")):
    if iface == "lo":
        continue
    if not os.path.exists(f"/sys/class/net/{iface}/device"):
        continue
    try:
        with open(f"/sys/class/net/{iface}/address", encoding="utf-8") as fh:
            addr = fh.read().strip().lower()
    except OSError:
        continue
    if addr == target:
        print(iface)
        sys.exit(0)
sys.exit(1)
' "${mac}" </dev/null 2>/dev/null | tr -d '[:space:]'
}

netplane_node_already_clustered() {
    local node="$1"
    lxc --project default exec "local:${node}" -- lxc cluster list --format json </dev/null 2>/dev/null \
        | python3 -c '
import json, sys
target = sys.argv[1]
try:
    rows = json.load(sys.stdin)
    sys.exit(0 if any(isinstance(r, dict) and r.get("server_name") == target for r in rows) else 1)
except Exception:
    sys.exit(1)
' "${node}" 2>/dev/null
}

verify_microcloud_network_planes() {
    local ws_name="$1"
    local node_count="$2"
    local start_node="${3:-1}"
    local network_mode="${4:-standard-2nic}"
    local ovn_underlay_cidr="${5:-}"
    local ceph_network_cidr="${6:-}"
    local lxd_prefix="${ws_name//_/-}"
    local i=0 j=0 node="" mgmt_iface="" uplink_iface="" uplink_state="" default_route=""
    local plane="" cidr="" expected_ip="" actual_ip="" peer_ip="" route=""

    (( start_node < 1 )) && start_node=1

    netplane_log_info "Validating pre-Ansible network planes for ${ws_name} (mode=${network_mode}, nodes=${start_node}..${node_count})..."
    if (( start_node > node_count )); then
        netplane_log_info "Node count is unchanged (${node_count}); skipping raw pre-OVN interface checks."
        return 0
    fi

    for ((i = start_node; i <= node_count; i++)); do
        node="${lxd_prefix}-node-${i}"
        netplane_log_info "Waiting for cloud-init network configuration on ${node}..."
        if ! lxc --project default exec "local:${node}" -- cloud-init status --wait </dev/null >/dev/null; then
            netplane_log_error "cloud-init did not complete cleanly on ${node}."
            return 1
        fi

        # During reconcile, an already-clustered node may already have OVS bridges enslaved to its uplink NIC.
        if netplane_node_already_clustered "${node}"; then
            netplane_log_info "${node} is already an active MicroCloud member; skipping raw pre-OVN uplink checks."
            continue
        fi

        mgmt_iface="$(netplane_guest_iface_for_device "${node}" "eth0" || true)"
        uplink_iface="$(netplane_guest_iface_for_device "${node}" "eth1" || true)"
        if [[ -z "${mgmt_iface}" || -z "${uplink_iface}" ]]; then
            netplane_log_error "Could not map management (eth0) and OVN uplink (eth1) NICs by MAC on ${node}."
            return 1
        fi

        for iface in "${mgmt_iface}" "${uplink_iface}"; do
            if ! lxc --project default exec "local:${node}" -- ip link show dev "${iface}" </dev/null >/dev/null 2>&1; then
                netplane_log_error "Expected interface ${iface} is missing on ${node}."
                return 1
            fi
        done

        if [[ "${network_mode}" == "fully-segregated-4nic" ]]; then
            for iface in ovn-underlay ceph-general; do
                if ! lxc --project default exec "local:${node}" -- ip link show dev "${iface}" </dev/null >/dev/null 2>&1; then
                    netplane_log_error "Expected segregated interface ${iface} is missing on ${node}."
                    return 1
                fi
            done
        fi

        uplink_state="$(lxc --project default exec "local:${node}" -- ip -br link show dev "${uplink_iface}" </dev/null 2>/dev/null | awk '{print $2}')"
        if [[ "${uplink_state}" != "UP" ]]; then
            lxc --project default exec "local:${node}" -- ip link set dev "${uplink_iface}" up </dev/null >/dev/null 2>&1 || true
            uplink_state="$(lxc --project default exec "local:${node}" -- ip -br link show dev "${uplink_iface}" </dev/null 2>/dev/null | awk '{print $2}')"
        fi
        if [[ "${uplink_state}" != "UP" && "${uplink_state}" != "UNKNOWN" ]]; then
            netplane_log_error "OVN uplink ${uplink_iface} is '${uplink_state:-unavailable}' on ${node} (expected UP)."
            return 1
        fi

        if lxc --project default exec "local:${node}" -- ip -o addr show dev "${uplink_iface}" </dev/null 2>/dev/null | grep -Eq 'inet6? '; then
            netplane_log_error "OVN uplink ${uplink_iface} unexpectedly has an IP address on ${node}."
            return 1
        fi

        default_route="$(lxc --project default exec "local:${node}" -- ip -4 route show default </dev/null 2>/dev/null || true)"
        if [[ "${default_route}" != *" dev ${mgmt_iface}"* ]]; then
            netplane_log_error "Default IPv4 route on ${node} is not carried by management NIC ${mgmt_iface}."
            return 1
        fi

        [[ "${network_mode}" == "fully-segregated-4nic" ]] || continue

        for plane in ovn-underlay ceph-general; do
            if [[ "${plane}" == "ovn-underlay" ]]; then
                cidr="${ovn_underlay_cidr}"
            else
                cidr="${ceph_network_cidr}"
            fi
            expected_ip="$(netplane_cidr_host_address "${cidr}" $((i + 9)))"
            actual_ip="$(
                lxc --project default exec "local:${node}" -- ip -4 -o addr show dev "${plane}" scope global </dev/null 2>/dev/null \
                    | awk '{split($4, a, "/"); print a[1]; exit}'
            )"
            if [[ "${actual_ip}" != "${expected_ip}" ]]; then
                netplane_log_error "${node} ${plane} has '${actual_ip:-no IPv4}'; expected '${expected_ip}'."
                return 1
            fi
        done
    done

    if [[ "${network_mode}" == "standard-2nic" ]]; then
        netplane_log_success "Pre-Ansible check passed: IP-free OVN uplinks UP and management default routes verified."
        return 0
    fi

    for ((i = 1; i <= node_count; i++)); do
        node="${lxd_prefix}-node-${i}"
        j=$(( (i % node_count) + 1 ))
        (( i == j )) && continue
        for plane in ovn-underlay ceph-general; do
            if [[ "${plane}" == "ovn-underlay" ]]; then
                cidr="${ovn_underlay_cidr}"
            else
                cidr="${ceph_network_cidr}"
            fi
            expected_ip="$(netplane_cidr_host_address "${cidr}" $((i + 9)))"
            peer_ip="$(netplane_cidr_host_address "${cidr}" $((j + 9)))"
            route="$(lxc --project default exec "local:${node}" -- ip -4 route get "${peer_ip}" </dev/null 2>/dev/null || true)"
            if [[ "${route}" != *" dev ${plane}"* || "${route}" != *" src ${expected_ip}"* ]]; then
                netplane_log_error "${node} has no ${plane} route to ${peer_ip} with source ${expected_ip}."
                return 1
            fi
            if ! lxc --project default exec "local:${node}" -- ping -I "${plane}" -c 1 -W 2 "${peer_ip}" </dev/null >/dev/null 2>&1; then
                netplane_log_error "${node} cannot reach peer ${peer_ip} over ${plane}."
                return 1
            fi
        done
    done

    netplane_log_success "Pre-Ansible check passed: 4-NIC static plane addressing and ring connectivity verified."
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    NP_WS=""
    NP_NODES=3
    NP_START=1
    NP_MODE="standard-2nic"
    NP_OVN=""
    NP_CEPH=""
    for arg in "$@"; do
        case "${arg}" in
            --workspace=*)         NP_WS="${arg#*=}" ;;
            --nodes=*)             NP_NODES="${arg#*=}" ;;
            --start-node=*)        NP_START="${arg#*=}" ;;
            --network-mode=*)      NP_MODE="${arg#*=}" ;;
            --ovn-underlay-cidr=*) NP_OVN="${arg#*=}" ;;
            --ceph-network-cidr=*) NP_CEPH="${arg#*=}" ;;
            *) netplane_log_error "Unknown argument: ${arg}"; exit 1 ;;
        esac
    done
    [[ -n "${NP_WS}" ]] || { netplane_log_error "--workspace is required"; exit 1; }
    verify_microcloud_network_planes "${NP_WS}" "${NP_NODES}" "${NP_START}" "${NP_MODE}" "${NP_OVN}" "${NP_CEPH}"
fi
