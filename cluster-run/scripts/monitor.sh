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
LOG_DRAIN_TIMEOUT=5
STOP_GRACE_TICKS=3
JOB_NAME="${JOB_NAME:?}"
NAMESPACE="${INPUT_NAMESPACE:-default}"
NNODES="${INPUT_NNODES:-0}"
[ "$NNODES" -eq 0 ] && NNODES=1
START_TIME="${JOB_START_TIME:?}"
DEADLINE="${JOB_DEADLINE:?}"
POD_DEADLINE="${JOB_POD_DEADLINE:-$DEADLINE}"
EXEC_TIMEOUT_SECONDS="${JOB_EXEC_TIMEOUT_SECONDS:-}"
STARTUP_TIMEOUT_SET="${JOB_STARTUP_TIMEOUT_SET:-false}"
EXEC_ANCHORED=true
_started_count=0
LOG_STREAM_DEADLINE=$DEADLINE
if [ -n "$EXEC_TIMEOUT_SECONDS" ]; then
  if ! [[ "$EXEC_TIMEOUT_SECONDS" =~ ^[1-9][0-9]*$ ]]; then
    echo "::error::JOB_EXEC_TIMEOUT_SECONDS must be a positive integer when set" >&2
    exit 1
  fi
  EXEC_ANCHORED=false
  # The forked log streamer cannot see deadline changes. The parent still
  # stops it on timeout or cancellation; this cap allows it to survive startup.
  LOG_STREAM_DEADLINE=$POD_DEADLINE
fi
TASK_FILE="/wl_nas/devops/ppu-dashboard/tasks/${JOB_NAME}.json"
POD_W0="${JOB_NAME}-worker-0"
FINAL_STATUS="failed"
LOG_PID=""
LOG_STREAM_DIR=""
WAIT_PID=""
DRAIN_LOGS=false
LAUNCH_MODE="${INPUT_LAUNCH_MODE:-each-node}"
MASTER_MULTI=false
[ "$LAUNCH_MODE" != master ] || [ "$NNODES" -le 1 ] || MASTER_MULTI=true
SHUTDOWN_DEADLINE=$DEADLINE
# Master shutdown grace applies to execution, not to pulling worker images.
if [ "$MASTER_MULTI" = true ] && [ "$EXEC_ANCHORED" = true ]; then
  SHUTDOWN_DEADLINE=$((DEADLINE + 10))
fi
READY_WORKERS=" "
NOT_READY_SINCE=()

set_output() {
  if [ -n "${GITHUB_OUTPUT:-}" ]; then
    # In log_dir mode fd 3 is the unredirected console: mask internal handoff
    # values BEFORE they are written so a SIGKILL before the wrapper post-run
    # hook cannot leave later step env echoes unmasked.
    if [ -n "${INPUT_LOG_DIR:-}" ]; then
      case "$1" in
        master_runtime_dir|task_racks|task_pods|pod_queue|queue_reason)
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
set_output "job_status" "$FINAL_STATUS"

print_failed_worker_logs() {
  local pod collect_log details log_deadline remaining mode=${1:-}
  local -a log_pods=()
  while IFS=$'\t' read -r pod collect_log details; do
    [ -n "$pod" ] || continue
    printf 'Worker pod status: %s\n' "$details"
    if [ "$collect_log" = true ]; then
      log_pods+=("$pod")
    fi
  done < <(printf '%s' "$POD_SNAPSHOT" | jq -r --arg master "$POD_W0" --arg mode "$mode" --argjson exec_anchored "$EXEC_ANCHORED" '
    def container_states:
      map({name, waiting_reason: .state.waiting.reason,
        termination: (.state.terminated | if . == null then null else
          {reason, exit_code: .exitCode, signal, finished_at: .finishedAt} end)});
    .items | sort_by(.metadata.name)[] |
    (.status.phase == "Failed" or
      any(.status.initContainerStatuses[]?, .status.containerStatuses[]?;
        (.state.terminated.exitCode // 0) != 0) or
      ($mode == "early_exit" and .metadata.name != $master and .status.phase == "Succeeded")) as $collect_log |
    select($collect_log or .status.phase == "Unknown" or .metadata.deletionTimestamp != null or
      ($mode == "snapshot_only" and ($exec_anchored | not) and .status.phase == "Pending")) |
    {pod: .metadata.name, node: .spec.nodeName, phase: .status.phase, pod_reason: .status.reason,
     deleting: (.metadata.deletionTimestamp != null),
     init_containers: ((.status.initContainerStatuses // []) | container_states),
     containers: ((.status.containerStatuses // []) | container_states)} as $details |
    "\(.metadata.name)\t\($collect_log)\t\($details | tojson)"')
  [ "$mode" != snapshot_only ] && [ -n "${log_pods[0]:-}" ] || return 0
  log_deadline=$(( $(date +%s) + 10 ))
  for pod in "${log_pods[@]}"; do
    remaining=$(( log_deadline - $(date +%s) ))
    if [ "$remaining" -le 0 ]; then
      echo "Skipping remaining failed worker logs: shared collection budget exhausted"
      break
    fi
    echo "::group::Failed worker log: $pod"
    if ! timeout --signal=KILL "${remaining}s" \
      kubectl logs "$pod" -c worker -n "$NAMESPACE" --timestamps=true; then
      echo "Unable to read the failed worker log before cleanup: $pod"
    fi
    echo "::endgroup::"
  done
}

_wait_for_stop() {
  local ticks=$1
  shift
  while [ "$ticks" -gt 0 ] && kill -0 -- "$@" 2>/dev/null; do
    /bin/sleep 0.1
    ticks=$(( ticks - 1 ))
  done
}

_stop_children() {
  local pid
  local -a targets=()
  [ -z "$WAIT_PID" ] || targets+=("$WAIT_PID")
  [ -z "$LOG_PID" ] || targets+=("-$LOG_PID")
  if [ -n "${targets[0]:-}" ]; then
    if kill -0 -- "${targets[@]}" 2>/dev/null; then
      kill -TERM -- "${targets[@]}" 2>/dev/null || true
      _wait_for_stop "$STOP_GRACE_TICKS" "${targets[@]}"
      if kill -0 -- "${targets[@]}" 2>/dev/null; then
        kill -KILL -- "${targets[@]}" 2>/dev/null || true
        _wait_for_stop "$STOP_GRACE_TICKS" "${targets[@]}"
      fi
    fi
    # Only collect exit statuses; don't wait on a process still in the kernel.
    for pid in "$WAIT_PID" "$LOG_PID"; do
      if [ -n "$pid" ] && ! kill -0 "$pid" 2>/dev/null; then
        wait "$pid" 2>/dev/null || true
      fi
    done
  fi
  [ -z "$LOG_STREAM_DIR" ] || rm -rf -- "$LOG_STREAM_DIR" 2>/dev/null || true
}

# Bash job notifications can otherwise block on the same pipe as stdout.
_report_and_exit() {
  local report
  _stop_children
  # Do not re-enter finalization once reporting has begun.
  trap '' TERM INT
  # Let the reporter finalize outputs and the task record before writing to
  # the possibly full log sink. The separate fd 3 for masks stays untouched.
  report=$({
    JOB_STATUS="$FINAL_STATUS" JOB_START_TIME="$START_TIME" \
      bash "$_guard_script_dir/report-job.sh" || true
    [ "$FINAL_STATUS" != cancelled ] || echo "Workload monitoring cancelled"
  } 2>&1)
  [ -z "$report" ] || timeout --foreground --signal=KILL 1s cat <<< "$report" || true
  exit "$1"
} 2>/dev/null

_mark_cancelled() {
  FINAL_STATUS="cancelled"
  DRAIN_LOGS=false
  set_output "job_status" "$FINAL_STATUS"
}

_on_drain_signal() {
  trap '' TERM INT
  trap - EXIT
  _mark_cancelled
  _report_and_exit 130
}

_on_exit() {
  trap '_on_drain_signal' TERM INT
  trap - EXIT
  if [ "$DRAIN_LOGS" = true ] && [ -n "$LOG_PID" ]; then
    # Give the whole log group time to flush, reserving part of the same
    # wall-clock budget for TERM, KILL and reaping.
    _wait_for_stop "$(( LOG_DRAIN_TIMEOUT * 10 - 2 * STOP_GRACE_TICKS ))" "-$LOG_PID"
  fi
  _report_and_exit "$1"
}

_on_signal() {
  _mark_cancelled
  exit 130
}
trap '_on_exit "$?"' EXIT
trap '_on_signal' TERM INT

if [ "$MASTER_MULTI" = true ]; then
  echo "Streaming worker-0 logs; supervising ${NNODES} nodes until master completes"
else
  echo "Streaming worker-0 logs; waiting for all ${NNODES} worker pods to finish"
fi
stream_worker_logs() {
  local remaining phase
  while true; do
    remaining=$(( LOG_STREAM_DEADLINE - $(date +%s) ))
    [ "$remaining" -le 0 ] && break
    timeout --foreground --signal=TERM --kill-after=5s "${remaining}s" \
      kubectl logs "$POD_W0" -c worker -n "$NAMESPACE" -f --pod-running-timeout=5s &
    wait "$!" && break
    # Wait on a background query so the TERM trap need not wait for its API deadline.
    timeout --foreground --signal=KILL 10s \
      kubectl get pod "$POD_W0" -n "$NAMESPACE" -o jsonpath='{.status.phase}' > "$LOG_STREAM_DIR/phase" &
    wait "$!" || true
    IFS= read -r phase < "$LOG_STREAM_DIR/phase" || true
    case "$phase" in
      Succeeded|Failed)
        timeout --foreground --signal=TERM --kill-after=5s 10s kubectl logs "$POD_W0" -c worker -n "$NAMESPACE" &
        wait "$!" || true
        break
        ;;
    esac
    sleep 3 &
    wait "$!" || true
  done
}

# Bash job control creates one private process group, even without setsid.
# Disable it inside the group and use timeout --foreground to keep all children
# in that group. The FIFO lets the supervisor wait for the formatter separately.
_log_start_cancelled=false
trap '_log_start_cancelled=true' TERM INT
if LOG_STREAM_DIR=$(mktemp -d "${TMPDIR:-/tmp}/cluster-run-logs.XXXXXXXX") && mkfifo "$LOG_STREAM_DIR/stream"; then
  set -m
  (
    set +m
    trap - EXIT
    # All children also receive TERM. Reap them here when they cooperate; the
    # monitor will escalate if any are stuck (including the formatter's writes).
    trap 'trap "" TERM INT; wait; exit 0' TERM INT
    sed -u 's/^/[worker-0] /' < "$LOG_STREAM_DIR/stream" &
    formatter=$!
    stream_worker_logs > "$LOG_STREAM_DIR/stream"
    wait "$formatter" || true
  ) 2>/dev/null &
  LOG_PID=$!
  set +m
fi
trap '_on_signal' TERM INT
[ "$_log_start_cancelled" = false ] || _on_signal

while true; do
  NOW=$(date +%s)
  ELAPSED=$(( NOW - START_TIME ))
  REQUEST_SECONDS=$(( DEADLINE - NOW ))
  if [ "$REQUEST_SECONDS" -le 0 ]; then
    [ "$EXEC_ANCHORED" != true ] || FINAL_STATUS="timeout"
    REQUEST_SECONDS=$((SHUTDOWN_DEADLINE - NOW))
    [ "$REQUEST_SECONDS" -gt 0 ] || REQUEST_SECONDS=10
  fi
  [ "$REQUEST_SECONDS" -gt 10 ] && REQUEST_SECONDS=10
  if POD_SNAPSHOT=$(timeout --signal=KILL "${REQUEST_SECONDS}s" \
    kubectl get pods -n "$NAMESPACE" -l "ppu-job=$JOB_NAME" -o json); then
    NOW=$(date +%s)
  else
    rc=$?
    [ "$(date +%s)" -lt "$DEADLINE" ] || FINAL_STATUS="timeout"
    exit "$rc"
  fi
  if [ "$EXEC_ANCHORED" = false ]; then
    _started_count=0
    STARTED_EPOCH=0
    while IFS= read -r _ts; do
      [ -n "$_ts" ] || continue
      if _epoch=$(date -d "$_ts" +%s 2>/dev/null); then
        _started_count=$(( _started_count + 1 ))
        [ "$_epoch" -le "$STARTED_EPOCH" ] || STARTED_EPOCH=$_epoch
      fi
    done < <(printf '%s' "$POD_SNAPSHOT" | jq -r '
      .items[] | .status.containerStatuses[0].state |
      .running.startedAt // .terminated.startedAt // ""')

    # A poll at the deadline can still observe a start that happened on time.
    if [ "$_started_count" -eq "$NNODES" ] && [ "$STARTED_EPOCH" -gt 0 ] && [ "$STARTED_EPOCH" -lt "$DEADLINE" ]; then
      [ "$STARTED_EPOCH" -ge "$START_TIME" ] || STARTED_EPOCH=$START_TIME
      CANDIDATE_DEADLINE=$(( STARTED_EPOCH + EXEC_TIMEOUT_SECONDS ))
      [ "$CANDIDATE_DEADLINE" -le "$POD_DEADLINE" ] || CANDIDATE_DEADLINE=$POD_DEADLINE
      if [ "$STARTUP_TIMEOUT_SET" = true ] || [ "$CANDIDATE_DEADLINE" -gt "$DEADLINE" ]; then
        DEADLINE=$CANDIDATE_DEADLINE
      fi
      SHUTDOWN_DEADLINE=$DEADLINE
      [ "$MASTER_MULTI" != true ] || SHUTDOWN_DEADLINE=$((DEADLINE + 10))
      EXEC_ANCHORED=true
      echo "All ${NNODES} worker containers started (started_epoch=${STARTED_EPOCH}); execution deadline=${DEADLINE}"
    fi
  fi
  if [ "$MASTER_MULTI" = true ]; then
    POD_SNAPSHOT=$(printf '%s' "$POD_SNAPSHOT" | jq --argjson deadline "$DEADLINE" --argjson pod_deadline "$POD_DEADLINE" --arg prefix "${JOB_NAME}-worker-" '
      .items |= map(. as $pod |
        ((.status.containerStatuses[0].state.terminated.message // "" | fromjson?) // {}) as $message |
        . + {_cluster_timeout: (.status.reason == "DeadlineExceeded" or
          (($message | type) == "object" and $message.source == "cluster-master-runtime" and
           $message.outcome == "timeout" and ($message.deadline == $deadline or $message.deadline == $pod_deadline) and
           $message.rank == (($pod.metadata.name | ltrimstr($prefix) | tonumber?) // -1))),
          _cluster_command_finished_at:
            (if ($message | type) == "object" and $message.source == "cluster-master-runtime" and
                $message.outcome == "command" and ($message.deadline == $deadline or $message.deadline == $pod_deadline) and $message.rank == 0 and
                $pod.metadata.name == ($prefix + "0") and
                ($message.command_finished_at | type) == "string" and
                ($message.command_finished_at | test("^[0-9]{1,10}\\.[0-9]{9}$")) and
                $message.exit_code == $pod.status.containerStatuses[0].state.terminated.exitCode and
                ($message.exit_code | type) == "number" and $message.exit_code >= 0 and $message.exit_code <= 255 and
                $message.exit_code == ($message.exit_code | floor)
             then $message.command_finished_at else "" end)})')
  fi
  SUCCEEDED=$(printf '%s' "$POD_SNAPSHOT" | jq '[.items[] | select(.status.phase == "Succeeded")] | length')
  FAILED=$(printf '%s' "$POD_SNAPSHOT" | jq '[.items[] | select(.status.phase == "Failed" and ._cluster_timeout != true)] | length')
  TIMED_OUT=$(printf '%s' "$POD_SNAPSHOT" | jq '[.items[] | select(.status.phase == "Failed" and ._cluster_timeout == true)] | length')
  RUNNING=$(printf '%s' "$POD_SNAPSHOT" | jq '[.items[] | select(.status.phase == "Running")] | length')
  STARTING=$(printf '%s' "$POD_SNAPSHOT" | jq '[.items[] | select(.status.phase == "Pending")] | length')

  if [ -f "$TASK_FILE" ] && { [ "$RUNNING" -gt 0 ] || [ "$SUCCEEDED" -gt 0 ]; }; then
    (
      flock -w 5 9 || exit 0
      if jq -e '(.status == "pending" or .status == "scheduled") and ((.end_time // "") == "")' "$TASK_FILE" >/dev/null; then
        jq '.status = "running"' "$TASK_FILE" > "${TASK_FILE}.tmp" && mv "${TASK_FILE}.tmp" "$TASK_FILE"
      fi
    ) 9> "${TASK_FILE}.lock"
  fi

  MASTER_COMPLETED=0
  WORKER_COMPLETED=0
  if [ "$MASTER_MULTI" = true ]; then
    MASTER_COMPLETED=$(printf '%s' "$POD_SNAPSHOT" | jq --arg master "$POD_W0" '[.items[] | select(.metadata.name == $master and .status.phase == "Succeeded")] | length')
    WORKER_COMPLETED=$(printf '%s' "$POD_SNAPSHOT" | jq --arg master "$POD_W0" '[.items[] | select(.metadata.name != $master and .status.phase == "Succeeded")] | length')
    POD_COUNT=$(printf '%s' "$POD_SNAPSHOT" | jq '.items | length')
    if [ "$POD_COUNT" -ne "$NNODES" ]; then
      echo "::error::Master allocation lost a worker (expected=$NNODES actual=$POD_COUNT)"
      exit 0
    fi
    ABNORMAL=$(printf '%s' "$POD_SNAPSHOT" | jq '[.items[] | select(._cluster_timeout != true and (.metadata.deletionTimestamp != null or .status.phase == "Unknown" or (.status.phase != "Failed" and (any(.status.initContainerStatuses[]?; (.state.terminated.exitCode // 0) != 0) or any(.status.containerStatuses[]?; (.state.terminated.exitCode // 0) != 0)))))] | length')
    if [ "$ABNORMAL" -gt 0 ]; then
      echo "::error::Master allocation contains a deleting, unknown or initialization-failed pod"
      print_failed_worker_logs
      FINAL_STATUS="failed"
      exit 0
    fi
    while IFS='|' read -r name ready; do
      rank=${name##*-}
      if [ "$ready" = True ]; then
        case "$READY_WORKERS" in *" $name "*) ;; *) READY_WORKERS+="$name " ;; esac
        unset 'NOT_READY_SINCE[rank]'
      else
        case "$READY_WORKERS" in
          *" $name "*)
            [ -n "${NOT_READY_SINCE[$rank]:-}" ] || NOT_READY_SINCE[$rank]=$NOW
            if [ $((NOW - NOT_READY_SINCE[rank])) -ge 30 ]; then
              echo "::error::A previously ready worker remained unavailable for 30 seconds"
              exit 0
            fi
            ;;
        esac
      fi
    done < <(printf '%s' "$POD_SNAPSHOT" | jq -r --arg master "$POD_W0" '.items[] | select(.metadata.name != $master and .status.phase == "Running") | [.metadata.name, ([.status.conditions[]? | select(.type == "Ready") | .status] | first // "False")] | join("|")')
  fi

  if [ "$NOW" -ge "$DEADLINE" ]; then
    FINAL_STATUS="timeout"
    SUCCEEDED=0
    FAILED=0
    MASTER_COMPLETED=0
    WORKER_COMPLETED=0
    while IFS='|' read -r pod_name phase finished_at deadline_exit command_finished_at; do
      [ "$deadline_exit" != true ] || continue
      [ -n "$finished_at" ] || continue
      finished_epoch=$(date -d "$finished_at" +%s)
      if [ -n "$command_finished_at" ]; then
        command_seconds=${command_finished_at%%.*}
        command_fraction=${command_finished_at#*.}
        [ "$command_seconds" -le "$DEADLINE" ] && [ "$command_seconds" -le "$finished_epoch" ] || continue
        [ "$finished_epoch" -le "$SHUTDOWN_DEADLINE" ] || continue
        if [ "$finished_epoch" -eq "$SHUTDOWN_DEADLINE" ] && [[ "$finished_at" =~ \.([0-9]+) ]] \
          && [[ "${BASH_REMATCH[1]}" == *[1-9]* ]]; then continue; fi
        if [ "$command_seconds" -eq "$DEADLINE" ] && [[ "$command_fraction" == *[1-9]* ]]; then continue; fi
      else
        [ "$finished_epoch" -le "$DEADLINE" ] || continue
        if [ "$finished_epoch" -eq "$DEADLINE" ] && [[ "$finished_at" =~ \.([0-9]+) ]] \
          && [[ "${BASH_REMATCH[1]}" == *[1-9]* ]]; then continue; fi
      fi
      case "$phase" in
        Succeeded)
          # A successful exit does not make a start at the startup deadline on time.
          if [ "$EXEC_ANCHORED" = false ] && [ "$STARTED_EPOCH" -ge "$DEADLINE" ]; then continue; fi
          SUCCEEDED=$(( SUCCEEDED + 1 ))
          if [ "$pod_name" = "$POD_W0" ]; then
            MASTER_COMPLETED=1
          else
            WORKER_COMPLETED=$(( WORKER_COMPLETED + 1 ))
          fi
          ;;
        Failed) FAILED=$(( FAILED + 1 )) ;;
      esac
    done < <(printf '%s' "$POD_SNAPSHOT" | jq -r '.items[] | [.metadata.name, .status.phase, (.status.containerStatuses[0].state.terminated.finishedAt // ""), (._cluster_timeout // false), (._cluster_command_finished_at // "")] | join("|")')
  fi

  if [ "$MASTER_MULTI" = true ] && [ "$WORKER_COMPLETED" -gt 0 ]; then
    echo "::error::A worker SSH service exited before allocation cleanup"
    print_failed_worker_logs early_exit
    FINAL_STATUS="failed"
    exit 0
  fi
  COMPLETE=false
  if [ "$MASTER_MULTI" = true ]; then
    [ "$MASTER_COMPLETED" -eq 0 ] || COMPLETE=true
  elif [ "$SUCCEEDED" -eq "$NNODES" ]; then
    COMPLETE=true
  fi
  if [ "$COMPLETE" = true ] || [ "$FAILED" -gt 0 ]; then
    W0_PHASE=$(printf '%s' "$POD_SNAPSHOT" | jq -r --arg pod "$POD_W0" '.items[] | select(.metadata.name == $pod) | .status.phase')
    case "$W0_PHASE" in Succeeded|Failed) DRAIN_LOGS=true ;; esac
    if [ "$FAILED" -gt 0 ]; then
      echo "::error::Worker execution failed (failed=$FAILED)"
      print_failed_worker_logs
      FINAL_STATUS="failed"
      exit 0
    fi
    FINAL_STATUS="succeeded"
    if [ "$MASTER_MULTI" = true ]; then
      echo "Master completed successfully; worker services will be cleaned up"
    else
      echo "All worker pods succeeded"
    fi
    exit 0
  fi

  if [ "$MASTER_MULTI" = true ] && [ "$NOW" -ge "$DEADLINE" ] && [ "$NOW" -lt "$SHUTDOWN_DEADLINE" ] \
    && printf '%s' "$POD_SNAPSHOT" | jq -e --arg master "$POD_W0" 'any(.items[]; .metadata.name == $master and .status.phase == "Running")' >/dev/null; then
    WAIT_SECONDS=$((SHUTDOWN_DEADLINE - NOW))
    [ "$WAIT_SECONDS" -le 1 ] || WAIT_SECONDS=1
    sleep "$WAIT_SECONDS" &
    WAIT_PID=$!
    wait "$WAIT_PID"
    WAIT_PID=""
    continue
  fi

  if [ "$TIMED_OUT" -gt 0 ] && { [ "$EXEC_ANCHORED" = true ] || [ "$NOW" -lt "$DEADLINE" ]; }; then
    FINAL_STATUS="timeout"
    echo "::error::Master allocation reached its framework deadline"
    print_failed_worker_logs
    exit 0
  fi

  if [ "$NOW" -ge "$DEADLINE" ]; then
    if [ "$EXEC_ANCHORED" = false ]; then
      echo "::error::Worker container startup/image pull timed out before all containers started (started=${_started_count}/${NNODES})"
    else
      echo "::error::Workload exceeded the $(( DEADLINE - START_TIME ))s scheduling and execution budget"
    fi
    print_failed_worker_logs snapshot_only
    exit 0
  fi

  echo "${ELAPSED}s elapsed - starting=$STARTING running=$RUNNING succeeded=$SUCCEEDED failed=$FAILED"
  if [ "$STARTING" -gt 0 ]; then
    printf '%s' "$POD_SNAPSHOT" | jq -r '
      .items[] | select(.status.phase == "Pending") |
      "  \(.metadata.name): \(.status.containerStatuses[0].state.waiting.reason // "starting") \(.status.containerStatuses[0].state.waiting.message // "")"'
  fi
  WAIT_SECONDS=$(( DEADLINE - $(date +%s) ))
  [ "$WAIT_SECONDS" -gt "$POLL_INTERVAL" ] && WAIT_SECONDS=$POLL_INTERVAL
  if [ "$WAIT_SECONDS" -gt 0 ]; then
    sleep "$WAIT_SECONDS" &
    WAIT_PID=$!
    wait "$WAIT_PID"
    WAIT_PID=""
  fi
done
