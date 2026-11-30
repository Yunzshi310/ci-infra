#!/usr/bin/env bash
set -euo pipefail

# Wrap a cluster-run step script when inputs.log_dir is set: redirect the
# script's stdout/stderr into <log_dir>/<job_name>/<logfile> so the workflow
# console only shows minimal phase status lines. State channels (GITHUB_ENV,
# GITHUB_OUTPUT, GITHUB_PATH, exit codes) are left untouched, and with an
# empty log_dir the target command execs transparently.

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

# Validate the caller-provided directory and open the private log on fd 4.
# Returns 1 (with a path-free ::error::) instead of exiting so the cleanup
# phase can fall back to running the wrapped script without private logging.
setup_log() {
  local dir="${INPUT_LOG_DIR}" _cur="" _seg _w _phys_ws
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

  local job_dir="${dir}/${JOB_NAME:-_setup}"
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

# The runner signals the whole process group on cancellation. Keep the wrapper
# alive until the foreground child finishes its own handler so the next step
# (cleanup) never races an unfinished submit/monitor; the child receives the
# group signal directly and keeps its default dispositions.
trap ':' TERM INT

printf '[cluster-run] phase=%s status=started\n' "$phase"
set +e
"$@" >&4 2>&1
rc=$?
set -e
exec 4>&-

# The runner echoes resolved step env values into the console log, so redirecting
# stdout alone cannot hide internal handoffs. Mask them (log_dir mode only) once
# the producing step finishes; later step env echoes then render as ***.
_mask_internal_values() {
  local file="$1" key val
  [ -n "$file" ] && [ -f "$file" ] || return 0
  while IFS='=' read -r key val; do
    case "$key" in
      SOURCE_STAGE_DIR|master_runtime_dir|queue_reason|task_pods|pod_queue)
        # Never mask bare numbers: a mask of "0" would redact every digit in
        # all subsequent console output.
        case "$val" in
          ''|*[!0-9.]*) [ -n "$val" ] && printf '::add-mask::%s\n' "$val" ;;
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