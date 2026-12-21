# Archive Logs

Best-effort archival of a runner-local log directory into persistent private
storage, for callers of `cluster-run` (or any step) whose logs would otherwise
disappear with the ephemeral runner pod.

```yaml
- name: Run workload on PPU
  uses: t-head/ci-infra/cluster-run@main
  with:
    log_dir: ${{ runner.temp }}/cluster-run-logs
    # ...existing inputs

- name: Archive private logs
  if: always()
  uses: t-head/ci-infra/archive-logs@main
  with:
    log_dir: ${{ runner.temp }}/cluster-run-logs
    subpath: sglang/logs/sglang
```

The directory is copied to
`<PPU_CI_PRIVATE_RESULTS_ROOT>/<subpath>/<run_id>-<run_attempt>/<runner_name>/`,
preserving the per-job layout that already exists inside `log_dir`, including pod
snapshot files. `PPU_CI_PRIVATE_RESULTS_ROOT` comes from the runner environment and
is masked; `subpath` is caller-chosen. Archived directories are 0700 and files 0600.
The runner name keeps parallel jobs and matrix legs from overwriting each other's
logs, while repeated archival within one job tops up the same directory. The full
destination is also exposed as the `destination` step output. Symlinks found in
`log_dir` or already present in the destination are not archived, so archived
content cannot point outside the store, and a partially failed copy is still
cleaned and hardened.

Because the destination contains the masked results root and runner name, GitHub
Actions drops it from **job-level** outputs (`Skip output ... may contain secret`):
use the `destination` output only within the same job, and locate the archive on
disk from other jobs.

Public-repository callers should mask `log_dir` beforehand if its value must stay
out of the console: it is echoed in the step environment header before this script
runs. `log_dir` and the destination must not contain each other, and neither may
contain `GITHUB_WORKSPACE` or be contained by it.

## Guarantees

- **Never changes the job result.** An unset results root, a missing `log_dir`, an
  invalid path or any I/O failure emits a path-free `::warning::` and exits 0.
  Run the step with `if: always()` so cleanup and dmesg output are included.
- **No change to the producing action.** Logging still happens on the runner's
  local disk during the run, so a storage hiccup can only cost the archive, never
  the CI job itself.
- Paths must be absolute, outside `GITHUB_WORKSPACE`, and free of symlinked
  components. `subpath` must be relative and must not contain `.` or `..`.

## Scope note

The results root is an ordinary path, not a credential. It is readable by whatever
can read the runner environment; do not place secrets in it or in the archived
content you intend to keep private from the workload itself.
