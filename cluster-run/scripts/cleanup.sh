#!/usr/bin/env bash
set -uo pipefail

# cluster-run scripts are internal to the composite action. Bind the running script
# to the owning action directory so a wrapper composite action cannot bypass the
# action.yml environment contract by invoking these scripts directly.
_guard_script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
_guard_action_dir="$(cd "${GITHUB_ACTION_PATH:-/nonexistent}" 2>/dev/null && pwd || true)"
if [ -z "${GITHUB_ACTION_PATH:-}" ] || [ ! -f "${GITHUB_ACTION_PATH}/action.yml" ] || [ "$_guard_script_dir" != "${_guard_action_dir}/scripts" ]; then
  echo "::error::cluster-run must be invoked via 'uses: t-head/ci-infra/cluster-run@<ref>'; direct script invocation is not supported" >&2
  exit 1
fi

log_info()  { echo "[cleanup] $*"; }
log_warn()  { echo "[cleanup] [warn] $*"; }
log_error() { echo "::error::[cleanup] $*"; }

NAMESPACE="${INPUT_NAMESPACE:-default}"
JOB_NAME="${JOB_NAME:-}"
# cleanup_policy has been removed: always perform full cleanup.
NNODES="${INPUT_NNODES:-0}"
SOURCE_STAGE_DIR="${SOURCE_STAGE_DIR:-}"
LAUNCH_MODE="${INPUT_LAUNCH_MODE:-each-node}"
MASTER_RUNTIME_DIR="${MASTER_RUNTIME_DIR:-}"

# Resolve job name outputs job_name before any resources are created; an empty value means none exist yet.
if [ -z "$JOB_NAME" ]; then
  log_warn "job_name is unavailable; skipping cleanup"
  exit 0
fi

# Always remove the source tarball staged on NAS, regardless of cleanup_policy, since it is temporary transfer storage.
if [ -n "${SOURCE_STAGE_DIR:-}" ] && [ -f "$SOURCE_STAGE_DIR" ]; then
  log_info "Removing source tarball staged on NAS: $SOURCE_STAGE_DIR"
  rm -f "$SOURCE_STAGE_DIR"
  _parent_dir="$(dirname "$SOURCE_STAGE_DIR")"
  if [ -d "$_parent_dir" ] && [ -z "$(ls -A "$_parent_dir" 2>/dev/null)" ]; then
    rmdir "$_parent_dir" 2>/dev/null || true
  fi
fi

log_info "Performing full cleanup: $JOB_NAME (namespace=$NAMESPACE)"

# --- Update the task record ---
TASK_DIR="/wl_nas/devops/ppu-dashboard/tasks"
TASK_FILE="${TASK_DIR}/${JOB_NAME}.json"
(
  TASK_RECORD_LOCKED=false
  if [ -f "$TASK_FILE" ]; then
    exec 9> "${TASK_FILE}.lock"
    if flock -w 5 9; then
      TASK_RECORD_LOCKED=true
    else
      log_warn "Task record is locked; skipping its update"
    fi
  fi
  TASK_STATUS="${INPUT_JOB_STATUS:-}"
  if [ "$TASK_RECORD_LOCKED" = true ]; then
    RECORDED_STATUS=$(jq -r 'if (.end_time // "") != "" and (.status == "succeeded" or .status == "failed" or .status == "timeout" or .status == "cancelled") then .status else "" end' "$TASK_FILE")
    [ -z "$RECORDED_STATUS" ] || TASK_STATUS="$RECORDED_STATUS"
  fi
  case "$TASK_STATUS" in
    ""|unknown|pending|running|scheduled)
      if [ -f "$TASK_FILE" ]; then
        TASK_STATUS="$(jq -r '.status // empty' "$TASK_FILE")"
      fi
      ;;
  esac
  case "$TASK_STATUS" in
    ""|unknown|pending|running|scheduled)
      TASK_STATUS="failed"
      [ "${INPUT_WORKFLOW_STATUS:-}" = "cancelled" ] && TASK_STATUS="cancelled"
      ;;
  esac
  if [ -n "${GITHUB_OUTPUT:-}" ]; then
    echo "job_status=$TASK_STATUS" >> "$GITHUB_OUTPUT"
  fi
  if [ "$TASK_RECORD_LOCKED" = true ] && command -v jq >/dev/null 2>&1; then
    TASK_END_TIME="$(date +%Y-%m-%dT%H:%M:%S%z)"
    if jq --arg end_time "$TASK_END_TIME" --arg status "$TASK_STATUS" \
      '.end_time = (if (.end_time // "") == "" then $end_time else .end_time end) | .status = $status' \
      "$TASK_FILE" > "${TASK_FILE}.tmp" && mv "${TASK_FILE}.tmp" "$TASK_FILE"; then
      log_info "Task record updated: ${TASK_FILE} (status=${TASK_STATUS})"
    fi
  fi
)

POD_SELECTOR="ppu-job=$JOB_NAME"

# Apply a single time limit to cluster cleanup and keep a final force-delete allowance.
CLEANUP_TIMEOUT=60
FORCE_RESERVE=10
CLEANUP_START=$(date +%s)
CLEANUP_DEADLINE=$((CLEANUP_START + CLEANUP_TIMEOUT))
CLEANUP_CONFIRMED=true
PODS_CONFIRMED=false

kube_request() {
  local reserve=$1 remaining request_seconds
  shift
  remaining=$((CLEANUP_DEADLINE - $(date +%s) - reserve))
  [ "$remaining" -gt 0 ] || return 1
  request_seconds=$remaining
  [ "$request_seconds" -le 10 ] || request_seconds=10
  timeout --signal=KILL "${request_seconds}s" \
    kubectl "$@"
}

snapshot_kube_request() {
  local remaining
  remaining=$((CLEANUP_DEADLINE - $(date +%s) - FORCE_RESERVE))
  [ "$remaining" -gt 0 ] || return 1
  [ "$remaining" -le 5 ] || remaining=5
  timeout --signal=KILL "${remaining}s" kubectl "$@"
}

snapshot_dir_is_safe() {
  local _prefix="" _rest="${1#/}/"
  while [ -n "$_rest" ]; do
    _prefix="${_prefix}/${_rest%%/*}"
    _rest="${_rest#*/}"
    [ ! -L "$_prefix" ] || return 1
    if [ -e "$_prefix" ] && [ ! -d "$_prefix" ]; then
      return 1
    fi
  done
}

write_snapshot_json() {
  local _template=$1 _dest=$2 _json=$3 _tmp
  _tmp=$(mktemp "$_template") || return 1
  if printf '%s\n' "$_json" > "$_tmp" && chmod 0600 "$_tmp" \
    && [ ! -L "$_dest" ] && [ ! -d "$_dest" ] && mv -f -- "$_tmp" "$_dest"; then
    return 0
  fi
  rm -f -- "$_tmp"
  return 1
}

# The runner's exec stream can drop before report-job.sh publishes its snapshots.
capture_pre_cleanup_pod_snapshot() {
  [ -n "${INPUT_LOG_DIR:-}" ] || return 0
  case "$JOB_NAME" in ''|.|..|*[!A-Za-z0-9._-]*) return 0 ;; esac
  command -v jq >/dev/null 2>&1 && command -v kubectl >/dev/null 2>&1 || return 0
  local _clean_log_dir="$INPUT_LOG_DIR" _snap_dir _main_snapshot
  case "$_clean_log_dir" in /*) ;; *) return 0 ;; esac
  while [ "$_clean_log_dir" != / ] && [ "$_clean_log_dir" != "${_clean_log_dir%/}" ]; do
    _clean_log_dir="${_clean_log_dir%/}"
  done
  case "${_clean_log_dir}/" in *[[:cntrl:]]*|*/./*|*/../*|*//*) return 0 ;; esac
  _snap_dir="${_clean_log_dir}/${JOB_NAME}"
  _main_snapshot="$_snap_dir/pod-status.json"
  snapshot_dir_is_safe "$_snap_dir" || return 0
  if [ ! -L "$_main_snapshot" ] && [ -f "$_main_snapshot" ]; then return 0; fi

  (
    umask 077
    # with-log-dir.sh can run cleanup even when it rejects the private log path.
    if [ -n "${GITHUB_WORKSPACE:-}" ]; then
      _workspace=$(cd -P -- "$GITHUB_WORKSPACE" && pwd -P) || _workspace="$GITHUB_WORKSPACE"
      case "$_snap_dir/" in "${_workspace%/}/"*) exit 0 ;; esac
    fi

    _pods=$(snapshot_kube_request get pods -n "$NAMESPACE" -l "$POD_SELECTOR" -o json) || exit 0
    _pods=$(jq -c '.items[]' <<< "$_pods") || exit 0
    [ -n "$_pods" ] || exit 0

    snapshot_dir_is_safe "$_snap_dir" || exit 0
    mkdir -p -- "$_snap_dir" || exit 0
    [ ! -L "$_snap_dir" ] && [ -d "$_snap_dir" ] || exit 0
    # Reporting may have finished while the API request was in flight.
    if [ ! -L "$_main_snapshot" ] && [ -f "$_main_snapshot" ]; then exit 0; fi
    rm -f -- "$_main_snapshot" "$_snap_dir"/pod-status-worker-*.json "$_snap_dir/pod-events.json" || true

    while IFS= read -r _pod; do
      if _summary=$(jq -c '{pod: .metadata.name, node: .spec.nodeName, phase: .status.phase,
        pod_reason: .status.reason, deleting: (.metadata.deletionTimestamp != null),
        containers: ((.status.containerStatuses // []) | map({name, waiting_reason: .state.waiting.reason,
          termination: (.state.terminated | if . == null then null else {reason, exit_code: .exitCode, signal} end)}))}' <<< "$_pod"); then
        log_info "Pre-deletion pod snapshot (report-job snapshot missing): ${_summary}"
      fi
      _name=$(jq -r '.metadata.name // empty' <<< "$_pod") || continue
      _idx="${_name##*-worker-}"
      [ "$_idx" != "$_name" ] || continue
      case "$_idx" in ''|*[!0-9]*) continue ;; esac
      write_snapshot_json "$_snap_dir/.pod-status.XXXXXX" "$_snap_dir/pod-status-worker-${_idx}.json" "$_pod" || continue
      if [ "$_idx" = 0 ]; then
        write_snapshot_json "$_snap_dir/.pod-status.XXXXXX" "$_main_snapshot" "$_pod" || true
      fi
    done <<< "$_pods"

    _events=$(snapshot_kube_request get events -n "$NAMESPACE" -o json) || exit 0
    _events=$(jq -ce --arg job "$JOB_NAME" '[.items[] | select((.involvedObject.name // "") | startswith($job))]
      | sort_by(.lastTimestamp // .eventTime // .metadata.creationTimestamp // "") | .[-20:] | select(length > 0)' <<< "$_events") || exit 0
    snapshot_dir_is_safe "$_snap_dir" && [ -d "$_snap_dir" ] || exit 0
    write_snapshot_json "$_snap_dir/.pod-events.XXXXXX" "$_snap_dir/pod-events.json" "$_events"
  ) 2>/dev/null || true
}

cleanup_sleep() {
  local seconds=$1 reserve=$2 remaining
  remaining=$((CLEANUP_DEADLINE - $(date +%s) - reserve))
  [ "$remaining" -gt 0 ] || return 1
  [ "$seconds" -le "$remaining" ] || seconds=$remaining
  sleep "$seconds"
}

# Retry deletion to handle transient failures such as etcd NOSPACE.
kube_delete_retry() {
  local max_retries=3 delay=5 attempt resource delete_output
  local -a pending=("$@") failed=() delete_args=()
  for ((attempt=1; attempt<=max_retries; attempt++)); do
    failed=()
    for resource in "${pending[@]}"; do
      delete_args=("$JOB_NAME")
      [ "$resource" != pods ] || delete_args=(-l "$POD_SELECTOR")
      [ "$resource" != secret ] || delete_args=("${JOB_NAME}-ssh")
      if delete_output=$(kube_request "$FORCE_RESERVE" delete "$resource" "${delete_args[@]}" \
        -n "$NAMESPACE" --wait=false --ignore-not-found=true 2>&1); then
        [ -z "$delete_output" ] || log_info "$delete_output"
      else
        failed+=("$resource")
        log_warn "Could not delete ${resource}: ${delete_output}"
      fi
    done
    [ "${#failed[@]}" -ne 0 ] || return 0
    pending=("${failed[@]}")
    if [ "$attempt" -lt "$max_retries" ]; then
      log_warn "Deletion is unverified for ${pending[*]} (round ${attempt}); retrying in at most ${delay}s..."
      cleanup_sleep "$delay" "$FORCE_RESERVE" || break
    fi
  done
  log_warn "Deletion remains unconfirmed for ${pending[*]} after the available attempts or time budget."
  return 1
}

capture_pre_cleanup_pod_snapshot
log_info "Deleting pods: $JOB_NAME (namespace=$NAMESPACE)"
PENDING_RESOURCES=(pods)

# No Service or PodGroup exists for standalone workloads.
if [ "$NNODES" != "0" ]; then
  log_info "Deleting service: $JOB_NAME"
  log_info "Deleting podgroup: $JOB_NAME"
  PENDING_RESOURCES+=(svc podgroups.scheduling.x-k8s.io)
else
  log_info "Single-card/multi-card mode (nnodes=0): no service/podgroup to clean up; skipping."
fi
if [ "$LAUNCH_MODE" = master ] && [ "$NNODES" -gt 1 ]; then
  PENDING_RESOURCES+=(secret)
fi
kube_delete_retry "${PENDING_RESOURCES[@]}" || CLEANUP_CONFIRMED=false

log_info "Waiting for associated pods to terminate..."
FORCE_ATTEMPTED=false
while true; do
  REMAINING=$((CLEANUP_DEADLINE - $(date +%s)))
  [ "$REMAINING" -gt 0 ] || break

  if [ "$REMAINING" -le "$FORCE_RESERVE" ] && [ "$FORCE_ATTEMPTED" = false ]; then
    FORCE_ATTEMPTED=true
    log_warn "Pod removal is not confirmed; issuing a bounded force-delete request."
    if ! kube_request 0 delete pods -n "$NAMESPACE" -l "$POD_SELECTOR" \
      --force --grace-period=0 --wait=false --ignore-not-found=true 2>/dev/null; then
      CLEANUP_CONFIRMED=false
      log_warn "The force-delete request failed or reached the cleanup deadline."
    fi
    continue
  fi

  REQUEST_RESERVE=$FORCE_RESERVE
  [ "$FORCE_ATTEMPTED" = false ] || REQUEST_RESERVE=0
  if POD_LIST=$(kube_request "$REQUEST_RESERVE" get pods -n "$NAMESPACE" \
    -l "$POD_SELECTOR" --no-headers 2>/dev/null); then
    POD_COUNT=0
    while IFS= read -r pod_line; do
      if [ -n "$pod_line" ]; then POD_COUNT=$((POD_COUNT + 1)); fi
    done <<< "$POD_LIST"
    if [ "$POD_COUNT" -eq 0 ]; then
      PODS_CONFIRMED=true
      break
    fi
    ELAPSED=$(( $(date +%s) - CLEANUP_START ))
    echo "  Waiting for ${POD_COUNT} pods to terminate... (${ELAPSED}s/${CLEANUP_TIMEOUT}s)"
  else
    log_warn "Could not query pods; cleanup is unverified and will be checked again within the time limit."
  fi
  cleanup_sleep 5 "$REQUEST_RESERVE" || continue
done

if [ "$LAUNCH_MODE" = master ] && [ -n "$MASTER_RUNTIME_DIR" ]; then
  MASTER_RUNTIME_ROOT="/wl_nas/devops/runtime/master"
  runtime_name="${MASTER_RUNTIME_DIR#"$MASTER_RUNTIME_ROOT/"}"
  if [ "$PODS_CONFIRMED" = true ] && [[ "$runtime_name" =~ ^[a-z0-9][a-z0-9-]*$ ]] \
    && [[ "$runtime_name" == "$JOB_NAME-"* ]] \
    && [ "$MASTER_RUNTIME_DIR" = "$MASTER_RUNTIME_ROOT/$runtime_name" ] \
    && [ ! -L "$MASTER_RUNTIME_ROOT" ] && [ ! -L "$MASTER_RUNTIME_DIR" ]; then
    rm -rf -- "$MASTER_RUNTIME_DIR" || CLEANUP_CONFIRMED=false
  else
    log_warn "Master runtime directory removal was not safe or pods remain unconfirmed"
    CLEANUP_CONFIRMED=false
  fi
fi

if [ -d "/tmp/training-manifests" ]; then
  log_info "Removing temporary manifest files"
  rm -rf /tmp/training-manifests
fi

if [ "$CLEANUP_CONFIRMED" = true ] && [ "$PODS_CONFIRMED" = true ]; then
  log_info "All associated pods have terminated."
  log_info "Cleanup complete: $JOB_NAME"
else
  log_warn "Cleanup ended without confirmed cluster resource removal: $JOB_NAME. Finalizers may still retain pods; they were left untouched."
  if [ "$LAUNCH_MODE" = master ]; then
    log_error "Master resources were not fully removed; check Secret permissions and remaining pods"
    exit 1
  fi
fi
