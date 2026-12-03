#!/usr/bin/env bash
# Inference Snap Diagnostic Tool — inspects snap installation, service status,
# OpenAI-compatible entrypoint discovery, model availability, and Python client health.

set -u

INFERENCE_HOST_IS_SET=false
INFERENCE_MODEL_IS_SET=false
INFERENCE_ENGINE_IS_SET=false
if [[ -n "${INFERENCE_HOST+x}" ]]; then
    INFERENCE_HOST_IS_SET=true
fi
if [[ -n "${INFERENCE_MODEL+x}" ]]; then
    INFERENCE_MODEL_IS_SET=true
fi
if [[ -n "${INFERENCE_ENGINE+x}" ]]; then
    INFERENCE_ENGINE_IS_SET=true
fi

INFERENCE_ENGINE="${INFERENCE_ENGINE:-qwen3-5}"
INFERENCE_MODEL="${INFERENCE_MODEL:-auto}"
COLORS_ENABLED=true

default_port_for_engine() {
    case "$1" in
        deepseek-r1) echo 8324 ;;
        qwen-vl) echo 8326 ;;
        gemma3) echo 8328 ;;
        nemotron-3-nano) echo 8330 ;;
        nemotron-3-super) echo 8332 ;;
        nemotron-3-nano-omni) echo 8334 ;;
        gemma4) echo 8336 ;;
        qwen3) echo 8338 ;;
        qwen3-coder) echo 8340 ;;
        qwen3-6) echo 8342 ;;
        smollm2) echo 8344 ;;
        nemotron-3-5-lightning) echo 8346 ;;
        qwen3-5) echo 8352 ;;
        glm-4-7-flash) echo 8354 ;;
        qwen3-8) echo 8356 ;;
        phi4) echo 8360 ;;
        mimo-v2-6) echo 8362 ;;
        *) echo 8352 ;;
    esac
}

if [[ "$INFERENCE_ENGINE_IS_SET" == "false" ]] && ! snap list "$INFERENCE_ENGINE" >/dev/null 2>&1; then
    for candidate_snap in qwen3-5 qwen3 gemma4 gemma3 qwen3-6 qwen3-8 glm-4-7-flash phi4; do
        if snap list "$candidate_snap" >/dev/null 2>&1; then
            INFERENCE_ENGINE="$candidate_snap"
            break
        fi
    done
fi

INFERENCE_HOST="${INFERENCE_HOST:-http://127.0.0.1:$(default_port_for_engine "$INFERENCE_ENGINE")}"

color_green() {
    if [[ "${COLORS_ENABLED}" == "true" ]]; then
        echo -e "\033[0;32m✓\033[0m $1"
    else
        echo "[OK] $1"
    fi
}

color_red() {
    if [[ "${COLORS_ENABLED}" == "true" ]]; then
        echo -e "\033[0;31m✗\033[0m $1"
    else
        echo "[FAIL] $1"
    fi
}

color_yellow() {
    if [[ "${COLORS_ENABLED}" == "true" ]]; then
        echo -e "\033[0;33m⚠\033[0m $1"
    else
        echo "[WARN] $1"
    fi
}

normalize_openai_base() {
    local raw="${1:-}"
    raw="${raw%/}"
    if [[ "$raw" =~ /v[0-9]+$ ]]; then
        echo "$raw"
    else
        echo "$raw/v1"
    fi
}

service_root_from_openai_base() {
    local base="${1:-}"
    base="${base%/}"
    base="${base%/v1}"
    base="${base%/v3}"
    echo "$base"
}

echo "============================================================"
echo "Canonical Inference Snap Diagnostic Tool"
echo "============================================================"
echo ""
echo "Selected INFERENCE_ENGINE : $INFERENCE_ENGINE"
echo "Configured INFERENCE_HOST : $INFERENCE_HOST"
echo "Configured INFERENCE_MODEL: $INFERENCE_MODEL"
echo ""

# Test 1: Is the snap installed?
echo "--- TEST 1: Snap Installation ---"
if snap list "$INFERENCE_ENGINE" >/dev/null 2>&1; then
    color_green "'$INFERENCE_ENGINE' snap is installed"
    snap list "$INFERENCE_ENGINE"
else
    color_red "'$INFERENCE_ENGINE' snap is not installed"
    echo "Remediation: bash scripts/install_inference_snap.sh --engine $INFERENCE_ENGINE"
    exit 1
fi
echo ""

# Runtime discovery from snap status (supports both entrypoints.openai.url and legacy endpoints.openai)
EFFECTIVE_INFERENCE_HOST="$INFERENCE_HOST"
EFFECTIVE_INFERENCE_MODEL="$INFERENCE_MODEL"
DISCOVERED_OPENAI_ENDPOINT=""
DISCOVERED_MODEL=""
DISCOVERY_SOURCE="configuration"

if command -v "$INFERENCE_ENGINE" >/dev/null 2>&1; then
    STATUS_JSON="$("$INFERENCE_ENGINE" status --format json 2>/dev/null || true)"
    if [[ -n "$STATUS_JSON" ]] && command -v python3 >/dev/null 2>&1; then
        DISCOVERY_OUTPUT="$(printf '%s' "$STATUS_JSON" | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    print("")
    print("")
    raise SystemExit(0)
ep = (data.get("entrypoints") or {}).get("openai")
url = ""
if isinstance(ep, dict):
    url = ep.get("url") or ""
elif isinstance(ep, str):
    url = ep
if not url:
    legacy = (data.get("endpoints") or {}).get("openai")
    if isinstance(legacy, dict):
        url = legacy.get("url") or ""
    elif isinstance(legacy, str):
        url = legacy
print(url)
print((data.get("model") or {}).get("name") or "")
' 2>/dev/null || true)"
        DISCOVERED_OPENAI_ENDPOINT="$(printf '%s\n' "$DISCOVERY_OUTPUT" | sed -n '1p')"
        DISCOVERED_MODEL="$(printf '%s\n' "$DISCOVERY_OUTPUT" | sed -n '2p')"
    fi
fi

if [[ -n "$DISCOVERED_OPENAI_ENDPOINT" && "$INFERENCE_HOST_IS_SET" == "false" ]]; then
    EFFECTIVE_INFERENCE_HOST="$DISCOVERED_OPENAI_ENDPOINT"
    DISCOVERY_SOURCE="snap-status"
fi
if [[ -n "$DISCOVERED_MODEL" && "$INFERENCE_MODEL_IS_SET" == "false" ]]; then
    EFFECTIVE_INFERENCE_MODEL="$DISCOVERED_MODEL"
fi

OPENAI_BASE="$(normalize_openai_base "$EFFECTIVE_INFERENCE_HOST")"
SERVICE_ROOT="$(service_root_from_openai_base "$OPENAI_BASE")"

echo "--- Runtime Discovery ---"
echo "Resolved API base    : $OPENAI_BASE"
echo "Resolved service root: $SERVICE_ROOT"
echo "Resolved model       : $EFFECTIVE_INFERENCE_MODEL"
echo "Discovery source     : $DISCOVERY_SOURCE"
echo ""

# Test 2: Snap services
echo "--- TEST 2: Snap Services ---"
if snap services "$INFERENCE_ENGINE" 2>/dev/null | grep -q "active"; then
    color_green "Snap services are active"
    snap services "$INFERENCE_ENGINE"
else
    color_red "Snap services are not active"
    echo "Remediation: sudo snap restart $INFERENCE_ENGINE"
fi
echo ""

# Test 3: Listening port
echo "--- TEST 3: Port Check ---"
PORT="$(echo "$SERVICE_ROOT" | grep -oP ':\K[0-9]+' || default_port_for_engine "$INFERENCE_ENGINE")"

if command -v ss &>/dev/null; then
    if ss -tulpn 2>/dev/null | grep -q ":$PORT"; then
        color_green "Port $PORT is listening"
        ss -tulpn 2>/dev/null | grep ":$PORT"
    else
        color_red "Port $PORT is not listening"
    fi
elif command -v netstat &>/dev/null; then
    if netstat -tulpn 2>/dev/null | grep -q ":$PORT"; then
        color_green "Port $PORT is listening"
        netstat -tulpn 2>/dev/null | grep ":$PORT"
    else
        color_red "Port $PORT is not listening"
    fi
else
    color_yellow "Neither ss nor netstat found; skipping port check"
fi
echo ""

# Test 4: Health endpoint
echo "--- TEST 4: Health Endpoint ---"
HEALTH_RESPONSE=""
HEALTH_URL=""
for candidate in \
    "$SERVICE_ROOT/health" \
    "$SERVICE_ROOT/v2/health/ready" \
    "$OPENAI_BASE/models"
do
    code="$(curl -s -o /dev/null -w "%{http_code}" "$candidate" 2>/dev/null || true)"
    if [[ "$code" == "200" ]]; then
        HEALTH_RESPONSE="$code"
        HEALTH_URL="$candidate"
        break
    fi
done

if [[ "$HEALTH_RESPONSE" == "200" ]]; then
    color_green "Health endpoint responded (HTTP 200)"
    echo "  Endpoint: $HEALTH_URL"
else
    color_red "Health endpoint did not respond (HTTP ${HEALTH_RESPONSE:-N/A})"
    echo "  Try: curl -v $SERVICE_ROOT/health"
fi
echo ""

# Test 5: Available models
echo "--- TEST 5: Available Models ---"
MODELS_URL="$OPENAI_BASE/models"
MODELS_RESPONSE="$(curl -s -o /dev/null -w "%{http_code}" "$MODELS_URL" 2>/dev/null || true)"
if [[ "$MODELS_RESPONSE" == "200" ]]; then
    color_green "Models endpoint responded"
    echo "  Endpoint: $MODELS_URL"
    MODELS="$(curl -s "$MODELS_URL" 2>/dev/null | jq -r '.data[]?.id, .models[]?.name, .models[]?.model' 2>/dev/null | sed '/^null$/d' | head -10)"
    if [[ -z "$MODELS" ]]; then
        color_yellow "Model list is empty"
    else
        echo "  Loaded models:"
        echo "$MODELS" | sed 's/^/    - /'
        if [[ "$EFFECTIVE_INFERENCE_MODEL" == "auto" ]]; then
            EFFECTIVE_INFERENCE_MODEL="$(echo "$MODELS" | head -n 1)"
            color_green "Auto-selected model: $EFFECTIVE_INFERENCE_MODEL"
        elif echo "$MODELS" | grep -Fxq "$EFFECTIVE_INFERENCE_MODEL"; then
            color_green "Configured model found: $EFFECTIVE_INFERENCE_MODEL"
        else
            FIRST_MODEL="$(echo "$MODELS" | head -n 1)"
            color_yellow "Configured model '$EFFECTIVE_INFERENCE_MODEL' not matched; first available: $FIRST_MODEL"
            EFFECTIVE_INFERENCE_MODEL="$FIRST_MODEL"
        fi
    fi
else
    color_red "Models endpoint did not respond (HTTP $MODELS_RESPONSE)"
fi
echo ""

# Test 6: Chat completion probe
echo "--- TEST 6: Chat Completions Endpoint ---"
CHAT_RESPONSE=$(curl -s -w "\n%{http_code}" -X POST "$OPENAI_BASE/chat/completions" \
    -H "Content-Type: application/json" \
    -d '{
        "model":"'"$EFFECTIVE_INFERENCE_MODEL"'",
        "messages":[{"role":"user","content":"ping"}],
        "stream":false,
        "max_tokens":8
    }' 2>/dev/null | tail -1)

if [[ "$CHAT_RESPONSE" == "200" ]]; then
    color_green "Chat completions endpoint responded (HTTP 200)"
else
    color_red "Chat completions endpoint failed (HTTP $CHAT_RESPONSE)"
fi
echo ""

# Test 7: Python AIEngine check
echo "--- TEST 7: Python AIEngine Check ---"
if command -v python3 &>/dev/null; then
    PYTHON_BIN="python3"
    if [[ -x ".venv/bin/python" ]]; then
        PYTHON_BIN=".venv/bin/python"
    fi
    PYTHON_TEST=$("$PYTHON_BIN" << 'PYEOF'
import sys
sys.path.insert(0, '.')
sys.path.insert(0, 'src')
try:
    from lab_ai_assistant.config import get_config
    from lab_ai_assistant.ai_engine import AIEngine
    config = get_config()
    ai = AIEngine(config)
    if ai.is_available():
        info = ai.get_runtime_info()
        print(f"PASS ({info['endpoint']} | model={info['model']})")
    else:
        print("FAIL")
except Exception as e:
    print(f"ERROR: {e}")
PYEOF
)
    case "$PYTHON_TEST" in
        PASS*)
            color_green "Python client check passed: $PYTHON_TEST"
            ;;
        FAIL)
            color_red "Python client check failed"
            ;;
        *)
            color_yellow "Python client check: $PYTHON_TEST"
            ;;
    esac
else
    color_yellow "python3 not found; skipping Python client test"
fi
echo ""

echo "============================================================"
echo "Summary"
echo "============================================================"
echo "Start interactive chat:"
echo "  ./dev.sh --chat"
echo ""
echo "Switch inference snaps at any time:"
echo "  bash scripts/install_inference_snap.sh --engine qwen3-5 --model qwen3.5-9b"
echo "  INFERENCE_ENGINE=qwen3-5 ./dev.sh --chat"
echo ""
