#!/usr/bin/env bash
# pkg_cache.sh — Safe host-side APT, Snap, and LXD base-image cache helper
# Sourced by deploy_microcloud.sh / add_cluster_node.sh / dr_demo.sh or run directly:
#   pkg_cache.sh --action=warm|status|disable|purge
set -euo pipefail

PKG_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PKG_REPO_ROOT="$(cd "${PKG_SCRIPT_DIR}/.." && pwd)"
# shellcheck source=versions_lib.sh
source "${PKG_SCRIPT_DIR}/versions_lib.sh"

PKG_CACHE_CONTAINER="lab-pkg-cache"
PKG_CACHE_PORT=3142
PKG_CACHE_STATE_DIR="${SNAP_USER_COMMON:-${XDG_STATE_HOME:-$HOME/.local/state}/canonical-ai-lab-assistant}/pkg-cache"
PKG_CACHE_SETTINGS="${PKG_CACHE_STATE_DIR}/settings.env"
PKG_CACHE_SNAP_DIR="${SNAP_USER_COMMON:-${XDG_CACHE_HOME:-$HOME/.cache}/canonical-ai-lab-assistant}/snaps"

pkg_log_info()    { echo "[INFO] $1"; }
pkg_log_warn()    { echo "[WARN] $1"; }
pkg_log_success() { echo "[SUCCESS] $1"; }

pkg_cache_lxc() { lxc --project default "$@" </dev/null; }

pkg_cache_installed() {
    [[ -f "${PKG_CACHE_SETTINGS}" ]]
}

pkg_cache_saved_ip() {
    [[ -f "${PKG_CACHE_SETTINGS}" ]] || return 1
    (
        # shellcheck source=/dev/null
        source "${PKG_CACHE_SETTINGS}"
        [[ -n "${CACHE_IP:-}" ]] && printf '%s\n' "${CACHE_IP}"
    )
}

pkg_cache_owned() {
    local owner=""
    owner="$(pkg_cache_lxc config get "local:${PKG_CACHE_CONTAINER}" user.canonical-ai-lab-assistant.component 2>/dev/null || true)"
    if [[ -z "${owner}" ]]; then
        owner="$(pkg_cache_lxc config get "local:${PKG_CACHE_CONTAINER}" user.lab-automation.component 2>/dev/null || true)"
    fi
    if [[ "${owner}" != "pkg-cache" ]]; then
        pkg_log_warn "${PKG_CACHE_CONTAINER} exists in LXD but is not owned by pkg-cache; skipping."
        return 1
    fi
}

pkg_cache_detect_lxd_defaults() {
    local net="" pool="" cand="" ntype="" ip4=""
    while IFS= read -r cand; do
        [[ -z "${cand}" ]] && continue
        ntype="$(pkg_cache_lxc network show "${cand}" 2>/dev/null | awk -F': ' '$1=="type" {print $2; exit}')"
        [[ "${ntype}" != "bridge" ]] && continue
        ip4="$(pkg_cache_lxc network get "${cand}" ipv4.address 2>/dev/null || true)"
        if [[ "${cand}" == "lxdbr0" && -n "${ip4}" && "${ip4}" != "none" ]]; then
            net="${cand}"; break
        fi
        if [[ -z "${net}" && -n "${ip4}" && "${ip4}" != "none" ]]; then
            net="${cand}"
        fi
    done < <(pkg_cache_lxc network list --format csv 2>/dev/null | awk -F',' 'NF>0 {print $1}')

    if pkg_cache_lxc storage show default >/dev/null 2>&1; then
        pool="default"
    else
        pool="$(pkg_cache_lxc storage list --format csv 2>/dev/null | awk -F',' 'NR==1 {print $1}')"
    fi
    printf '%s|%s\n' "${net}" "${pool}"
}

pkg_cache_container_ip() {
    pkg_cache_lxc list "local:^${PKG_CACHE_CONTAINER}$" --format json | python3 -c '
import json, sys
for inst in json.load(sys.stdin):
    if inst.get("name") != sys.argv[1]:
        continue
    for nic, data in ((inst.get("state") or {}).get("network") or {}).items():
        if nic == "lo":
            continue
        for addr in data.get("addresses", []):
            if addr.get("family") == "inet" and addr.get("scope") == "global":
                print(addr["address"])
                sys.exit(0)
sys.exit(1)
' "${PKG_CACHE_CONTAINER}"
}

pkg_cache_warm_images() {
    local vm_img="${UBUNTU_IMAGE:?}" ct_img="${PKG_CACHE_IMAGE:?}"
    if pkg_cache_lxc image list "local:" --format csv -c t,d 2>/dev/null | grep -qi "VIRTUAL-MACHINE.*${vm_img#ubuntu:}"; then
        pkg_log_info "LXD VM base image (${vm_img}) is already cached locally."
    else
        pkg_log_info "Warming LXD VM base image (${vm_img})..."
        pkg_cache_lxc image copy "${vm_img}" local: --vm --auto-update || pkg_log_warn "Could not pre-cache VM image ${vm_img}; LXD will pull on demand."
    fi
    if pkg_cache_lxc image list "local:" --format csv -c t,d 2>/dev/null | grep -qi "CONTAINER.*${ct_img#ubuntu:}"; then
        pkg_log_info "LXD container base image (${ct_img}) is already cached locally."
    else
        pkg_log_info "Warming LXD container base image (${ct_img})..."
        pkg_cache_lxc image copy "${ct_img}" local: --auto-update || pkg_log_warn "Could not pre-cache container image ${ct_img}; LXD will pull on demand."
    fi
}

pkg_cache_enable_apt() {
    local net="${1:-}" pool="${2:-}" ip="" status="" _ http_code=""
    if [[ -z "${net}" || -z "${pool}" ]]; then
        IFS='|' read -r net pool < <(pkg_cache_detect_lxd_defaults)
    fi
    [[ -n "${net}" && -n "${pool}" ]] || { pkg_log_warn "Could not detect LXD network/pool for APT cache."; return 1; }

    mkdir -p "${PKG_CACHE_STATE_DIR}" || return 1
    chmod 700 "${PKG_CACHE_STATE_DIR}" || return 1

    if pkg_cache_lxc info "local:${PKG_CACHE_CONTAINER}" >/dev/null 2>&1; then
        pkg_cache_owned || return 1
        status="$(pkg_cache_lxc list "local:^${PKG_CACHE_CONTAINER}$" -c s -f csv 2>/dev/null || true)"
        if [[ "${status}" != "RUNNING" ]]; then
            pkg_log_info "Starting existing ${PKG_CACHE_CONTAINER} container..."
            pkg_cache_lxc start "local:${PKG_CACHE_CONTAINER}" || return 1
        fi
    else
        pkg_log_info "Creating APT cache container ${PKG_CACHE_CONTAINER} (${PKG_CACHE_IMAGE:?})..."
        pkg_cache_lxc launch "${PKG_CACHE_IMAGE}" "local:${PKG_CACHE_CONTAINER}" \
            --network "${net}" --storage "${pool}" \
            -c limits.cpu=2 -c limits.memory=1GiB -d root,size=25GiB \
            -c user.canonical-ai-lab-assistant.component=pkg-cache || return 1
    fi

    for _ in {1..45}; do
        pkg_cache_lxc exec "local:${PKG_CACHE_CONTAINER}" -- true >/dev/null 2>&1 && break
        sleep 2
    done

    for _ in {1..45}; do
        if ip="$(pkg_cache_container_ip 2>/dev/null)" && [[ -n "${ip}" ]]; then
            break
        fi
        sleep 2
    done
    [[ -n "${ip}" ]] || { pkg_log_warn "Could not obtain IPv4 address for ${PKG_CACHE_CONTAINER}."; return 1; }

    pkg_cache_lxc config device set "local:${PKG_CACHE_CONTAINER}" eth0 ipv4.address="${ip}" >/dev/null 2>&1 || true

    pkg_cache_lxc exec "local:${PKG_CACHE_CONTAINER}" -- bash -c '
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
if ! dpkg -s apt-cacher-ng >/dev/null 2>&1; then
    apt-get -q -o DPkg::Lock::Timeout=300 update
    apt-get -y -q -o DPkg::Lock::Timeout=300 install apt-cacher-ng ca-certificates
fi
install -d -m 0755 /etc/apt-cacher-ng
cat > /etc/apt-cacher-ng/zz_ai_lab_assistant.conf <<EOF
BindAddress: 0.0.0.0
Port: 3142
PassThroughPattern: .*
Remap-ubuntu: file:ubuntu_mirrors /ubuntu
EOF
systemctl enable --now apt-cacher-ng
systemctl restart apt-cacher-ng
' >/dev/null 2>&1 || { pkg_log_warn "Failed to configure apt-cacher-ng in ${PKG_CACHE_CONTAINER}."; return 1; }

    for _ in {1..30}; do
        http_code="$(curl -sS --noproxy "${ip}" --connect-timeout 3 --max-time 5 \
            -o /dev/null -w '%{http_code}' "http://${ip}:${PKG_CACHE_PORT}/acng-report.html" 2>/dev/null || true)"
        [[ "${http_code}" == "200" ]] && break
        sleep 2
    done
    [[ "${http_code}" == "200" ]] || { pkg_log_warn "apt-cacher-ng did not become ready (HTTP ${http_code:-000})."; return 1; }

    (
        umask 077
        printf 'CACHE_IP=%q\nCACHE_PORT=%q\n' "${ip}" "${PKG_CACHE_PORT}" > "${PKG_CACHE_SETTINGS}"
    )
    pkg_log_success "APT cache ready at http://${ip}:${PKG_CACHE_PORT} (0.3s fallback to DIRECT)."
}

pkg_cache_configure_guest() {
    local inst="$1" cache_ip="${2:-}"
    if [[ -z "${cache_ip}" ]]; then
        cache_ip="$(pkg_cache_saved_ip 2>/dev/null || true)"
    fi
    [[ "${cache_ip}" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || return 0

    lxc exec "local:${inst}" -- bash -s "${cache_ip}" "${PKG_CACHE_PORT}" <<'GUEST_EOF' >/dev/null 2>&1 || true
set -euo pipefail
cache_ip="$1"
cache_port="$2"
cat > /usr/local/bin/lab-apt-proxy-detect <<EOF
#!/bin/bash
if timeout 0.3 bash -c "</dev/tcp/${cache_ip}/${cache_port}" 2>/dev/null; then
    echo "http://${cache_ip}:${cache_port}"
else
    echo "DIRECT"
fi
EOF
chmod 0755 /usr/local/bin/lab-apt-proxy-detect
cat > /etc/apt/apt.conf.d/01lab-cache <<'EOF'
Acquire::http::Proxy-Auto-Detect "/usr/local/bin/lab-apt-proxy-detect";
Acquire::https::Proxy "DIRECT";
EOF
chmod 0644 /etc/apt/apt.conf.d/01lab-cache
GUEST_EOF
}

pkg_cache_download_one_snap() {
    local name="$1" channel="$2" slug="" dir=""
    slug="${name}_${channel//[^A-Za-z0-9._-]/_}"
    dir="${PKG_CACHE_SNAP_DIR}/${slug}"
    mkdir -p "${dir}" || return 1
    if compgen -G "${dir}/${name}_*.snap" >/dev/null && compgen -G "${dir}/${name}_*.assert" >/dev/null; then
        pkg_log_info "Snap cache hit: ${name} (${channel})."
        return 0
    fi
    pkg_log_info "Downloading snap ${name} (${channel}) into host cache..."
    (
        cd "${dir}" &&
        rm -f -- "${name}_"*.snap "${name}_"*.assert &&
        snap download "${name}" --channel="${channel}" --basename="${name}_cached"
    ) || {
        pkg_log_warn "Could not pre-download ${name} (${channel}); Ansible will install from Snap Store."
        return 1
    }
    printf '%s\n' "${channel}" > "${dir}/channel.txt"
}

pkg_cache_warm_microcloud_snaps() {
    command -v snap >/dev/null 2>&1 || return 0
    mkdir -p "${PKG_CACHE_SNAP_DIR}" || return 0
    pkg_cache_download_one_snap "snapd" "${PKG_CACHE_SNAPD_CHANNEL:?}" || true
    pkg_cache_download_one_snap "core24" "${PKG_CACHE_CORE24_CHANNEL:?}" || true
    pkg_cache_download_one_snap "core26" "${PKG_CACHE_CORE26_CHANNEL:?}" || true
    pkg_cache_download_one_snap "lxd" "${LXD_CHANNEL:?}" || true
    pkg_cache_download_one_snap "microceph" "${MICROCEPH_CHANNEL:?}" || true
    pkg_cache_download_one_snap "microovn" "${MICROOVN_CHANNEL:?}" || true
    pkg_cache_download_one_snap "microcloud" "${MICROCLOUD_CHANNEL:?}" || true
}

pkg_cache_install_snap_on_vm() {
    local vm="$1" name="$2" channel="$3"
    local slug="${name}_${channel//[^A-Za-z0-9._-]/_}"
    local dir="${PKG_CACHE_SNAP_DIR}/${slug}"
    local snap_file="" assert_file="" _try=0

    snap_file="$(compgen -G "${dir}/${name}_*.snap" | head -n 1 || true)"
    assert_file="$(compgen -G "${dir}/${name}_*.assert" | head -n 1 || true)"
    [[ -f "${snap_file}" && -f "${assert_file}" ]] || return 0

    for _try in {1..15}; do
        lxc exec "local:${vm}" -- true </dev/null >/dev/null 2>&1 && break
        sleep 2
    done

    if lxc exec "local:${vm}" -- snap list "${name}" </dev/null >/dev/null 2>&1; then
        return 0
    fi

    pkg_log_info "Staging cached snap ${name} (${channel}) onto ${vm}..."
    lxc exec "local:${vm}" -- install -d -m 0700 /var/cache/lab-snaps </dev/null >/dev/null 2>&1 || return 0
    if lxc file push "${assert_file}" "local:${vm}/var/cache/lab-snaps/${name}.assert" </dev/null >/dev/null 2>&1 &&
       lxc file push "${snap_file}" "local:${vm}/var/cache/lab-snaps/${name}.snap" </dev/null >/dev/null 2>&1; then
        lxc exec "local:${vm}" -- bash -c "
set -euo pipefail
snap wait system seed.loaded
snap ack /var/cache/lab-snaps/${name}.assert
snap install /var/cache/lab-snaps/${name}.snap --cohort=+
snap switch --channel='${channel}' --cohort=+ '${name}' >/dev/null 2>&1 || true
rm -f /var/cache/lab-snaps/${name}.assert /var/cache/lab-snaps/${name}.snap
" </dev/null >/dev/null 2>&1 || pkg_log_warn "Cached install of ${name} on ${vm} skipped; Ansible will pull from Snap Store."
    fi
    lxc exec "local:${vm}" -- rm -rf /var/cache/lab-snaps </dev/null >/dev/null 2>&1 || true
}

pkg_cache_stage_to_vms() {
    local cache_ip="" vm=""
    cache_ip="$(pkg_cache_saved_ip 2>/dev/null || true)"
    for vm in "$@"; do
        [[ -n "${vm}" ]] || continue
        [[ -n "${cache_ip}" ]] && pkg_cache_configure_guest "${vm}" "${cache_ip}"
        if [[ -d "${PKG_CACHE_SNAP_DIR}" ]] && compgen -G "${PKG_CACHE_SNAP_DIR}/*/*.snap" >/dev/null; then
            pkg_cache_install_snap_on_vm "${vm}" "snapd" "${PKG_CACHE_SNAPD_CHANNEL:?}"
            pkg_cache_install_snap_on_vm "${vm}" "core24" "${PKG_CACHE_CORE24_CHANNEL:?}"
            pkg_cache_install_snap_on_vm "${vm}" "core26" "${PKG_CACHE_CORE26_CHANNEL:?}"
            pkg_cache_install_snap_on_vm "${vm}" "lxd" "${LXD_CHANNEL:?}"
            pkg_cache_install_snap_on_vm "${vm}" "microceph" "${MICROCEPH_CHANNEL:?}"
            pkg_cache_install_snap_on_vm "${vm}" "microovn" "${MICROOVN_CHANNEL:?}"
            pkg_cache_install_snap_on_vm "${vm}" "microcloud" "${MICROCLOUD_CHANNEL:?}"
        fi
    done
}

pkg_cache_auto_prepare() {
    local net="${1:-}" pool="${2:-}"
    [[ "${PKG_CACHE_AUTO_DISABLE:-0}" != "1" ]] || return 0
    pkg_cache_lxc info local: >/dev/null 2>&1 || return 0
    pkg_cache_warm_images || true
    if [[ "${PKG_CACHE_AUTO_APT:-0}" == "1" ]] || pkg_cache_installed; then
        pkg_cache_enable_apt "${net}" "${pool}" || true
    fi
    if [[ "${PKG_CACHE_AUTO_SNAPS:-0}" == "1" ]]; then
        pkg_cache_warm_microcloud_snaps || true
    fi
}

pkg_cache_status() {
    local ip="" ct_state="not created" snap_count=0
    if pkg_cache_installed; then
        ip="$(pkg_cache_saved_ip 2>/dev/null || echo 'unknown')"
        ct_state="$(pkg_cache_lxc list "local:^${PKG_CACHE_CONTAINER}$" -c s -f csv 2>/dev/null || echo 'missing')"
    fi
    if [[ -d "${PKG_CACHE_SNAP_DIR}" ]]; then
        snap_count="$(find "${PKG_CACHE_SNAP_DIR}" -name '*.snap' 2>/dev/null | wc -l | tr -d ' ')"
    fi
    echo "Host Download Cache Status"
    printf '  %-24s %s\n' "APT cache container" "${PKG_CACHE_CONTAINER} (${ct_state:-not created}${ip:+, http://${ip}:${PKG_CACHE_PORT}})"
    printf '  %-24s %s\n' "Cached MicroCloud snaps" "${snap_count} snap blob(s) in ${PKG_CACHE_SNAP_DIR}"
}

pkg_cache_disable() {
    if pkg_cache_lxc info "local:${PKG_CACHE_CONTAINER}" >/dev/null 2>&1; then
        pkg_cache_owned || return 1
        pkg_cache_lxc delete --force "local:${PKG_CACHE_CONTAINER}"
    fi
    rm -f -- "${PKG_CACHE_SETTINGS}"
    pkg_log_success "APT cache container removed (guest VMs fall back to DIRECT internet automatically)."
}

pkg_cache_purge() {
    pkg_cache_disable || return 1
    if [[ -d "${PKG_CACHE_SNAP_DIR}" ]]; then
        rm -rf -- "${PKG_CACHE_SNAP_DIR}"
    fi
    if [[ -d "${PKG_CACHE_STATE_DIR}" ]]; then
        rm -rf -- "${PKG_CACHE_STATE_DIR}"
    fi
    pkg_log_success "Purged APT cache container and all cached MicroCloud snap blobs."
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    load_lab_versions "${PKG_REPO_ROOT}/versions.env"
    ACTION="status"
    for arg in "$@"; do
        case "${arg}" in
            --action=*) ACTION="${arg#*=}" ;;
            --auto-approve) : ;;
            *) echo "[ERROR] Unknown argument: ${arg}" >&2; exit 1 ;;
        esac
    done
    case "${ACTION}" in
        warm)
            pkg_cache_warm_images
            pkg_cache_enable_apt
            pkg_cache_warm_microcloud_snaps
            pkg_cache_status
            ;;
        status)
            pkg_cache_status
            ;;
        disable)
            pkg_cache_disable
            ;;
        purge)
            pkg_cache_purge
            ;;
        *)
            echo "[ERROR] Unsupported cache action: ${ACTION}" >&2
            exit 1
            ;;
    esac
fi
