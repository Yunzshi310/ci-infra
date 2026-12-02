#!/usr/bin/env bash
set -euo pipefail

# Wrap a cluster-run step script when inputs.log_dir is set: redirect the
# script's stdout/stderr into <log_dir>/<job_name>/<logfile> so the workflow
# console only shows minimal phase status lines. State channels (GITHUB_ENV,
# GITHUB_OUTPUT, GITHUB_PATH, exit codes) are left untouched, and with an
# empty log_dir the target command execs transparently.
#
# fd 3 stays bound to the unredirected console: wrapped scripts emit
# ::add-mask:: through it BEFORE writing internal handoff values.

if [ "$#" -lt 4 ] || [ "${3:-}" != "--" ]; then
  echo "::error::Usage: with-log-dir.sh <phase> <logfile> -- <cmd...>" >&2
  exit 2
fi
phase="$1"
logfile="$2"
shift 3

[[ "$phase" =~ ^[a-z0-9_-]+$ ]] || { echo "::error::Invalid phase name"; exit 1; }
[[ "$logfile" =~ ^[A-Za-z0-9._-]+$ ]] || { echo "::error::Invalid log file name"; exit 1; }

if [ -z "${INPUT_LOG_DIR:-}" ]; then
  exec "$@"
fi

_orig_umask="$(umask)"
job_dir=""

# Validate the caller-provided directory and open the private log on fd 4.
# Returns 1 (with a path-free ::error::) instead of exiting so the cleanup
# phase can fall back to running the wrapped script without private logging.
setup_log() {
  local dir="${INPUT_LOG_DIR}" _cur="" _seg _w _phys_ws _job_name
  local -a _segs=()
  case "$dir" in
    /*) ;;
    *) echo "::error::log_dir must be an absolute path"; return 1 ;;
  esac
  case "$dir" in
    *[[:cntrl:]]*) echo "::error::log_dir must not contain control characters"; return 1 ;;
  esac
  while [ "$dir" != "/" ] && [ "$dir" != "${dir%/}" ]; do
    dir="${dir%/}"
  done
  case "${dir}/" in
    /|*/./*|*/../*|*//*)
      echo "::error::log_dir must be a normalized absolute path without '.' or '..' segments"
      return 1 ;;
  esac
  if [ -n "${GITHUB_WORKSPACE:-}" ]; then
    _phys_ws="$(cd -P -- "$GITHUB_WORKSPACE" 2>/dev/null && pwd -P || true)"
    for _w in "$GITHUB_WORKSPACE" "$_phys_ws"; do
      [ -n "$_w" ] || continue
      while [ "$_w" != "/" ] && [ "$_w" != "${_w%/}" ]; do
        _w="${_w%/}"
      done
      case "$dir" in
        "$_w"|"$_w"/*) echo "::error::log_dir must be outside GITHUB_WORKSPACE"; return 1 ;;
      esac
    done
  fi
  IFS='/' read -ra _segs <<< "${dir#/}"
  for _seg in "${_segs[@]}"; do
    [ -n "$_seg" ] || continue
    _cur="${_cur}/${_seg}"
    if [ -L "$_cur" ]; then
      echo "::error::log_dir must not be or traverse a symlink"
      return 1
    fi
    if [ -e "$_cur" ] && [ ! -d "$_cur" ]; then
      echo "::error::log_dir path component is not a directory"
      return 1
    fi
  done

  # The setup phase runs before job naming and must never inherit an outer
  # JOB_NAME (which could contain traversal segments). When naming was skipped
  # (early failure), always-run phases fall back to _setup/ as well; unsafe
  # nonempty names are rejected so the per-job directory cannot escape log_dir.
  _job_name="${JOB_NAME:-}"
  if [ "$phase" = setup ] || [ -z "$_job_name" ]; then
    job_dir="${dir}/_setup"
  else
    case "$_job_name" in
      .|..) echo "::error::Invalid JOB_NAME for private logging"; return 1 ;;
      *[!A-Za-z0-9._-]*) echo "::error::Invalid JOB_NAME for private logging"; return 1 ;;
    esac
    job_dir="${dir}/${_job_name}"
  fi
  umask 077
  if ! mkdir -p -- "$job_dir" 2>/dev/null; then
    umask "$_orig_umask"
    echo "::error::Unable to create log_dir"
    return 1
  fi
  if [ -L "$job_dir" ] || [ ! -d "$job_dir" ] || [ ! -w "$job_dir" ]; then
    umask "$_orig_umask"
    echo "::error::log_dir is not a writable directory"
    return 1
  fi
  local log_path="${job_dir}/${logfile}"
  if [ -L "$log_path" ] || { [ -e "$log_path" ] && [ ! -f "$log_path" ]; }; then
    umask "$_orig_umask"
    echo "::error::Refusing to write log to non-regular path"
    return 1
  fi
  # Suppress the shell's own redirection diagnostic, which would print log_path.
  if ! exec 4>>"$log_path" 2>/dev/null; then
    umask "$_orig_umask"
    echo "::error::Unable to open log file"
    return 1
  fi
  if ! chmod 0600 "$log_path" 2>/dev/null; then
    exec 4>&-
    umask "$_orig_umask"
    echo "::error::Unable to secure log file permissions"
    return 1
  fi
  # Restore the caller umask so NAS artifacts and dashboard records keep their
  # standard permissions; only the log file itself stays private.
  umask "$_orig_umask"
  return 0
}

if ! setup_log; then
  if [ "$phase" = cleanup ]; then
    exec 4>/dev/null
    printf '::warning::[cluster-run] phase=cleanup private logging unavailable; continuing resource cleanup\n'
  else
    exit 1
  fi
fi

# Unredirected console channel for pre-write masks.
exec 3>&1

# The runner name is a default runner env var (not echoed in step env headers);
# mask it before the job-naming step receives it as PPU_RUNNER_NAME.
if [ "$phase" = setup ] && [ -n "${RUNNER_NAME:-}" ]; then
  printf '::add-mask::%s\n' "$RUNNER_NAME"
fi

# The runner signals the whole process group on cancellation. Keep the wrapper
# alive until the foreground child finishes its own handler so the next step
# (cleanup) never races an unfinished submit/monitor; the child receives the
# group signal directly and keeps its default dispositions.
trap ':' TERM INT

# The k8s runner hook executes steps over pods/exec, and kubelet closes idle
# streaming connections after streamingConnectionIdleTimeout (default 4h).
# With stdout/stderr redirected, submit/monitor would otherwise go silent and
# be force-closed mid-run (falsely reported as success). A single-process
# keepalive writes a path-free line to the unredirected console fd every
# interval so the exec stream never idles. No child sleep process: kill+wait
# reaps it before fd 3 closes, and a reparented keepalive exits on its own.
keepalive_pid=""
if [ "$phase" = submit ] || [ "$phase" = monitor ]; then
  if command -v python3 >/dev/null 2>&1; then
    _ka_interval="${CLUSTER_RUN_KEEPALIVE_SECONDS:-600}"
    [[ "$_ka_interval" =~ ^[1-9][0-9]*$ ]] || _ka_interval=600
    python3 -I -B -c '
import os, sys, time
interval = int(sys.argv[1])
phase = sys.argv[2]
parent = int(sys.argv[3])
tick = min(interval, 5)
elapsed = 0
waited = 0
while True:
    # Explicit parent pid (not getppid) avoids recording a reaper if the
    # wrapper dies during startup; short ticks bound orphan pipe holding once
    # the runner reaps the wrapper (a zombie still answers signal 0).
    try:
        os.kill(parent, 0)
    except ProcessLookupError:
        break
    except PermissionError:
        pass
    time.sleep(tick)
    waited += tick
    if waited < interval:
        continue
    waited = 0
    elapsed += interval
    try:
        os.write(3, ("[cluster-run] phase=%s status=running elapsed_s=%d\n" % (phase, elapsed)).encode())
    except OSError:
        break
' "$_ka_interval" "$phase" "$$" &
    keepalive_pid=$!
  else
    printf '::warning::[cluster-run] python3 unavailable; console keepalive disabled\n'
  fi
fi

# Later caller steps must not inherit the internal staging path in their env.
# Write the reset before the cleanup child starts so a force-kill during
# resource deletion still leaves it in place; the child's own environment is
# unaffected by GITHUB_ENV writes.
if [ "$phase" = cleanup ] && [ -n "${GITHUB_ENV:-}" ]; then
  echo "SOURCE_STAGE_DIR=" >> "$GITHUB_ENV" 2>/dev/null || true
fi

printf '[cluster-run] phase=%s status=started\n' "$phase"
set +e
"$@" >&4 2>&1
rc=$?
set -e
exec 4>&-
if [ -n "$keepalive_pid" ]; then
  kill "$keepalive_pid" 2>/dev/null || true
  wait "$keepalive_pid" 2>/dev/null || true
fi

# The runner echoes resolved step env values into the console log, so redirecting
# stdout alone cannot hide internal handoffs. Wrapped scripts already mask values
# through fd 3 before writing them; this post-run pass is a second safety net for
# the producing step's own and later step env echoes.
_mask_internal_values() {
  local file="$1" key val
  [ -n "$file" ] && [ -f "$file" ] || return 0
  while IFS='=' read -r key val; do
    case "$key" in
      SOURCE_STAGE_DIR|master_runtime_dir|queue_reason|task_pods|task_racks|pod_queue)
        # Never mask bare numbers: a mask of "0" would redact every digit in
        # all subsequent console output.
        case "$val" in
          ''|*[!0-9.]*)
            if [ -n "$val" ]; then
              _mask="${val//%/%25}"
              _mask="${_mask//$'\r'/%0D}"
              _mask="${_mask//$'\n'/%0A}"
              printf '::add-mask::%s\n' "$_mask"
            fi
            ;;
        esac
        ;;
    esac
  done < "$file"
}
_mask_internal_values "${GITHUB_ENV:-}"
_mask_internal_values "${GITHUB_OUTPUT:-}"

if [ "$rc" -eq 0 ]; then
  printf '[cluster-run] phase=%s status=completed\n' "$phase"
else
  printf '::error::[cluster-run] phase=%s status=failed rc=%s\n' "$phase" "$rc"
fi
exit "$rc"