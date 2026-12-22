# Cluster Run

A GitHub composite action that submits and manages framework-agnostic distributed jobs
(from a single card up to multi-node, multi-card) on a Kubernetes PPU cluster.

The action runs on a CPU-only orchestration runner and consumes no accelerator itself.
All PPU resources are requested by the worker pods it creates.

## Features

- Declarative inputs: node count, cards per node, image and command.
- Gang scheduling through `PodGroup` with a dedicated `ppu-scheduler` and
  multi-node pod anti-affinity.
- Standard distributed environment contract injected into every worker pod.
- Automatic source staging: `$GITHUB_WORKSPACE` (plus optional artifacts) is packed and
  extracted inside the worker pod.
- Default CPU/memory limits derived from board type and card count.
- Scheduling progress and worker output appear in distinct steps: placement must finish before the log step begins, which shows startup state and follows the full worker-0 log. By default, one deadline covers both steps; resources are still removed after errors or cancellation.
- One-line `PPU usage` notice on the run page plus a collapsed usage summary in the job log, covering queue time and occupied/execution PPU card-hours; the GitHub Job Summary is left untouched.
- One `PPU queue` annotation emitted after the job ends, listing each pod's queue time (creation until scheduling). It is a warning with the latest scheduling failure reason when any pod queued for five minutes or more or never scheduled, and a notice otherwise. Apart from these two and errors, the action creates no run annotations.
- Failed worker logs are printed in per-pod groups before resources are removed; a bounded log-read error never replaces the workload result.
- Optional kernel log (`dmesg`) collection from worker nodes.

## Usage

```yaml
jobs:
  train:
    runs-on: <cpu-orchestration-runner-label>
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false

      - uses: t-head/ci-infra/cluster-run@main
        with:
          image: <registry>/<image>:<tag>
          nnodes: 2
          nproc_per_node: 8
          node_selector: board-type=ZW-M890P
          timeout_minutes: 120
          command: |
            torchrun \
              --nnodes=$NNODES --nproc_per_node=$NPROC_PER_NODE \
              --node_rank=$NODE_RANK \
              --master_addr=$MASTER_ADDR --master_port=$MASTER_PORT \
              train.py
```

### Execution modes

| `nnodes` | Mode | Behavior |
|----------|------|----------|
| `0` (default) | Single pod | One pod, no `PodGroup` or headless `Service` |
| `1..N` | Gang | `N` worker pods, a `PodGroup` (`minMember=N`) and a headless `Service` for rendezvous |

`launch_mode` controls execution independently of allocation. `each-node` is the
unchanged default: every pod runs setup and then command. In multi-node `master`
mode, all pods install SSH, establish trusted passwordless connections, and run
setup; only worker-0 executes the foreground command. Worker SSH services remain
supervised until allocation cleanup. MPI is one possible master-mode launcher,
not a separate launch mode.

### Automatic SSH installation

Multi-node master mode installs `openssh-server`, the client package, `jq` and
required package dependencies inside each root container. Compatible installed
tools are reused. Otherwise, matching authenticated packages are read from
`/mnt/wl_nas/devops/cache/openssh`, or downloaded from Aliyun repositories and
cached. Global APT/YUM repository configuration is not replaced.

| Image OS | Installation path |
| --- | --- |
| Ubuntu 20.04/22.04/24.04; Debian 11/12/13 | APT and authenticated distro metadata |
| CentOS Linux 7 (x86_64) | YUM and signed RPM packages |
| CentOS Linux 8; CentOS Stream 8/9 (x86_64/aarch64) | DNF and signed RPM packages |
| Alibaba Cloud Linux 2/3 (x86_64/aarch64) | YUM/DNF and signed RPM packages |

CentOS releases that are end-of-life use the corresponding Aliyun archive;
installation support does not provide ongoing security maintenance. CentOS 7
and Alibaba Cloud Linux 2 use signed EPEL 7 packages for `jq`. RPM signing keys must match the fixed
vendor identities; an arbitrary NAS checksum or repository key is not trusted.

The container must have a writable root filesystem, Bash, its package manager,
GNU timeout/checksum tools, and a usable TLS trust store. RPM installation also
needs RPM signature tooling and key-download tooling. Frameworks such as MPI,
PCCL and the accelerator SDK are still supplied by the image or `setup_command`.
No privileged mode, source compilation, or multi-source fallback is enabled by
SSH installation. Master mode additionally requires namespace-scoped Secret
permissions and a runner-owned NAS runtime root prepared by cluster operations.

### What reaches the worker

Staging omits Git config files from repositories, submodules and worktrees so checkout
authentication is not carried into the archive. Objects, refs and `HEAD` are preserved
for commands such as `git describe --always`; the runner's workspace config is left
intact. Configure Git on the worker if the workload needs custom settings. The checkout
example disables credential persistence with `persist-credentials: false`.

Extra artifacts are copied by basename only when the workspace does not already contain
that name. Existing destinations are kept as-is, while missing paths are warning-only skips.

## Inputs

| Name | Required | Default | Description |
|------|----------|---------|-------------|
| `image` | yes | | Container image with job code and dependencies |
| `command` | yes | | Foreground shell command, on each node or only worker-0 according to launch mode |
| `launch_mode` | no | `each-node` | `each-node` or `master` |
| `setup_command` | no | | Per-node initialization; multi-node master establishes SSH first and retains exported variables |
| `ssh_port` | no | `2222` | Preferred SSH port; occupied ports use discovered per-node alternatives |
| `nnodes` | no | `0` | Single-pod mode at `0`; otherwise the number of gang-scheduled pods |
| `nproc_per_node` | no | `1` | PPU cards requested per pod (`alibabacloud.com/ppu`) |
| `namespace` | no | `default` | Kubernetes namespace |
| `timeout_minutes` | no | `60` | Combined scheduling, startup and execution limit; when `execution_timeout_minutes` is set, bounds scheduling time only |
| `execution_timeout_minutes` | no | | Execution budget measured from the latest worker container start (`startedAt`) |
| `startup_timeout_minutes` | no | | Separate budget for image pull and container startup after all pods reach `PodScheduled`; requires `execution_timeout_minutes` |
| `host_volumes` | no | | `/host/a:/ctr/a[:ro\|:rw],...`; explicit extra mounts, see storage policy below |
| `extra_env` | no | | `KEY1=VAL1,KEY2=VAL2` |
| `master_port` | no | `29500` | Rendezvous port |
| `cleanup_policy` | no | `always` | Accepted but not applied; resource removal is unconditional |
| `source_dir` | no | `/workspace/source` | Path where staged source is extracted in the pod |
| `node_selector` | no | | `KEY1=VAL1,...`, merged into `spec.nodeSelector` |
| `rack_policy` | no | | `same` for one automatically selected ICN rack, `spread` for balanced multi-rack placement; empty imposes no rack constraint |
| `rack_count` | no | | Exact rack count with `spread`, between 2 and `nnodes`; empty uses all eligible racks |
| `segment_policy` | no | | `same` keeps all workers in one automatically selected ICN segment (810E only); empty imposes no segment constraint |
| `container_options` | no | | YAML snippet, see below |
| `artifact_paths` | no | | Extra paths (one per line) staged with the source |
| `job_suffix` | no | | Readable segment of resource names; a unique hash is always appended |
| `dmesg_policy` | no | `never` | No logs with `never`; either `on_failure` or `always` enables collection, printing and NAS storage |
| `log_dir` | no | | Runner-local absolute directory outside `GITHUB_WORKSPACE`; when set, detailed step logs go to private files instead of the workflow console |

With `execution_timeout_minutes` set, all worker containers must start within
`startup_timeout_minutes` of scheduling. If no startup budget is specified,
this startup window defaults to `execution_timeout_minutes`. The overall pod
deadline is the sum of `timeout_minutes`, `execution_timeout_minutes`, and any
explicit `startup_timeout_minutes`. With no explicit startup budget, execution
can use time left over from scheduling but cannot extend past that overall
deadline. Set a startup budget to give workers the full execution time even
after late scheduling and a cold image pull.

Changing `cleanup_policy` cannot keep pods or other job resources, which are removed
for all terminal states. The current implementation treats `on_failure` exactly like
`always`: kernel logs also remain on NAS after successful execution, not just after
an error, deadline or cancellation.

### Storage mount policy

Worker pods mount shared storage under a fixed least-privilege policy; there is no
input to widen it:

| Mount | Mode | Provided |
|---|---|---|
| `/nas_aisw`, `/mnt/wl_nas`, `/wl_nas` roots | read-only | always |
| `/mnt/wl_nas/devops/<run_id>-<run_attempt>/` and `/wl_nas/devops/<run_id>-<run_attempt>/` | read-write | always (run-scoped working directory) |
| `/mnt/wl_nas/devops/runtime/master/<job-id>/` | read-write | multi-node `master` mode |
| `/mnt/wl_nas/devops/dmesg/<run_id>-<run_attempt>/<job_name>/` | read-write | `dmesg_policy != never` |
| `/mnt/wl_nas/devops/cache/openssh/` | read-only | `master` mode (cache hits still work; backfill degrades) |
| anything else | `:ro` / `:rw` per declaration | explicit `host_volumes` entry |

Root mounts use `hostPath.type: DirectoryOrCreate` so nodes without a NAS mount
point still start the pod (an empty read-only directory); explicit `:ro`
declarations use `Directory` and require the source to exist.

The policy binds non-privileged workers. `container_options.privileged: true` is an
explicit, workflow-author-approved exit from the mount boundary (privileged containers
can remount binds); for non-privileged workers `cap_add` rejects `SYS_ADMIN`,
`CAP_SYS_ADMIN` and `ALL` after normalization.

`host_volumes` accepts `/host/path:/container/path[:ro|:rw]` (mode defaults to `rw`,
case-insensitive). Read-only mounts use `hostPath.type: Directory` (the directory must
exist); read-write mounts use `DirectoryOrCreate`. Declarations are validated before
any Kubernetes resource is created: absolute normalized paths only, no duplicate
container paths, no overlap with runtime-owned mounts (`/dev/shm`, `/run/cluster*`),
action-owned policy subtrees (master runtime, dmesg, openssh cache) or the staged
source directory. NAS roots cannot be remounted read-write; an identical `:ro` root
declaration is deduplicated. Source staging extraction reads the tarball through the
read-only `/mnt/wl_nas` root, so no extra mount is needed for it.

### `log_dir`

For public repositories that must not print internal cluster paths, node names, or raw
worker output to the workflow console, set `log_dir` to an absolute directory outside
`GITHUB_WORKSPACE` (and outside its resolved physical path). The directory is created
with `0700` permissions and each log file with `0600`, while the caller's original
`umask` is restored so NAS staging and dashboard records keep standard permissions.

- Detailed output from every phase is redirected into per-job files under
  `${log_dir}/${job_name}/`: `stage.log`, `submit.log`, `monitor.log`, `cleanup.log`,
  `summary.log`, and (when `dmesg_policy != 'never'`) `dmesg.log`. `Setup kubectl` writes
  `setup-<run_id>-<run_attempt>.log` under `log_dir/_setup/`.
- The console shows only minimal `[cluster-run] phase=... status=...` lines plus a
  path-free `::error::` on failure. Because the runner echoes resolved step env values
  into the log, internal handoff values (staging path, master runtime dir, queue reason,
  pod names, racks) are registered as `::add-mask::` so those echoes render as `***`.
  Masks are emitted through an unredirected console channel *before* the values are
  written to `GITHUB_ENV`/`GITHUB_OUTPUT`, so a cancellation `SIGKILL` cannot leave a
  later step header unmasked; the wrapper also re-masks after each step as a safety net.
  The runner name is masked during setup, and `cleanup` clears `SOURCE_STAGE_DIR` from
  the outer environment so later caller steps do not inherit the internal staging path.
- Before worker pods are deleted, `report-job.sh` writes best-effort `0600` snapshots
  `pod-status-worker-<i>.json` (and `pod-status.json` for `worker-0`) under
  `${log_dir}/${job_name}/`, reusing the pod query it already performs. These capture the
  Kubelet-resolved `status.containerStatuses[].imageID` digest and container state for
  provenance checks and OOM/eviction triage; they never block reporting or cleanup.
- During `submit` and `monitor`, a single-process keepalive writes
  `[cluster-run] phase=<phase> status=running elapsed_s=...` to the unredirected console
  every `CLUSTER_RUN_KEEPALIVE_SECONDS` (default `600`). This keeps the runner's
  `pods/exec` stream from idling: kubelet closes idle streaming connections after
  `streamingConnectionIdleTimeout` (default 4h), which would otherwise force-close a
  silent redirected step mid-run and falsely report it as successful. The keepalive
  requires `python3` (a console warning is emitted and the run continues without it if
  absent) and is reaped before the console channel closes.
- Scheduling, step outputs, `GITHUB_ENV`/`GITHUB_OUTPUT` handoffs, dashboard task records
  and exit codes are unchanged: the wrapper only redirects stdout/stderr and execs the
  original script transparently when `log_dir` is empty. The setup phase always writes
  under `log_dir/_setup/` and other phases require a safe `JOB_NAME` token, so an inherited
  outer `JOB_NAME` cannot escape the log directory. If private logging becomes
  unavailable, the `cleanup` phase still runs (with a console warning) so cluster
  resources are always removed; other phases fail closed.

Because GitHub Actions prints non-secret action inputs in step headers, public-repository
callers should source `log_dir` from a secret or emit `::add-mask::` before invoking the
action so the path itself is not exposed.

### `rack_policy`

Choose a placement policy without naming racks:

```yaml
nnodes: 4
nproc_per_node: 1
node_selector: "board-type=ZW-M890P,nic-type=cx8"
rack_policy: same
```

| Policy | Placement |
| --- | --- |
| Empty (default) | No additional rack constraint; existing node selectors still apply |
| `same` | All workers share one automatically selected rack; a single worker is also supported |
| `spread` | Workers span at least two matching racks with a count difference of at most one across eligible racks |

Set `rack_policy: spread` for cross-rack placement. For example, six workers across
three eligible racks distribute 2+2+2; eight workers across three distribute 3+3+2.
Without `rack_count`, this is not one worker per rack, nor an exactly-two-rack policy.
The rack of worker-0 and worker rank placement are scheduler decisions.
The existing PodGroup and per-host anti-affinity remain unchanged.

An active policy requires `board-type=ZW-M890P` in `node_selector` and nodes with an
`icn-rack` label; other conditions such as `nic-type` are combined with it.
`spread` requires `nnodes >= 2`. A simultaneous explicit `icn-rack` node selector
is rejected; use that selector only when the policy is empty. 810E has no rack
labels and rejects either active policy; use `segment_policy` for 810E segment placement.

`same` uses required task-scoped rack affinity; the first assumed worker anchors
placement. Kubernetes does not backtrack the whole gang to another rack if the
selected rack lacks capacity, so the job may wait even if another rack has room.
`spread` uses `maxSkew=1`, `minDomains=2`, and `DoNotSchedule`, honoring node affinity
and taints. Eligible domains are not a snapshot of free capacity: a rack with no
room can still constrain spreading. With fewer than two domains, the group cannot
finish placement. Constraints are never silently relaxed; unavailable placement
waits within `timeout_minutes`, which also covers execution. Gang scheduling is not
transactional resource reservation. Scheduled-pod logs include the actual node rack.

### `rack_count`

With `spread`, request an exact rack count without naming the racks:

```yaml
nnodes: 8
nproc_per_node: 1
node_selector: "board-type=ZW-M890P,nic-type=cx8"
rack_policy: spread
rack_count: 4
```

This selects four racks with two workers per rack. Set `rack_count: 2` for four
workers in each of two racks. Counts that do not divide `nnodes` evenly differ by
at most one: five workers with two racks use 3+2. `rack_count` must be a positive
integer between 2 and `nnodes`; supplying it with `same` or an empty policy is an
error. Leave it empty to spread across all eligible racks.

The Action selects the largest matching candidate rack groups, with rack names
breaking ties. Candidates must match the node selectors, be Ready and uncordoned,
have no blocking NoSchedule/NoExecute taints, and register at least
`nproc_per_node` PPU devices each. Each selected rack needs enough distinct nodes
for its balanced share. Too few candidates are rechecked within the shared job
timeout before worker resources are created.

Selected racks are enforced through `icn-rack` node affinity and
`minDomains=rack_count`; other racks cannot be used. Candidate counts describe
registered capacity, not current free PPU/CPU/memory or reservations. Kubernetes
still arbitrates resource competition, and a selected rack becoming unavailable
can keep the group queued; the Action does not switch racks after submission or
relax the count. Explicit per-rack names and counts are not an input; a fixed
single-rack selector remains available when `rack_policy` is empty.

### `segment_policy`

810E nodes have no ICN rack; their interconnect domain is a segment, carried by the
node label `segment` (for example `segment=SG23`). `segment_policy: same` keeps all
workers of a job inside one automatically selected segment:

```yaml
nnodes: 2
nproc_per_node: 8
node_selector: "board-type=OAM-810E"
segment_policy: same
```

Only `same` is supported; there is no spread or count variant. An active policy
requires `board-type=OAM-810E` or `board-type=ZW-810E` in `node_selector` (normalized
to `OAM-810E`) and nodes with a `segment` label; it is mutually exclusive with
`rack_policy` and `rack_count`. A simultaneous explicit `segment` node selector is
rejected; use that selector only when the policy is empty to pin one segment.

Placement uses the same mechanism as `rack_policy: same`: required `segment` node
affinity plus task-scoped pod affinity with `topologyKey: segment`, so the first
assumed worker anchors the segment and Kubernetes does not backtrack the whole gang
to another segment when it lacks capacity. A single worker is also supported.
Unavailable placement waits within `timeout_minutes`; constraints are never silently
relaxed. Scheduled-pod logs include the actual node segment, and `task_segments`
reports the per-worker values in rank order.

### `container_options`

| Key | Maps to |
|-----|---------|
| `privileged` | container `securityContext.privileged` |
| `host_ipc` | pod `spec.hostIPC` |
| `host_network` | pod `spec.hostNetwork` (sets `dnsPolicy: ClusterFirstWithHostNet`) |
| `dns_policy` | pod `spec.dnsPolicy` |
| `shm_size` | `/dev/shm` emptyDir `sizeLimit` (default `64Gi`) |
| `cap_add` | `securityContext.capabilities.add`, comma separated |
| `cpus` / `cpu` | `resources.limits.cpu` |
| `memory` | `resources.limits.memory`; docker units `b/k/m/g/t` are converted |

When `cpus` or `memory` is not set, limits are computed per card and then capped:
`ZW-M890P` uses 31 cores and 256Gi (memory capped at 2048Gi), while `OAM-810E`
(including `ZW-810E`) uses 11 cores and 100Gi, with memory capped at
`min(cards * 100, 1600)Gi`. The 810E per-card values are the whole-node caps
(176 cores / 1600Gi) divided evenly over 16 cards, so a whole-node job requests
exactly the caps. The caps stay below node allocatable, leaving headroom for
daemons and co-tenant jobs so whole-node jobs never deadlock gang scheduling.
To request more, set `container_options.memory`
explicitly — the cap only applies to the auto-computed default.
Without a `board-type` selector, `OAM-810E` values are used.
Board equivalence affects resource defaults only; node selection retains the supplied label value.

## Environment contract

Each worker pod receives:

| Variable | Value |
|----------|-------|
| `NNODES` / `WORLD_SIZE` | Number of worker pods |
| `NPROC_PER_NODE` | Cards per pod |
| `NODE_RANK` / `RANK` | Pod index |
| `LOCAL_RANK` | `0` |
| `MASTER_ADDR` | Standalone pod: `127.0.0.1`; gang workers: worker-0 headless `Service` DNS name |
| `MASTER_PORT` | `master_port` input |
| `NODE_NAME` | Kubernetes node name |
| `SOURCE_DIR` | Source extraction directory |
| `CLUSTER_HOSTS_FILE` | Multi-node master: local ordered FQDN list |
| `CLUSTER_NODES_FILE` | Multi-node master: local node metadata with actual SSH ports |

Master mode provides `cluster-ssh` and `cluster-exec` to select each destination's
actual port and enforce host-key verification. They accept the trusted FQDN, an
unambiguous pod/host IP, or a unique first-label short hostname; dialing still uses
the mapped FQDN and rank host key. Remote commands restore the
destination node's exported environment; node-level RANK/WORLD_SIZE are not MPI
process ranks. The orchestrator must wait for all remote tasks and propagate
their failures before exiting. Command completion is recorded independently of
container shutdown; up to ten seconds after the deadline are reserved only for
reporting that result and stopping SSH services, not for extending the command budget.

Variables declared in the workflow or job `env` context are forwarded automatically.

## Outputs

| Name | Description |
|------|-------------|
| `job_name` | Resource name of the job |
| `job_status` | `succeeded`, `failed`, `timeout`, `cancelled` |
| `duration_seconds` | Job duration |
| `queue_duration_seconds` | Time until all PPU pods are scheduled |
| `occupied_ppu_card_hours` | PPU card-hours from pod scheduling until completion, including image pulling and startup |
| `execution_ppu_card_hours` | PPU card-hours while worker containers are running |
| `task_pods` | Comma-separated worker pod names |
| `task_racks` | JSON array of `icn-rack` values per worker in rank order; empty unless `rack_policy` is set |
| `task_segments` | JSON array of `segment` values per worker in rank order; empty unless `segment_policy` is set |

The queue duration is measured from the first pod creation until every pod is scheduled. For a pod
that never schedules, it is measured until the job ends. Both card-hours metrics sum each
pod independently, so multi-node jobs are accounted for correctly.

## Action layout

```
action.yml          Composite action definition
scripts/            Naming, submission, cleanup and dmesg scripts
tests/              Workload lifecycle and source-transfer checks
```
