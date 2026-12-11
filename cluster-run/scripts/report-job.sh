#!/usr/bin/env bash
set -euo pipefail

# Best-effort fallback on runners without Python. Pins the checked job directory as
# cwd and uses an exclusive 0700 mktemp -d staging subdir under umask 077, but
# unlike the Python dir_fd implementation does not claim kernel directory-fd binding
# against concurrent directory entry replacement inside a shared writable directory.
pod_snapshot_jq() {
  local mode=$1 budget=$2 namespace=$3 stamp=$4 invocation_id=${5:-}
  local dir=${INPUT_LOG_DIR:-} job=${JOB_NAME:-} workspace part path=""
  local status_file=pod-status.json events_file=pod-events.json stamp_file=.pod-snapshot-stamp
  local pods events workers index pod worker_zero="" deadline
  local LC_ALL=C CDPATH=""
  local -a parts=()

  snapshot_clear() {
    local file
    for file in "$stamp_file" "$events_file" "$status_file" pod-status-worker-*.json; do
      if [ -L "$file" ] || [ -f "$file" ]; then
        rm -f -- "$file" || return 1
      fi
    done
  }

  snapshot_current() {
    local actual="" has_worker=false file
    if [ -z "$stamp" ]; then
      [ ! -L "$status_file" ] && [ -f "$status_file" ]
      return
    fi
    [ ! -L "$stamp_file" ] && [ -f "$stamp_file" ] || return 1
    if [ ! -L "$status_file" ] && [ -f "$status_file" ]; then
      has_worker=true
    else
      for file in pod-status-worker-*.json; do
        if [ ! -L "$file" ] && [ -f "$file" ]; then
          has_worker=true
          break
        fi
      done
    fi
    [ "$has_worker" = true ] || return 1
    # Read to EOF without dropping trailing newlines or accepting NUL bytes.
    if IFS= read -r -d '' actual < "$stamp_file"; then
      return 1
    fi
    [ "$actual" = "$stamp" ]
  }

  snapshot_write() {
    local file=$1 data=$2 stage_dir
    local -a move=(-f)
    case "$OSTYPE" in linux*) move+=(-T) ;; darwin*) move+=(-h) ;; esac
    # Write inside a fresh 0700 staging directory under umask 077 so the
    # payload path cannot be replaced in a shared task directory before write.
    stage_dir=$(mktemp -d .pod-snapdir-XXXXXXXX) || return 1
    if printf '%s' "$data" > "$stage_dir/payload" &&
       [ ! -L "$file" ] && [ ! -d "$file" ] && mv "${move[@]}" -- "$stage_dir/payload" "$file"; then
      rmdir -- "$stage_dir" 2>/dev/null || rm -rf -- "$stage_dir" 2>/dev/null || true
      return 0
    fi
    rm -rf -- "$stage_dir"
    return 1
  }

  snapshot_items() {
    local resource=$1 seconds
    shift
    seconds=$(jq -n --argjson deadline "$deadline" '[($deadline - now), 5] | min | select(. > 0)') || return 1
    [ -n "$seconds" ] || return 1
    timeout --signal=KILL --foreground "${seconds}s" \
      kubectl get "$resource" -n "$namespace" "$@" -o json | jq -ce '.items | arrays'
  }

  if [ "$mode" != clear ] && ! command -v jq >/dev/null 2>&1; then
    return 0
  fi
  if [ "$mode" = capture ]; then
    deadline=$(jq -n --arg budget "$budget" 'now + ($budget | tonumber)')
  fi
  case "$job" in ''|.|..|*[!A-Za-z0-9._-]*) return 1 ;; esac
  case "$dir" in /*) ;; *) return 1 ;; esac
  while [ "$dir" != "${dir%/}" ]; do dir=${dir%/}; done
  case "$dir/" in /|*//*|*/./*|*/../*|*[[:cntrl:]]*) return 1 ;; esac
  case "$OSTYPE:$dir" in
    darwin*:/tmp|darwin*:/tmp/*|darwin*:/var|darwin*:/var/*) dir=/private$dir ;;
  esac
  dir=$dir/$job
  if [ -n "${GITHUB_WORKSPACE:-}" ]; then
    workspace=$(cd -P -- "$GITHUB_WORKSPACE" && pwd -P) || return 1
    case "$dir" in "$workspace"|"${workspace%/}"/*) return 1 ;; esac
  fi
  umask 077
  IFS=/ read -ra parts <<< "${dir#/}"
  cd /
  for part in "${parts[@]}"; do
    path=$path/$part
    [ ! -L "./$part" ] || return 1
    if [ ! -d "./$part" ]; then
      [ ! -e "./$part" ] || return 1
      [ "$mode" != clear ] || return 0
      mkdir -- "./$part"
    fi
    [ ! -L "./$part" ] && cd -P -- "./$part" && [ "$PWD" = "$path" ] || return 1
  done

  if [ "$mode" = clear ]; then
    snapshot_clear
    return
  elif [ "$mode" = capture ]; then
    if snapshot_current; then return 0; fi
    pods=$(snapshot_items pods -l "ppu-job=$job") || return 0
    if [ -n "$invocation_id" ]; then
      pods=$(jq -ce --arg inv "$invocation_id" '
        [.[] | select(((.metadata.annotations["cluster-run.t-head.cn/invocation-id"] // "") == "")
          or (.metadata.annotations["cluster-run.t-head.cn/invocation-id"] == $inv))]' <<< "$pods") || return 0
    fi
    if snapshot_current; then return 0; fi
  else
    pods=$(jq -ce '.items | arrays')
  fi

  snapshot_clear
  if [ "$mode" = capture ]; then
    jq -r '.[] | "[cleanup] Pre-deletion pod snapshot (report-job snapshot missing): " + ({
      pod: .metadata.name, node: .spec.nodeName, phase: .status.phase, pod_reason: .status.reason,
      deleting: (.metadata.deletionTimestamp != null),
      containers: [ .status.containerStatuses[]? | {
        name, waiting_reason: .state.waiting.reason,
        termination: (.state.terminated | if . == null then null else
          {reason, exit_code: .exitCode, signal} end)
      } ]
    } | tojson)' <<< "$pods"
  fi
  workers=$(jq -r '.[] | (.metadata.name // "" | capture("-worker-(?<index>[0-9]+)\\z").index) as $index
    | "\($index)\t\(.)"' <<< "$pods")
  while IFS=$'\t' read -r index pod; do
    [ -n "$index" ] || continue
    snapshot_write "pod-status-worker-$index.json" "$pod"$'\n'
    if [ "$index" = 0 ]; then worker_zero=$pod; fi
  done <<< "$workers"
  if [ -n "$stamp" ] && [ -n "$workers" ]; then snapshot_write "$stamp_file" "$stamp"; fi
  if [ -n "$worker_zero" ]; then snapshot_write "$status_file" "$worker_zero"$'\n'; fi

  if [ "$mode" = capture ] && events=$(snapshot_items events); then
    events=$(jq -cs --arg job "$job" '
      (reduce (.[0][] | select(.metadata.name | type == "string")) as $pod
        ({}; .[$pod.metadata.name] = ($pod.metadata.uid // ""))) as $uids
      | ($job + "-worker-") as $prefix
      | [.[1][] | .involvedObject as $ref | $ref.name as $name
        | select($name | type == "string")
        | ($name | startswith($prefix) and (ltrimstr($prefix) | test("^[0-9]+\\z"))) as $is_worker
        | select($name == $job or $name == ($job + "-ssh") or ($uids | has($name)) or $is_worker)
        | ($uids[$name] // "") as $uid
        | ($ref.uid // "") as $ev_uid
        | select(
            $ev_uid == ""
            or (
              if ($is_worker or ($ref.kind == "Pod") or ($uids | has($name)))
              then ($uid != "" and $ev_uid == $uid)
              else true
              end
            )
          )]
      | sort_by([.lastTimestamp, .eventTime, .metadata.creationTimestamp]
        | map(select(type == "string" and length > 0)) | first // "") | .[-20:]' <<< "$pods"$'\n'"$events")
    snapshot_write "$events_file" "$events"$'\n'
  fi
}

# Share the snapshot filesystem operations with submit and cleanup. In capture
# mode the outer timeout bounds even directory traversal, parsing and writes.
pod_snapshot() {
  local mode=$1 budget=$2 namespace=${3:-}
  local run_id=${GITHUB_RUN_ID:-} attempt=${GITHUB_RUN_ATTEMPT:-} invocation_id=${CLUSTER_RUN_INVOCATION_ID:-}
  local stamp=""
  if [ -n "$invocation_id" ]; then
    stamp="$run_id:$attempt:$invocation_id"
  elif [ -n "$run_id" ]; then
    stamp="$run_id:$attempt"
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    timeout --signal=KILL "${budget}s" bash -euo pipefail -c \
      "$(declare -f pod_snapshot_jq)"$'\npod_snapshot_jq "$@"' report-job.sh "$mode" "$budget" "$namespace" "$stamp" "$invocation_id"
    return
  fi
  timeout --signal=KILL "${budget}s" python3 -I -B -c '
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import time

mode, budget, log_dir, job, stamp, invocation_id, namespace = sys.argv[1:]
deadline = time.monotonic() + float(budget)
stamp = stamp.encode() if stamp else None
status_file = "pod-status.json"
events_file = "pod-events.json"
stamp_file = ".pod-snapshot-stamp"


def open_snapshot_dir(create):
    parts = log_dir.rstrip("/").split("/")
    if (parts[0] or len(parts) < 2 or any(p in ("", ".", "..") for p in parts[1:])
            or any(ord(c) < 32 or ord(c) == 127 for c in log_dir)):
        raise ValueError("unsafe log directory")
    if job in (".", "..") or not re.fullmatch(r"[A-Za-z0-9._-]+", job):
        raise ValueError("unsafe job name")
    # Normalize only the system aliases on macOS, not symlinks in the
    # caller-provided log path. Every hop below is opened without following links.
    if sys.platform == "darwin" and parts[1] in ("tmp", "var"):
        parts.insert(1, "private")
    parts.append(job)
    workspace = os.environ.get("GITHUB_WORKSPACE")
    if workspace:
        workspace = os.path.realpath(workspace)
        if os.path.commonpath((workspace, "/".join(parts))) == workspace:
            raise ValueError("snapshot directory inside workspace")

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    dfd = os.open("/", flags)
    try:
        for part in parts[1:]:
            try:
                child = os.open(part, flags, dir_fd=dfd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, mode=0o700, dir_fd=dfd)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=dfd)
            os.close(dfd)
            dfd = child
        if not stat.S_ISDIR(os.fstat(dfd).st_mode):
            raise ValueError("not a snapshot directory")
        return dfd
    except BaseException:
        os.close(dfd)
        raise


def unlink(dfd, name):
    try:
        os.unlink(name, dir_fd=dfd)
    except FileNotFoundError:
        pass


def clear(dfd):
    for name in (stamp_file, events_file, status_file):
        unlink(dfd, name)
    for name in os.listdir(dfd):
        if name.startswith("pod-status-worker-") and name.endswith(".json"):
            unlink(dfd, name)


def write(dfd, name, data):
    tmp = ".pod-snapshot-" + secrets.token_hex(16)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(tmp, flags, 0o600, dir_fd=dfd)
    try:
        with os.fdopen(fd, "wb") as out:
            os.fchmod(out.fileno(), 0o600)
            out.write(data)
        os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    except BaseException:
        unlink(dfd, tmp)
        raise


def write_json(dfd, name, data):
    write(dfd, name, (json.dumps(data, separators=(",", ":")) + "\n").encode())


def is_current(dfd):
    try:
        def regular(name):
            try:
                return stat.S_ISREG(os.stat(name, dir_fd=dfd, follow_symlinks=False).st_mode)
            except FileNotFoundError:
                return False

        if stamp is None:
            return regular(status_file)
        if not regular(stamp_file):
            return False
        has_worker = regular(status_file) or any(
            name.startswith("pod-status-worker-") and name.endswith(".json") and regular(name)
            for name in os.listdir(dfd)
        )
        if not has_worker:
            return False
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(stamp_file, flags, dir_fd=dfd), "rb") as f:
            return stat.S_ISREG(os.fstat(f.fileno()).st_mode) and f.read(len(stamp) + 1) == stamp
    except OSError:
        return False


def pod_summary(pod):
    metadata = pod.get("metadata") or {}
    status = pod.get("status") or {}
    containers = []
    for container in status.get("containerStatuses") or []:
        state = container.get("state") or {}
        terminated = state.get("terminated")
        containers.append({"name": container.get("name"),
                           "waiting_reason": (state.get("waiting") or {}).get("reason"),
                           "termination": None if terminated is None else {
                               "reason": terminated.get("reason"), "exit_code": terminated.get("exitCode"),
                               "signal": terminated.get("signal")}})
    return {"pod": metadata.get("name"), "node": (pod.get("spec") or {}).get("nodeName"),
            "phase": status.get("phase"), "pod_reason": status.get("reason"),
            "deleting": metadata.get("deletionTimestamp") is not None, "containers": containers}


def publish_pods(dfd, pods):
    worker_zero = None
    published = False
    for pod in pods:
        name = (pod.get("metadata") or {}).get("name") or ""
        if mode == "capture":
            print("[cleanup] Pre-deletion pod snapshot (report-job snapshot missing): "
                  + json.dumps(pod_summary(pod), separators=(",", ":")), flush=True)
        worker = re.search(r"-worker-([0-9]+)\Z", name)
        if worker:
            index = worker[1]
            write_json(dfd, f"pod-status-worker-{index}.json", pod)
            published = True
            if index == "0":
                worker_zero = pod
    if published and stamp is not None:
        write(dfd, stamp_file, stamp)
    # Publish the canonical snapshot last so it never marks a partial report.
    if worker_zero is not None:
        write_json(dfd, status_file, worker_zero)


def kube_items(resource, *options):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    try:
        # Keep kubectl in the outer timeout process group too, so it cannot
        # outlive the total capture budget while its per-request timer runs.
        data = subprocess.check_output(["timeout", "--signal=KILL", "--foreground", f"{min(5, remaining)}s",
                                        "kubectl", "get", resource, "-n", namespace, *options, "-o", "json"])
        items = json.loads(data)["items"]
        return items if isinstance(items, list) else None
    except (subprocess.CalledProcessError, OSError, ValueError, KeyError, TypeError):
        return None


def publish_events(dfd, events, pods):
    metadata = (pod.get("metadata") or {} for pod in pods)
    pod_uids = {meta.get("name"): meta.get("uid") for meta in metadata if isinstance(meta.get("name"), str)}
    names = set(pod_uids) | {job, f"{job}-ssh"}
    worker_name = re.compile(rf"{re.escape(job)}-worker-\d+")
    matched = []
    for event in events:
        ref = event.get("involvedObject") or {}
        name = ref.get("name")
        if not isinstance(name, str):
            continue
        is_worker = bool(worker_name.fullmatch(name))
        if not (name in names or is_worker):
            continue
        ev_uid = ref.get("uid")
        if ev_uid and (is_worker or ref.get("kind") == "Pod" or name in pod_uids):
            expected_uid = pod_uids.get(name)
            if not expected_uid or ev_uid != expected_uid:
                continue
        matched.append(event)
    matched.sort(key=lambda e: e.get("lastTimestamp") or e.get("eventTime")
                 or (e.get("metadata") or {}).get("creationTimestamp") or "")
    write_json(dfd, events_file, matched[-20:])


def snapshot():
    dfd = open_snapshot_dir(create=mode != "clear")
    try:
        if mode == "clear":
            clear(dfd)
            return
        if mode == "capture":
            if is_current(dfd):
                return
            pods = kube_items("pods", "-l", f"ppu-job={job}")
            # Reporting may have completed during the request. Recheck on the
            # same directory descriptor, not by reopening the log path.
            if pods is None or is_current(dfd):
                return
            if invocation_id:
                pods = [
                    pod for pod in pods
                    if not (
                        isinstance(pod, dict)
                        and ((pod.get("metadata") or {}).get("annotations") or {}).get("cluster-run.t-head.cn/invocation-id")
                        and ((pod.get("metadata") or {}).get("annotations") or {}).get("cluster-run.t-head.cn/invocation-id") != invocation_id
                    )
                ]
        else:
            pods = json.load(sys.stdin)["items"]
        clear(dfd)
        publish_pods(dfd, pods)
        if mode == "capture":
            events = kube_items("events")
            if events is not None:
                publish_events(dfd, events, pods)
    finally:
        os.close(dfd)


snapshot()
' "$mode" "$budget" "$INPUT_LOG_DIR" "$JOB_NAME" "$stamp" "$invocation_id" "$namespace"
}

case "${1:-}" in
  --snapshot-clear) pod_snapshot clear 12; exit ;;
  --snapshot-capture) pod_snapshot capture "$2" "$3"; exit ;;
esac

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

JOB_NAME="${JOB_NAME:?}"
NAMESPACE="${INPUT_NAMESPACE:-default}"
NPROC="${INPUT_NPROC_PER_NODE:-1}"
START_TIME="${JOB_START_TIME:?}"
FINAL_STATUS="${JOB_STATUS:?}"
TASK_FILE="/wl_nas/devops/ppu-dashboard/tasks/${JOB_NAME}.json"
set_output "job_status" "$FINAL_STATUS"
METRICS_END_EPOCH=$(date +%s)
METRICS_END_TIME=$(date +%Y-%m-%dT%H:%M:%S%z)
DURATION=$(( METRICS_END_EPOCH - START_TIME ))
set_output "duration_seconds" "$DURATION"
if [ "${WORKERS_SUBMITTED:-true}" = false ]; then
  POD_SNAPSHOT='{"items":[]}'
else
  POD_SNAPSHOT=$(timeout --signal=KILL 10s kubectl get pods -n "$NAMESPACE" -l "ppu-job=$JOB_NAME" -o json)
fi

# Best-effort pre-deletion worker Pod snapshots for log_dir consumers (imageID
# provenance checks, OOM/eviction triage). Never blocks reporting or cleanup.
if [ -n "${INPUT_LOG_DIR:-}" ]; then
  printf '%s' "$POD_SNAPSHOT" | pod_snapshot publish 12 2>/dev/null || true
fi

QUEUE_START_EPOCH=0
QUEUE_END_EPOCH=0
QUEUE_DURATION_SECONDS=0
UNSCHEDULED_PODS=0
LONG_QUEUE_PODS=0
POD_QUEUE=""
OCCUPIED_PPU_CARD_SECONDS=0
EXECUTION_PPU_CARD_SECONDS=0

while IFS='|' read -r _pod_name _created_at _scheduled_at _started_at _finished_at; do
  [ -z "$_pod_name" ] && continue

  _created_epoch=$(date -d "$_created_at" +%s 2>/dev/null || echo 0)
  if [ "$_created_epoch" -gt 0 ]; then
    if [ "$QUEUE_START_EPOCH" -eq 0 ] || [ "$_created_epoch" -lt "$QUEUE_START_EPOCH" ]; then
      QUEUE_START_EPOCH=$_created_epoch
    fi
    _pod_queue_end_epoch=$METRICS_END_EPOCH
    if [ -n "$_scheduled_at" ]; then
      _pod_queue_end_epoch=$(date -d "$_scheduled_at" +%s 2>/dev/null || echo "$METRICS_END_EPOCH")
    fi
    [ "$_pod_queue_end_epoch" -gt "$QUEUE_END_EPOCH" ] && QUEUE_END_EPOCH=$_pod_queue_end_epoch
    _pod_queue_seconds=$(( _pod_queue_end_epoch - _created_epoch ))
    [ "$_pod_queue_seconds" -lt 0 ] && _pod_queue_seconds=0
    _pod_scheduled=1
    [ -z "$_scheduled_at" ] && _pod_scheduled=0
    [ "$_pod_queue_seconds" -ge 300 ] && LONG_QUEUE_PODS=$(( LONG_QUEUE_PODS + 1 ))
    POD_QUEUE="${POD_QUEUE:+${POD_QUEUE},}${_pod_name#"${JOB_NAME}-"}:${_pod_queue_seconds}:${_pod_scheduled}"
  fi

  _resource_end_epoch=$METRICS_END_EPOCH
  if [ -n "$_finished_at" ]; then
    _resource_end_epoch=$(date -d "$_finished_at" +%s 2>/dev/null || echo "$METRICS_END_EPOCH")
  fi

  [ -z "$_scheduled_at" ] && UNSCHEDULED_PODS=$(( UNSCHEDULED_PODS + 1 ))

  if [ -n "$_scheduled_at" ]; then
    _scheduled_epoch=$(date -d "$_scheduled_at" +%s 2>/dev/null || echo 0)
    if [ "$_scheduled_epoch" -gt 0 ]; then
      _occupied_seconds=$(( _resource_end_epoch - _scheduled_epoch ))
      [ "$_occupied_seconds" -lt 0 ] && _occupied_seconds=0
      OCCUPIED_PPU_CARD_SECONDS=$(( OCCUPIED_PPU_CARD_SECONDS + _occupied_seconds * NPROC ))
    fi
  fi

  if [ -n "$_started_at" ]; then
    _started_epoch=$(date -d "$_started_at" +%s 2>/dev/null || echo 0)
    if [ "$_started_epoch" -gt 0 ]; then
      _execution_seconds=$(( _resource_end_epoch - _started_epoch ))
      [ "$_execution_seconds" -lt 0 ] && _execution_seconds=0
      EXECUTION_PPU_CARD_SECONDS=$(( EXECUTION_PPU_CARD_SECONDS + _execution_seconds * NPROC ))
    fi
  fi
done < <(
  printf '%s' "$POD_SNAPSHOT" | jq -r --arg prefix "${JOB_NAME}-worker-" '
    .items | sort_by((.metadata.name | ltrimstr($prefix) | tonumber?) // 0) | .[] |
    [
      .metadata.name,
      (.metadata.creationTimestamp // ""),
      ([.status.conditions[]? | select(.type == "PodScheduled" and .status == "True") | .lastTransitionTime] | first // ""),
      (.status.containerStatuses[0].state.running.startedAt // .status.containerStatuses[0].state.terminated.startedAt // ""),
      (.status.containerStatuses[0].state.terminated.finishedAt // "")
    ] | join("|")
  '
)

if [ "$QUEUE_START_EPOCH" -gt 0 ] && [ "$QUEUE_END_EPOCH" -ge "$QUEUE_START_EPOCH" ]; then
  QUEUE_DURATION_SECONDS=$(( QUEUE_END_EPOCH - QUEUE_START_EPOCH ))
fi

QUEUE_REASON=""
if [ "$LONG_QUEUE_PODS" -gt 0 ] || [ "$UNSCHEDULED_PODS" -gt 0 ]; then
  QUEUE_REASON=$(timeout --signal=KILL 10s kubectl get events -n "$NAMESPACE" --field-selector "reason=FailedScheduling" -o json 2>/dev/null \
    | jq -r --arg job "$JOB_NAME" '
        [.items[] | select(.involvedObject.name | startswith($job))]
        | sort_by(.lastTimestamp // .eventTime // "") | last | .message // empty' 2>/dev/null \
    | tr '\r\n' '  ' | sed 's/ *$//' | cut -c1-300 || true)
fi

OCCUPIED_PPU_CARD_HOURS=$(awk -v seconds="$OCCUPIED_PPU_CARD_SECONDS" 'BEGIN { printf "%.4f", seconds / 3600 }')
EXECUTION_PPU_CARD_HOURS=$(awk -v seconds="$EXECUTION_PPU_CARD_SECONDS" 'BEGIN { printf "%.4f", seconds / 3600 }')
TASK_PODS=$(printf '%s' "$POD_SNAPSHOT" | jq -r '[.items[].metadata.name] | join(",")')

set_output "queue_duration_seconds" "$QUEUE_DURATION_SECONDS"
set_output "unscheduled_pods" "$UNSCHEDULED_PODS"
set_output "pod_queue" "$POD_QUEUE"
set_output "queue_reason" "$QUEUE_REASON"
set_output "occupied_ppu_card_hours" "$OCCUPIED_PPU_CARD_HOURS"
set_output "execution_ppu_card_hours" "$EXECUTION_PPU_CARD_HOURS"
set_output "task_pods" "$TASK_PODS"

echo "Job: $JOB_NAME | Status: $FINAL_STATUS | Duration: ${DURATION}s | Pods: $TASK_PODS"

if [ -f "$TASK_FILE" ]; then
  (
    flock -w 5 9 || exit 0
    if jq -e '(.status == "pending" or .status == "scheduled" or .status == "running") and ((.end_time // "") == "")' "$TASK_FILE" >/dev/null; then
      jq \
        --arg end_time "$METRICS_END_TIME" \
        --arg status "$FINAL_STATUS" \
        --argjson queue_duration_seconds "$QUEUE_DURATION_SECONDS" \
        --argjson occupied_ppu_card_seconds "$OCCUPIED_PPU_CARD_SECONDS" \
        --argjson execution_ppu_card_seconds "$EXECUTION_PPU_CARD_SECONDS" \
        --argjson occupied_ppu_card_hours "$OCCUPIED_PPU_CARD_HOURS" \
        --argjson execution_ppu_card_hours "$EXECUTION_PPU_CARD_HOURS" \
        --argjson unscheduled_pods "$UNSCHEDULED_PODS" \
        --arg pod_queue "$POD_QUEUE" \
        --arg queue_reason "$QUEUE_REASON" \
        '.end_time = $end_time
         | .status = $status
         | .queue_duration_seconds = $queue_duration_seconds
         | .unscheduled_pods = $unscheduled_pods
         | .pod_queue = ($pod_queue | if . == "" then [] else split(",") | map(split(":") | {pod: .[0], queue_seconds: (.[1] | tonumber), scheduled: (.[2] == "1")}) end)
         | .queue_reason = $queue_reason
         | .occupied_ppu_card_seconds = $occupied_ppu_card_seconds
         | .execution_ppu_card_seconds = $execution_ppu_card_seconds
         | .occupied_ppu_card_hours = $occupied_ppu_card_hours
         | .execution_ppu_card_hours = $execution_ppu_card_hours' \
        "$TASK_FILE" > "${TASK_FILE}.tmp" && mv "${TASK_FILE}.tmp" "$TASK_FILE"
      echo "Task record finalized: $TASK_FILE"
    fi
  ) 9> "${TASK_FILE}.lock"
fi
