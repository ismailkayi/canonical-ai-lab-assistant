#!/usr/bin/env bash
# release_version.sh — Single-source semantic version manager & CI validator
# Usage:
#   scripts/release_version.sh --show
#   scripts/release_version.sh --check [--tag=vX.Y.Z]
#   scripts/release_version.sh --set=X.Y.Z
#   scripts/release_version.sh --bump=major|minor|patch
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
VERSION_FILE="${REPO_ROOT}/VERSION"
SNAPCRAFT_FILE="${REPO_ROOT}/snap/snapcraft.yaml"
SEMVER_REGEX='^([0-9]+)\.([0-9]+)\.([0-9]+)(-[0-9A-Za-z.-]+)?$'

sync_snapcraft_version() {
    local ver="$1"
    if [[ -f "${SNAPCRAFT_FILE}" ]]; then
        python3 - "${SNAPCRAFT_FILE}" "${ver}" <<'PY'
import re, sys
from pathlib import Path
p = Path(sys.argv[1])
ver = sys.argv[2]
text = p.read_text(encoding="utf-8")
updated, count = re.subn(r"(?m)^version:\s*.*$", f"version: {ver}", text, count=1)
if count:
    p.write_text(updated, encoding="utf-8")
PY
    fi
}

read_current_version() {
    if [[ ! -r "${VERSION_FILE}" ]]; then
        echo "[ERROR] VERSION file not found at ${VERSION_FILE}" >&2
        exit 1
    fi
    tr -d '[:space:]' < "${VERSION_FILE}"
}

validate_semver() {
    local ver="$1"
    if [[ ! "${ver}" =~ ${SEMVER_REGEX} ]]; then
        echo "[ERROR] '${ver}' is not a valid SemVer string (expected X.Y.Z or X.Y.Z-prerelease)." >&2
        exit 1
    fi
}

check_consistency() {
    local expected_tag="${1:-}"
    local ver py_ver
    ver="$(read_current_version)"
    validate_semver "${ver}"

    local python_bin="python3"
    if [[ -x "${REPO_ROOT}/.venv/bin/python" ]]; then
        python_bin="${REPO_ROOT}/.venv/bin/python"
    fi

    py_ver="$(PYTHONPATH="${REPO_ROOT}/src${PYTHONPATH:+:${PYTHONPATH}}" "${python_bin}" -c 'import lab_ai_assistant; print(lab_ai_assistant.__version__)')"
    if [[ "${py_ver}" != "${ver}" ]]; then
        echo "[ERROR] Version mismatch: VERSION='${ver}' vs lab_ai_assistant.__version__='${py_ver}'" >&2
        exit 1
    fi

    if [[ -f "${SNAPCRAFT_FILE}" ]]; then
        local snap_ver
        snap_ver="$(awk -F': *' '$1=="version" {print $2; exit}' "${SNAPCRAFT_FILE}" | tr -d '[:space:]\"'"'"'')"
        if [[ "${snap_ver}" != "${ver}" ]]; then
            echo "[ERROR] Version mismatch: VERSION='${ver}' vs snap/snapcraft.yaml='${snap_ver}'" >&2
            exit 1
        fi
    fi

    if [[ -n "${expected_tag}" ]]; then
        local clean_tag="${expected_tag#refs/tags/}"
        clean_tag="${clean_tag#v}"
        if [[ "${clean_tag}" != "${ver}" ]]; then
            echo "[ERROR] Git tag '${expected_tag}' does not match VERSION '${ver}'" >&2
            exit 1
        fi
    fi

    echo "[OK] Version ${ver} is valid and consistent across VERSION and Python package."
}

bump_version() {
    local part="$1"
    local cur major minor patch
    cur="$(read_current_version)"
    validate_semver "${cur}"
    major="${BASH_REMATCH[1]}"
    minor="${BASH_REMATCH[2]}"
    patch="${BASH_REMATCH[3]}"

    case "${part}" in
        major) major=$((major + 1)); minor=0; patch=0 ;;
        minor) minor=$((minor + 1)); patch=0 ;;
        patch) patch=$((patch + 1)) ;;
        *) echo "[ERROR] --bump must be major, minor, or patch (got '${part}')" >&2; exit 1 ;;
    esac

    local next="${major}.${minor}.${patch}"
    printf '%s\n' "${next}" > "${VERSION_FILE}"
    sync_snapcraft_version "${next}"
    echo "[SUCCESS] Bumped version: ${cur} -> ${next}"
}

ACTION="show"
TARGET_VAL=""

for arg in "$@"; do
    case "${arg}" in
        --show)       ACTION="show" ;;
        --check)      ACTION="check" ;;
        --tag=*)      TARGET_VAL="${arg#*=}" ;;
        --set=*)      ACTION="set"; TARGET_VAL="${arg#*=}" ;;
        --bump=*)     ACTION="bump"; TARGET_VAL="${arg#*=}" ;;
        -h | --help)
            echo "Usage: $0 [--show | --check [--tag=vX.Y.Z] | --set=X.Y.Z | --bump=major|minor|patch]"
            exit 0
            ;;
        *)
            echo "[ERROR] Unknown argument: ${arg}" >&2
            exit 1
            ;;
    esac
done

case "${ACTION}" in
    show)  read_current_version; echo "" ;;
    check) check_consistency "${TARGET_VAL}" ;;
    set)
        validate_semver "${TARGET_VAL}"
        printf '%s\n' "${TARGET_VAL}" > "${VERSION_FILE}"
        sync_snapcraft_version "${TARGET_VAL}"
        echo "[SUCCESS] Set version to ${TARGET_VAL}"
        ;;
    bump)  bump_version "${TARGET_VAL}" ;;
esac
