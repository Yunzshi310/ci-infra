#!/usr/bin/env bash
set -euo pipefail

# Wrap a cluster-run composite step script when inputs.log_dir is set, keeping
# detailed scheduler/worker output inside per-job log directories and keeping
# internal NAS/runtime paths and scheduling reasons in job-private state.
#
# When INPUT_LOG_DIR is empty, exec the wrapped command transparently.

_reject_log_dir() {
  echo "::error::$1" >&2
  exit 1
}

_is_safe_token() {
  local tok="${1:-}"
  [ -n "$tok" ] && [ "$tok" != "." ] && [ "$tok" != ".." ] && [[ "$tok" =~ ^[A-Za-z0-9._-]+$ ]]
}

_normalize_log_dir() {
  local raw="${1:-}"
  case "$raw" in
    /*) ;;
    *) _reject_log_dir "log_dir must be an absolute path" ;;
  esac
  case "$raw" in
    *[[:cntrl:]]*) _reject_log_dir "log_dir must not contain control characters" ;;
  esac
  while [ "$raw" != "/" ] && [ "$raw" != "${raw%/}" ]; do
    raw="${raw%/}"
  done
  case "${raw}/" in
    /) _reject_log_dir "log_dir cannot be /" ;;
    */./*|*/../*|*//*)
      _reject_log_dir "log_dir must be a normalized absolute path without '.' or '..' segments"
      ;;
  esac
  if [ -n "${GITHUB_WORKSPACE:-}" ]; then
    local _phys_ws="" _ws
    _phys_ws="$(cd -P -- "$GITHUB_WORKSPACE" 2>/dev/null && pwd -P || true)"
    for _ws in "$GITHUB_WORKSPACE" "$_phys_ws"; do
      [ -n "$_ws" ] || continue
      while [ "$_ws" != "/" ] && [ "$_ws" != "${_ws%/}" ]; do
        _ws="${_ws%/}"
      done
      case "$raw" in
        "$_ws"|"$_ws"/*)
          _reject_log_dir "log_dir must be outside GITHUB_WORKSPACE"
          ;;
      esac
    done
  fi
  printf '%s' "$raw"
}

_check_no_symlink_prefix() {
  local dir="$1"
  local _cur="" _seg
  local -a _segs=()
  IFS='/' read -ra _segs <<< "${dir#/}"
  for _seg in "${_segs[@]+"${_segs[@]}"}"; do
    [ -n "$_seg" ] || continue
    _cur="${_cur}/${_seg}"
    if [ -L "$_cur" ]; then
      _reject_log_dir "log_dir must not be or traverse a symlink"
    fi
    if [ -e "$_cur" ] && [ ! -d "$_cur" ]; then
      _reject_log_dir "log_dir path component is not a directory"
    fi
  done
}

validate_and_init_log_dir() {
  local dir="" allow_chmod_fallback="${1:-false}"
  dir="$(_normalize_log_dir "${INPUT_LOG_DIR:-}")" || exit 1
  [ -n "$dir" ] || exit 1
  _check_no_symlink_prefix "$dir"
  umask 077
  mkdir -p -- "$dir" || _reject_log_dir "Unable to create log_dir"
  _check_no_symlink_prefix "$dir"
  if [ ! -d "$dir" ] || [ ! -w "$dir" ]; then
    _reject_log_dir "log_dir is not a writable directory"
  fi
  if ! chmod 0700 "$dir" 2>/dev/null; then
    if [ "$allow_chmod_fallback" != "true" ]; then
      _reject_log_dir "Unable to enforce 0700 permissions on log_dir"
    fi
    echo "::warning::[cluster-run] Unable to enforce 0700 permissions on log_dir" >&2
  fi
  printf '%s' "$dir"
}

_ensure_private_subdir() {
  local d="$1"
  [ -n "$d" ] || return 1
  if [ -L "$d" ] || { [ -e "$d" ] && [ ! -d "$d" ]; }; then
    return 1
  fi
  mkdir -p -- "$d" 2>/dev/null || return 1
  if [ -L "$d" ] || [ ! -d "$d" ] || [ ! -w "$d" ]; then
    return 1
  fi
  chmod 0700 "$d" 2>/dev/null || return 1
  return 0
}

if [ "${1:-}" = "--init-dir" ]; then
  [ "$#" -eq 1 ] || { echo "::error::Unexpected arguments after --init-dir" >&2; exit 2; }
  if [ -z "${INPUT_LOG_DIR:-}" ]; then
    exit 0
  fi
  _orig_umask="$(umask)"
  umask 077
  validate_and_init_log_dir >/dev/null
  umask "$_orig_umask"
  exit 0
fi

if [ "$#" -lt 4 ]; then
  echo "::error::Usage: with-log-dir.sh <phase> <logfile> [--keepalive] -- <cmd...>" >&2
  exit 2
fi

phase="$1"
logfile="$2"
shift 2

keepalive=false
if [ "${1:-}" = "--keepalive" ]; then
  keepalive=true
  shift
fi

if [ "${1:-}" != "--" ]; then
  echo "::error::Missing '--' separator in with-log-dir.sh invocation" >&2
  exit 2
fi
shift

if [ "$#" -lt 1 ]; then
  echo "::error::Missing target command after '--'" >&2
  exit 2
fi

if ! [[ "$phase" =~ ^[a-z0-9_-]+$ ]]; then
  echo "::error::Invalid phase name: $phase" >&2
  exit 2
fi
if [ "$logfile" = "." ] || [ "$logfile" = ".." ] || ! [[ "$logfile" =~ ^[a-zA-Z0-9._-]+$ ]]; then
  echo "::error::Invalid log file name: $logfile" >&2
  exit 2
fi

if [ -z "${INPUT_LOG_DIR:-}" ]; then
  exec "$@"
fi

_orig_umask="$(umask)"
umask 077
exec 3>&1

# Reset SOURCE_STAGE_DIR unconditionally when log_dir is active so stale outer env never leaks.
SOURCE_STAGE_DIR=""
export SOURCE_STAGE_DIR

if ! command -v python3 >/dev/null 2>&1; then
  if [ "$phase" = "cleanup" ]; then
    printf '::warning::[cluster-run] phase=cleanup python3 unavailable; continuing resource cleanup\n' >&3
  else
    umask "$_orig_umask"
    _reject_log_dir "python3 is required when log_dir is set"
  fi
fi

_safe_job_name=""
if [ -n "${JOB_NAME:-}" ]; then
  if _is_safe_token "$JOB_NAME"; then
    _safe_job_name="$JOB_NAME"
  elif [ "$phase" != "cleanup" ]; then
    umask "$_orig_umask"
    _reject_log_dir "Invalid JOB_NAME for private logging"
  fi
fi

cleanup_log_fallback=false
log_dir=""
if [ "$phase" = "cleanup" ]; then
  if ! log_dir="$(validate_and_init_log_dir true 2>/dev/null)"; then
    log_dir=""
    cleanup_log_fallback=true
  fi
else
  log_dir="$(validate_and_init_log_dir false)"
fi

job_log_dir=""
log_state_dir=""
if [ "$cleanup_log_fallback" = false ] && [ -n "$log_dir" ]; then
  if [ -n "$_safe_job_name" ]; then
    job_log_dir="${log_dir}/${_safe_job_name}"
  else
    job_log_dir="$log_dir"
  fi
  if ! _ensure_private_subdir "$job_log_dir"; then
    if [ "$phase" = "cleanup" ]; then
      job_log_dir=""
      cleanup_log_fallback=true
    else
      umask "$_orig_umask"
      _reject_log_dir "Unable to initialize per-job private log directory"
    fi
  fi
fi

_log_state_unavailable=false
if [ "$phase" = "cleanup" ] || [ "$phase" = "summary" ]; then
  if [ "$cleanup_log_fallback" = true ] || [ -z "$job_log_dir" ]; then
    _log_state_unavailable=true
  elif [ -L "${job_log_dir}/.state" ]; then
    _log_state_unavailable=true
  elif [ -e "${job_log_dir}/.state" ]; then
    if [ -d "${job_log_dir}/.state" ] && [ -r "${job_log_dir}/.state" ] && [ -w "${job_log_dir}/.state" ] && [ -x "${job_log_dir}/.state" ]; then
      log_state_dir="${job_log_dir}/.state"
    else
      _log_state_unavailable=true
    fi
  fi
elif [ -n "$job_log_dir" ]; then
  if ! _ensure_private_subdir "${job_log_dir}/.state"; then
    _log_state_unavailable=true
    umask "$_orig_umask"
    _reject_log_dir "Unable to initialize per-job private state directory"
  else
    log_state_dir="${job_log_dir}/.state"
  fi
else
  _log_state_unavailable=true
fi

# Independent runner-local backup state so cleanup recovers paths even if log_dir fails.
runner_state_dir=""
_runner_base="$(cd -P -- "${RUNNER_TEMP:-/tmp}" 2>/dev/null && pwd -P || true)"
if [ -n "$_runner_base" ] && [ -d "$_runner_base" ] && [ -n "$_safe_job_name" ]; then
  _uid="${EUID:-$(id -u)}"
  _run_id="${GITHUB_RUN_ID:-0}"
  _run_attempt="${GITHUB_RUN_ATTEMPT:-1}"
  if _is_safe_token "$_uid" && _is_safe_token "$_run_id" && _is_safe_token "$_run_attempt"; then
    _state_parent="${_runner_base}/.cluster-run-state-${_uid}"
    _candidate_runner_state="${_state_parent}/${_run_id}-${_run_attempt}-${_safe_job_name}"
    if [ "$phase" = "cleanup" ] || [ "$phase" = "summary" ]; then
      if [ -d "$_state_parent" ] && [ ! -L "$_state_parent" ] && [ -O "$_state_parent" ] && \
         [ -d "$_candidate_runner_state" ] && [ ! -L "$_candidate_runner_state" ] && [ -O "$_candidate_runner_state" ] && \
         [ -r "$_candidate_runner_state" ] && [ -x "$_candidate_runner_state" ]; then
        runner_state_dir="$_candidate_runner_state"
      fi
    elif [ -w "$_runner_base" ]; then
      if _ensure_private_subdir "$_state_parent" && [ -O "$_state_parent" ]; then
        if _ensure_private_subdir "$_candidate_runner_state" && [ -O "$_candidate_runner_state" ]; then
          runner_state_dir="$_candidate_runner_state"
        fi
      fi
    fi
  fi
fi

log_path=""
if [ "$cleanup_log_fallback" = false ] && [ -n "$job_log_dir" ]; then
  log_path="${job_log_dir}/${logfile}"
  if [ -L "$log_path" ] || { [ -e "$log_path" ] && [ ! -f "$log_path" ]; }; then
    if [ "$phase" = "cleanup" ]; then
      cleanup_log_fallback=true
    else
      umask "$_orig_umask"
      _reject_log_dir "Refusing to write log to non-regular path"
    fi
  fi
fi

if [ "$cleanup_log_fallback" = false ]; then
  if ! { exec 4>>"$log_path" && chmod 0600 "$log_path"; } 2>/dev/null; then
    if [ "$phase" = "cleanup" ]; then
      cleanup_log_fallback=true
    else
      umask "$_orig_umask"
      _reject_log_dir "Unable to open log file with 0600 permissions"
    fi
  fi
fi

if [ "$cleanup_log_fallback" = true ]; then
  exec 4>/dev/null
  printf '::warning::[cluster-run] phase=cleanup private log directory or file unavailable; continuing resource cleanup\n' >&3
fi

_write_state() {
  local key="$1" val="$2"
  local d tmp dst saved=false
  for d in "$log_state_dir" "$runner_state_dir"; do
    [ -n "$d" ] || continue
    dst="${d}/${key}"
    if [ -L "$dst" ]; then
      continue
    fi
    tmp="${d}/.${key}.tmp.$$"
    if { rm -f -- "$tmp" && printf '%s' "$val" > "$tmp" && chmod 0600 "$tmp" && mv -f -- "$tmp" "$dst"; } 2>/dev/null; then
      saved=true
    else
      rm -f -- "$tmp" 2>/dev/null || true
    fi
  done
  [ "$saved" = true ]
}

_clear_state() {
  local key="$1" d p
  for d in "$log_state_dir" "$runner_state_dir"; do
    [ -n "$d" ] || continue
    p="${d}/${key}"
    if [ -e "$p" ] && [ ! -L "$p" ]; then
      rm -f -- "$p" 2>/dev/null || true
    fi
  done
}

_cleanup_stage_state_unreadable=false
_cleanup_master_state_unreadable=false
_cleanup_master_unverified=false

_read_state() {
  local key="$1" out_var="$2"
  local val="" found=false had_unreadable=false
  local d f
  for d in "$log_state_dir" "$runner_state_dir"; do
    [ -n "$d" ] || continue
    f="${d}/${key}"
    [ -e "$f" ] || continue
    if [ -L "$f" ] || [ ! -f "$f" ]; then
      had_unreadable=true
      continue
    fi
    if { exec 5<"$f"; } 2>/dev/null; then
      IFS= read -r -d '' val <&5 || true
      exec 5<&-
      found=true
      break
    else
      had_unreadable=true
    fi
  done
  if [ "$found" = false ] && [ "$had_unreadable" = true ]; then
    if [ "$phase" = "cleanup" ]; then
      case "$key" in
        source_stage_dir) _cleanup_stage_state_unreadable=true ;;
        master_runtime_dir) _cleanup_master_state_unreadable=true ;;
      esac
      printf '::warning::[cluster-run] phase=cleanup unable to read private %s state; continuing resource cleanup\n' "$key" >&3
    else
      umask "$_orig_umask"
      _reject_log_dir "Unable to read private cluster-run state"
    fi
  fi
  printf -v "$out_var" '%s' "$val"
}

_tmp_state_base="${log_state_dir:-${runner_state_dir:-${_runner_base:-/tmp}}}"
_priv_stage_env=""
_priv_output_file=""
_outer_github_output="${GITHUB_OUTPUT:-}"

case "$phase" in
  stage)
    _priv_stage_env="$(mktemp "${_tmp_state_base}/.cluster-run-env.XXXXXX" 2>/dev/null || true)"
    if [ -z "$_priv_stage_env" ]; then
      umask "$_orig_umask"
      _reject_log_dir "Unable to allocate private staging handoff file"
    fi
    chmod 0600 "$_priv_stage_env" 2>/dev/null || true
    export GITHUB_ENV="$_priv_stage_env"
    ;;
  submit|monitor)
    _read_state source_stage_dir SOURCE_STAGE_DIR
    export SOURCE_STAGE_DIR
    if [ "$phase" = "monitor" ] && [ -z "${MASTER_RUNTIME_DIR:-}" ]; then
      _read_state master_runtime_dir MASTER_RUNTIME_DIR
      export MASTER_RUNTIME_DIR
    fi
    _priv_output_file="$(mktemp "${_tmp_state_base}/.cluster-run-out.XXXXXX" 2>/dev/null || true)"
    if [ -z "$_priv_output_file" ]; then
      umask "$_orig_umask"
      _reject_log_dir "Unable to allocate private output capture file"
    fi
    chmod 0600 "$_priv_output_file" 2>/dev/null || true
    export GITHUB_OUTPUT="$_priv_output_file"
    ;;
  cleanup)
    _read_state source_stage_dir SOURCE_STAGE_DIR
    if [ -z "${SOURCE_STAGE_DIR:-}" ] && [ -n "$_safe_job_name" ] && \
       _is_safe_token "${GITHUB_RUN_ID:-}" && _is_safe_token "${GITHUB_RUN_ATTEMPT:-}"; then
      _nas_root="${CLUSTER_RUN_NAS_DEVOPS_DIR:-/wl_nas/devops}"
      _det_tar="${_nas_root%/}/${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}/${_safe_job_name}/source.tar.gz"
      if [ -f "$_det_tar" ] && [ ! -L "$_det_tar" ]; then
        SOURCE_STAGE_DIR="$_det_tar"
      fi
    fi
    export SOURCE_STAGE_DIR
    if [ -z "${MASTER_RUNTIME_DIR:-}" ]; then
      _read_state master_runtime_dir MASTER_RUNTIME_DIR
      if [ -z "${MASTER_RUNTIME_DIR:-}" ] && [ "${INPUT_LAUNCH_MODE:-}" = "master" ] && \
         [[ "${INPUT_NNODES:-0}" =~ ^[0-9]+$ ]] && [ "${INPUT_NNODES:-0}" -gt 1 ] && \
         [ -n "$_safe_job_name" ] && _is_safe_token "${GITHUB_RUN_ID:-}" && _is_safe_token "${GITHUB_RUN_ATTEMPT:-}"; then
        _master_root="${CLUSTER_RUN_MASTER_RUNTIME_ROOT:-/wl_nas/devops/runtime/master}"
        if [ -d "$_master_root" ] && [ ! -L "$_master_root" ] && [ -r "$_master_root" ] && [ -x "$_master_root" ]; then
          _master_prefix="${_master_root%/}/${_safe_job_name}-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}-"
          _was_nullglob=false
          shopt -q nullglob && _was_nullglob=true
          shopt -s nullglob
          _match_count=0
          _matched_dir=""
          for _cand in "${_master_prefix}"????????????????; do
            [ -e "$_cand" ] || continue
            _match_count=$((_match_count + 1))
            if [ "$_match_count" -eq 1 ] && [ -d "$_cand" ] && [ ! -L "$_cand" ]; then
              _matched_dir="$_cand"
            else
              _matched_dir=""
            fi
          done
          [ "$_was_nullglob" = true ] || shopt -u nullglob
          if [ "$_match_count" -eq 1 ] && [ -n "$_matched_dir" ]; then
            MASTER_RUNTIME_DIR="$_matched_dir"
          elif [ "$_match_count" -gt 1 ]; then
            _cleanup_master_unverified=true
          fi
        else
          if [ -n "$log_state_dir" ] || [ -n "$runner_state_dir" ] || [ "$_log_state_unavailable" = true ] || [ -n "${INPUT_JOB_STATUS:-}" ]; then
            _cleanup_master_unverified=true
          fi
        fi
      fi
      export MASTER_RUNTIME_DIR
    fi
    ;;
  summary)
    if [ -z "${QUEUE_REASON:-}" ]; then
      _read_state queue_reason QUEUE_REASON
      export QUEUE_REASON
    fi
    ;;
esac

printf '[cluster-run] phase=%s status=started\n' "$phase" >&3

if [ "$phase" = "cleanup" ] && [ -n "$job_log_dir" ] && [ -n "$_safe_job_name" ]; then
  pod_status_file="${job_log_dir}/pod-status.json"
  if [ -L "$pod_status_file" ]; then
    printf '::warning::[cluster-run] phase=cleanup ignoring symlink pod-status.json\n' >&3
  else
    _pod_tmp="${job_log_dir}/.pod-status.tmp.$$"
    snap_pid=""
    _snap_cancelled=false
    _on_snap_signal() {
      local sig="$1"
      trap '' TERM INT
      _snap_cancelled=true
      if [ -n "$snap_pid" ]; then
        kill -TERM "$snap_pid" 2>/dev/null || true
        wait "$snap_pid" 2>/dev/null || true
        snap_pid=""
      fi
      rm -f -- "$_pod_tmp" 2>/dev/null || true
      printf '::warning::[cluster-run] phase=cleanup snapshot interrupted by %s; continuing cleanup\n' "$sig" >&3
    }
    trap '_on_snap_signal TERM' TERM
    trap '_on_snap_signal INT' INT
    rm -f -- "$pod_status_file" "$_pod_tmp" 2>/dev/null || true
    if [ "$_snap_cancelled" = false ]; then
      # Redirect stderr to fd 4 before opening _pod_tmp so open errors stay out of console stderr.
      timeout --signal=KILL 10s kubectl get pods "${_safe_job_name}-worker-0" \
        -n "${INPUT_NAMESPACE:-default}" -o json 2>&4 > "$_pod_tmp" &
      snap_pid=$!
      set +e
      wait "$snap_pid"
      _snap_rc=$?
      set -e
      snap_pid=""
      if [ "$_snap_cancelled" = false ] && [ "$_snap_rc" -eq 0 ] && [ -s "$_pod_tmp" ]; then
        mv -f -- "$_pod_tmp" "$pod_status_file" 2>/dev/null || rm -f -- "$_pod_tmp" 2>/dev/null || true
      else
        rm -f -- "$_pod_tmp" 2>/dev/null || true
      fi
    fi
    trap - TERM INT
  fi
fi

_flush_private_outputs() {
  [ -n "$_priv_output_file" ] || return 0
  local _flush_rc=0
  local _extracted_file=""
  local _public_file=""
  if [ -L "$_priv_output_file" ] || [ ! -f "$_priv_output_file" ] || ! command -v python3 >/dev/null 2>&1; then
    _flush_rc=1
  else
    _extracted_file="$(mktemp "${_tmp_state_base}/.cluster-run-ext.XXXXXX" 2>/dev/null || true)"
    _public_file="$(mktemp "${_tmp_state_base}/.cluster-run-pub.XXXXXX" 2>/dev/null || true)"
    if [ -z "$_extracted_file" ] || [ -z "$_public_file" ]; then
      _flush_rc=1
    else
      chmod 0600 "$_extracted_file" "$_public_file" 2>/dev/null || true
      if ! python3 -B - "$_priv_output_file" "$_extracted_file" "$_public_file" 2>/dev/null <<'PY'
import json
import sys
from pathlib import Path

priv_path, extracted_path, public_path = map(Path, sys.argv[1:4])
private_keys = {"master_runtime_dir", "queue_reason"}
lines = priv_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
public_chunks = []
captured = {}
i = 0
n = len(lines)
while i < n:
    line = lines[i]
    stripped = line.rstrip("\r\n")
    if "<<" in stripped and "=" not in stripped.split("<<", 1)[0]:
        key, delim = stripped.split("<<", 1)
        block = [line]
        val_lines = []
        i += 1
        while i < n:
            cur = lines[i]
            block.append(cur)
            i += 1
            if cur.rstrip("\r\n") == delim:
                break
            val_lines.append(cur)
        if key in private_keys:
            captured[key] = "".join(val_lines).rstrip("\r\n")
        else:
            public_chunks.extend(block)
    elif "=" in stripped:
        key, val = stripped.split("=", 1)
        if key in private_keys:
            captured[key] = val
        else:
            public_chunks.append(line)
        i += 1
    else:
        public_chunks.append(line)
        i += 1

extracted_path.write_text(json.dumps(captured), encoding="utf-8")
public_path.write_text("".join(public_chunks), encoding="utf-8")
PY
      then
        _flush_rc=1
      else
        local _k _v _py_rc=0
        for _k in master_runtime_dir queue_reason; do
          set +e
          _v="$(python3 -B -c 'import json, sys; d=json.loads(open(sys.argv[1], encoding="utf-8").read() or "{}"); print(d.get(sys.argv[2], ""), end="")' "$_extracted_file" "$_k" 2>/dev/null)"
          _py_rc=$?
          set -e
          if [ "$_py_rc" -ne 0 ]; then
            _flush_rc=1
            break
          fi
          if [ -n "$_v" ]; then
            if ! _write_state "$_k" "$_v"; then
              _flush_rc=1
              break
            fi
          fi
        done
        if [ -n "$_outer_github_output" ] && [ -s "$_public_file" ]; then
          if ! python3 -B -c 'from pathlib import Path; import sys; src, dst = Path(sys.argv[1]), Path(sys.argv[2]); dst.open("a", encoding="utf-8").write(src.read_text(encoding="utf-8"))' "$_public_file" "$_outer_github_output" 2>/dev/null; then
            _flush_rc=1
          fi
        fi
      fi
    fi
  fi
  rm -f -- "$_extracted_file" "$_public_file" "$_priv_output_file" 2>/dev/null || true
  if [ "$_flush_rc" -ne 0 ]; then
    printf '::error::[cluster-run] phase=%s unable to persist step outputs or private state\n' "$phase" >&3
    return 1
  fi
  return 0
}

_finalize_phase_state() {
  local _exit_rc="$1"
  local _fin_status=0
  case "$phase" in
    stage)
      if [ "$_exit_rc" -eq 0 ]; then
        if [ -n "$_priv_stage_env" ] && [ -f "$_priv_stage_env" ] && [ ! -L "$_priv_stage_env" ]; then
          local _k _v _staged=""
          if { exec 5<"$_priv_stage_env"; } 2>/dev/null; then
            while IFS='=' read -r _k _v || [ -n "$_k" ]; do
              if [ "$_k" = "SOURCE_STAGE_DIR" ]; then
                _staged="$_v"
              fi
            done <&5
            exec 5<&-
          fi
          if [ -z "$_staged" ] || ! _write_state source_stage_dir "$_staged"; then
            _clear_state source_stage_dir
            printf '::error::[cluster-run] phase=stage unable to persist private source_stage_dir state\n' >&3
            _fin_status=1
          fi
        else
          _clear_state source_stage_dir
          printf '::error::[cluster-run] phase=stage private staging env file missing or unreadable\n' >&3
          _fin_status=1
        fi
      else
        _clear_state source_stage_dir
      fi
      [ -z "$_priv_stage_env" ] || rm -f -- "$_priv_stage_env" 2>/dev/null || true
      ;;
    submit|monitor)
      if ! _flush_private_outputs; then
        _fin_status=1
      fi
      ;;
    cleanup)
      if [ -z "${SOURCE_STAGE_DIR:-}" ] || [ ! -e "${SOURCE_STAGE_DIR:-}" ]; then
        _clear_state source_stage_dir
      fi
      if [ "$_cleanup_master_state_unreadable" = false ] && \
         { [ -z "${MASTER_RUNTIME_DIR:-}" ] || [ ! -e "${MASTER_RUNTIME_DIR:-}" ]; }; then
        _clear_state master_runtime_dir
      fi
      if [ "${INPUT_LAUNCH_MODE:-}" = "master" ] && \
         [[ "${INPUT_NNODES:-0}" =~ ^[0-9]+$ ]] && [ "${INPUT_NNODES:-0}" -gt 1 ] && \
         [ -z "${MASTER_RUNTIME_DIR:-}" ]; then
        if [ "$_cleanup_master_state_unreadable" = true ] || \
           [ "$_cleanup_master_unverified" = true ] || \
           { [ "$_log_state_unavailable" = true ] && [ -z "$runner_state_dir" ]; }; then
          printf '::error::[cluster-run] phase=cleanup unable to verify master runtime directory cleanup\n' >&3
          _fin_status=1
        fi
      fi
      ;;
    summary)
      _clear_state queue_reason
      if [ -n "$log_state_dir" ]; then rmdir "$log_state_dir" 2>/dev/null || true; fi
      if [ -n "$runner_state_dir" ]; then rmdir "$runner_state_dir" 2>/dev/null || true; fi
      ;;
  esac
  return "$_fin_status"
}

child_pid=""
keepalive_pid=""

stop_keepalive() {
  if [ -n "$keepalive_pid" ]; then
    kill -TERM "$keepalive_pid" 2>/dev/null || true
    wait "$keepalive_pid" 2>/dev/null || true
    keepalive_pid=""
  fi
}

_on_signal() {
  local sig="$1"
  local _rc=143
  [ "$sig" = "INT" ] && _rc=130
  trap '' TERM INT
  set +e
  stop_keepalive
  if [ -n "$child_pid" ]; then
    kill -s "$sig" "$child_pid" 2>/dev/null || true
    wait "$child_pid"
    _rc=$?
    child_pid=""
  fi
  umask 077
  set +e
  _finalize_phase_state "$_rc"
  set -e
  umask "$_orig_umask"
  printf '[cluster-run] phase=%s status=cancelled rc=%s\n' "$phase" "$_rc" >&3
  exit "$_rc"
}

trap '_on_signal TERM' TERM
trap '_on_signal INT' INT

# Restore caller umask so NAS task records and artifacts retain standard permissions.
umask "$_orig_umask"

# Non-interactive background jobs inherit SIG_IGN for SIGINT/SIGQUIT per POSIX;
# restore SIG_DFL before exec so trapped Bash child scripts can handle SIGINT.
if command -v python3 >/dev/null 2>&1; then
  python3 -B -c '
import os, signal, sys
signal.signal(signal.SIGINT, signal.SIG_DFL)
signal.signal(signal.SIGQUIT, signal.SIG_DFL)
os.execvp(sys.argv[1], sys.argv[1:])
' "$@" 3>&- >&4 2>&1 4>&- &
else
  "$@" 3>&- >&4 2>&1 4>&- &
fi
child_pid=$!
exec 4>&-

if [ "$keepalive" = true ] && command -v python3 >/dev/null 2>&1; then
  keepalive_s="${CLUSTER_RUN_KEEPALIVE_SECONDS:-300}"
  [[ "$keepalive_s" =~ ^[1-9][0-9]*$ ]] || keepalive_s=300
  python3 -B -c '
import sys, time
label, interval = sys.argv[1], int(sys.argv[2])
elapsed = 0
while True:
    time.sleep(interval)
    elapsed += interval
    sys.stdout.write(f"[cluster-run] keepalive phase={label} elapsed_s={elapsed}\n")
    sys.stdout.flush()
' "$phase" "$keepalive_s" </dev/null >&3 2>/dev/null &
  keepalive_pid=$!
fi

set +e
wait "$child_pid"
rc=$?
set -e
child_pid=""
stop_keepalive

umask 077
set +e
_finalize_phase_state "$rc"
_fin_rc=$?
set -e
umask "$_orig_umask"

if [ "$rc" -eq 0 ] && [ "$_fin_rc" -ne 0 ]; then
  rc="$_fin_rc"
fi

if [ "$rc" -eq 0 ]; then
  printf '[cluster-run] phase=%s status=completed\n' "$phase" >&3
else
  printf '::error::[cluster-run] phase=%s status=failed rc=%s\n' "$phase" "$rc" >&3
fi
exit "$rc"
