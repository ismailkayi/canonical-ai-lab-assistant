#!/usr/bin/env bash
# Common version-loader helper sourced by Canonical AI Lab Assistant scripts.

load_lab_versions() {
    local file="${LAB_AI_VERSIONS_FILE:-${1:-}}"
    local line="" key="" value="" override="" lineno=0
    local line_pattern='^([A-Z][A-Z0-9_]*)=([A-Za-z0-9._/:@,+~-]+)$'
    local value_pattern='^[A-Za-z0-9._/:@,+~-]+$'

    if [[ -z "${file}" ]]; then
        local helper_dir
        helper_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
        file="${helper_dir}/../versions.env"
    fi

    if [[ ! -r "${file}" ]]; then
        echo "[ERROR] Cannot read product versions file: ${file}" >&2
        return 1
    fi

    while IFS= read -r line || [[ -n "${line}" ]]; do
        lineno=$((lineno + 1))
        [[ "${line}" =~ ^[[:space:]]*(#.*)?$ ]] && continue
        if [[ ! "${line}" =~ ${line_pattern} ]]; then
            echo "[ERROR] ${file}:${lineno}: expected KEY=value (uppercase key; no spaces or quotes)." >&2
            return 1
        fi
        key="${BASH_REMATCH[1]}"
        value="${BASH_REMATCH[2]}"
        override="$(printenv "${key}" || true)"
        if [[ -n "${override}" ]]; then
            if [[ ! "${override}" =~ ${value_pattern} ]]; then
                echo "[ERROR] Exported ${key} has an unsupported value." >&2
                return 1
            fi
            value="${override}"
        fi
        export "${key}=${value}"
    done < "${file}"
}

version_env_args() {
    local -n _out_ref="$1"
    local prefix="${2:-}"
    local key="" val=""
    _out_ref=()
    while IFS='=' read -r key val; do
        [[ "${key}" == "${prefix}"* ]] || continue
        _out_ref+=(--env "${key}=${val}")
    done < <(env)
}
