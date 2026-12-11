# CI Infrastructure

Shared building blocks for CI automation: a composite action for cluster
workloads and reusable workflows for build, release and publishing pipelines.

## Actions

- [`cluster-run`](cluster-run): Submit and manage single-node or distributed
  jobs on the Kubernetes PPU cluster from a CPU-only orchestration runner.
  See its [README](cluster-run/README.md) for inputs, execution modes and the
  distributed environment contract.

## Reusable workflows

Called through `jobs.<job_id>.uses: t-head/ci-infra/.github/workflows/<name>.yml@main`.
Each template directory under [`ci-workflows`](ci-workflows) has its own README,
helper scripts and a complete caller example.

| Template | Workflow entry point | Purpose |
|----------|----------------------|---------|
| [`build-and-push-docker`](ci-workflows/build-and-push-docker) | `build-and-push-docker.yml` | Build a `linux/amd64` image and push it to GHCR, the T-Head registry, or both. |
| [`build-and-push-tmp-docker`](ci-workflows/build-and-push-tmp-docker) | `build-and-push-tmp-docker.yml` | Build a temporary image and push it to the Artifactory `docker_tmp` repository. |
| [`push-tmp-wheel`](ci-workflows/push-tmp-wheel) | `push-tmp-wheel.yml` | Publish wheels from a run artifact to the Artifactory `pypi_tmp` repository. |
| [`upload-artifact-properties`](ci-workflows/upload-artifact-properties) | `upload-artifact-properties.yml` | Upload a run artifact ZIP to a versioned Artifactory path and set properties on it. |
| [`release-pypi`](ci-workflows/release-pypi) | `matrix-release.yml` | Build and release Python packages across a Python / OS / HGGCRT / PyTorch / SDK matrix. |
| — | `nightly-build.yml` | Reusable nightly build entry point expanding the same package build matrix. |

## Repository CI

The `*-ci.yml` workflows check the Docker and release templates; they are
path-scoped and run only when the template directories or workflow files they
cover change. [`cluster-run-ci.yml`](.github/workflows/cluster-run-ci.yml)
checks the `cluster-run` action itself with staging contract tests plus
end-to-end scenarios on real PPU boards.
