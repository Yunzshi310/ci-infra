#!/usr/bin/env bash
set -eo pipefail

echo "::group::Prepare source archive on NAS (tar)"
_nas_root="${CLUSTER_RUN_NAS_DEVOPS_DIR:-/wl_nas/devops}"
_tmp_prefix="${CLUSTER_RUN_STAGE_TMP_PREFIX:-/tmp/source-}"
STAGE_TARBALL="${_nas_root%/}/${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}/${JOB_NAME}/source.tar.gz"
echo "NAS staging tarball: $STAGE_TARBALL"
echo "Source directory:    $GITHUB_WORKSPACE"
# Ensure the NAS target directory exists and is writable.
if [ ! -d "$_nas_root" ]; then
  echo "[warn] NAS devops directory does not exist; attempting to create it..."
  mkdir -p "$_nas_root" && chmod 777 "$_nas_root"
fi
mkdir -p "$(dirname "$STAGE_TARBALL")"
# Process artifact_paths: copy extra artifacts into the workspace to include in the archive.
if [ -n "${ARTIFACT_PATHS:-}" ]; then
  echo "Processing additional artifact paths..."
  while IFS= read -r _apath; do
    # Skip empty and whitespace-only lines.
    [ -z "$(printf '%s' "$_apath" | tr -d '[:space:]')" ] && continue
    # Trim leading and trailing whitespace.
    _apath="$(printf '%s' "$_apath" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
    # Resolve relative paths against GITHUB_WORKSPACE.
    if [[ "$_apath" != /* ]]; then
      _apath="$GITHUB_WORKSPACE/$_apath"
    fi
    if [ ! -e "$_apath" ]; then
      echo "[warn] Artifact path does not exist; skipping: $_apath"
      continue
    fi
    _basename="$(basename "$_apath")"
    # Copy only if the basename is absent from the workspace.
    if [ ! -e "$GITHUB_WORKSPACE/$_basename" ]; then
      cp -a "$_apath" "$GITHUB_WORKSPACE/$_basename"
      echo "Staged additional artifact: $_apath -> $_basename"
    else
      echo "Artifact is already present in the workspace: $_basename"
    fi
  done <<< "$ARTIFACT_PATHS"
fi
# Archive the local workspace first, then copy to NAS to avoid excessive NFS file operations and silly renames.
echo "GITHUB_WORKSPACE=$GITHUB_WORKSPACE"
echo "Top-level workspace contents:"
ls -la "$GITHUB_WORKSPACE/" | head -30 || true
echo "Workspace .github directory:"
ls -la "$GITHUB_WORKSPACE/.github/" 2>/dev/null | head -10 || echo "(.github directory does not exist)"
_local_tmp_dir="$(mktemp -d "${_tmp_prefix}${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}.XXXXXX")"
_local_tarball="${_local_tmp_dir}/source.tar.gz"
trap 'rm -rf -- "${_local_tmp_dir:-}"' EXIT
tar czf "$_local_tarball" \
  --exclude='*/.git/config' --exclude='*/.git/config.worktree' \
  --exclude='*/.git/modules/*/config' --exclude='*/.git/modules/*/config.worktree' \
  --exclude='*/.git/worktrees/*/config' --exclude='*/.git/worktrees/*/config.worktree' \
  -C "$GITHUB_WORKSPACE" .
cp "$_local_tarball" "$STAGE_TARBALL"
rm -rf -- "$_local_tmp_dir"
trap - EXIT
echo "SOURCE_STAGE_DIR=$STAGE_TARBALL" >> "$GITHUB_ENV"
echo "✓ Source archived and staged on NAS: $STAGE_TARBALL ($(du -h "$STAGE_TARBALL" | cut -f1))"
echo "::endgroup::"
