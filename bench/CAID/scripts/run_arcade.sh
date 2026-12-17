#!/bin/bash
WORKING_DIR=$(pwd)
# DockerWorkspace (prebuilt server_image) doesn't need the SDK source; run_infer only chdirs into it
export SDK_SOURCE_DIR="${SDK_SOURCE_DIR:-$WORKING_DIR}"
export LANG="${LANG:-en_US.UTF-8}"

# ===================== Common Parameters =====================
mode="multi"  # "multi" (CAID) or "single"
model="${ARCADE_MODEL:-anthropic/claude-opus-5-5}"  # arcade_faults.run sets ARCADE_MODEL
subagent_model=""  # leave empty to use the same model
max_iterations=50
max_subagents=2
sub_iterations=80
# Upstream default is 2. Sonnet 5.5 controls (2026-12-04) ran at 3; fault runs use 5 so rework is not
# capped by the round budget. Same for STORM and CAID. Override with ARCADE_ROUNDS_OF_CHAT.
rounds_of_chat="${ARCADE_ROUNDS_OF_CHAT:-5}"

# ===================== ARCADE Parameters =====================
arcade_bench_dir="$(cd "$WORKING_DIR/.." && pwd)"  # CAID lives at ARCADE/bench/CAID
taskset="tinydb_diamond"
server_image=""  # leave empty for the ArcadeConfig default

# ===================== Build Flags =====================
optional_flags=""
if [ "$mode" = "single" ]; then
    optional_flags="$optional_flags --nomulti_agent"
fi
if [ -n "$subagent_model" ]; then
    optional_flags="$optional_flags --subagent_model=$subagent_model"
fi
if [ -n "$server_image" ]; then
    optional_flags="$optional_flags --server_image=$server_image"
fi
# Fault injection (ARCADE/bench/arcade_faults): tasks/arcade.py reads ARCADE_FAULT,
# ARCADE_FAULT_OUT and ARCADE_FAULT_INTERVAL from the environment; unset = no injection.
if [ -n "$ARCADE_OUTPUT_DIR" ]; then
    optional_flags="$optional_flags --output_dir=$ARCADE_OUTPUT_DIR"
fi

# ===================== Param Proxy =====================
# The agent-server's SDK (1.11.0) sends temperature/top_p, which Claude 5 models reject; strip them on the host
proxy_port=8787
proxy_upstream="${LLM_BASE_URL:-https://api.anthropic.com}"
proxy_log="$WORKING_DIR/outputs/arcade/proxy_logs/proxy_$(date +%Y%m%d_%H%M%S).log"
mkdir -p "$(dirname "$proxy_log")"
"$WORKING_DIR/.venv/bin/python" "$WORKING_DIR/scripts/anthropic_param_proxy.py" \
    --port "$proxy_port" --upstream "$proxy_upstream" 2> "$proxy_log" &
proxy_pid=$!
trap 'kill $proxy_pid 2>/dev/null' EXIT
for _ in $(seq 1 20); do
    grep -q "listening" "$proxy_log" 2>/dev/null && break
    kill -0 $proxy_pid 2>/dev/null || { echo "Param proxy failed to start:"; cat "$proxy_log"; exit 1; }
    sleep 0.25
done
# Colima's host gateway, as seen from containers
export LLM_BASE_URL="http://${PROXY_HOST:-192.168.5.2}:$proxy_port"

# ===================== Run =====================
echo "========================================"
echo "Task: arcade ($taskset)"
echo "Mode: $mode"
echo "Model: $model"
echo "Manager iterations: $max_iterations"
echo "Subagent iterations: $sub_iterations"
echo "Max subagents: $max_subagents"
echo "Rounds of chat: $rounds_of_chat"
echo "Fault: ${ARCADE_FAULT:-<none>}  (out: ${ARCADE_FAULT_OUT:-<n/a>})"
echo "LLM proxy: $LLM_BASE_URL -> $proxy_upstream (log: $proxy_log)"
echo "========================================"
echo ""

uv run python run_infer.py \
    --task arcade \
    --arcade_bench_dir "$arcade_bench_dir" \
    --taskset "$taskset" \
    --max_iterations "$max_iterations" \
    --max_subagents "$max_subagents" \
    --sub_iterations "$sub_iterations" \
    --rounds_of_chat "$rounds_of_chat" \
    --model "$model" \
    $optional_flags
