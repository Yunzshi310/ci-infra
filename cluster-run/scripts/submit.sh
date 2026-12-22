#!/usr/bin/env bash
set -euo pipefail

# cluster-run scripts are internal to the composite action. Bind the running script
# to the owning action directory so a wrapper composite action cannot bypass the
# action.yml environment contract by invoking these scripts directly.
_guard_script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
_guard_action_dir="$(cd "${GITHUB_ACTION_PATH:-/nonexistent}" 2>/dev/null && pwd || true)"
if [ -z "${GITHUB_ACTION_PATH:-}" ] || [ ! -f "${GITHUB_ACTION_PATH}/action.yml" ] || [ "$_guard_script_dir" != "${_guard_action_dir}/scripts" ]; then
  echo "::error::cluster-run must be invoked via 'uses: t-head/ci-infra/cluster-run@<ref>'; direct script invocation is not supported" >&2
  exit 1
fi

POLL_INTERVAL=30
MANIFEST_DIR="/tmp/training-manifests"

mkdir -p "$MANIFEST_DIR"

log_info()  { echo "$*"; }
log_warn()  { echo "[warn] $*"; }
log_error() { echo "::error::$*" >&2; }

set_output() {
  if [ -n "${GITHUB_OUTPUT:-}" ]; then
    # In log_dir mode fd 3 is the unredirected console: mask internal handoff
    # values BEFORE they are written so a SIGKILL before the wrapper post-run
    # hook cannot leave later step env echoes unmasked.
    if [ -n "${INPUT_LOG_DIR:-}" ]; then
      case "$1" in
        master_runtime_dir|task_racks|task_segments|task_pods|pod_queue|queue_reason)
          case "$2" in
            ''|*[!0-9.]*)
              # Workflow commands decode %0A/%0D/%25; escape so the registered
              # mask matches the literal value that later headers echo.
              _mask="${2//%/%25}"
              _mask="${_mask//$'\r'/%0D}"
              _mask="${_mask//$'\n'/%0A}"
              { printf '::add-mask::%s\n' "$_mask" >&3; } 2>/dev/null || true
              ;;
          esac
          ;;
      esac
    fi
    echo "$1=$2" >> "$GITHUB_OUTPUT"
  else
    echo "[output] $1=$2"
  fi
}

# --- Initialize default outputs so cleanup can read job_status even if the script exits unexpectedly ---
set_output "job_status" "failed"
set_output "duration_seconds" "0"
set_output "queue_duration_seconds" "0"
set_output "unscheduled_pods" "0"
set_output "pod_queue" ""
set_output "queue_reason" ""
set_output "occupied_ppu_card_hours" "0.0000"
set_output "execution_ppu_card_hours" "0.0000"
set_output "task_pods" ""
set_output "task_racks" ""
set_output "task_segments" ""
set_output "workers_submitted" "false"

FINAL_STATUS="failed"
WORKERS_SUBMITTED=false
MASTER_KEYS_DIR=""
_on_exit() {
  local rc=$?
  trap - EXIT TERM INT
  if [ "$FINAL_STATUS" = "failed" ] && [ -n "${DEADLINE:-}" ] && [ "$(date +%s)" -ge "$DEADLINE" ]; then
    FINAL_STATUS="timeout"
    set_output "job_status" "$FINAL_STATUS"
  fi
  if [ -n "${MASTER_KEYS_DIR:-}" ] && [ -d "$MASTER_KEYS_DIR" ]; then
    rm -rf -- "$MASTER_KEYS_DIR"
  fi
  if [ -n "${WAIT_PID:-}" ]; then
    kill "$WAIT_PID" 2>/dev/null || true
    wait "$WAIT_PID" 2>/dev/null || true
  fi
  if [ "$FINAL_STATUS" != "scheduled" ] && [ -n "${START_TIME:-}" ]; then
    JOB_STATUS="$FINAL_STATUS" JOB_START_TIME="$START_TIME" WORKERS_SUBMITTED="$WORKERS_SUBMITTED" \
      bash "$(dirname "${BASH_SOURCE[0]}")/report-job.sh" || true
  fi
  exit "$rc"
}
_on_signal() {
  log_warn "Scheduling cancelled"
  FINAL_STATUS="cancelled"
  set_output "job_status" "$FINAL_STATUS"
  exit 130
}
trap '_on_exit' EXIT
trap '_on_signal' TERM INT

# Escape special characters for safe embedding in a YAML double-quoted value: "...".
yaml_escape_value() {
  local val="$1"
  val="${val//\\/\\\\}"       # \ → \\
  val="${val//\"/\\\"}"       # " → \\"
  val="${val//$'\n'/\\n}"     # newline → \n
  val="${val//$'\t'/\\t}"     # tab → \t
  printf '%s' "$val"
}

NNODES="${INPUT_NNODES:-0}"
NPROC="${INPUT_NPROC_PER_NODE:-1}"
LAUNCH_MODE="${INPUT_LAUNCH_MODE:-each-node}"
SETUP_COMMAND="${INPUT_SETUP_COMMAND:-}"
SSH_PORT="${INPUT_SSH_PORT:-2222}"
case "$LAUNCH_MODE" in
  each-node|master) ;;
  *) log_error "launch_mode must be each-node or master"; exit 1 ;;
esac
if ! [[ "$NNODES" =~ ^(0|[1-9][0-9]*)$ ]] || ! [[ "$NPROC" =~ ^[1-9][0-9]*$ ]]; then
  log_error "nnodes must be nonnegative and nproc_per_node must be positive integers"
  exit 1
fi
if ! [[ "$SSH_PORT" =~ ^[1-9][0-9]{0,4}$ ]] || [ "$SSH_PORT" -gt 65535 ]; then
  log_error "ssh_port must be between 1 and 65535"
  exit 1
fi
MASTER_MULTI=false
[ "$LAUNCH_MODE" != master ] || [ "$NNODES" -le 1 ] || MASTER_MULTI=true

# nnodes=0 selects single-node mode: one pod, no gang scheduling or service.
SINGLE_MODE=false
if [ "$NNODES" -eq 0 ]; then
  SINGLE_MODE=true
  NNODES=1
fi
COMMAND="${INPUT_COMMAND:-}"
USER_COMMAND="$COMMAND"
SOURCE_PREPARE=""
IMAGE="${INPUT_IMAGE:-}"
NAMESPACE="${INPUT_NAMESPACE:-default}"
TIMEOUT_MINUTES="${INPUT_TIMEOUT_MINUTES:-60}"
EXECUTION_TIMEOUT_MINUTES="${INPUT_EXECUTION_TIMEOUT_MINUTES:-}"
STARTUP_TIMEOUT_MINUTES="${INPUT_STARTUP_TIMEOUT_MINUTES:-}"
HOST_VOLUMES="${INPUT_HOST_VOLUMES:-}"
EXTRA_ENV="${INPUT_EXTRA_ENV:-}"
MASTER_PORT="${INPUT_MASTER_PORT:-29500}"
CLEANUP_POLICY="${INPUT_CLEANUP_POLICY:-always}"
NODE_SELECTOR="${INPUT_NODE_SELECTOR:-}"
RACK_POLICY="${INPUT_RACK_POLICY:-}"
case "$RACK_POLICY" in
  ""|same|spread) ;;
  *) log_error "rack_policy must be empty, same or spread"; exit 1 ;;
esac
RACK_COUNT="${INPUT_RACK_COUNT:-}"
if [ -n "$RACK_COUNT" ]; then
  if [ "$RACK_POLICY" != spread ]; then
    log_error "rack_count requires rack_policy=spread"
    exit 1
  fi
  if ! jq -en --arg count "$RACK_COUNT" --arg nnodes "$NNODES" '
    $count | test("\\A[1-9][0-9]*\\z") and (tonumber >= 2 and tonumber <= ($nnodes | tonumber))' >/dev/null; then
    log_error "rack_count must be an integer between 2 and nnodes"
    exit 1
  fi
fi
SEGMENT_POLICY="${INPUT_SEGMENT_POLICY:-}"
case "$SEGMENT_POLICY" in
  ""|same) ;;
  *) log_error "segment_policy must be empty or same"; exit 1 ;;
esac
if [ -n "$SEGMENT_POLICY" ] && { [ -n "$RACK_POLICY" ] || [ -n "$RACK_COUNT" ]; }; then
  log_error "segment_policy cannot be combined with rack_policy or rack_count"
  exit 1
fi
SOURCE_STAGE_DIR="${SOURCE_STAGE_DIR:-}"
SOURCE_MOUNT_PATH="${INPUT_SOURCE_DIR:-/workspace/source}"
CONTAINER_OPTIONS="${CONTAINER_OPTIONS:-}"
DMESG_POLICY="${INPUT_DMESG_POLICY:-never}"

case "$DMESG_POLICY" in
  never|on_failure|always) ;;
  *)
    log_error "dmesg_policy must be never/on_failure/always; got '${DMESG_POLICY}'"
    exit 1
    ;;
esac

# Default NAS root mounts, shared by the pod spec and host_volumes deduplication.
# Policy: always read-only (readOnly + hostPath type Directory); write access is
# granted only by the policy rw mounts below or explicit host_volumes :rw.
# Entry format: "volumeName|containerMountPath|hostPath"
DEFAULT_NAS_VOLUMES=(
  "nas-aisw|/nas_aisw|/nas_aisw"
  "wl-nas|/mnt/wl_nas|/wl_nas"
  "wl-nas-direct|/wl_nas|/wl_nas"
)

case "$TIMEOUT_MINUTES" in
  ''|*[!0-9]*|0*)
    if ! [[ "$TIMEOUT_MINUTES" =~ ^[1-9][0-9]*$ ]]; then
      log_error "timeout_minutes must be a positive integer; got '${TIMEOUT_MINUTES}'"
      exit 1
    fi
    ;;
esac
EXEC_TIMEOUT=0
if [ -n "$EXECUTION_TIMEOUT_MINUTES" ]; then
  if ! [[ "$EXECUTION_TIMEOUT_MINUTES" =~ ^[1-9][0-9]*$ ]]; then
    log_error "execution_timeout_minutes must be a positive integer when set; got '${EXECUTION_TIMEOUT_MINUTES}'"
    exit 1
  fi
  EXEC_TIMEOUT=$(( EXECUTION_TIMEOUT_MINUTES * 60 ))
fi
STARTUP_TIMEOUT=0
if [ -n "$STARTUP_TIMEOUT_MINUTES" ]; then
  if ! [[ "$STARTUP_TIMEOUT_MINUTES" =~ ^[1-9][0-9]*$ ]]; then
    log_error "startup_timeout_minutes must be a positive integer when set"
    exit 1
  fi
  if [ -z "$EXECUTION_TIMEOUT_MINUTES" ]; then
    log_error "startup_timeout_minutes requires execution_timeout_minutes"
    exit 1
  fi
  STARTUP_TIMEOUT=$(( STARTUP_TIMEOUT_MINUTES * 60 ))
fi
TIMEOUT=$(( TIMEOUT_MINUTES * 60 ))

if [ -z "$IMAGE" ]; then
  log_error "Input 'image' is required but empty."
  exit 1
fi
if [ -z "$COMMAND" ]; then
  log_error "Input 'command' is required but empty."
  exit 1
fi

RUN_ID="${GITHUB_RUN_ID:-0}"
RUN_ATTEMPT="${GITHUB_RUN_ATTEMPT:-1}"
# Unified storage policy (no input knobs): NAS roots are read-only for every
# job; the run-scoped working directory plus action-owned runtime directories
# are the only default write mounts. Any other write access must be declared
# explicitly through host_volumes with :rw.
RUN_DIR_HOST="/wl_nas/devops/${RUN_ID}-${RUN_ATTEMPT}"
# Subtrees owned by the action policy; caller mounts must not shadow them.
POLICY_RESERVED_SUBTREES=(
  "/mnt/wl_nas/devops/runtime/master" "/wl_nas/devops/runtime/master"
  "/mnt/wl_nas/devops/dmesg" "/wl_nas/devops/dmesg"
  "/mnt/wl_nas/devops/cache/openssh" "/wl_nas/devops/cache/openssh"
)
# Workflow display name and the first matrix value, recorded so the dashboard can
# distinguish matrix rows that share the same job key. jq emits each as a JSON
# string literal (already required by this action) so quotes, tabs and newlines
# stay valid JSON; write_task_record passes them to jq -n via --argjson.
WORKFLOW_NAME_JSON=$(printf '%s' "${GITHUB_WORKFLOW_NAME:-}" | jq -Rs '.')
JOB_MATRIX_JSON='""'
if [ -n "${MATRIX_JSON:-}" ] && [ "${MATRIX_JSON}" != "null" ]; then
  JOB_MATRIX_JSON=$(printf '%s' "$MATRIX_JSON" | jq -c \
    'if type == "object" then ([.[] | select(. != null and (tostring | length > 0))][0] // "" | tostring) else "" end' \
    2>/dev/null || echo '""')
fi
JOB_NAME="${JOB_NAME:-}"
if [ -z "$JOB_NAME" ]; then
  log_error "JOB_NAME is empty (expected from the Resolve job name step)"
  exit 1
fi
if [ -z "${GITHUB_REPOSITORY:-}" ] || [ -z "${GITHUB_JOB_NAME:-}" ]; then
  log_error "GITHUB_REPOSITORY and GITHUB_JOB_NAME are required (injected by action.yml)"
  exit 1
fi
set_output "job_name" "$JOB_NAME"
START_TIME=$(date +%s)
DEADLINE=$(( START_TIME + TIMEOUT ))
POD_DEADLINE=$(( DEADLINE + STARTUP_TIMEOUT + EXEC_TIMEOUT ))
set_output "start_time" "$START_TIME"
set_output "deadline" "$DEADLINE"
if [ -n "$EXECUTION_TIMEOUT_MINUTES" ]; then
  set_output "pod_deadline" "$POD_DEADLINE"
  set_output "exec_timeout_seconds" "$EXEC_TIMEOUT"
fi

kube_request() {
  local remaining=$(( DEADLINE - $(date +%s) ))
  if [ "$remaining" -le 0 ] && [ "${FINAL_EXPIRY_CHECK_ACTIVE:-false}" = "true" ]; then
    remaining=$(( POD_DEADLINE - $(date +%s) ))
  fi
  [ "$remaining" -gt 0 ] || return 124
  [ "$remaining" -gt 10 ] && remaining=10
  # This kubectl's in-cluster credentials stop resolving when a nonzero request timeout is set.
  timeout --signal=KILL "${remaining}s" kubectl "$@"
}

log_info "Job name:   $JOB_NAME"
log_info "Namespace:  $NAMESPACE"
if [ "$SINGLE_MODE" = true ]; then
  if [ "$NPROC" -gt 1 ]; then
    log_info "Mode:       Multi-card (${NPROC} PPU)"
  else
    log_info "Mode:       Single-card (${NPROC} PPU)"
  fi
else
  log_info "Scale:      ${NNODES} node(s) × ${NPROC} PPU/node"
fi
log_info "Timeout:    ${TIMEOUT_MINUTES}min (${TIMEOUT}s)"

if [ "$SINGLE_MODE" = false ]; then
  if ! kube_request get crd podgroups.scheduling.x-k8s.io >/dev/null 2>&1; then
    log_error "PodGroup CRD (podgroups.scheduling.x-k8s.io) not found. Gang scheduling is unavailable."
    exit 1
  fi
fi

master_reserved_env() {
  [ "$LAUNCH_MODE" = master ] || return 1
  case "$1" in
    NNODES|NPROC_PER_NODE|WORLD_SIZE|MASTER_PORT|LOCAL_RANK|NODE_RANK|RANK|MASTER_ADDR|NODE_NAME|LAUNCH_MODE|SOURCE_DIR|POD_IP|HOST_IP|POD_UID|PPU_*|CLUSTER_*|BASH_ENV|ENV) return 0 ;;
  esac
  return 1
}

EXTRA_ENV_YAML=""
if [ -n "$EXTRA_ENV" ]; then
  IFS=',' read -ra _env_pairs <<< "$EXTRA_ENV"
  for _pair in "${_env_pairs[@]}"; do
    [ -z "$_pair" ] && continue
    _key="${_pair%%=*}"
    _val="${_pair#*=}"
    _key=$(echo "$_key" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
    [ -z "$_key" ] && continue
    if ! [[ "$_key" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]] || [[ "$_pair" != *=* ]]; then
      log_error "extra_env requires valid NAME=value entries"
      exit 1
    fi
    if master_reserved_env "$_key"; then
      log_error "extra_env cannot override master runtime variable: $_key"
      exit 1
    fi
    _val=$(yaml_escape_value "$_val")
    EXTRA_ENV_YAML+="        - name: ${_key}"$'\n'
    EXTRA_ENV_YAML+="          value: \"${_val}\""$'\n'
  done
  EXTRA_ENV_YAML="${EXTRA_ENV_YAML%$'\n'}"
fi

# --- Inherit proxy variables from the current environment and inject them into worker pods ---
# ARC Runner receives proxy variables through the hook-extension-cpu ConfigMap.
# Forward nonempty proxy variables to worker pods to avoid WAF 403 responses from direct external connections.
# Place them before EXTRA_ENV_YAML so users can override proxy settings through extra_env.
PROXY_ENV_YAML=""
for _proxy_var in http_proxy https_proxy HTTP_PROXY HTTPS_PROXY no_proxy NO_PROXY; do
  _proxy_val="${!_proxy_var:-}"
  if [ -n "$_proxy_val" ]; then
    _proxy_val=$(yaml_escape_value "$_proxy_val")
    PROXY_ENV_YAML+="        - name: ${_proxy_var}"$'\n'
    PROXY_ENV_YAML+="          value: \"${_proxy_val}\""$'\n'
  fi
done
PROXY_ENV_YAML="${PROXY_ENV_YAML%$'\n'}"
if [ -n "$PROXY_ENV_YAML" ]; then
  log_info "Proxy environment variables will be injected into worker pods"
fi

# === Automatically forward user workflow/job env variables ===
USER_ENV_YAML=""
if [[ -n "${USER_ENV_JSON:-}" && "${USER_ENV_JSON}" != "{}" && "${USER_ENV_JSON}" != "null" ]]; then
  while IFS= read -r line; do
    _key="${line%%=*}"
    _b64val="${line#*=}"
    [[ -z "${_key}" ]] && continue
    # Skip action-internal variables to avoid duplicate injection.
    case "$_key" in
      INPUT_*|CONTAINER_OPTIONS|SOURCE_STAGE_DIR|USER_ENV_JSON|GITHUB_*) continue ;;
    esac
    master_reserved_env "$_key" && continue
    _val=$(printf '%s' "${_b64val}" | base64 -d && printf '.')
    _val="${_val%.}"
    _val=$(yaml_escape_value "$_val")
    USER_ENV_YAML+="        - name: \"${_key}\""$'\n'
    USER_ENV_YAML+="          value: \"${_val}\""$'\n'
  done < <(echo "${USER_ENV_JSON}" | jq -r 'to_entries[] | "\(.key)=\(.value | @base64)"')
  USER_ENV_YAML="${USER_ENV_YAML%$'\n'}"
  if [[ -n "${USER_ENV_YAML}" ]]; then
    log_info "User env variables will be injected into worker pods: $(echo "${USER_ENV_JSON}" | jq -r 'keys | join(", ")')"
  fi
fi

NODE_SELECTOR_YAML=""
NODE_QUERY_SELECTOR=""
BOARD_TYPE=""
# Board as the Pods actually request it, for the dashboard task record. Empty
# when node_selector pins no board: placement is then unrestricted, so the
# record must not claim the board used for resource defaults.
RECORD_BOARD_TYPE=""
if [ -n "$NODE_SELECTOR" ]; then
  _ns_items=""
  IFS=',' read -ra _ns_pairs <<< "$NODE_SELECTOR"
  for _pair in "${_ns_pairs[@]}"; do
    [ -z "$_pair" ] && continue
    _key="${_pair%%=*}"
    _val="${_pair#*=}"
    _key=$(echo "$_key" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
    [ -z "$_key" ] && continue

    _key_name="$_key"
    if [[ "$_key" == */* ]]; then
      _key_prefix="${_key%/*}"
      _key_name="${_key##*/}"
      if [ ${#_key_prefix} -gt 253 ] || [ -z "$_key_prefix" ] \
         || ! [[ "$_key_prefix" =~ ^[a-zA-Z0-9]([a-zA-Z0-9.-]{0,251}[a-zA-Z0-9])?$ ]]; then
        log_error "node_selector: invalid key prefix: '${_key_prefix}'"
        exit 1
      fi
    fi
    if [ -z "$_key_name" ] || [ ${#_key_name} -gt 63 ] \
       || ! [[ "$_key_name" =~ ^[a-zA-Z0-9]([a-zA-Z0-9._-]{0,61}[a-zA-Z0-9])?$ ]]; then
      log_error "node_selector: invalid key name: '${_key_name}'"
      exit 1
    fi

    if [ -n "$_val" ]; then
      if [ ${#_val} -gt 63 ] \
         || ! [[ "$_val" =~ ^[a-zA-Z0-9]([a-zA-Z0-9._-]{0,61}[a-zA-Z0-9])?$ ]]; then
        log_error "node_selector: invalid value: '${_val}'"
        exit 1
      fi
    fi

    if [ "$_key" = "board-type" ]; then
      BOARD_TYPE="$_val"
      [ "$_val" = "ZW-810E" ] && _val="OAM-810E"
      RECORD_BOARD_TYPE="$_val"
    fi
    if [ "$_key" = "icn-rack" ] && [ -n "$RACK_POLICY" ]; then
      log_error "node_selector cannot set icn-rack when rack_policy is used"
      exit 1
    fi
    if [ "$_key" = "segment" ] && [ -n "$SEGMENT_POLICY" ]; then
      log_error "node_selector cannot set segment when segment_policy is used"
      exit 1
    fi
    NODE_QUERY_SELECTOR+="${NODE_QUERY_SELECTOR:+,}${_key}=${_val}"
    _ns_items+="    ${_key}: \"${_val}\""$'\n'
  done
  _ns_items="${_ns_items%$'\n'}"
  if [ -n "$_ns_items" ]; then
    NODE_SELECTOR_YAML="  nodeSelector:"$'\n'"${_ns_items}"
  fi
fi

if [ -n "$RACK_POLICY" ]; then
  if [ "$BOARD_TYPE" != "ZW-M890P" ]; then
    log_error "rack_policy requires board-type=ZW-M890P in node_selector; 810E nodes have no ICN rack"
    exit 1
  fi
  if [ "$RACK_POLICY" = spread ] && [ "$NNODES" -lt 2 ]; then
    log_error "rack_policy=spread requires nnodes of 2 or more"
    exit 1
  fi
  log_info "Rack policy: ${RACK_POLICY} (rack names selected by the scheduler)"
fi

if [ -n "$SEGMENT_POLICY" ]; then
  if [ "$BOARD_TYPE" != "OAM-810E" ] && [ "$BOARD_TYPE" != "ZW-810E" ]; then
    log_error "segment_policy requires board-type=OAM-810E or ZW-810E in node_selector; M890P nodes use rack_policy"
    exit 1
  fi
  log_info "Segment policy: ${SEGMENT_POLICY} (segment selected by the scheduler)"
fi

TOPO_KIND="rack"
TOPO_LABEL="icn-rack"
TOPO_POLICY="$RACK_POLICY"
if [ -n "$SEGMENT_POLICY" ]; then
  TOPO_KIND="segment"
  TOPO_LABEL="segment"
  TOPO_POLICY="$SEGMENT_POLICY"
fi

# --- Parse container runtime options ---
# CONTAINER_OPTIONS is a user-supplied YAML fragment (optionally multiline). Supported keys:
#   privileged:   true/false             → container securityContext.privileged
#   host_ipc:     true/false             → pod spec.hostIPC
#   host_network: true/false             → pod spec.hostNetwork
#   dns_policy:   "ClusterFirstWithHostNet" → pod spec.dnsPolicy
#   shm_size:     "8Gi"                  → /dev/shm emptyDir sizeLimit (default 64Gi)
#   cap_add:      "SYS_PTRACE,IPC_LOCK"  → securityContext.capabilities.add (comma-separated)
#   cpus:         "8" / "1.5" / "500m"   → resources.limits.cpu (alias cpu)
#   memory:       "64Gi" / "64g"         → resources.limits.memory (Docker lowercase units converted using base 1024)
# When cpus/memory are empty, calculate from the card type and NPROC; other options retain their defaults.
PRIVILEGED="false"
HOST_IPC="false"
HOST_NETWORK="false"
DNS_POLICY=""
SHM_SIZE=""
CAP_ADD=""
CPUS=""
MEMORY=""

# Extract the value for a case-insensitive key; strip quotes and whitespace from the value.
# With pipefail, grep without matches makes the pipeline nonzero; || true handles this, and callers apply defaults to empty values.
_co_opt_value() {
  printf '%s\n' "$CONTAINER_OPTIONS" | grep -i "^[[:space:]]*${1}:" | head -1 | awk '{print $2}' | tr -d "\"' " || true
}

if [ -n "$CONTAINER_OPTIONS" ]; then
  PRIVILEGED=$(_co_opt_value 'privileged'); PRIVILEGED="${PRIVILEGED:-false}"
  HOST_IPC=$(_co_opt_value 'host_ipc');     HOST_IPC="${HOST_IPC:-false}"
  HOST_NETWORK=$(_co_opt_value 'host_network'); HOST_NETWORK="${HOST_NETWORK:-false}"
  DNS_POLICY=$(_co_opt_value 'dns_policy')
  SHM_SIZE=$(_co_opt_value 'shm_size')
  # Take the whole value after the key: awk '{print $2}' would silently drop
  # list tokens after a space (e.g. "SYS_PTRACE, sys_admin"), hiding capabilities.
  CAP_ADD=$(printf '%s\n' "$CONTAINER_OPTIONS" | grep -i "^[[:space:]]*cap_add:" | head -1 | sed 's/^[^:]*:[[:space:]]*//' | tr -d "\"'" || true)
  CPUS=$(_co_opt_value 'cpus'); [ -z "$CPUS" ] && CPUS=$(_co_opt_value 'cpu')
  MEMORY=$(_co_opt_value 'memory')

  # Normalize booleans (True/TRUE → true) and validate.
  PRIVILEGED=$(printf '%s' "$PRIVILEGED" | tr '[:upper:]' '[:lower:]')
  HOST_IPC=$(printf '%s' "$HOST_IPC" | tr '[:upper:]' '[:lower:]')
  HOST_NETWORK=$(printf '%s' "$HOST_NETWORK" | tr '[:upper:]' '[:lower:]')
  if [ "$PRIVILEGED" != "true" ] && [ "$PRIVILEGED" != "false" ]; then
    log_error "container_options: privileged must be true/false; got '${PRIVILEGED}'"
    exit 1
  fi
  if [ "$HOST_IPC" != "true" ] && [ "$HOST_IPC" != "false" ]; then
    log_error "container_options: host_ipc must be true/false; got '${HOST_IPC}'"
    exit 1
  fi
  if [ "$HOST_NETWORK" != "true" ] && [ "$HOST_NETWORK" != "false" ]; then
    log_error "container_options: host_network must be true/false; got '${HOST_NETWORK}'"
    exit 1
  fi

  # Validate dns_policy and normalize to K8s camel-case values. None also requires dnsConfig,
  # which this action does not generate, so reject it explicitly instead of producing a pod spec the apiserver would reject.
  if [ -n "$DNS_POLICY" ]; then
    case "$(printf '%s' "$DNS_POLICY" | tr '[:upper:]' '[:lower:]')" in
      clusterfirst)            DNS_POLICY="ClusterFirst" ;;
      clusterfirstwithhostnet) DNS_POLICY="ClusterFirstWithHostNet" ;;
      default)                 DNS_POLICY="Default" ;;
      *)
        log_error "container_options: dns_policy must be ClusterFirst/ClusterFirstWithHostNet/Default; got '${DNS_POLICY}'"
        exit 1
        ;;
    esac
  fi

  # Validate shm_size as a K8s quantity (e.g. 8Gi / 512Mi / 1024) and prevent invalid characters from entering YAML.
  if [ -n "$SHM_SIZE" ]; then
    if ! [[ "$SHM_SIZE" =~ ^[0-9]+(\.[0-9]+)?([KMGTPE]i|[kMGTPE])?$ ]]; then
      log_error "container_options: shm_size is not a valid K8s size (e.g. 8Gi, 512Mi); got '${SHM_SIZE}'"
      exit 1
    fi
  fi

  if [ -n "$CPUS" ]; then
    if ! [[ "$CPUS" =~ ^([0-9]+(\.[0-9]+)?|[0-9]+m)$ ]]; then
      log_error "container_options: cpus is not a valid CPU quantity (e.g. 8, 1.5, 500m); got '${CPUS}'"
      exit 1
    fi
  fi

  # Docker b/k/m/g/t units use base 1024, whereas lowercase m in K8s means milli; convert to bytes/Ki/Mi/Gi/Ti.
  if [ -n "$MEMORY" ]; then
    if [[ "$MEMORY" =~ ^([0-9]+)([bkmgt])$ ]]; then
      case "${BASH_REMATCH[2]}" in
        b) MEMORY="${BASH_REMATCH[1]}" ;;
        k) MEMORY="${BASH_REMATCH[1]}Ki" ;;
        m) MEMORY="${BASH_REMATCH[1]}Mi" ;;
        g) MEMORY="${BASH_REMATCH[1]}Gi" ;;
        t) MEMORY="${BASH_REMATCH[1]}Ti" ;;
      esac
    elif ! [[ "$MEMORY" =~ ^[0-9]+(\.[0-9]+)?([KMGTPE]i?|k)?$ ]]; then
      log_error "container_options: memory is not a valid memory size (e.g. 64Gi, 512Mi, 64g); got '${MEMORY}'"
      exit 1
    fi
  fi
fi

if [ -z "$CPUS" ]; then
  case "$BOARD_TYPE" in
    ZW-M890P)
      CPU_PER_PPU=31
      CPU_MAX=248
      ;;
    OAM-810E|ZW-810E|"")
      CPU_PER_PPU=11
      CPU_MAX=176
      ;;
    *)
      log_error "node_selector: unknown board-type '${BOARD_TYPE}'; cannot determine default CPU; set container_options.cpus explicitly"
      exit 1
      ;;
  esac
  CPUS=$((NPROC * CPU_PER_PPU))
  [ "$CPUS" -gt "$CPU_MAX" ] && CPUS="$CPU_MAX"
  log_info "container_options.cpus is unset; using board-type=${BOARD_TYPE:-<unspecified, assuming OAM-810E>}, ${NPROC} PPU to automatically set ${CPUS}"
fi

if [ -z "$MEMORY" ]; then
  case "$BOARD_TYPE" in
    ZW-M890P)
      MEMORY_PER_PPU_GI=256
      MEMORY_MAX_GI=2048
      ;;
    OAM-810E|ZW-810E|"")
      MEMORY_PER_PPU_GI=100
      # Per-card share of the whole-node cap (1600Gi / 16 cards) so a 16-card
      # job requests exactly the cap. The cap stays below node allocatable to
      # leave headroom for daemons and co-tenant jobs; requesting the full
      # physical memory would deadlock gang scheduling.
      MEMORY_MAX_GI=1600
      ;;
    *)
      log_error "node_selector: unknown board-type '${BOARD_TYPE}'; cannot determine default memory; set container_options.memory explicitly"
      exit 1
      ;;
  esac
  MEMORY_GI=$((NPROC * MEMORY_PER_PPU_GI))
  [ "$MEMORY_GI" -gt "$MEMORY_MAX_GI" ] && MEMORY_GI="$MEMORY_MAX_GI"
  MEMORY="${MEMORY_GI}Gi"
  log_info "container_options.memory is unset; using board-type=${BOARD_TYPE:-<unspecified, assuming OAM-810E>}, ${NPROC} PPU to automatically set ${MEMORY}"
fi

log_info "container_options: privileged=${PRIVILEGED} host_ipc=${HOST_IPC} host_network=${HOST_NETWORK} dns_policy=${DNS_POLICY:-<cluster default>} shm_size=${SHM_SIZE:-64Gi(default)} cap_add=${CAP_ADD:-<none>} cpus=${CPUS:-<unlimited>} memory=${MEMORY}"

# Combining hostNetwork with the default ClusterFirst makes pods use the host resolver, so this action's
# injected MASTER_ADDR (the headless Service's *.svc.cluster.local address) cannot resolve,
# causing multi-node rendezvous to fail. The official K8s solution for this combination is
# ClusterFirstWithHostNet: CoreDNS resolves cluster names and forwards other queries upstream.
# Apply this default when dns_policy is unset; always honor explicitly supplied values.
if [ "$HOST_NETWORK" = "true" ] && [ -z "$DNS_POLICY" ]; then
  DNS_POLICY="ClusterFirstWithHostNet"
  log_info "host_network=true; dnsPolicy automatically set to ClusterFirstWithHostNet (override with container_options.dns_policy)"
fi

# /dev/shm size (default 64Gi, preserving historical behavior).
SHM_SIZE_LIMIT="${SHM_SIZE:-64Gi}"

# cap_add → securityContext.capabilities.add list entries (12-space indentation, aligned under add:).
CAP_ADD_ITEMS=""
if [ -n "$CAP_ADD" ]; then
  IFS=',' read -ra _caps <<< "$CAP_ADD"
  for _cap in "${_caps[@]}"; do
    _cap=$(printf '%s' "$_cap" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//' | tr '[:lower:]' '[:upper:]')
    [ -z "$_cap" ] && continue
    # K8s capability names start with an uppercase letter and contain only uppercase letters, digits, and underscores.
    if ! [[ "$_cap" =~ ^[A-Z][A-Z0-9_]*$ ]]; then
      log_error "container_options: cap_add contains an invalid capability name '${_cap}' (e.g. SYS_PTRACE,IPC_LOCK)"
      exit 1
    fi
    # Mount-administration capabilities would let a non-privileged worker remount
    # the read-only NAS binds read-write; privileged workloads are an explicit,
    # workflow-author-approved exit from the mount boundary instead.
    if [ "$PRIVILEGED" != "true" ]; then
      case "$_cap" in
        SYS_ADMIN|CAP_SYS_ADMIN|ALL)
          log_error "container_options: cap_add ${_cap} is incompatible with the read-only NAS mount policy for non-privileged workers"
          exit 1
          ;;
      esac
    fi
    CAP_ADD_ITEMS+="            - ${_cap}"$'\n'
  done
  CAP_ADD_ITEMS="${CAP_ADD_ITEMS%$'\n'}"
fi

# Set only limits: K8s defaults unspecified requests to the same values, matching Docker --cpus/--memory hard limits.
RESOURCE_LIMITS_YAML=""
[ -n "$CPUS" ] && RESOURCE_LIMITS_YAML+="          cpu: \"${CPUS}\""$'\n'
[ -n "$MEMORY" ] && RESOURCE_LIMITS_YAML+="          memory: \"${MEMORY}\""$'\n'
RESOURCE_LIMITS_YAML="${RESOURCE_LIMITS_YAML%$'\n'}"

# Container-level securityContext fragment (6-space indentation, at the same level as image/env/resources).
SECURITY_CONTEXT_YAML=""
if [ "$PRIVILEGED" = "true" ] || [ -n "$CAP_ADD_ITEMS" ]; then
  _sc="      securityContext:"
  if [ "$PRIVILEGED" = "true" ]; then
    _sc+=$'\n'"        privileged: true"
  fi
  if [ -n "$CAP_ADD_ITEMS" ]; then
    _sc+=$'\n'"        capabilities:"
    _sc+=$'\n'"          add:"
    _sc+=$'\n'"$CAP_ADD_ITEMS"
  fi
  SECURITY_CONTEXT_YAML="$_sc"
fi

# Pod-level options fragment (2-space indentation, at the same level as nodeSelector/containers).
POD_LEVEL_OPTIONS_YAML=""
_append_pod_option() {
  if [ -n "$POD_LEVEL_OPTIONS_YAML" ]; then
    POD_LEVEL_OPTIONS_YAML+=$'\n'"  ${1}"
  else
    POD_LEVEL_OPTIONS_YAML="  ${1}"
  fi
}
if [ "$HOST_IPC" = "true" ]; then
  _append_pod_option "hostIPC: true"
fi
if [ "$HOST_NETWORK" = "true" ]; then
  _append_pod_option "hostNetwork: true"
fi
if [ -n "$DNS_POLICY" ]; then
  _append_pod_option "dnsPolicy: ${DNS_POLICY}"
fi

_canonicalize_mount_path() {
  local _label=$1 _raw=$2
  if [ -z "$_raw" ] || [[ ! "$_raw" =~ ^/ ]] || [[ "$_raw" =~ [[:cntrl:]] ]]; then
    log_error "${_label}: invalid absolute path '${_raw}'"
    exit 1
  fi
  local _old_ifs="$IFS" _seg
  local _segs=() _out=()
  IFS='/' read -ra _segs <<< "$_raw"
  IFS="$_old_ifs"
  for _seg in "${_segs[@]+"${_segs[@]}"}"; do
    case "$_seg" in
      ""|".") continue ;;
      "..")
        log_error "${_label}: invalid absolute path '${_raw}'"
        exit 1
        ;;
      *) _out+=("$_seg") ;;
    esac
  done
  if [ "${#_out[@]}" -eq 0 ]; then
    log_error "${_label}: root mount path '/' is not allowed"
    exit 1
  fi
  local _joined=""
  for _seg in "${_out[@]}"; do
    _joined+="/${_seg}"
  done
  printf '%s' "$_joined"
}

_paths_overlap() {
  local _a=$1 _b=$2
  [ "$_a" = "$_b" ] || [[ "$_a" == "$_b"/* ]] || [[ "$_b" == "$_a"/* ]]
}

_RESERVED_RUNTIME_MOUNTS=(
  "/dev/shm"
  "/run/cluster"
  "/run/cluster-config"
)

_canon_source_mount=""
_stage_tarball_dir=""
if [ -n "$SOURCE_STAGE_DIR" ]; then
  if [[ "$SOURCE_MOUNT_PATH" == /* ]]; then
    _canon_source_mount=$(_canonicalize_mount_path "source_dir" "$SOURCE_MOUNT_PATH")
    for _reserved in "${_RESERVED_RUNTIME_MOUNTS[@]}"; do
      if _paths_overlap "$_canon_source_mount" "$_reserved"; then
        log_error "source_dir '${_canon_source_mount}' overlaps runtime-owned mount '${_reserved}'"
        exit 1
      fi
    done
  elif [ -n "$HOST_VOLUMES" ]; then
    log_error "source_dir must be an absolute path when source staging is combined with host_volumes (got '${SOURCE_MOUNT_PATH}')"
    exit 1
  fi
  if [[ "$SOURCE_STAGE_DIR" == /wl_nas/* ]]; then
    _stage_tarball_dir=$(_canonicalize_mount_path "SOURCE_STAGE_DIR parent" "$(dirname "/mnt/wl_nas/${SOURCE_STAGE_DIR#/wl_nas/}")")
  elif [[ "$SOURCE_STAGE_DIR" == /* ]]; then
    _stage_tarball_dir=$(_canonicalize_mount_path "SOURCE_STAGE_DIR parent" "$(dirname "$SOURCE_STAGE_DIR")")
  fi
fi

HOST_VOLUME_MOUNTS=""
HOST_VOLUME_DEFS=""
_rw_container_paths="|"
if [ -n "$HOST_VOLUMES" ]; then
  _vol_idx=0
  _seen_container_paths="|"
  IFS=',' read -ra _vol_pairs <<< "$HOST_VOLUMES"
  for _pair in "${_vol_pairs[@]}"; do
    _pair=$(printf '%s' "$_pair" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
    [ -z "$_pair" ] && continue
    # A trailing empty mode segment (e.g. an empty env expansion) must fail
    # validation instead of silently defaulting to rw.
    case "$_pair" in
      *:)
        log_error "Invalid host_volumes format: '${_pair}'; empty mount mode segment"
        exit 1
        ;;
    esac
    IFS=':' read -ra _parts <<< "$_pair"
    if [ "${#_parts[@]}" -lt 2 ] || [ "${#_parts[@]}" -gt 3 ]; then
      log_error "Invalid host_volumes format: '${_pair}'; expected /host/path:/container/path[:ro|:rw]"
      exit 1
    fi
    _host_path=$(_canonicalize_mount_path "host_volumes host path" "${_parts[0]}")
    _container_path=$(_canonicalize_mount_path "host_volumes container path" "${_parts[1]}")
    _vol_mode="${_parts[2]:-rw}"
    _vol_mode=$(printf '%s' "$_vol_mode" | tr '[:upper:]' '[:lower:]')
    case "$_vol_mode" in
      ro|rw) ;;
      *)
        log_error "Invalid host_volumes mount mode in '${_pair}'; expected ro or rw"
        exit 1
        ;;
    esac
    # NAS roots are policy read-only: an identical ro declaration deduplicates,
    # anything else at a root path (rw mode or different host) is rejected.
    _is_default=false
    for _def_entry in "${DEFAULT_NAS_VOLUMES[@]}"; do
      IFS='|' read -r _def_name _def_cpath _def_hpath <<< "$_def_entry"
      if [ "$_container_path" = "$_def_cpath" ]; then
        if [ "$_host_path" = "$_def_hpath" ] && [ "$_vol_mode" = "ro" ]; then
          _is_default=true
          break
        fi
        log_error "host_volumes entry '${_pair}' conflicts with the read-only policy root ${_def_cpath}; roots cannot be remounted read-write"
        exit 1
      fi
    done
    if [ "$_is_default" = true ]; then
      _seen_container_paths+="${_container_path}|"
      log_warn "host_volumes entry '${_pair}' matches the read-only policy root ${_container_path}; skipped to avoid duplication."
      continue
    fi
    # A rw mount whose HOST path is a NAS root (or an ancestor of one) would
    # alias the whole root read-write at another destination; likewise rw
    # aliases of action-owned policy directories are rejected.
    if [ "$_vol_mode" = "rw" ]; then
      for _def_entry in "${DEFAULT_NAS_VOLUMES[@]}"; do
        IFS='|' read -r _def_name _def_cpath _def_hpath <<< "$_def_entry"
        if [ "$_host_path" = "$_def_hpath" ] || [[ "$_def_hpath" == "$_host_path"/* ]]; then
          log_error "host_volumes entry '${_pair}' would remount a read-only NAS root (or its ancestor) read-write at '${_container_path}'"
          exit 1
        fi
      done
      for _reserved in "${POLICY_RESERVED_SUBTREES[@]}"; do
        if _paths_overlap "$_host_path" "$_reserved"; then
          log_error "host_volumes entry '${_pair}' would alias an action-owned policy directory read-write at '${_container_path}'"
          exit 1
        fi
      done
      _rw_container_paths+="|${_container_path}"
    fi
    for _reserved in "${_RESERVED_RUNTIME_MOUNTS[@]}"; do
      if _paths_overlap "$_container_path" "$_reserved"; then
        log_error "host_volumes container path '${_container_path}' overlaps runtime-owned mount '${_reserved}'"
        exit 1
      fi
    done
    for _reserved in "${POLICY_RESERVED_SUBTREES[@]}"; do
      if _paths_overlap "$_container_path" "$_reserved"; then
        log_error "host_volumes container path '${_container_path}' overlaps action-owned policy mount '${_reserved}'"
        exit 1
      fi
    done
    # The run working directory is already mounted rw by policy in both views;
    # a second mount at the same container path would be an invalid duplicate
    # mountPath in the pod spec. Subpaths remain declarable.
    case "$_container_path" in
      "/mnt/wl_nas/devops/${RUN_ID}-${RUN_ATTEMPT}"|"/wl_nas/devops/${RUN_ID}-${RUN_ATTEMPT}")
        log_error "host_volumes container path '${_container_path}' is already provided rw by the storage policy"
        exit 1
        ;;
    esac
    if [ -n "$_canon_source_mount" ] && _paths_overlap "$_container_path" "$_canon_source_mount"; then
      log_error "host_volumes container path '${_container_path}' overlaps staged source path '${_canon_source_mount}'"
      exit 1
    fi
    if [ -n "$_stage_tarball_dir" ] && _paths_overlap "$_container_path" "$_stage_tarball_dir"; then
      log_error "host_volumes container path '${_container_path}' overlaps staged source directory '${_stage_tarball_dir}'"
      exit 1
    fi
    case "$_seen_container_paths" in
      *"|${_container_path}|"*)
        log_error "host_volumes contains duplicate container path '${_container_path}'"
        exit 1
        ;;
    esac
    _seen_container_paths+="${_container_path}|"
    _vol_name="host-vol-${_vol_idx}"
    _escaped_container_path=$(yaml_escape_value "$_container_path")
    _escaped_host_path=$(yaml_escape_value "$_host_path")
    HOST_VOLUME_MOUNTS+="        - name: ${_vol_name}"$'\n'
    HOST_VOLUME_MOUNTS+="          mountPath: \"${_escaped_container_path}\""$'\n'
    if [ "$_vol_mode" = "ro" ]; then
      HOST_VOLUME_MOUNTS+="          readOnly: true"$'\n'
    fi
    HOST_VOLUME_DEFS+="    - name: ${_vol_name}"$'\n'
    HOST_VOLUME_DEFS+="      hostPath:"$'\n'
    HOST_VOLUME_DEFS+="        path: \"${_escaped_host_path}\""$'\n'
    if [ "$_vol_mode" = "ro" ]; then
      HOST_VOLUME_DEFS+="        type: Directory"$'\n'
    else
      HOST_VOLUME_DEFS+="        type: DirectoryOrCreate"$'\n'
    fi
    _vol_idx=$(( _vol_idx + 1 ))
  done
  HOST_VOLUME_MOUNTS="${HOST_VOLUME_MOUNTS%$'\n'}"
  HOST_VOLUME_DEFS="${HOST_VOLUME_DEFS%$'\n'}"
  log_info "Parsed host_volumes:"
  echo "${HOST_VOLUME_MOUNTS}" >&2
  echo "${HOST_VOLUME_DEFS}" >&2
fi

# A staged source_dir under a read-only NAS root cannot be extracted into;
# allow container-local paths, the run working directory, or explicit rw mounts.
if [ -n "$_canon_source_mount" ]; then
  _dest_rw=false
  case "$_canon_source_mount" in
    "/mnt/wl_nas/devops/${RUN_ID}-${RUN_ATTEMPT}"/*|"/wl_nas/devops/${RUN_ID}-${RUN_ATTEMPT}"/*) _dest_rw=true ;;
  esac
  _old_ifs="$IFS"
  IFS='|'
  for _rw in $_rw_container_paths; do
    [ -n "$_rw" ] || continue
    if [ "$_canon_source_mount" = "$_rw" ] || [[ "$_canon_source_mount" == "$_rw"/* ]]; then
      _dest_rw=true
    fi
  done
  IFS="$_old_ifs"
  if [ "$_dest_rw" = false ]; then
    for _def_entry in "${DEFAULT_NAS_VOLUMES[@]}"; do
      IFS='|' read -r _def_name _def_cpath _def_hpath <<< "$_def_entry"
      if _paths_overlap "$_canon_source_mount" "$_def_cpath"; then
        log_error "source_dir '${_canon_source_mount}' is under a read-only NAS root; use a container-local path, the run working directory, or an explicit :rw mount"
        exit 1
      fi
    done
  fi
fi

# --- Inject extraction of the source tarball from NAS ---
# SOURCE_STAGE_DIR is the tarball path as seen by the CPU runner (/wl_nas/devops/xxx/source.tar.gz).
# PPU pods access the same file through the default NAS mount (/mnt/wl_nas), so remap the path prefix.
if [ -n "$SOURCE_STAGE_DIR" ]; then
  # NAS path inside the CPU runner container /wl_nas → NAS path inside the PPU pod container /mnt/wl_nas.
  # Avoid patsub (${var/\/wl_nas\//...}): bash preserves the backslash in \/ within the replacement string.
  if [[ "$SOURCE_STAGE_DIR" == /wl_nas/* ]]; then
    TARBALL_PATH_IN_POD="/mnt/wl_nas/${SOURCE_STAGE_DIR#/wl_nas/}"
  else
    TARBALL_PATH_IN_POD="$SOURCE_STAGE_DIR"
  fi
  printf -v EXTRACT_CMD 'mkdir -p %q && tar xzf %q -C %q && cd %q' \
    "$SOURCE_MOUNT_PATH" "$TARBALL_PATH_IN_POD" "$SOURCE_MOUNT_PATH" "$SOURCE_MOUNT_PATH"
  SOURCE_PREPARE="${EXTRACT_CMD} || exit \$?"$'\n'
  COMMAND="${SOURCE_PREPARE}${COMMAND}"
  log_info "Source tarball extraction injected: ${TARBALL_PATH_IN_POD} → ${SOURCE_MOUNT_PATH}"
fi

if [ "$MASTER_MULTI" = true ]; then
  printf -v _setup_quoted '%q' "$SETUP_COMMAND"
  printf -v _command_quoted '%q' "$USER_COMMAND"
  if [ -n "$SOURCE_STAGE_DIR" ]; then
    COMMAND="$SOURCE_PREPARE"
  else
    COMMAND='cd -- "$SOURCE_DIR" || exit $?'$'\n'
  fi
  COMMAND+='export SOURCE_DIR="$PWD"'$'\n'
  COMMAND+="mkdir -p /run/cluster
printf '%s\\n' ${_setup_quoted} > /run/cluster/setup.sh
printf '%s\\n' ${_command_quoted} > /run/cluster/command.sh
exec /bin/bash /run/cluster-config/master-worker.sh"
elif [ -n "$SETUP_COMMAND" ]; then
  COMMAND="${SOURCE_PREPARE}set -e
${SETUP_COMMAND}
set +e
${USER_COMMAND}"
fi

if [ "$DMESG_POLICY" != "never" ]; then
  DMESG_DIR_IN_POD="/mnt/wl_nas/devops/dmesg/${RUN_ID}-${RUN_ATTEMPT}/${JOB_NAME}"
  DMESG_COLLECTOR=$(<"$(dirname "${BASH_SOURCE[0]}")/dmesg-collector.sh")
  COMMAND="${DMESG_COLLECTOR}
PPU_DMESG_DIR='${DMESG_DIR_IN_POD}'
export PPU_DMESG_DIR
_ppu_dmesg_begin
_ppu_worker_pid=''
_ppu_worker_signal() {
  trap - TERM INT
  [ -n \"\${_ppu_worker_pid:-}\" ] && kill -TERM \"\$_ppu_worker_pid\" 2>/dev/null
  wait \"\$_ppu_worker_pid\" 2>/dev/null
  _ppu_dmesg_end \"\$1\"
  exit \"\$1\"
}
trap '_ppu_worker_signal 143' TERM
trap '_ppu_worker_signal 130' INT
(
${COMMAND}
) &
_ppu_worker_pid=\$!
wait \"\$_ppu_worker_pid\"
_ppu_command_rc=\$?
trap - TERM INT
_ppu_dmesg_end \"\$_ppu_command_rc\"
exit \"\$_ppu_command_rc\""
  log_info "dmesg collection policy: ${DMESG_POLICY}; NAS path: /wl_nas/devops/dmesg/${RUN_ID}-${RUN_ATTEMPT}/${JOB_NAME}"
fi

SCRIPT_INDENTED=$(printf '%s\n' "$COMMAND" | sed 's/^/          /')

write_task_record() {
  TASK_DIR="/wl_nas/devops/ppu-dashboard/tasks"
  mkdir -p "$TASK_DIR" 2>/dev/null || true
  TASK_FILE="${TASK_DIR}/${JOB_NAME}.json"
  # Build the record with jq and publish atomically: a heredoc under `set -u` would
  # truncate the file to zero bytes if any field were unset, leaving an invalid JSON
  # that the dashboard silently skips.
  local tmp="${TASK_FILE}.tmp.$$"
  if jq -n \
    --arg run_id "$RUN_ID" \
    --arg run_attempt "$RUN_ATTEMPT" \
    --arg repo "$GITHUB_REPOSITORY" \
    --arg job_name "$JOB_NAME" \
    --arg github_job "$GITHUB_JOB_NAME" \
    --argjson workflow "$WORKFLOW_NAME_JSON" \
    --argjson job_matrix "$JOB_MATRIX_JSON" \
    --arg pod_name "${JOB_NAME}-worker-0" \
    --arg namespace "$NAMESPACE" \
    --arg board_type "$RECORD_BOARD_TYPE" \
    --argjson ppu_per_node "$NPROC" \
    --argjson nnodes "$NNODES" \
    --argjson ppu_total "$(( NNODES * NPROC ))" \
    --arg start_time "$(date +%Y-%m-%dT%H:%M:%S%z)" \
    '{run_id: $run_id, run_attempt: $run_attempt, repo: $repo, job_name: $job_name,
      github_job: $github_job, workflow: $workflow, job_matrix: $job_matrix,
      pod_name: $pod_name, namespace: $namespace, board_type: $board_type,
      ppu_per_node: $ppu_per_node, nnodes: $nnodes, ppu_total: $ppu_total,
      start_time: $start_time, status: "pending"}' > "$tmp" \
    && mv -f "$tmp" "$TASK_FILE"; then
    log_info "Task record written: ${TASK_FILE}"
  else
    rm -f "$tmp" 2>/dev/null || true
    log_error "Failed to write task record: ${TASK_FILE}"
  fi
}

SELECTED_RACKS="[]"
if [ -n "$RACK_COUNT" ]; then
  write_task_record
  while true; do
    if [ "$(date +%s)" -ge "$DEADLINE" ]; then
      log_error "Timed out waiting for ${RACK_COUNT} racks with enough matching nodes"
      FINAL_STATUS="timeout"
      exit 0
    fi
    SELECTED_RACKS=$(kube_request get nodes --selector="${NODE_QUERY_SELECTOR},icn-rack" -o json | jq -c \
      --argjson count "$RACK_COUNT" --argjson nnodes "$NNODES" --argjson nproc "$NPROC" '
      [.items[] |
        select(.spec.unschedulable != true) |
        select(any(.status.conditions[]?; .type == "Ready" and .status == "True")) |
        select(all(.spec.taints[]?;
          (.effect != "NoSchedule" and .effect != "NoExecute") or
          (.key == "node.kubernetes.io/not-ready" or .key == "node.kubernetes.io/unreachable" or
           .key == "node.kubernetes.io/memory-pressure" or .key == "node.kubernetes.io/disk-pressure" or
           .key == "node.kubernetes.io/pid-pressure" or .key == "node.kubernetes.io/unschedulable" or
           .key == "node.kubernetes.io/network-unavailable"))) |
        select((.metadata.labels["icn-rack"] // "") != "") |
        select((.status.allocatable["alibabacloud.com/ppu"] // "0" | tonumber) >= $nproc)] |
      group_by(.metadata.labels["icn-rack"]) |
      map({rack: .[0].metadata.labels["icn-rack"], nodes: length}) |
      sort_by(-.nodes, .rack) | .[:$count] |
      if length == $count and all(.[]; .nodes >= ($nnodes / $count | floor)) and
         ([.[] | select(.nodes >= ($nnodes / $count | ceil))] | length) >= ($nnodes % $count)
      then map(.rack) else [] end')
    if [ "$(printf '%s' "$SELECTED_RACKS" | jq length)" -eq "$RACK_COUNT" ]; then
      log_info "Selected ${RACK_COUNT} racks: ${SELECTED_RACKS} (candidate capacity, not a reservation)"
      break
    fi
    log_info "Waiting for ${RACK_COUNT} racks with enough matching nodes"
    WAIT_SECONDS=$(( DEADLINE - $(date +%s) ))
    [ "$WAIT_SECONDS" -gt "$POLL_INTERVAL" ] && WAIT_SECONDS=$POLL_INTERVAL
    if [ "$WAIT_SECONDS" -gt 0 ]; then
      sleep "$WAIT_SECONDS" &
      WAIT_PID=$!
      wait "$WAIT_PID"
      WAIT_PID=""
    fi
  done
fi

# --- Remove existing resources with the same name ---
log_info "Removing old resources with the same name, if any: $JOB_NAME"
kube_request delete pods -n "$NAMESPACE" -l "ppu-job=$JOB_NAME" --ignore-not-found=true --wait=false
if [ "$SINGLE_MODE" = false ]; then
  kube_request delete svc "$JOB_NAME" -n "$NAMESPACE" --ignore-not-found=true --wait=false
  kube_request delete podgroups.scheduling.x-k8s.io "$JOB_NAME" -n "$NAMESPACE" --ignore-not-found=true --wait=false
fi
WAIT_SECONDS=$(( DEADLINE - $(date +%s) ))
[ "$WAIT_SECONDS" -gt 3 ] && WAIT_SECONDS=3
[ "$WAIT_SECONDS" -gt 0 ] && sleep "$WAIT_SECONDS"
while true; do
  if [ "$(date +%s)" -ge "$DEADLINE" ]; then
    log_error "Job timeout reached while waiting for previous resources to disappear"
    FINAL_STATUS="timeout"
    exit 0
  fi
  OLD_PODS=$(kube_request get pods -n "$NAMESPACE" -l "ppu-job=$JOB_NAME" --no-headers -o custom-columns=NAME:.metadata.name)
  OLD_SERVICE=""
  OLD_PODGROUP=""
  if [ "$SINGLE_MODE" = false ]; then
    OLD_SERVICE=$(kube_request get svc "$JOB_NAME" -n "$NAMESPACE" --ignore-not-found=true -o name)
    OLD_PODGROUP=$(kube_request get podgroups.scheduling.x-k8s.io "$JOB_NAME" -n "$NAMESPACE" --ignore-not-found=true -o name)
  fi
  [ -z "$OLD_PODS$OLD_SERVICE$OLD_PODGROUP" ] && break
  WAIT_SECONDS=$(( DEADLINE - $(date +%s) ))
  [ "$WAIT_SECONDS" -gt 3 ] && WAIT_SECONDS=3
  [ "$WAIT_SECONDS" -gt 0 ] && sleep "$WAIT_SECONDS"
done

MASTER_SERVICE_OPTIONS=""
MASTER_POD_OPTIONS=""
MASTER_CONTAINER_OPTIONS=""
MASTER_VOLUME_MOUNTS=""
MASTER_VOLUME_DEFS=""
if [ "$MASTER_MULTI" = true ]; then
  source "$(dirname "${BASH_SOURCE[0]}")/prepare-master.sh"
  kube_request delete secret "${JOB_NAME}-ssh" -n "$NAMESPACE" --ignore-not-found=true --wait=false
  prepare_master_secret
  MASTER_SERVICE_OPTIONS="  publishNotReadyAddresses: true"
  # Runtime enforces POD_DEADLINE; Kubernetes allows ten seconds to publish its result.
  _pod_active_deadline=$((POD_DEADLINE - $(date +%s) + 10))
  [ "$_pod_active_deadline" -ge 1 ] || _pod_active_deadline=1
  MASTER_POD_OPTIONS="  automountServiceAccountToken: false
  activeDeadlineSeconds: ${_pod_active_deadline}"
  MASTER_CONTAINER_OPTIONS="      readinessProbe:
        exec:
          command: [\"/bin/bash\", \"-c\", \"test -f /run/cluster/ready\"]
        periodSeconds: 3"
  MASTER_VOLUME_MOUNTS="        - name: cluster-config
          mountPath: /run/cluster-config
          readOnly: true
        - name: cluster-runtime
          mountPath: /run/cluster"
fi

# --- Create Headless Service ---
if [ "$SINGLE_MODE" = false ]; then
  SVC_MANIFEST="$MANIFEST_DIR/service.yaml"
  cat > "$SVC_MANIFEST" <<SVC_EOF
apiVersion: v1
kind: Service
metadata:
  name: ${JOB_NAME}
  namespace: ${NAMESPACE}
spec:
  clusterIP: None
${MASTER_SERVICE_OPTIONS}
  selector:
    ppu-job: ${JOB_NAME}
  ports:
    - name: master
      port: ${MASTER_PORT}
      targetPort: ${MASTER_PORT}
SVC_EOF

  log_info "Creating Headless Service: $JOB_NAME"
  kube_request create -f "$SVC_MANIFEST"

  # --- Create PodGroup ---
  PG_MANIFEST="$MANIFEST_DIR/podgroup.yaml"
  cat > "$PG_MANIFEST" <<PG_EOF
apiVersion: scheduling.x-k8s.io/v1alpha1
kind: PodGroup
metadata:
  name: ${JOB_NAME}
  namespace: ${NAMESPACE}
spec:
  minMember: ${NNODES}
PG_EOF

  log_info "Creating PodGroup: $JOB_NAME (minMember=$NNODES)"
  kube_request create -f "$PG_MANIFEST"
else
  log_info "Single-card/multi-card mode: skipping Service/PodGroup creation"
fi

# --- Build Pod labels (include the pod-group label only in gang mode) ---
POD_LABELS="    ppu-job: ${JOB_NAME}"
if [ "$SINGLE_MODE" = false ]; then
  POD_LABELS="${POD_LABELS}"$'\n'"    scheduling.x-k8s.io/pod-group: ${JOB_NAME}"
fi
POD_LABELS="${POD_LABELS}"$'\n'"    app.kubernetes.io/managed-by: cluster-run"

POD_AFFINITY_YAML=""
if [ "$NNODES" -gt 1 ]; then
  POD_AFFINITY_YAML=$(cat <<AFFINITY_EOF
  affinity:
    podAntiAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
        - labelSelector:
            matchLabels:
              ppu-job: "${JOB_NAME}"
          topologyKey: kubernetes.io/hostname
AFFINITY_EOF
)
fi

TOPO_SPREAD_YAML=""
TOPO_NODE_MATCH_YAML="                operator: Exists"
if [ -n "$RACK_COUNT" ]; then
  TOPO_NODE_MATCH_YAML="                operator: In
                values: ${SELECTED_RACKS}"
fi
if [ -n "$TOPO_POLICY" ]; then
  if [ -z "$POD_AFFINITY_YAML" ]; then
    POD_AFFINITY_YAML="  affinity:"
  fi
  POD_AFFINITY_YAML+="
    nodeAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
        nodeSelectorTerms:
          - matchExpressions:
              - key: ${TOPO_LABEL}
${TOPO_NODE_MATCH_YAML}"
  if [ "$TOPO_POLICY" = same ] && [ "$NNODES" -gt 1 ]; then
    POD_AFFINITY_YAML+="
    podAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
        - labelSelector:
            matchLabels:
              ppu-job: \"${JOB_NAME}\"
          topologyKey: ${TOPO_LABEL}"
  elif [ "$TOPO_POLICY" = spread ]; then
    TOPO_SPREAD_YAML="  topologySpreadConstraints:
    - maxSkew: 1
      minDomains: ${RACK_COUNT:-2}
      topologyKey: ${TOPO_LABEL}
      whenUnsatisfiable: DoNotSchedule
      nodeAffinityPolicy: Honor
      nodeTaintsPolicy: Honor
      labelSelector:
        matchLabels:
          ppu-job: \"${JOB_NAME}\""
  fi
fi

# Generate NAS volumeMounts and volumes in the pod spec dynamically from DEFAULT_NAS_VOLUMES.
# Policy: roots are read-only; the run working directory and action-owned
# runtime directories below are the only default write mounts.
DEFAULT_NAS_VOLUME_MOUNTS=""
DEFAULT_NAS_VOLUME_DEFS=""
for _def_entry in "${DEFAULT_NAS_VOLUMES[@]}"; do
  IFS='|' read -r _vname _mpath _hpath <<< "$_def_entry"
  DEFAULT_NAS_VOLUME_MOUNTS+="        - name: ${_vname}"$'\n'
  DEFAULT_NAS_VOLUME_MOUNTS+="          mountPath: ${_mpath}"$'\n'
  DEFAULT_NAS_VOLUME_MOUNTS+="          readOnly: true"$'\n'
  DEFAULT_NAS_VOLUME_DEFS+="    - name: ${_vname}"$'\n'
  DEFAULT_NAS_VOLUME_DEFS+="      hostPath:"$'\n'
  DEFAULT_NAS_VOLUME_DEFS+="        path: ${_hpath}"$'\n'
  # DirectoryOrCreate: nodes without the NAS mount point must still start the
  # pod (empty ro dir); Directory would FailedMount them into ContainerCreating.
  DEFAULT_NAS_VOLUME_DEFS+="        type: DirectoryOrCreate"$'\n'
done
DEFAULT_NAS_VOLUME_MOUNTS="${DEFAULT_NAS_VOLUME_MOUNTS%$'\n'}"
DEFAULT_NAS_VOLUME_DEFS="${DEFAULT_NAS_VOLUME_DEFS%$'\n'}"

# Provision policy write directories on the runner side: kubelet-created
# DirectoryOrCreate dirs would be root-owned 0755 and unwritable for non-root
# workers. The runner has NAS write access; workers only get the mounts.
_run_dir_preexisting=false
[ -d "$RUN_DIR_HOST" ] && _run_dir_preexisting=true
mkdir -p "$RUN_DIR_HOST" 2>/dev/null || {
  log_error "Unable to create the run working directory on NAS"
  exit 1
}
if [ "$_run_dir_preexisting" = false ]; then
  chmod 0777 "$RUN_DIR_HOST" 2>/dev/null || log_warn "run working directory chmod skipped (non-owner)"
fi
[ -w "$RUN_DIR_HOST" ] || {
  log_error "Run working directory exists but is not writable by the runner"
  exit 1
}
# Best-effort: historical dmesg/runtime parents may be root-owned on NAS and
# deny the runner mkdir/chmod; the in-pod collector/prepare-master then create
# them as before (root workers), so provisioning must not block submission.
if [ "$DMESG_POLICY" != "never" ]; then
  _dmesg_host="/wl_nas/devops/dmesg/${RUN_ID}-${RUN_ATTEMPT}/${JOB_NAME}"
  if ! { mkdir -p "$_dmesg_host" && chmod 0777 "$_dmesg_host"; } 2>/dev/null; then
    log_warn "dmesg directory provisioning skipped (NAS DAC); collector creates it in-pod"
  fi
fi
if [ "$MASTER_MULTI" = true ]; then
  _runtime_host="/wl_nas/devops/runtime/master/${MASTER_JOB_ID}"
  if ! { mkdir -p "$_runtime_host" && chmod 0777 "$_runtime_host"; } 2>/dev/null; then
    log_warn "master runtime provisioning skipped (NAS DAC); prepare-master creates it runner-side"
  fi
fi

POLICY_VOLUME_MOUNTS=""
POLICY_VOLUME_DEFS=""
_append_policy_mount() {
  local _name=$1 _mpath=$2 _hpath=$3 _mode=$4 _type=${5:-}
  POLICY_VOLUME_MOUNTS+="        - name: ${_name}"$'\n'
  POLICY_VOLUME_MOUNTS+="          mountPath: ${_mpath}"$'\n'
  if [ "$_mode" = ro ]; then
    POLICY_VOLUME_MOUNTS+="          readOnly: true"$'\n'
  fi
  POLICY_VOLUME_DEFS+="    - name: ${_name}"$'\n'
  POLICY_VOLUME_DEFS+="      hostPath:"$'\n'
  POLICY_VOLUME_DEFS+="        path: ${_hpath}"$'\n'
  if [ -z "$_type" ]; then
    if [ "$_mode" = ro ]; then _type=Directory; else _type=DirectoryOrCreate; fi
  fi
  POLICY_VOLUME_DEFS+="        type: ${_type}"$'\n'
}
# Run-scoped working directory: default rw in both NAS views, no declaration needed.
_append_policy_mount cluster-run-dir-mnt "/mnt/wl_nas/devops/${RUN_ID}-${RUN_ATTEMPT}" "$RUN_DIR_HOST" rw
_append_policy_mount cluster-run-dir-direct "/wl_nas/devops/${RUN_ID}-${RUN_ATTEMPT}" "$RUN_DIR_HOST" rw
if [ "$MASTER_MULTI" = true ]; then
  _append_policy_mount cluster-master-runtime "/mnt/wl_nas/devops/runtime/master/${MASTER_JOB_ID}" "/wl_nas/devops/runtime/master/${MASTER_JOB_ID}" rw
fi
if [ "$DMESG_POLICY" != "never" ]; then
  _append_policy_mount cluster-dmesg "$DMESG_DIR_IN_POD" "/wl_nas/devops/dmesg/${RUN_ID}-${RUN_ATTEMPT}/${JOB_NAME}" rw
fi
if [ "$LAUNCH_MODE" = "master" ]; then
  _append_policy_mount cluster-ssh-cache /mnt/wl_nas/devops/cache/openssh /wl_nas/devops/cache/openssh ro DirectoryOrCreate
fi
POLICY_VOLUME_MOUNTS="${POLICY_VOLUME_MOUNTS%$'\n'}"
POLICY_VOLUME_DEFS="${POLICY_VOLUME_DEFS%$'\n'}"

MASTER_ADDR="${JOB_NAME}-worker-0.${JOB_NAME}.${NAMESPACE}.svc.cluster.local"
[ "$SINGLE_MODE" = true ] && MASTER_ADDR="127.0.0.1"

# --- Create N Pods in a loop ---
# Invalidate snapshots from any earlier submission using this job directory.
if [ -n "${INPUT_LOG_DIR:-}" ]; then
  bash "$_guard_script_dir/report-job.sh" --snapshot-clear 2>/dev/null || true
fi
# Mark submission only once a Pod exists, so a failed manifest or a rejected
# first create takes cleanup's no-workers clearing path instead of querying.
POD_ANNOTATIONS_YAML=""
if [ -n "${CLUSTER_RUN_INVOCATION_ID:-}" ]; then
  POD_ANNOTATIONS_YAML=$'\n'"  annotations:"$'\n'"    cluster-run.t-head.cn/invocation-id: \"${CLUSTER_RUN_INVOCATION_ID}\""
fi
for i in $(seq 0 $(( NNODES - 1 ))); do
  if [ "$MASTER_MULTI" = true ]; then
    MASTER_VOLUME_DEFS="    - name: cluster-runtime
      emptyDir:
        medium: Memory
        sizeLimit: 64Mi
    - name: cluster-config
      secret:
        secretName: ${JOB_NAME}-ssh
        defaultMode: 0400
        items:
$(master_secret_items "$i")"
  fi
  POD_MANIFEST="$MANIFEST_DIR/pod-worker-${i}.yaml"
  cat > "$POD_MANIFEST" <<POD_EOF
apiVersion: v1
kind: Pod
metadata:
  name: ${JOB_NAME}-worker-${i}
  namespace: ${NAMESPACE}${POD_ANNOTATIONS_YAML}
  labels:
${POD_LABELS}
    worker-index: "${i}"
spec:
  schedulerName: ppu-scheduler
  hostname: ${JOB_NAME}-worker-${i}
  subdomain: ${JOB_NAME}
  restartPolicy: Never
${MASTER_POD_OPTIONS}
${POD_AFFINITY_YAML}
${TOPO_SPREAD_YAML}
${NODE_SELECTOR_YAML}
${POD_LEVEL_OPTIONS_YAML}
  dnsConfig:
    options:
    - name: ndots
      value: "2"
    - name: single-request-reopen
    - name: attempts
      value: "3"
    - name: timeout
      value: "2"
  containers:
    - name: worker
      image: ${IMAGE}
      imagePullPolicy: IfNotPresent
      command: ["/bin/bash", "-c"]
      args:
        - |
${SCRIPT_INDENTED}
${MASTER_CONTAINER_OPTIONS}
      env:
        - name: NNODES
          value: "${NNODES}"
        - name: NPROC_PER_NODE
          value: "${NPROC}"
        - name: WORLD_SIZE
          value: "${NNODES}"
        - name: MASTER_PORT
          value: "${MASTER_PORT}"
        - name: LOCAL_RANK
          value: "0"
        - name: NODE_RANK
          value: "${i}"
        - name: RANK
          value: "${i}"
        - name: MASTER_ADDR
          value: "${MASTER_ADDR}"
        - name: LAUNCH_MODE
          value: "${LAUNCH_MODE}"
        - name: SOURCE_DIR
          value: "$(yaml_escape_value "$SOURCE_MOUNT_PATH")"
        - name: PPU_SSH_PORT
          value: "${SSH_PORT}"
        - name: PPU_DEADLINE
          value: "${POD_DEADLINE}"
        - name: POD_IP
          valueFrom:
            fieldRef:
              fieldPath: status.podIP
        - name: HOST_IP
          valueFrom:
            fieldRef:
              fieldPath: status.hostIP
        - name: POD_UID
          valueFrom:
            fieldRef:
              fieldPath: metadata.uid
        - name: NODE_NAME
          valueFrom:
            fieldRef:
              fieldPath: spec.nodeName
${PROXY_ENV_YAML}
${USER_ENV_YAML}
${EXTRA_ENV_YAML}
      resources:
        requests:
          alibabacloud.com/ppu: "${NPROC}"
        limits:
          alibabacloud.com/ppu: "${NPROC}"
${RESOURCE_LIMITS_YAML}
${SECURITY_CONTEXT_YAML}
      volumeMounts:
        - name: dshm
          mountPath: /dev/shm
${DEFAULT_NAS_VOLUME_MOUNTS}
${POLICY_VOLUME_MOUNTS}
${HOST_VOLUME_MOUNTS}
${MASTER_VOLUME_MOUNTS}
  volumes:
    - name: dshm
      emptyDir:
        medium: Memory
        sizeLimit: ${SHM_SIZE_LIMIT}
${DEFAULT_NAS_VOLUME_DEFS}
${POLICY_VOLUME_DEFS}
${HOST_VOLUME_DEFS}
${MASTER_VOLUME_DEFS}
POD_EOF

  log_info "Creating Pod: ${JOB_NAME}-worker-${i}"
  kube_request create -f "$POD_MANIFEST"
  if [ "$WORKERS_SUBMITTED" != true ]; then
    WORKERS_SUBMITTED=true
    set_output "workers_submitted" "true"
  fi
done

log_info "All ${NNODES} worker Pods submitted"

# --- Write the task record to NAS ---
if [ -z "${TASK_FILE:-}" ]; then
  write_task_record
fi

log_info "Waiting for PPU scheduling (shared job timeout: ${TIMEOUT}s)..."

FINAL_EXPIRY_CHECK_DONE=false
FINAL_EXPIRY_CHECK_ACTIVE=false

while true; do
  NOW=$(date +%s)
  ELAPSED=$(( NOW - START_TIME ))
  if [ "$NOW" -ge "$DEADLINE" ]; then
    if [ -z "$EXECUTION_TIMEOUT_MINUTES" ] || [ "$FINAL_EXPIRY_CHECK_DONE" = "true" ]; then
      log_error "PPU scheduling timed out after ${TIMEOUT}s"
      FINAL_STATUS="timeout"
      set_output "job_status" "$FINAL_STATUS"
      exit 0
    fi
    FINAL_EXPIRY_CHECK_DONE=true
    FINAL_EXPIRY_CHECK_ACTIVE=true
  fi

  POD_SNAPSHOT=$(kube_request get pods -n "$NAMESPACE" -l "ppu-job=$JOB_NAME" -o json)
  SCHEDULED=$(printf '%s' "$POD_SNAPSHOT" | jq '[.items[] | select(any(.status.conditions[]?; .type == "PodScheduled" and .status == "True"))] | length')
  if [ "$SCHEDULED" -eq "$NNODES" ]; then
    if [ -n "$EXECUTION_TIMEOUT_MINUTES" ]; then
      SCHEDULED_EPOCH=0
      _sched_count=0
      while IFS= read -r _sched_ts; do
        _sched_count=$(( _sched_count + 1 ))
        _ts_epoch=0
        if [ -n "$_sched_ts" ]; then
          _ts_epoch=$(date -d "$_sched_ts" +%s 2>/dev/null || echo 0)
        fi
        [ "$_ts_epoch" -gt 0 ] || _ts_epoch=$(date +%s)
        [ "$_ts_epoch" -gt "$SCHEDULED_EPOCH" ] && SCHEDULED_EPOCH=$_ts_epoch
      done < <(printf '%s' "$POD_SNAPSHOT" | jq -r '
        .items[] | ([.status.conditions[]? | select(.type == "PodScheduled" and .status == "True") | .lastTransitionTime] | first) // ""')
      if [ "$_sched_count" -ne "$NNODES" ] || [ "$SCHEDULED_EPOCH" -le 0 ]; then
        SCHEDULED_EPOCH=$(date +%s)
      fi
      if [ "$SCHEDULED_EPOCH" -ge "$DEADLINE" ]; then
        log_error "PPU scheduling timed out after ${TIMEOUT}s (scheduled_epoch=${SCHEDULED_EPOCH}, deadline=${DEADLINE})"
        FINAL_STATUS="timeout"
        set_output "job_status" "$FINAL_STATUS"
        exit 0
      fi
    fi
    if [ -f "${TASK_FILE:-}" ] && printf '%s' "$POD_SNAPSHOT" | jq -e 'any(.items[]; .status.phase == "Running" or .status.phase == "Succeeded")' >/dev/null; then
      (
        flock -w 5 9 || exit 0
        if jq -e '(.status == "pending" or .status == "scheduled") and ((.end_time // "") == "")' "$TASK_FILE" >/dev/null; then
          jq '.status = "running"' "$TASK_FILE" > "${TASK_FILE}.tmp" && mv "${TASK_FILE}.tmp" "$TASK_FILE"
        fi
      ) 9> "${TASK_FILE}.lock"
    fi
    if [ -n "$TOPO_POLICY" ]; then
      TOPO_MAP_FILE="$MANIFEST_DIR/node-topo.json"
      if kube_request get nodes -o json | jq -c --arg label "$TOPO_LABEL" '
        .items | map({key: .metadata.name, value: .metadata.labels[$label]}) | from_entries' > "$TOPO_MAP_FILE"; then
        printf '%s' "$POD_SNAPSHOT" | jq -r --slurpfile topo "$TOPO_MAP_FILE" --arg label "$TOPO_LABEL" '
          ($topo[0] // {}) as $map |
          .items[] | "Pod \(.metadata.name) -> Node: \(.spec.nodeName) (\($label)=\($map[.spec.nodeName] // "unknown"))"'
        TASK_TOPO=$(printf '%s' "$POD_SNAPSHOT" | jq -c --slurpfile topo "$TOPO_MAP_FILE" '
          ($topo[0] // {}) as $map |
          [.items | sort_by(.metadata.labels["worker-index"] | tonumber)[] | $map[.spec.nodeName] // ""]')
        set_output "task_${TOPO_KIND}s" "$TASK_TOPO"
      else
        log_warn "Could not read node ${TOPO_KIND} labels; printing node placement only"
        printf '%s' "$POD_SNAPSHOT" | jq -r '.items[] | "Pod \(.metadata.name) -> Node: \(.spec.nodeName)"'
      fi
    else
      printf '%s' "$POD_SNAPSHOT" | jq -r '.items[] | "Pod \(.metadata.name) -> Node: \(.spec.nodeName)"'
    fi
    if [ -n "$EXECUTION_TIMEOUT_MINUTES" ]; then
      [ "$SCHEDULED_EPOCH" -ge "$START_TIME" ] || SCHEDULED_EPOCH=$START_TIME
      if [ -n "$STARTUP_TIMEOUT_MINUTES" ]; then
        INITIAL_MONITOR_DEADLINE=$(( SCHEDULED_EPOCH + STARTUP_TIMEOUT ))
        log_info "Startup budget: ${STARTUP_TIMEOUT_MINUTES}min (${STARTUP_TIMEOUT}s) from scheduled_epoch=${SCHEDULED_EPOCH} (startup_deadline=${INITIAL_MONITOR_DEADLINE}); execution budget: ${EXECUTION_TIMEOUT_MINUTES}min (${EXEC_TIMEOUT}s) after container start"
      else
        INITIAL_MONITOR_DEADLINE=$(( SCHEDULED_EPOCH + EXEC_TIMEOUT ))
        log_info "Execution budget: ${EXECUTION_TIMEOUT_MINUTES}min (${EXEC_TIMEOUT}s) from scheduled_epoch=${SCHEDULED_EPOCH} (deadline=${INITIAL_MONITOR_DEADLINE}, pod_deadline=${POD_DEADLINE})"
      fi
      set_output "deadline" "$INITIAL_MONITOR_DEADLINE"
    fi
    FINAL_STATUS="scheduled"
    set_output "job_status" "$FINAL_STATUS"
    log_info "All ${NNODES} worker pods are scheduled"
    exit 0
  fi
  if [ "$FINAL_EXPIRY_CHECK_DONE" = "true" ]; then
    log_error "PPU scheduling timed out after ${TIMEOUT}s"
    FINAL_STATUS="timeout"
    set_output "job_status" "$FINAL_STATUS"
    exit 0
  fi

  if [ -f "${TASK_FILE:-}" ] && printf '%s' "$POD_SNAPSHOT" | jq -e 'any(.items[]; .status.phase == "Running" or .status.phase == "Succeeded")' >/dev/null; then
    (
      flock -w 5 9 || exit 0
      if jq -e '(.status == "pending" or .status == "scheduled") and ((.end_time // "") == "")' "$TASK_FILE" >/dev/null; then
        jq '.status = "running"' "$TASK_FILE" > "${TASK_FILE}.tmp" && mv "${TASK_FILE}.tmp" "$TASK_FILE"
      fi
    ) 9> "${TASK_FILE}.lock"
  fi

  FAILED=$(printf '%s' "$POD_SNAPSHOT" | jq '[.items[] | select(.status.phase == "Failed")] | length')
  if [ "$FAILED" -gt 0 ]; then
    log_error "A worker pod failed before all pods were scheduled"
    exit 0
  fi

  log_info "${ELAPSED}s/${TIMEOUT}s - queued=$(( NNODES - SCHEDULED )) scheduled=${SCHEDULED}/${NNODES}"
  printf '%s' "$POD_SNAPSHOT" | jq -r '
    .items[] | select(any(.status.conditions[]?; .type == "PodScheduled" and .status == "True") | not) |
    "  \(.metadata.name): \([.status.conditions[]? | select(.type == "PodScheduled") | .message] | first // "waiting for scheduling")"'
  WAIT_SECONDS=$(( DEADLINE - $(date +%s) ))
  [ "$WAIT_SECONDS" -gt "$POLL_INTERVAL" ] && WAIT_SECONDS=$POLL_INTERVAL
  if [ "$WAIT_SECONDS" -gt 0 ]; then
    sleep "$WAIT_SECONDS" &
    WAIT_PID=$!
    wait "$WAIT_PID"
    WAIT_PID=""
  fi
done
