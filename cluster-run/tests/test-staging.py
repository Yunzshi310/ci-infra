#!/usr/bin/env python3
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest


ACTION = Path(__file__).resolve().parent.parent
WORKFLOW = ACTION.parent / ".github" / "workflows" / (ACTION.name + "-ci.yml")


def load_yaml(path):
    result = subprocess.run(
        ["ruby", "-ryaml", "-rjson", "-e",
         "puts JSON.generate(YAML.safe_load(File.read(ARGV.fetch(0)), aliases: true))",
         str(path)], check=True, text=True, capture_output=True)
    return json.loads(result.stdout)


def wrapper(tool):
    return ("#!/bin/sh\nexec " + shlex.quote(sys.executable) + " "
            + shlex.quote(str(Path(__file__).resolve()))
            + " --fake " + tool + ' "$@"\n')


def fake_command(tool, args):
    root = Path(os.environ["STAGING_FIXTURE"])
    fixture = json.loads((root / "fixture.json").read_text())
    with (root / "calls.jsonl").open("a") as calls:
        calls.write(json.dumps({"tool": tool, "args": args}) + "\n")
    hang = fixture.get("hang_snapshot")
    if ((tool == "python3" and hang == "python3") or (tool == "kubectl" and args[0] == "get"
            and args[1] == hang and args[-2:] == ["-o", "json"])):
        (root / "snapshot-started").touch()
        time.sleep(8)
        (root / "snapshot-finished").touch()
    if tool == "tar":
        if fixture.get("tar_status"):
            return fixture["tar_status"]
        return subprocess.run([os.environ["STAGING_REAL_TAR"], *args]).returncode
    if tool == "timeout":
        foreground = args[1] == "--foreground"
        duration = 2 if foreground else 1
        with subprocess.Popen(args[duration + 1:], start_new_session=not foreground,
                              env={**os.environ, "STAGING_API_TIMEOUT": args[duration]}) as child:
            try:
                return child.wait(timeout=float(args[duration].removesuffix("s")) or None)
            except subprocess.TimeoutExpired:
                try:
                    if foreground:
                        child.kill()
                    else:
                        os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                return 137
    if tool == "kubectl":
        if any(arg.startswith("--request-timeout=") for arg in args):
            raise ValueError("Request timeout overrides break in-cluster configuration")
        if args[0] == "version":
            if "--client" not in args and not os.environ.get("STAGING_API_TIMEOUT"):
                raise ValueError("Server version requests must have an outer deadline")
            print("fixture kubectl")
            return 0 if "--client" in args else fixture.get("server_status", 0)
        if args[:2] == ["get", "crd"]:
            if not os.environ.get("STAGING_API_TIMEOUT"):
                raise ValueError("CRD requests must have an outer deadline")
            if args[2] != "podgroups.scheduling.x-k8s.io":
                raise ValueError("Only x-k8s.io PodGroups are supported")
            return fixture.get("crd_status", 0)
        if args[:2] == ["auth", "can-i"]:
            if not os.environ.get("STAGING_API_TIMEOUT"):
                raise ValueError("Secret permission checks must have an outer deadline")
            denied = fixture.get("denied_secret_verb") == args[2]
            print("no" if denied else "yes")
            return int(denied)
        if args[:2] == ["create", "-f"] and fixture.get("inspect_submit"):
            snap_dir = Path(os.environ["INPUT_LOG_DIR"]) / os.environ["JOB_NAME"]
            (root / "snapshots-at-create.json").write_text(json.dumps(sorted(p.name for p in snap_dir.iterdir())))
            return 23  # Stop submit at the first pod create attempt.
        if args[0] == "delete":
            return 0
        if args[0] == "get" and args[1] in ("svc", "podgroups.scheduling.x-k8s.io", "secret", "secrets"):
            if fixture.get("remaining_resource") == args[1]:
                print(args[1] + "/remaining")
            return fixture.get("resource_query_status", 0)
        if args[:2] == ["get", "pods"]:
            if args[-2:] == ["-o", "json"] and "pods_json" in fixture:
                if fixture.get("swap_snapshot_dir"):
                    snap_dir = Path(os.environ["INPUT_LOG_DIR"]) / os.environ["JOB_NAME"]
                    snap_dir.rename(root / "pinned-log-dir")
                    snap_dir.symlink_to(root / "outside", target_is_directory=True)
                print(json.dumps({"items": fixture["pods_json"]}))
                return fixture.get("pods_json_status", 0)
            print(fixture.get("pods", ""), end="")
            return fixture.get("query_status", 0)
        if args[:2] == ["get", "events"] and "events" in fixture:
            items = fixture["events"]
            if "--field-selector" in args:
                selector = args[args.index("--field-selector") + 1]
                fields = dict(part.split("=", 1) for part in selector.split(",") if "=" in part)
                name = fields.get("involvedObject.name")
                uid = fields.get("involvedObject.uid")
                items = [event for event in items
                         if (name is None or event.get("involvedObject", {}).get("name") == name)
                         and (uid is None or event.get("involvedObject", {}).get("uid") == uid)]
            print(json.dumps({"items": items}))
            return 0
        if args[:2] == ["get", "nodes"]:
            print(json.dumps({"items": fixture.get("nodes", [])}))
            return fixture.get("query_status", 0)
    if tool == "curl":
        if "-o" in args:
            Path(args[args.index("-o") + 1]).write_text(wrapper("kubectl"))
        else:
            print("v1.31.0")
        return 0
    if tool == "file":
        print("fixture download: " + ("ELF binary" if fixture.get("elf", True) else "HTML document"))
        return 0
    if tool == "install":
        return 1
    raise ValueError(f"Unexpected fixture command: {tool} {args}")


class StagingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.action = load_yaml(ACTION / "action.yml")
        cls.workflow = load_yaml(WORKFLOW)
        cls.bash = shutil.which("bash")
        cls.tar = os.environ.get("STAGING_TAR") or shutil.which("gtar") or shutil.which("tar")
        if not cls.bash or not cls.tar:
            raise RuntimeError("Bash and GNU tar are required")

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="ppu-staging-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.nas = self.root / "nas"
        self.nas.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        (self.root / "fixture.json").write_text("{}")
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("INPUT_", "GITHUB_", "JOB_", "GIT_"))
                    and key not in ("BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", "TAR_OPTIONS", "SNAPSHOT_TIMEOUT",
                                    "CLUSTER_RUN_INVOCATION_ID")}
        self.env.update(
            HOME=str(self.home), PATH=str(self.bin) + os.pathsep + os.environ["PATH"],
            STAGING_FIXTURE=str(self.root), STAGING_REAL_TAR=str(self.tar),
            GITHUB_WORKSPACE=str(self.workspace), GITHUB_RUN_ID="1234", GITHUB_RUN_ATTEMPT="1",
            JOB_NAME="fixture-job", ARTIFACT_PATHS="", GITHUB_ENV=str(self.root / "env"),
            GITHUB_PATH=str(self.root / "path"), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        self.fake("tar")

    def fake(self, tool, directory=None):
        path = (directory or self.bin) / tool
        path.write_text(wrapper(tool))
        path.chmod(0o755)
        return path

    def fixture(self, **values):
        (self.root / "fixture.json").write_text(json.dumps(values))

    def step(self, name):
        return next(step["run"] for step in self.action["runs"]["steps"] if step["name"] == name)

    def shell(self, script, env=None):
        return subprocess.run([self.bash, "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
                              env=env or self.env, text=True, capture_output=True, timeout=30)

    def stage(self, paths=""):
        env = dict(self.env, ARTIFACT_PATHS=paths)
        script = (ACTION / "scripts" / "stage-source.sh").read_text().replace("/wl_nas/devops", str(self.nas))
        script = script.replace("/tmp/source-", str(self.root / "source-"))
        return self.shell(script, env)

    def staged(self):
        return self.nas / "1234-1" / "fixture-job" / "source.tar.gz"

    def assert_staged(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.staged().is_file())
        self.assertEqual((self.root / "env").read_text(), "SOURCE_STAGE_DIR=" + str(self.staged()) + "\n")

    def git(self, *args, directory=None):
        result = subprocess.run(
            ["git", "-C", str(directory or self.workspace),
             "-c", "user.name=Staging Fixture", "-c", "user.email=staging@example.invalid", *args],
            env=self.env, check=True, text=True, capture_output=True, timeout=30)
        return result.stdout.strip()

    def test_gnu_tar_is_used(self):
        result = subprocess.run([self.tar, "--version"], check=True, text=True, capture_output=True)
        self.assertIn("GNU tar", result.stdout, "Set STAGING_TAR to a GNU tar binary on macOS")

    def test_git_configs_excluded_and_version_metadata_preserved(self):
        self.git("init", "-q")
        (self.workspace / "tracked.txt").write_text("version fixture\n")
        self.git("add", "tracked.txt")
        self.git("commit", "-qm", "Create isolated staging fixture")
        self.git("tag", "-a", "staging-v1", "-m", "Version fixture")
        expected = self.git("describe", "--always")
        snapshots = {}
        for prefix in ("", "nested/"):
            for suffix in ("config", "config.worktree", "modules/sub/config", "modules/sub/config.worktree",
                           "modules/sub/modules/deep/config", "modules/sub/modules/deep/config.worktree",
                           "worktrees/linked/config", "worktrees/linked/config.worktree",
                           "modules/sub/worktrees/linked/config.worktree"):
                relative = prefix + ".git/" + suffix
                config = self.workspace / relative
                config.parent.mkdir(parents=True, exist_ok=True)
                with config.open("a") as handle:
                    handle.write('\n[http "https://example.invalid/"]\n\textraheader = fake-tokenmarker-' + relative + '\n')
                snapshots[relative] = config.read_bytes()
        result = self.stage()
        self.assert_staged(result)
        with tarfile.open(self.staged()) as archive:
            members = archive.getmembers()
            names = {member.name.removeprefix("./") for member in members}
            for relative in snapshots:
                self.assertNotIn(relative, names)
            self.assertIn(".git/HEAD", names)
            self.assertIn(".git/refs/tags/staging-v1", names)
            self.assertTrue(any(name.startswith(".git/objects/") for name in names))
            for member in members:
                if member.isfile():
                    self.assertNotIn(b"fake-tokenmarker", archive.extractfile(member).read())
        extracted = self.root / "extracted"
        extracted.mkdir()
        subprocess.run([self.tar, "xzf", str(self.staged()), "-C", str(extracted)], check=True, env=self.env)
        self.assertEqual(self.git("describe", "--always", directory=extracted), expected)
        for relative, contents in snapshots.items():
            self.assertEqual((self.workspace / relative).read_bytes(), contents)

    def test_same_source_and_duplicate_paths_are_skipped(self):
        artifact = self.workspace / "artifact"
        artifact.mkdir()
        (artifact / "marker").write_text("original")
        self.assert_staged(self.stage("artifact\n" + str(artifact) + "\n" + str(artifact)))
        self.assertFalse((artifact / "artifact").exists())
        self.assertEqual((artifact / "marker").read_text(), "original")
        with tarfile.open(self.staged()) as archive:
            self.assertEqual(archive.extractfile("./artifact/marker").read(), b"original")

    def test_existing_destination_is_kept(self):
        source = self.root / "outside" / "artifact"
        source.parent.mkdir()
        source.write_text("external")
        target = self.workspace / "artifact"
        target.write_text("workspace")
        result = self.stage(str(source))
        self.assert_staged(result)
        self.assertEqual(target.read_text(), "workspace")
        with tarfile.open(self.staged()) as archive:
            self.assertEqual(archive.extractfile("./artifact").read(), b"workspace")

    def test_source_symlink_is_copied_as_link(self):
        payload = self.root / "payload"
        payload.write_text("external")
        source = self.root / "artifact-link"
        source.symlink_to(payload)
        result = self.stage(str(source))
        self.assert_staged(result)
        target = self.workspace / source.name
        self.assertTrue(target.is_symlink())
        self.assertEqual(os.readlink(target), str(payload))
        with tarfile.open(self.staged()) as archive:
            self.assertTrue(archive.getmember("./artifact-link").issym())

    def test_missing_artifact_path_is_warned_and_skipped(self):
        result = self.stage("missing-artifact")
        self.assert_staged(result)
        self.assertIn("[warn]", result.stdout)
        self.assertIn(str(self.workspace / "missing-artifact"), result.stdout)
        self.assertNotIn("::error::", result.stdout)

    def test_hardlink_to_same_file_is_skipped(self):
        artifact = self.root / "artifact"
        artifact.write_text("same inode")
        os.link(artifact, self.workspace / "artifact")
        self.assert_staged(self.stage(str(artifact)))
        self.assertTrue(os.path.samefile(artifact, self.workspace / "artifact"))
        with tarfile.open(self.staged()) as archive:
            self.assertEqual(archive.extractfile("./artifact").read(), b"same inode")

    def test_existing_directory_destination_is_kept(self):
        source = self.root / "outside" / "artifact"
        source.mkdir(parents=True)
        (source / "marker").write_text("external")
        target = self.workspace / "artifact"
        target.mkdir()
        (target / "marker").write_text("workspace")
        result = self.stage(str(source))
        self.assert_staged(result)
        self.assertEqual((target / "marker").read_text(), "workspace")
        self.assertFalse((target / "artifact").exists())

    def test_external_artifacts_are_copied(self):
        directory = self.root / "extra files"
        directory.mkdir()
        (directory / "marker").write_text("directory fixture")
        file = self.root / "extra.txt"
        file.write_text("file fixture")
        self.assert_staged(self.stage(" \n " + str(directory) + " \n" + str(file) + "\n"))
        self.assertEqual((self.workspace / "extra files" / "marker").read_text(), "directory fixture")
        self.assertEqual((self.workspace / "extra.txt").read_text(), "file fixture")
        with tarfile.open(self.staged()) as archive:
            self.assertEqual(archive.extractfile("./extra.txt").read(), b"file fixture")
            self.assertEqual(archive.extractfile("./extra files/marker").read(), b"directory fixture")

    def test_large_listing_does_not_abort_staging(self):
        for index in range(2000):
            (self.workspace / (f"entry-{index:05d}-" + "x" * 160)).touch()
        unguarded = self.shell('ls -la "$GITHUB_WORKSPACE/" | head -30')
        self.assertNotEqual(unguarded.returncode, 0, "Fixture must trigger the listing pipeline failure")
        self.assert_staged(self.stage())

    def test_archive_failure_is_not_ignored(self):
        self.fixture(tar_status=23)
        result = self.stage()
        self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
        self.assertFalse(self.staged().exists())
        self.assertFalse((self.root / "env").exists())

    def setup_script(self):
        for tool in ("mkdir", "mv", "chmod", "head", "grep"):
            (self.bin / tool).symlink_to(shutil.which(tool))
        self.fake("timeout")
        self.env["PATH"] = str(self.bin)
        script = (ACTION / "scripts" / "setup-kubectl.sh").read_text().replace("/opt/bin", str(self.root / "opt" / "bin"))
        script = script.replace("/tmp/kubectl", str(self.root / "downloaded-kubectl"))
        return script.replace("/usr/local/bin/kubectl", str(self.root / "system-kubectl"))

    def next_step_kubectl(self, expected):
        paths = (self.root / "path").read_text().splitlines()
        self.assertEqual(paths, [str(expected)])
        env = dict(self.env, PATH=os.pathsep.join(paths + [self.env["PATH"]]))
        result = self.shell("kubectl version --client", env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("fixture kubectl", result.stdout)

    def test_hostpath_kubectl_survives_next_step(self):
        script = self.setup_script()
        host = self.root / "opt" / "bin"
        host.mkdir(parents=True)
        self.fake("kubectl", host)
        result = self.shell(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.next_step_kubectl(host)

    def test_preflight_server_failure_is_bounded_and_nonfatal(self):
        script = self.setup_script()
        host = self.root / "opt" / "bin"
        host.mkdir(parents=True)
        self.fake("kubectl", host)
        self.fixture(server_status=42)
        result = self.shell(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("server version unavailable", result.stdout)
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        requests = [call for call in calls if call["tool"] == "timeout"]
        self.assertEqual(requests[0]["args"][:2], ["--signal=KILL", "10s"])
        self.assertNotIn("log_artifact_name", self.action["outputs"])

    def test_preflight_requires_supported_crd_only_in_gang_mode(self):
        self.fake("kubectl")
        self.fake("timeout")
        script = self.step("Validate inputs and check PodGroup CRD")
        env = dict(self.env, INPUT_IMAGE="fixture:latest", INPUT_COMMAND="exit 0",
                   INPUT_LAUNCH_MODE="each-node", INPUT_SSH_PORT="2222", INPUT_SETUP_COMMAND="")
        for nodes, status, expected in (("0", 42, 0), ("2", 0, 0), ("2", 42, 1)):
            with self.subTest(nodes=nodes, status=status):
                self.fixture(crd_status=status)
                result = self.shell(script, dict(env, INPUT_NNODES=nodes))
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        crds = [call for call in calls if call["tool"] == "kubectl"]
        self.assertEqual(len(crds), 2)
        self.assertTrue(all(call["args"][2] == "podgroups.scheduling.x-k8s.io" for call in crds))
        requests = [call for call in calls if call["tool"] == "timeout"]
        self.assertTrue(all(call["args"][:2] == ["--signal=KILL", "10s"] for call in requests))

    def test_download_fallback_survives_next_step(self):
        script = self.setup_script()
        for tool in ("curl", "file", "install"):
            self.fake(tool)
        result = self.shell(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.next_step_kubectl(self.home / ".local" / "bin")
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        self.assertTrue(any(call["tool"] == "file" for call in calls))

    def test_invalid_download_fails_before_installation(self):
        script = self.setup_script()
        for tool in ("curl", "file", "install"):
            self.fake(tool)
        self.fixture(elf=False)
        result = self.shell(script)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("::error::", result.stdout)
        self.assertFalse((self.root / "path").exists())
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        self.assertFalse(any(call["tool"] == "install" for call in calls))

    def test_ci_query_failures_and_remaining_pods_fail(self):
        self.fake("kubectl")
        self.fake("timeout")
        scripts = [step["run"] for job in self.workflow["jobs"].values() for step in job["steps"]
                   if "kubectl get pods" in step.get("run", "") and "-o json" not in step.get("run", "")
                   and "LOG_DIR" not in step.get("env", {})]
        self.assertTrue(scripts)
        env = dict(self.env)
        for script in scripts:
            step = next(step for job in self.workflow["jobs"].values() for step in job["steps"]
                        if step.get("run") == script)
            for key in step.get("env", {}):
                if "OUTCOME" in key:
                    env[key] = "failure" if '[ "$ALLOCATION_OUTCOME" = failure ]' in script else "success"
                elif key == "ALLOCATION_STATUS":
                    if '[ "$ALLOCATION_STATUS" = timeout ]' in script:
                        env[key] = "timeout"
                    elif '[ "$ALLOCATION_STATUS" = failed ]' in script:
                        env[key] = "failed"
                    else:
                        env[key] = "succeeded"
                elif key == "ALLOCATION_PODS":
                    env[key] = ""
                else:
                    env[key] = "succeeded"
            env.update(NAMESPACE="fixture", TEST_NAMESPACE="fixture", ALLOCATION_NAME="fixture-job")
            script = script.replace("/wl_nas/devops/runtime/master", str(self.nas / "runtime"))
            for status, pods, expected in ((0, "", 0), (0, "pod/remaining\n", 1), (37, "", 37)):
                with self.subTest(query_status=status, pods=pods):
                    self.fixture(query_status=status, pods=pods)
                    result = self.shell(script, env)
                    self.assertEqual(result.returncode, expected, result.stdout + result.stderr)

    def test_ci_checkout_and_runner_extension_are_preserved(self):
        steps = [step for job in self.workflow["jobs"].values() for step in job["steps"]]
        checkouts = [step for step in steps if step.get("uses") == "actions/checkout@v4"]
        self.assertTrue(checkouts)
        for step in checkouts:
            self.assertIs(step.get("with", {}).get("persist-credentials"), False)
        extension = "$/" + ACTION.name
        self.assertTrue(any(step.get("uses") == extension for step in steps))
        self.assertFalse(any(step.get("uses") == "./" + ACTION.name for step in steps))
        lifecycle = "python3 " + ACTION.name + "/tests/test-lifecycle.py"
        staging = "python3 " + ACTION.name + "/tests/test-staging.py"
        sequence = next(job["steps"] for job in self.workflow["jobs"].values()
                        if any(step.get("run") == lifecycle for step in job["steps"]))
        index = next(index for index, step in enumerate(sequence) if step.get("run") == lifecycle)
        self.assertEqual(sequence[index + 1].get("run"), staging)

    def test_master_action_inputs_and_internal_output_handoff(self):
        existing = {"nnodes", "nproc_per_node", "command", "image", "namespace", "timeout_minutes",
                    "execution_timeout_minutes", "startup_timeout_minutes",
                    "host_volumes", "extra_env", "master_port", "cleanup_policy", "source_dir",
                    "node_selector", "container_options", "artifact_paths", "job_suffix", "dmesg_policy",
                    "rack_policy", "rack_count", "segment_policy", "log_dir"}
        self.assertEqual(set(self.action["inputs"]) - existing, {"launch_mode", "setup_command", "ssh_port"})
        for key, default in (("launch_mode", "each-node"), ("setup_command", ""), ("ssh_port", "2222"),
                             ("execution_timeout_minutes", ""), ("startup_timeout_minutes", "")):
            self.assertEqual(str(self.action["inputs"][key]["default"]), default)
            self.assertIs(self.action["inputs"][key].get("required", False), False)
        steps = {step["id"]: step for step in self.action["runs"]["steps"] if "id" in step}
        for key in ("launch_mode", "setup_command", "ssh_port", "execution_timeout_minutes", "startup_timeout_minutes"):
            self.assertEqual(steps["submit"]["env"]["INPUT_" + key.upper()], "${{ inputs." + key + " }}")
        validate = next(step for step in self.action["runs"]["steps"]
                        if step["name"] == "Validate inputs and check PodGroup CRD")
        self.assertEqual(validate["env"]["INPUT_STARTUP_TIMEOUT_MINUTES"], "${{ inputs.startup_timeout_minutes }}")
        for name in ("monitor", "cleanup"):
            self.assertEqual(steps[name]["env"]["INPUT_LAUNCH_MODE"], "${{ inputs.launch_mode }}")
            self.assertEqual(steps[name]["env"]["MASTER_RUNTIME_DIR"], "${{ steps.submit.outputs.master_runtime_dir }}")
        self.assertEqual(steps["monitor"]["env"]["JOB_DEADLINE"], "${{ steps.submit.outputs.deadline }}")
        self.assertEqual(steps["monitor"]["env"]["JOB_POD_DEADLINE"], "${{ steps.submit.outputs.pod_deadline }}")
        self.assertEqual(steps["monitor"]["env"]["JOB_EXEC_TIMEOUT_SECONDS"], "${{ steps.submit.outputs.exec_timeout_seconds }}")
        self.assertEqual(steps["monitor"]["env"]["JOB_STARTUP_TIMEOUT_SET"], "${{ inputs.startup_timeout_minutes != '' }}")
        self.assertEqual(steps["cleanup"]["if"], "always()")

    def test_rack_policy_input_is_optional_and_reaches_submission(self):
        policy = self.action["inputs"]["rack_policy"]
        self.assertEqual(policy["default"], "")
        self.assertIs(policy.get("required", False), False)
        self.assertNotIn("rack_nodes", self.action["inputs"])
        steps = {step["id"]: step for step in self.action["runs"]["steps"] if "id" in step}
        self.assertEqual(steps["submit"]["env"]["INPUT_RACK_POLICY"], "${{ inputs.rack_policy }}")
        self.assertEqual(self.action["inputs"]["rack_count"]["default"], "")
        self.assertIs(self.action["inputs"]["rack_count"].get("required", False), False)
        self.assertEqual(steps["submit"]["env"]["INPUT_RACK_COUNT"], "${{ inputs.rack_count }}")
        self.assertEqual(self.action["outputs"]["task_racks"]["value"], "${{ steps.submit.outputs.task_racks }}")

    def test_segment_policy_input_is_optional_and_reaches_submission(self):
        policy = self.action["inputs"]["segment_policy"]
        self.assertEqual(policy["default"], "")
        self.assertIs(policy.get("required", False), False)
        steps = {step["id"]: step for step in self.action["runs"]["steps"] if "id" in step}
        self.assertEqual(steps["submit"]["env"]["INPUT_SEGMENT_POLICY"], "${{ inputs.segment_policy }}")
        self.assertEqual(self.action["outputs"]["task_segments"]["value"], "${{ steps.submit.outputs.task_segments }}")

    def test_master_preflight_validates_mode_and_port_without_cluster_side_effects(self):
        self.fake("kubectl")
        self.fake("timeout")
        script = self.step("Validate inputs and check PodGroup CRD")
        env = dict(self.env, INPUT_IMAGE="fixture:latest", INPUT_COMMAND="exit 0", INPUT_NNODES="0",
                   INPUT_LAUNCH_MODE="master", INPUT_SSH_PORT="2222", INPUT_SETUP_COMMAND="")
        for mode, port, expected in (("each-node", "1", 0), ("master", "65535", 0),
                                     ("each_node", "2222", 1), ("MASTER", "2222", 1),
                                     ("master", "0", 1), ("master", "65536", 1),
                                     ("master", "22x", 1), ("master", "2222;exit 0", 1)):
            with self.subTest(mode=mode, port=port):
                result = self.shell(script, dict(env, INPUT_LAUNCH_MODE=mode, INPUT_SSH_PORT=port))
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                if expected:
                    self.assertIn("::error::", result.stdout + result.stderr)
        self.assertFalse((self.root / "calls.jsonl").exists(), "Standalone preflight must not contact a cluster")

    def test_preflight_validates_scheduling_startup_and_execution_timeouts(self):
        self.fake("kubectl")
        self.fake("timeout")
        script = self.step("Validate inputs and check PodGroup CRD")
        env = dict(self.env, INPUT_IMAGE="fixture:latest", INPUT_COMMAND="exit 0", INPUT_NNODES="0",
                   INPUT_LAUNCH_MODE="each-node", INPUT_SSH_PORT="2222",
                   INPUT_TIMEOUT_MINUTES="90", INPUT_EXECUTION_TIMEOUT_MINUTES="")
        for tmin, emin, smin, error in (
                ("90", "", "", ""), ("90", "30", "", ""), ("90", "30", "45", ""),
                ("0", "", "", "timeout_minutes must be a positive integer"),
                ("-5", "30", "", "timeout_minutes must be a positive integer"),
                ("90", "0", "", "execution_timeout_minutes must be a positive integer when set"),
                ("90", "abc", "", "execution_timeout_minutes must be a positive integer when set"),
                ("90", "", "45", "startup_timeout_minutes requires execution_timeout_minutes"),
                ("90", "30", "0", "startup_timeout_minutes must be a positive integer when set"),
                ("90", "30", "1.5", "startup_timeout_minutes must be a positive integer when set")):
            with self.subTest(timeout_minutes=tmin, execution_timeout_minutes=emin, startup_timeout_minutes=smin):
                result = self.shell(script, dict(env, INPUT_TIMEOUT_MINUTES=tmin,
                                                 INPUT_EXECUTION_TIMEOUT_MINUTES=emin,
                                                 INPUT_STARTUP_TIMEOUT_MINUTES=smin))
                self.assertEqual(result.returncode, int(bool(error)), result.stdout + result.stderr)
                if error:
                    self.assertIn(f"::error::{error}", result.stdout + result.stderr)
        self.assertFalse((self.root / "calls.jsonl").exists())

    def test_ci_covers_real_runtime_and_installer_with_required_linux_tools(self):
        steps = self.workflow["jobs"]["checks"]["steps"]
        runs = [step.get("run", "") for step in steps]
        self.assertTrue(any("sudo python3" in run and "cluster-run/tests/test-master-runtime.py" in run
                            for run in runs), "Real sshd tests must run as root in the isolated Ubuntu job")
        self.assertTrue(any("python3 cluster-run/tests/test-ssh-install.py" in run for run in runs))
        self.assertTrue(any("python3 cluster-run/tests/test-ssh-rpm.py" in run for run in runs))
        dependencies = next(run for run in runs if "apt-get install" in run)
        for package in ("openssh-server", "openssh-client", "jq", "util-linux", "sudo"):
            self.assertIn(package, dependencies)
        self.assertEqual(self.workflow["jobs"]["checks"]["runs-on"], "ubuntu-latest")

    def test_ci_runtime_guard_rejects_missing_or_skipped_real_ssh_coverage(self):
        script = next(step["run"] for step in self.workflow["jobs"]["checks"]["steps"]
                      if step["name"] == "Exercise real two-node SSH runtime and port collision fallback")
        script = script.replace("sudo python3 -", shlex.quote(sys.executable) + " -")
        directory = self.workspace / "cluster-run" / "tests"
        directory.mkdir(parents=True)
        path = directory / "test-master-runtime.py"
        complete = ("import unittest\nclass RealSshdTests(unittest.TestCase):\n"
                    "    def test_real_two_node_public_key(self): pass\n"
                    "    def test_real_port_collision(self): pass\n")
        variants = {
            "complete": (complete, 0),
            "missing_collision": (complete.replace("    def test_real_port_collision(self): pass\n", ""), 1),
            "skipped_two_node": (complete.replace("    def test_real_two_node_public_key(self): pass",
                                                   "    @unittest.skip('locked root')\n"
                                                   "    def test_real_two_node_public_key(self): pass"), 1),
            "class_skipped": (complete.replace("class RealSshdTests", "@unittest.skip('unavailable sshd')\nclass RealSshdTests"), 1),
            "setup_class_skipped": (complete + "    @classmethod\n    def setUpClass(cls):\n"
                                    "        raise unittest.SkipTest('unavailable sshd')\n", 1),
            "only_simulated": (complete.replace("RealSshdTests", "SimulatedClusterTests"), 1),
        }
        for name, (source, expected) in variants.items():
            with self.subTest(name=name):
                path.write_text(source)
                result = subprocess.run([self.bash, "-e", "-o", "pipefail", "-c", script],
                                        cwd=self.workspace, env=dict(self.env, PYTHONDONTWRITEBYTECODE="1"),
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                if expected:
                    self.assertIn("SSH", result.stderr)

    def test_ci_shell_validation_includes_untracked_scripts_but_not_python(self):
        script = next(step["run"] for step in self.workflow["jobs"]["checks"]["steps"]
                      if step["name"] == "Parse Bash scripts")
        self.assertNotIn("git ls-files", script)
        directory = self.workspace / "cluster-run" / "scripts"
        directory.mkdir(parents=True)
        (directory / "not shell.py").write_text("def python_only():\n    return {}\n")
        shell = directory / "untracked script.sh"
        shell.write_text("#!/bin/bash\ntrue\n")

        def parse():
            return subprocess.run([self.bash, "-e", "-o", "pipefail", "-c", script],
                                  cwd=self.workspace, env=self.env, capture_output=True, text=True, timeout=10)

        result = parse()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("untracked script.sh", result.stdout)
        self.assertNotIn("not shell.py", result.stdout)
        shell.write_text("if then\n")
        result = parse()
        self.assertNotEqual(result.returncode, 0, "An untracked invalid shell script must fail CI")

    def master_job(self):
        extension = "$" + "/" + ACTION.name
        jobs = [job for job in self.workflow["jobs"].values()
                if any(step.get("uses") == extension and step.get("with", {}).get("launch_mode") == "master"
                       for step in job["steps"])]
        self.assertEqual(len(jobs), 1)
        return jobs[0]

    def test_ci_exercises_real_signed_apt_and_networkless_cache_reuse(self):
        job = self.workflow["jobs"]["ssh-cache-check"]
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        self.assertEqual(job["needs"], "checks")
        self.assertNotIn("strategy", job)
        scripts = "\n".join(step.get("run", "") for step in job["steps"])
        self.assertIn("mirrors.aliyun.com", scripts)
        self.assertIn('"$image" /bin/bash /action/install-ssh.sh 2>&1', scripts)
        self.assertIn("/etc/ssl/certs/ca-certificates.crt:ro", scripts)
        self.assertNotIn("SOURCE_MODE", scripts)
        self.assertNotIn("127.0.0.1:1", scripts)
        for required in ("docker pull ubuntu:24.04", "docker image inspect", "--network none",
                         "/action/install-ssh.sh", "authenticated offline cache hit",
                         "published authenticated dependency cache", "/cache/openssh:ro"):
            self.assertIn(required, scripts)
        self.assertNotIn("--fake", scripts)

    def test_ci_covers_rpm_images_signed_cache_and_public_key_ssh(self):
        job = self.workflow["jobs"]["rpm-ssh-cache-check"]
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        self.assertEqual(job["needs"], "checks")
        entries = job["strategy"]["matrix"]["include"]
        self.assertEqual({entry["os"] for entry in entries},
                         {"CentOS 7", "CentOS Stream 8", "CentOS Stream 9",
                          "Alibaba Cloud Linux 2", "Alibaba Cloud Linux 3"})
        script = "\n".join(step.get("run", "") for step in job["steps"])
        for expected in ("docker image inspect", "/action/install-ssh.sh", "--network none",
                         "AuthenticationMethods publickey", "ChallengeResponseAuthentication no",
                         "cluster_ssh_options", "rpm-ssh-ok", "COMPLETE", "authenticated offline RPM cache hit"):
            self.assertIn(expected, script)
        self.assertIn("-o StrictHostKeyChecking=yes", (ACTION / "scripts/master-worker.sh").read_text())
        self.assertNotIn("--privileged", script)
        self.assertNotIn("--nogpgcheck", script)
        self.assertEqual(script.count('"$image" /bin/bash -c "$smoke"'), 2,
                         "Cold and fresh offline containers must both authenticate against real sshd")
        assertion = next(line for line in script.splitlines() if line.startswith("grep -") and "rpm-offline.log" in line)
        log = self.root / "rpm-offline.log"
        log.write_text("install-ssh-rpm: authenticated offline RPM cache hit\n")
        result = self.shell(assertion.replace('$RUNNER_TEMP/rpm-offline.log', str(log)), self.env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_ci_master_matrix_and_trusted_runner_gate(self):
        job = self.master_job()
        self.assertEqual(job["needs"], ["checks", "ssh-cache-check"])
        self.assertEqual(job["runs-on"], "sail-cluster-c-thead")
        self.assertEqual(job["if"], "github.event_name == 'push' || github.event.pull_request.head.repo.full_name == github.repository")
        self.assertIs(job["strategy"]["fail-fast"], False)
        entries = {entry["label"]: entry for entry in job["strategy"]["matrix"]["include"]}
        self.assertEqual(set(entries), {"master-success", "master-command-fail", "worker-setup-fail", "master-timeout"})
        for label, expected in (("master-success", "succeeded"), ("master-command-fail", "failed"),
                                ("worker-setup-fail", "failed"), ("master-timeout", "timeout")):
            self.assertEqual(entries[label]["expected_status"], expected)
        launch = next(step for step in job["steps"] if step.get("id") == "master")
        self.assertIs(launch["continue-on-error"], True)
        self.assertEqual(launch["with"]["nnodes"], 2)
        self.assertEqual(launch["with"]["nproc_per_node"], 1)
        self.assertEqual(str(launch["with"]["ssh_port"]), "2222")
        self.assertEqual(launch["with"]["namespace"], "${{ env.TEST_NAMESPACE }}")
        self.assertEqual(launch["with"]["image"], "${{ env.WORKER_IMAGE }}")
        self.assertNotIn("container_options", launch["with"], "Do not force hostNetwork on shared infrastructure")
        probe = self.workflow["env"]["MASTER_SMOKE_COMMAND"]
        for required in ("cluster-exec", "CI_MASTER_SETUP", "WORLD_SIZE", "RANK", "known_hosts",
                         "authorized_keys", "identity", "master-command-once", ".port", "nodes"):
            self.assertIn(required, probe)

    def test_ci_master_expected_failures_require_actual_execution_evidence(self):
        step = next(step for step in self.master_job()["steps"] if step["name"] == "Assert master terminal state")
        proof = self.root / "proof"
        proof.mkdir()
        env = dict(self.env, PROOF_DIR=str(proof), REQUIRED_SCENARIO="worker-setup-fail",
                   ALLOCATION_STATUS="failed", ALLOCATION_OUTCOME="failure",
                   REQUIRED_STATUS="failed", REQUIRED_OUTCOME="failure", EXECUTION_CARD_HOURS="0.0010")
        result = self.shell(step["run"], env)
        self.assertNotEqual(result.returncode, 0, "A package-download failure must not pass the worker setup test")
        (proof / "setup-1").write_text("setup-1")
        (proof / "worker-setup-fault").write_text("7")
        result = self.shell(step["run"], env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        (proof / "master-command-reached").write_text("reached")
        result = self.shell(step["run"], env)
        self.assertNotEqual(result.returncode, 0, "Worker setup failure must prevent the master command")
        env["REQUIRED_SCENARIO"] = "master-command-fail"
        (proof / "setup-0").write_text("setup-0")
        result = self.shell(step["run"], env)
        self.assertNotEqual(result.returncode, 0, "Master failure must be the intended command failure")
        (proof / "master-command-fault").write_text("7")
        result = self.shell(step["run"], env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        env.update(REQUIRED_SCENARIO="master-timeout", ALLOCATION_STATUS="timeout", REQUIRED_STATUS="timeout")
        result = self.shell(step["run"], env)
        self.assertNotEqual(result.returncode, 0, "Scheduling or setup timeout must not pass the command timeout test")
        (proof / "timeout-command-started").write_text("started")
        result = self.shell(step["run"], env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_ci_master_entry_is_recorded_before_ssh_smoke_can_fail(self):
        launch = next(step for step in self.master_job()["steps"] if step.get("id") == "master")
        command = launch["with"]["command"].replace("${{ env.MASTER_SMOKE_COMMAND }}", "set -e; false")
        command = command.replace("${{ matrix.workload }}", ":")
        proof = self.root / "entry-proof"
        proof.mkdir()
        result = self.shell(command, dict(self.env, CI_MASTER_PROOF_DIR=str(proof)))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((proof / "master-command-reached").read_text(), "reached")

    def test_ci_master_evidence_cleanup_stays_within_its_owned_directory(self):
        step = next(step for step in self.master_job()["steps"] if step["name"] == "Remove master execution evidence")
        prefix = str(self.root / "master-ci-123-1-")
        script = step["run"].replace("/wl_nas/devops/${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}/master-ci-", prefix)
        owned = self.root / "master-ci-123-1-ABC123"
        other = self.root / "other-proof"
        for path in (owned, other):
            path.mkdir()
        env = dict(self.env, GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="1", PROOF_DIR=str(other))
        result = self.shell(script, env)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(other.exists())
        result = self.shell(script, dict(env, PROOF_DIR=str(owned)))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(owned.exists())
        self.assertTrue(other.exists())

    def test_ci_master_fixture_creates_run_parent_before_mktemp(self):
        step = next(step for step in self.master_job()["steps"] if step["name"] == "Prepare master execution evidence")
        run = step["run"]
        self.assertIn('mkdir -p "/wl_nas/devops/${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"', run)
        self.assertLess(run.index("mkdir -p"), run.index("mktemp -d"))

    def test_ci_master_secret_authorization_denial_fails_instead_of_skipping(self):
        self.fake("kubectl")
        self.fake("timeout")
        script = next(step["run"] for step in self.master_job()["steps"]
                      if step["name"] == "Require Secret create and delete permissions")
        # Keep the fixture from accidentally selecting a real runner's /opt/bin/kubectl.
        script = script.replace("/opt/bin/kubectl", str(self.root / "absent-kubectl"))
        for denied, expected in ((None, 0), ("create", 1), ("delete", 1), ("get", 1)):
            with self.subTest(denied=denied):
                self.fixture(denied_secret_verb=denied)
                result = self.shell(script, dict(self.env, TEST_NAMESPACE="fixture"))
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                if denied:
                    self.assertIn("::error::Master CI requires", result.stdout)
                    self.assertIn(denied, result.stdout)

    def test_ci_master_cleanup_rejects_remaining_resources_and_query_failures(self):
        self.fake("kubectl")
        self.fake("timeout")
        script = next(step["run"] for step in self.master_job()["steps"]
                      if step["name"] == "Require full master resource cleanup")
        runtime = self.nas / "runtime"
        runtime.mkdir()
        script = script.replace("/wl_nas/devops/runtime/master", str(runtime))
        env = dict(self.env, TEST_NAMESPACE="fixture", ALLOCATION_NAME="fixture-job")
        for resource in ("svc", "podgroups.scheduling.x-k8s.io", "secret"):
            with self.subTest(resource=resource):
                self.fixture(remaining_resource=resource)
                result = self.shell(script, env)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.fixture(resource_query_status=37)
        result = self.shell(script, env)
        self.assertEqual(result.returncode, 37, result.stdout + result.stderr)
        self.fixture()
        result = self.shell(script, env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        (runtime / "unrelated-job-id").mkdir()
        result = self.shell(script, env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        (runtime / "fixture-job-attempt-nonce").mkdir()
        result = self.shell(script, env)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)

    def test_ci_runs_real_zw_810e_workload(self):
        extension = "$/" + ACTION.name
        for job in self.workflow["jobs"].values():
            entries = job.get("strategy", {}).get("matrix", {}).get("include", [])
            for entry in entries:
                board_key = next((key for key, value in entry.items() if value == "ZW-810E"), None)
                if board_key is None:
                    continue
                expected_selector = "board-type=${{ matrix." + board_key + " }}"
                action_steps = [step for step in job["steps"] if step.get("uses") == extension]
                self.assertTrue(action_steps)
                self.assertTrue(any(step.get("with", {}).get("node_selector") == expected_selector
                                    for step in action_steps))
                return
        self.fail("expected a real ZW-810E action workload in the CI matrix")

    def test_scheduling_step_recognizes_810e_board_alias(self):
        step = next(step for step in self.action["runs"]["steps"] if step.get("id") == "submit")
        self.assertIn(
            "(contains(format(',{0},', inputs.node_selector), ',board-type=OAM-810E,') || "
            "contains(format(',{0},', inputs.node_selector), ',board-type=ZW-810E,')) && '810E'",
            step["name"])
        self.assertIn("',board-type=ZW-M890P,') && '890P' || 'PPU'", step["name"])

    def test_log_dir_input_contract_and_step_wiring(self):
        log_input = self.action["inputs"]["log_dir"]
        self.assertEqual(log_input["default"], "")
        self.assertIs(log_input.get("required", False), False)
        steps = self.action["runs"]["steps"]
        by_id = {step["id"]: step for step in steps if "id" in step}
        by_name = {step["name"]: step for step in steps if "name" in step}
        wired = [by_name["Setup kubectl"], by_name["Stage source to NAS"], by_id["submit"],
                 by_id["monitor"], by_id["cleanup"], by_name["Print PPU usage summary"],
                 by_name["Print dmesg logs"]]
        for step in wired:
            self.assertEqual(step["env"]["INPUT_LOG_DIR"], "${{ inputs.log_dir }}")
            self.assertIn('with-log-dir.sh"', step["run"])
        self.assertIn("setup-kubectl.sh", by_name["Setup kubectl"]["run"])
        self.assertIn("stage-source.sh", by_name["Stage source to NAS"]["run"])
        for step in steps:
            self.assertNotIn("/wl_nas", step.get("run", ""))

    def wrapper(self, phase, logfile, cmd):
        return [self.bash, str(ACTION / "scripts" / "with-log-dir.sh"), phase, logfile, "--",
                self.bash, "-c", cmd]

    def test_with_log_dir_empty_is_transparent(self):
        env_file = self.root / "outer-env"
        out_file = self.root / "outer-out"
        env = dict(self.env, INPUT_LOG_DIR="", GITHUB_ENV=str(env_file), GITHUB_OUTPUT=str(out_file))
        cmd = "echo visible-stdout; echo visible-stderr >&2; echo K=V >> \"$GITHUB_ENV\"; echo job_status=succeeded >> \"$GITHUB_OUTPUT\""
        result = subprocess.run(self.wrapper("submit", "submit.log", cmd),
                                env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("visible-stdout", result.stdout)
        self.assertIn("visible-stderr", result.stderr)
        self.assertEqual(env_file.read_text(), "K=V\n")
        self.assertEqual(out_file.read_text(), "job_status=succeeded\n")

    def test_with_log_dir_redirects_console_and_preserves_state(self):
        resolved_root = self.root.resolve()
        log_dir = resolved_root / "private-logs"
        env_file = self.root / "outer-env"
        out_file = self.root / "outer-out"
        marker = "internal-node-01 /wl_nas/devops/secret"
        env = dict(self.env, INPUT_LOG_DIR=str(log_dir), GITHUB_ENV=str(env_file),
                   GITHUB_OUTPUT=str(out_file), PRIVATE_MARKER=marker)
        cmd = ('umask 0022; echo "worker $PRIVATE_MARKER"; echo "err $PRIVATE_MARKER" >&2; '
               'echo "SOURCE_STAGE_DIR=/wl_nas/devops/x/source.tar.gz" >> "$GITHUB_ENV"; '
               'echo "job_status=succeeded" >> "$GITHUB_OUTPUT"; '
               'echo "master_runtime_dir=/wl_nas/devops/runtime/master/j1" >> "$GITHUB_OUTPUT"; '
               'echo "task_pods=fixture-job-worker-0" >> "$GITHUB_OUTPUT"; '
               'echo "unscheduled_pods=0" >> "$GITHUB_OUTPUT"; '
               'touch "$INPUT_LOG_DIR/child-file"')
        result = subprocess.run(self.wrapper("monitor", "monitor.log", cmd),
                                env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        combined = result.stdout + result.stderr
        self.assertNotIn(marker, combined)
        self.assertEqual(result.stdout.splitlines(),
                         ["[cluster-run] phase=monitor status=started",
                          "::add-mask::/wl_nas/devops/x/source.tar.gz",
                          "::add-mask::/wl_nas/devops/runtime/master/j1",
                          "::add-mask::fixture-job-worker-0",
                          "[cluster-run] phase=monitor status=completed"])
        self.assertEqual(result.stderr, "")
        self.assertNotIn("::add-mask::0", result.stdout)
        self.assertEqual(env_file.read_text(), "SOURCE_STAGE_DIR=/wl_nas/devops/x/source.tar.gz\n")
        self.assertEqual(out_file.read_text(),
                         "job_status=succeeded\nmaster_runtime_dir=/wl_nas/devops/runtime/master/j1\n"
                         "task_pods=fixture-job-worker-0\nunscheduled_pods=0\n")
        job_dir = log_dir / "fixture-job"
        log_text = (job_dir / "monitor.log").read_text()
        self.assertIn(marker, log_text)
        self.assertEqual((job_dir / "monitor.log").stat().st_mode & 0o777, 0o600)
        self.assertEqual(job_dir.stat().st_mode & 0o777, 0o700)
        # Caller umask restored: child-created files keep standard permissions.
        self.assertEqual((log_dir / "child-file").stat().st_mode & 0o777, 0o644)

    def test_with_log_dir_propagates_failure_exit_code(self):
        log_dir = self.root.resolve() / "fail-logs"
        env = dict(self.env, INPUT_LOG_DIR=str(log_dir))
        result = subprocess.run(self.wrapper("submit", "submit.log", "echo boom >&2; exit 7"),
                                env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 7)
        self.assertNotIn("boom", result.stdout + result.stderr)
        self.assertIn("::error::[cluster-run] phase=submit status=failed rc=7", result.stdout)
        self.assertIn("boom", (log_dir / "fixture-job" / "submit.log").read_text())

    def test_with_log_dir_rejects_unsafe_paths(self):
        resolved_root = self.root.resolve()
        workspace = self.workspace.resolve()
        symlink_dir = resolved_root / "sym-logs"
        symlink_dir.symlink_to(resolved_root)
        regular = resolved_root / "not-a-dir"
        regular.write_text("file\n")
        env = dict(self.env, GITHUB_WORKSPACE=str(workspace))
        cases = ("relative-logs", "/", "/tmp/../logs", "/tmp/./logs", "/tmp//logs",
                 "line\nbreak", str(workspace), str(workspace / "sub"),
                 str(symlink_dir), str(regular), str(regular / "child"))
        for candidate in cases:
            with self.subTest(log_dir=candidate):
                result = subprocess.run(
                    self.wrapper("submit", "submit.log", "echo ok"),
                    env=dict(env, INPUT_LOG_DIR=candidate), text=True, capture_output=True, timeout=15)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("::error::", result.stdout + result.stderr)
                self.assertNotIn("ok", result.stdout)

    def test_with_log_dir_forwards_process_group_signal(self):
        log_dir = self.root.resolve() / "sig-logs"
        marker = self.root / "child-terminated"
        env = dict(self.env, INPUT_LOG_DIR=str(log_dir))
        cmd = f"trap 'echo term > {shlex.quote(str(marker))}; exit 42' TERM; echo ready; while true; do sleep 1; done"
        proc = subprocess.Popen(self.wrapper("submit", "submit.log", cmd),
                                env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
        log_path = log_dir / "fixture-job" / "submit.log"
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (log_path.is_file() and "ready" in log_path.read_text()):
            time.sleep(0.05)
        os.killpg(proc.pid, signal.SIGTERM)
        out, err = proc.communicate(timeout=10)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not marker.is_file():
            time.sleep(0.05)
        self.assertTrue(marker.is_file(), "Child must receive the process-group SIGTERM")
        self.assertEqual(marker.read_text().strip(), "term")
        self.assertEqual(proc.returncode, 42, "Wrapper must wait for the child handler and propagate its exit code")

    def test_with_log_dir_cleanup_falls_back_when_logging_unavailable(self):
        resolved_root = self.root.resolve()
        blocked = resolved_root / "not-a-dir"
        blocked.write_text("file\n")
        done_marker = resolved_root / "cleanup-ran"
        env = dict(self.env, INPUT_LOG_DIR=str(blocked))
        cmd = f"echo cleaned > {shlex.quote(str(done_marker))}"
        result = subprocess.run(self.wrapper("cleanup", "cleanup.log", cmd),
                                env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(done_marker.is_file(), "cleanup must run even when private logging is unavailable")
        self.assertIn("::warning::", result.stdout)
        self.assertNotIn(str(blocked), result.stdout + result.stderr)
        # Non-cleanup phases fail closed on the same invalid directory.
        result = subprocess.run(self.wrapper("submit", "submit.log", "echo ok"),
                                env=env, text=True, capture_output=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)

    def test_with_log_dir_rejects_symlinked_job_directory(self):
        resolved_root = self.root.resolve()
        log_dir = resolved_root / "sym-job-logs"
        log_dir.mkdir()
        (log_dir / "fixture-job").symlink_to(self.workspace.resolve())
        env = dict(self.env, INPUT_LOG_DIR=str(log_dir))
        result = subprocess.run(self.wrapper("submit", "submit.log", "echo ok"),
                                env=env, text=True, capture_output=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("::error::", result.stdout)
        self.assertFalse((self.workspace / "submit.log").exists())

    def test_with_log_dir_open_failure_is_path_free(self):
        resolved_root = self.root.resolve()
        log_dir = resolved_root / "open-fail-logs"
        job_dir = log_dir / "fixture-job"
        job_dir.mkdir(parents=True)
        (job_dir / "submit.log").mkdir()
        env = dict(self.env, INPUT_LOG_DIR=str(log_dir))
        result = subprocess.run(self.wrapper("submit", "submit.log", "echo ok"),
                                env=env, text=True, capture_output=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("::error::", result.stdout)
        self.assertNotIn(str(log_dir), result.stdout + result.stderr)

    def test_log_dir_setup_pins_setup_dir_and_validates_job_name(self):
        resolved_root = self.root.resolve()
        log_dir = resolved_root / "pin-logs"
        env = dict(self.env, INPUT_LOG_DIR=str(log_dir), JOB_NAME="../evil")
        result = subprocess.run(self.wrapper("setup", "setup.log", "echo ok"),
                                env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((log_dir / "_setup" / "setup.log").is_file())
        self.assertFalse((resolved_root / "evil").exists())
        for bad in ("../evil", "bad/name", "..", "."):
            with self.subTest(job_name=bad):
                result = subprocess.run(self.wrapper("submit", "submit.log", "echo ok"),
                                        env=dict(env, JOB_NAME=bad), text=True, capture_output=True, timeout=15)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("::error::", result.stdout)
        # When naming was skipped, always-run phases fall back to _setup/.
        for phase in ("cleanup", "summary", "dmesg"):
            result = subprocess.run(self.wrapper(phase, f"{phase}.log", "echo ok"),
                                    env=dict(env, JOB_NAME=""), text=True, capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue((log_dir / "_setup" / f"{phase}.log").is_file())

    def test_log_dir_keepalive_writes_unredirected_console(self):
        log_dir = self.root.resolve() / "ka-logs"
        env = dict(self.env, INPUT_LOG_DIR=str(log_dir), CLUSTER_RUN_KEEPALIVE_SECONDS="1")
        result = subprocess.run(self.wrapper("monitor", "monitor.log", "echo private-line; sleep 2.3"),
                                env=env, text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[cluster-run] phase=monitor status=running elapsed_s=1", result.stdout)
        self.assertNotIn("private-line", result.stdout + result.stderr)
        self.assertIn("private-line", (log_dir / "fixture-job" / "monitor.log").read_text())

    def test_log_dir_keepalive_skipped_without_python3(self):
        log_dir = self.root.resolve() / "ka-nopy-logs"
        no_py = self.root / "ka-nopy-bin"
        no_py.mkdir()
        for tool in ("mkdir", "chmod", "rm", "mv", "sleep", "bash"):
            found = shutil.which(tool)
            if found:
                (no_py / tool).symlink_to(found)
        env = dict(self.env, INPUT_LOG_DIR=str(log_dir), CLUSTER_RUN_KEEPALIVE_SECONDS="1",
                   PATH=str(no_py))
        result = subprocess.run(self.wrapper("monitor", "monitor.log", "echo ok; sleep 1.2"),
                                env=env, text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("console keepalive disabled", result.stdout)
        self.assertNotIn("status=running", result.stdout)

    def test_log_dir_keepalive_only_for_submit_and_monitor(self):
        log_dir = self.root.resolve() / "ka-phase-logs"
        env = dict(self.env, INPUT_LOG_DIR=str(log_dir), CLUSTER_RUN_KEEPALIVE_SECONDS="1")
        result = subprocess.run(self.wrapper("cleanup", "cleanup.log", "echo ok; sleep 1.5"),
                                env=env, text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("status=running", result.stdout)
        # Invalid interval falls back to the default without failing.
        result = subprocess.run(self.wrapper("monitor", "monitor.log", "echo ok"),
                                env=dict(env, CLUSTER_RUN_KEEPALIVE_SECONDS="abc"),
                                text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_log_dir_keepalive_exits_promptly_when_wrapper_killed(self):
        log_dir = self.root.resolve() / "ka-orphan-logs"
        env = dict(self.env, INPUT_LOG_DIR=str(log_dir), CLUSTER_RUN_KEEPALIVE_SECONDS="600")
        proc = subprocess.Popen(self.wrapper("monitor", "monitor.log", "sleep 3"),
                                env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (log_dir / "fixture-job" / "monitor.log").exists():
            time.sleep(0.05)
        os.kill(proc.pid, signal.SIGKILL)
        # Reap the wrapper like the runner does; the keepalive's liveness probe
        # then fails and it must release the console pipe within a short tick.
        proc.wait(timeout=5)
        out, err = proc.communicate(timeout=12)
        self.assertNotIn("status=running", out)

    def test_log_dir_pre_write_mask_survives_sigkill(self):
        log_dir = self.root.resolve() / "kill-logs"
        out_file = self.root / "kill-out"
        env = dict(self.env, INPUT_LOG_DIR=str(log_dir), GITHUB_OUTPUT=str(out_file))
        cmd = ("printf '::add-mask::secret-runtime-path\\n' >&3; "
               "echo 'master_runtime_dir=secret-runtime-path' >> \"$GITHUB_OUTPUT\"; "
               "kill -9 $$")
        result = subprocess.run(self.wrapper("submit", "submit.log", cmd),
                                env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 137)
        self.assertIn("::add-mask::secret-runtime-path", result.stdout)
        self.assertIn("master_runtime_dir=secret-runtime-path", out_file.read_text())

    def test_stage_source_masks_before_env_write(self):
        resolved_root = self.root.resolve()
        (self.workspace / "tracked.txt").write_text("mask fixture\n")
        script = (ACTION / "scripts" / "stage-source.sh").read_text()
        script = script.replace("/wl_nas/devops", str(self.nas)).replace("/tmp/source-", str(self.root / "source-"))
        script_path = self.root / "stage-mask.sh"
        script_path.write_text(script)
        capture = self.root / "mask-capture"
        env = dict(self.env, INPUT_LOG_DIR=str(resolved_root / "mask-logs"),
                   GITHUB_ENV=str(self.root / "outer-env"))
        result = subprocess.run([self.bash, "-c", f'exec 3>"{capture}"; exec {shlex.quote(self.bash)} "{script_path}"'],
                                env=env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        tarball = str(self.staged())
        self.assertIn(f"::add-mask::{tarball}", capture.read_text())
        self.assertIn(f"SOURCE_STAGE_DIR={tarball}", (self.root / "outer-env").read_text())
        # Without log_dir the script must not emit masks (zero impact).
        capture.write_text("")
        result = subprocess.run([self.bash, "-c", f'exec 3>"{capture}"; exec {shlex.quote(self.bash)} "{script_path}"'],
                                env=dict(env, INPUT_LOG_DIR=""), text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(capture.read_text(), "")

    def test_set_output_masks_sensitive_keys_only_in_log_dir_mode(self):
        import re
        capture = self.root / "so-capture"
        out_file = self.root / "so-out"
        for script in ("submit.sh", "monitor.sh", "report-job.sh"):
            text = (ACTION / "scripts" / script).read_text()
            func = re.search(r"set_output\(\) \{.*?\n\}", text, re.DOTALL).group(0)
            calls = (f'{func}\n'
                     'set_output task_racks \'["rack-a"]\'\n'
                     'set_output task_pods fixture-job-worker-0\n'
                     'set_output duration_seconds 0.0000\n'
                     'set_output queue_reason ""\n')
            script_path = self.root / "so-test.sh"
            script_path.write_text(calls)
            for log_dir_value, expect_mask in ((str(self.root / "so-logs"), True), ("", False)):
                capture.write_text("")
                env = dict(self.env, INPUT_LOG_DIR=log_dir_value, GITHUB_OUTPUT=str(out_file))
                result = subprocess.run([self.bash, "-c", f'exec 3>"{capture}"; exec {shlex.quote(self.bash)} "{script_path}"'],
                                        env=env, text=True, capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                captured = capture.read_text()
                if expect_mask:
                    self.assertIn('::add-mask::["rack-a"]', captured)
                    self.assertIn("::add-mask::fixture-job-worker-0", captured)
                else:
                    self.assertEqual(captured, "")
                self.assertNotIn("::add-mask::0.0000", captured)

    def test_setup_masks_runner_name(self):
        log_dir = self.root.resolve() / "rn-logs"
        env = dict(self.env, INPUT_LOG_DIR=str(log_dir), RUNNER_NAME="ppu-runner-internal-01")
        result = subprocess.run(self.wrapper("setup", "setup.log", "echo ok"),
                                env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("::add-mask::ppu-runner-internal-01", result.stdout)

    def snapshot_path_without_python3(self, with_jq=True):
        tools_dir = self.root / "snapshot-tools"
        tools_dir.mkdir()
        tools = ["bash", "awk", "cat", "chmod", "cut", "date", "dirname", "mkdir", "mktemp", "mv", "rm", "sed", "tr"]
        if with_jq:
            tools.append("jq")
        for tool in tools:
            (tools_dir / tool).symlink_to(shutil.which(tool))
        return os.pathsep.join((str(self.bin), str(tools_dir)))

    def test_naming_clears_snapshots_and_scopes_invocation_before_staging(self):
        steps = self.action["runs"]["steps"]
        by_id = {step["id"]: step for step in steps if "id" in step}
        naming = by_id["naming"]
        self.assertEqual(naming["env"]["INPUT_LOG_DIR"], "${{ inputs.log_dir }}")
        self.assertLess(steps.index(naming), [step["name"] for step in steps].index("Stage source to NAS"))
        for step in ("submit", "monitor", "cleanup"):
            self.assertEqual(by_id[step]["env"]["CLUSTER_RUN_INVOCATION_ID"],
                             "${{ steps.naming.outputs.invocation_id }}")

        self.fake("timeout")
        log_dir = self.root.resolve() / "logs"
        output = self.root / "naming-output"
        env = dict(self.env, INPUT_LOG_DIR=str(log_dir), GITHUB_ACTION_PATH=str(ACTION),
                   GITHUB_OUTPUT=str(output), INPUT_JOB_SUFFIX="snapshot")

        def resolve_job():
            output.write_text("")
            result = self.shell(naming["run"], env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return dict(line.split("=", 1) for line in output.read_text().splitlines())

        first = resolve_job()
        snap_dir = log_dir / first["job_name"]
        snap_dir.mkdir(parents=True)
        (snap_dir / ".pod-snapshot-stamp").write_text(f"1234:1:{first['invocation_id']}")
        for name in ("pod-status-worker-0.json", "pod-status.json", "pod-events.json", "stage.log"):
            (snap_dir / name).write_text("old")
        second = resolve_job()
        self.assertEqual(first["job_name"], second["job_name"])
        self.assertTrue(first["invocation_id"] and second["invocation_id"])
        self.assertNotEqual(first["invocation_id"], second["invocation_id"])
        self.assertEqual([p.name for p in snap_dir.iterdir()], ["stage.log"])

    def test_report_job_writes_pod_snapshots(self):
        resolved_root = self.root.resolve()
        log_dir = resolved_root / "snap-logs"
        pods_doc = {"items": [
            {"metadata": {"name": f"fixture-job-worker-{i}", "creationTimestamp": "2026-11-30T00:00:00Z"},
             "status": {"conditions": [{"type": "PodScheduled", "status": "True",
                                        "lastTransitionTime": "2026-11-30T00:00:01Z"}],
                        "containerStatuses": [{"name": "worker",
                                               "imageID": f"docker-pullable://example.invalid/img@sha256:{i:064d}",
                                               "state": {"terminated": {"startedAt": "2026-11-30T00:00:02Z",
                                                                        "finishedAt": "2026-11-30T00:00:10Z",
                                                                        "exitCode": 0}}}]}}
            for i in range(2)]}
        pods_file = self.root / "pods.json"
        pods_file.write_text(json.dumps(pods_doc))
        kubectl = self.bin / "kubectl"
        kubectl.write_text('#!/usr/bin/env bash\n'
                           'if [ "$1" = get ] && [ "$2" = pods ]; then cat "$PODS_JSON_FILE"; exit 0; fi\n'
                           'if [ "$1" = get ] && [ "$2" = events ]; then echo \'{"items":[]}\'; exit 0; fi\n'
                           'exit 1\n')
        kubectl.chmod(0o755)
        self.fake("timeout")
        out_file = self.root / "snap-out"
        # Stale prior-invocation snapshot and a symlinked target must not survive.
        stale_dir = log_dir / "fixture-job"
        stale_dir.mkdir(parents=True)
        (stale_dir / "pod-status-worker-5.json").write_text('{"stale":true}')
        (stale_dir / "pod-events.json").write_text('[{"stale":true}]')
        (stale_dir / ".pod-snapshot-stamp").write_text("old-run:1")
        outside = self.root / "outside-target.json"
        outside.write_text('{"outside":true}')
        (stale_dir / "pod-status-worker-0.json").symlink_to(outside)
        env = dict(self.env, INPUT_LOG_DIR=str(log_dir), PODS_JSON_FILE=str(pods_file),
                   GITHUB_OUTPUT=str(out_file), JOB_START_TIME="1764460800", JOB_STATUS="succeeded",
                   INPUT_NAMESPACE="ppu-sched", INPUT_NPROC_PER_NODE="1")
        result = subprocess.run([self.bash, str(ACTION / "scripts" / "report-job.sh")],
                                env=env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        snap_dir = log_dir / "fixture-job"
        for name in ("pod-status-worker-0.json", "pod-status-worker-1.json", "pod-status.json"):
            path = snap_dir / name
            self.assertTrue(path.is_file(), name)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads((snap_dir / "pod-status.json").read_text())["metadata"]["name"],
                         "fixture-job-worker-0")
        self.assertIn("imageID", (snap_dir / "pod-status-worker-1.json").read_text())
        self.assertIn("task_pods=fixture-job-worker-0,fixture-job-worker-1", out_file.read_text())
        self.assertFalse((stale_dir / "pod-status-worker-5.json").exists())
        self.assertFalse((stale_dir / "pod-status-worker-0.json").is_symlink())
        self.assertFalse((stale_dir / "pod-events.json").exists())
        stamp = snap_dir / ".pod-snapshot-stamp"
        self.assertEqual(stamp.read_text(), "1234:1")
        self.assertEqual(stamp.stat().st_mode & 0o777, 0o600)
        self.assertEqual(outside.read_text(), '{"outside":true}')
        # Empty snapshot (workers never submitted) must not fail or write files.
        env = dict(env, WORKERS_SUBMITTED="false", INPUT_LOG_DIR=str(resolved_root / "snap-empty"))
        result = subprocess.run([self.bash, str(ACTION / "scripts" / "report-job.sh")],
                                env=env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((resolved_root / "snap-empty" / "fixture-job" / "pod-status.json").exists())

    def cleanup_requests_before_delete(self, delete_resources=("pods",), **extra_env):
        self.fake("kubectl")
        self.fake("timeout")
        calls_file = self.root / "calls.jsonl"
        calls_file.write_text("")
        env = dict(self.env, GITHUB_ACTION_PATH=str(ACTION), INPUT_NAMESPACE="fixture", **extra_env)
        cmd = "exec " + shlex.join([self.bash, str(ACTION / "scripts" / "cleanup.sh")])
        result = subprocess.run(self.wrapper("cleanup", "cleanup.log", cmd),
                                env=env, text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = [json.loads(line) for line in calls_file.read_text().splitlines()]
        kubectl = [call["args"] for call in calls if call["tool"] == "kubectl"]
        operations = [args[:2] for args in kubectl]
        self.assertIn(["delete", "pods"], operations)
        delete = operations.index(["delete", "pods"])
        self.assertEqual(operations[delete:], [["delete", resource] for resource in delete_resources]
                         + [["get", "pods"]])
        self.assertIn("--no-headers", kubectl[-1])
        for args in kubectl[:delete]:
            timeouts = [call["args"][:3] for call in calls if call["tool"] == "timeout"
                        and call["args"][3:] == ["kubectl", *args]]
            self.assertEqual(len(timeouts), 1, args)
            self.assertEqual(timeouts[0][:2], ["--signal=KILL", "--foreground"])
            self.assertTrue(timeouts[0][2].endswith("s"))
            seconds = float(timeouts[0][2][:-1])
            self.assertGreater(seconds, 0)
            self.assertLessEqual(seconds, min(5, float(extra_env.get("SNAPSHOT_TIMEOUT", 12))))
        return kubectl[:delete]

    def snapshot_requests(self, pods=(), job="fixture-job", namespace="fixture"):
        requests = [["get", "pods", "-n", namespace, "-l", "ppu-job=" + job, "-o", "json"]]
        targets = [(job, ""), (job + "-ssh", "")]
        targets += [(pod["metadata"]["name"], pod["metadata"].get("uid", "")) for pod in pods]
        for name, uid in targets:
            selector = "involvedObject.name=" + name
            if uid:
                selector += ",involvedObject.uid=" + uid
            requests.append(["get", "events", "-n", namespace, "--field-selector", selector, "-o", "json"])
        return requests

    def test_cleanup_snapshot_timeout_preserves_deletion_budget(self):
        # Advance the cleanup clock by more than its deletion budget when the
        # snapshot starts; it must start timing deletion after capture returns.
        date = self.bin / "date"
        date.write_text('#!/bin/sh\n'
                        'if [ "$1" = +%s ]; then\n'
                        '  if [ -f "$STAGING_FIXTURE/snapshot-started" ]; then echo 1090; else echo 1000; fi\n'
                        'else exec /bin/date "$@"; fi\n')
        date.chmod(0o755)
        worker = {"metadata": {"name": "fixture-job-worker-0"}}
        resources = ("pods", "svc", "podgroups.scheduling.x-k8s.io")
        for hang in ("pods", "events"):
            with self.subTest(hang=hang):
                (self.root / "snapshot-started").unlink(missing_ok=True)
                self.fixture(pods_json=[worker], events=[], hang_snapshot=hang)
                start = time.monotonic()
                requests = self.cleanup_requests_before_delete(
                    resources, INPUT_LOG_DIR=str(self.root.resolve() / hang), INPUT_NNODES="2",
                    SNAPSHOT_TIMEOUT="2")
                self.assertLess(time.monotonic() - start, 7)
                self.assertTrue((self.root / "snapshot-started").exists())
                self.assertFalse((self.root / "snapshot-finished").exists())
                self.assertEqual([args[1] for args in requests],
                                 {"pods": ["pods"], "events": ["pods", "events"]}[hang])
                timeouts = [call["args"] for line in (self.root / "calls.jsonl").read_text().splitlines()
                            if (call := json.loads(line))["tool"] == "timeout"]
                publisher, = [args for args in timeouts if args[2] == "bash"]
                self.assertEqual(publisher[:5], ["--signal=KILL", "2s", "bash", "-euo", "pipefail"])
                self.assertEqual([(args[1], args[4]) for args in timeouts if args[2:4] == ["kubectl", "delete"]],
                                 [("10s", resource) for resource in resources])
                if hang == "events":
                    snapshot = self.root.resolve() / "events" / "fixture-job" / "pod-status.json"
                    self.assertEqual(json.loads(snapshot.read_text()), worker)

    def test_snapshot_capture_outer_budget_kills_hung_publisher(self):
        # The single shell publisher hangs; the outer SNAPSHOT_TIMEOUT must kill
        # it instead of letting it consume the cleanup deletion budget.
        self.fake("timeout")
        hanging = self.bin / "bash"
        hanging.write_text('#!/bin/sh\nexec sleep 30\n')
        hanging.chmod(0o755)
        log_dir = self.root.resolve() / "budget-logs"
        start = time.monotonic()
        result = subprocess.run(
            [self.bash, str(ACTION / "scripts" / "report-job.sh"), "--snapshot-capture", "2", "fixture"],
            env=dict(self.env, INPUT_LOG_DIR=str(log_dir), JOB_NAME="fixture-job"),
            text=True, capture_output=True, timeout=10)
        self.assertLess(time.monotonic() - start, 7)
        self.assertEqual(result.returncode, 137, result.stderr)
        self.assertFalse((log_dir / "fixture-job" / "pod-status.json").exists())

    def test_cleanup_pre_delete_snapshot_writes_when_missing(self):
        self.assert_cleanup_pre_delete_snapshot_writes_when_missing()

    def test_cleanup_without_python3_writes_missing_snapshot(self):
        self.assert_cleanup_pre_delete_snapshot_writes_when_missing(PATH=self.snapshot_path_without_python3())

    def assert_cleanup_pre_delete_snapshot_writes_when_missing(self, **extra_env):
        log_dir = self.root.resolve() / "logs"
        snap_dir = log_dir / "fixture-job"
        snap_dir.mkdir(parents=True)
        stale_worker = snap_dir / "pod-status-worker-5.json"
        stale_worker.symlink_to(self.root / "missing-worker.json")
        stale_events = snap_dir / "pod-events.json"
        outside = self.root / "outside-events.json"
        outside.write_text('{"untouched":true}')
        stale_events.symlink_to(outside)

        worker = {"metadata": {"name": "fixture-job-worker-0", "uid": "worker-uid"},
                  "spec": {"nodeName": "fixture-node", "containers": [
                      {"env": [{"name": "TOKEN", "value": "private-fixture-value"}]}]},
                  "status": {"phase": "Failed", "containerStatuses": [
                      {"name": "worker", "state": {"terminated": {"reason": "OOMKilled", "exitCode": 137}}}]}}
        non_worker = {"metadata": {"name": "observed-helper", "uid": "helper-uid"}}
        events = [{"involvedObject": {"name": "fixture-job-worker-0", "uid": "worker-uid"}, "reason": "Failed",
                   "lastTimestamp": f"2026-12-11T00:00:{i:02d}Z"} for i in range(21)]
        unrelated_event = {"involvedObject": {"name": "other-job-worker-0"},
                           "lastTimestamp": "2026-12-11T00:00:59Z"}
        observed_event = {"involvedObject": {"name": "observed-helper", "uid": "helper-uid"},
                          "lastTimestamp": "2026-12-11T00:00:21Z"}
        self.fixture(pods_json=[worker, non_worker], events=[observed_event, unrelated_event, *reversed(events)])

        requests = self.cleanup_requests_before_delete(INPUT_LOG_DIR=str(log_dir) + "///", **extra_env)
        self.assertEqual(requests, self.snapshot_requests([worker, non_worker]))
        for name, expected in (("pod-status-worker-0.json", worker), ("pod-status.json", worker),
                               ("pod-events.json", [*events[2:], observed_event])):
            path = snap_dir / name
            self.assertFalse(path.is_symlink(), name)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600, name)
            self.assertEqual(json.loads(path.read_text()), expected)
        self.assertFalse(stale_worker.is_symlink())
        self.assertEqual(outside.read_text(), '{"untouched":true}')
        log = (snap_dir / "cleanup.log").read_text()
        marker = "Pre-deletion pod snapshot (report-job snapshot missing): "
        summaries = [json.loads(line.split(marker, 1)[1]) for line in log.splitlines() if marker in line]
        self.assertEqual([summary["pod"] for summary in summaries],
                         ["fixture-job-worker-0", "observed-helper"])
        self.assertEqual(summaries[0]["containers"][0]["termination"],
                         {"reason": "OOMKilled", "exit_code": 137, "signal": None})
        self.assertNotIn("private-fixture-value", log)

    def test_snapshot_stamp_lands_after_the_canonical_status(self):
        log_dir = self.root.resolve() / "logs"
        snap_dir = log_dir / "fixture-job"
        snap_dir.mkdir(parents=True)
        worker = {"metadata": {"name": "fixture-job-worker-0", "uid": "uid-1",
                               "annotations": {"cluster-run.t-head.cn/invocation-id": "inv-1"}}}
        self.fixture(pods_json=[worker], events=[])
        env = dict(INPUT_LOG_DIR=str(log_dir), CLUSTER_RUN_INVOCATION_ID="inv-1")
        # A directory planted at the canonical path fails its write; the stamp
        # must stay absent so cleanup retries instead of treating it as current.
        (snap_dir / "pod-status.json").mkdir()
        requests = self.cleanup_requests_before_delete(**env)
        # The failed canonical write aborts the publisher before the events query.
        self.assertEqual([args[:2] for args in requests], [["get", "pods"]])
        self.assertTrue((snap_dir / "pod-status-worker-0.json").exists())
        self.assertFalse((snap_dir / ".pod-snapshot-stamp").exists())
        (snap_dir / "pod-status.json").rmdir()
        requests = self.cleanup_requests_before_delete(**env)
        self.assertEqual([args[:2] for args in requests], [args[:2] for args in self.snapshot_requests([worker])])
        self.assertEqual((snap_dir / ".pod-snapshot-stamp").read_text(), "1234:1:inv-1")
        self.assertEqual(self.cleanup_requests_before_delete(**env), [])

    def test_snapshot_clear_removes_abandoned_staging_payloads(self):
        self.fake("timeout")
        log_dir = self.root.resolve() / "logs"
        snap_dir = log_dir / "fixture-job"
        snap_dir.mkdir(parents=True)
        abandoned = snap_dir / ".pod-snapfile-ABANDONE"
        abandoned.write_text('{"env":"private-value"}')
        outside = self.root / "outside.json"
        outside.write_text("outside")
        linked = snap_dir / ".pod-snapfile-LINKED00"
        linked.symlink_to(outside)
        result = subprocess.run([self.bash, str(ACTION / "scripts" / "report-job.sh"), "--snapshot-clear"],
                                env=dict(self.env, INPUT_LOG_DIR=str(log_dir)),
                                text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(abandoned.exists())
        self.assertFalse(linked.is_symlink())
        self.assertEqual(outside.read_text(), "outside")

    def test_report_publish_keeps_only_the_current_invocation(self):
        self.fake("kubectl")
        self.fake("timeout")
        log_dir = self.root.resolve() / "logs"
        snap_dir = log_dir / "fixture-job"
        annotation = "cluster-run.t-head.cn/invocation-id"
        current = {"metadata": {"name": "fixture-job-worker-0", "uid": "cur-0",
                                "annotations": {annotation: "inv-1"}}}
        previous = {"metadata": {"name": "fixture-job-worker-1", "uid": "old-1",
                                 "annotations": {annotation: "inv-0"}}}
        unannotated = {"metadata": {"name": "fixture-job-worker-2", "uid": "legacy-2"}}
        self.fixture(pods_json=[current, previous, unannotated])
        env = dict(self.env, INPUT_LOG_DIR=str(log_dir), JOB_START_TIME="1764460800",
                   JOB_STATUS="failed", CLUSTER_RUN_INVOCATION_ID="inv-1")
        result = subprocess.run([self.bash, str(ACTION / "scripts" / "report-job.sh")],
                                env=env, text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads((snap_dir / "pod-status.json").read_text()), current)
        self.assertEqual(json.loads((snap_dir / "pod-status-worker-0.json").read_text()), current)
        self.assertFalse((snap_dir / "pod-status-worker-1.json").exists())
        self.assertFalse((snap_dir / "pod-status-worker-2.json").exists())
        self.assertEqual((snap_dir / ".pod-snapshot-stamp").read_text(), "1234:1:inv-1")

    def test_cleanup_empty_pod_list_still_captures_exact_job_events(self):
        log_dir = self.root.resolve() / "logs"
        snap_dir = log_dir / "fixture-job"
        # Exercise the Darwin system alias without accepting arbitrary links.
        log_path = log_dir
        if sys.platform == "darwin" and log_dir.parts[:3] in (("/", "private", "tmp"), ("/", "private", "var")):
            log_path = Path("/", *log_dir.parts[2:])
        relevant = [{"involvedObject": {"name": name}}
                    for name in ("fixture-job", "fixture-job-ssh")]
        # A worker event needs an observed Pod UID; with pods=[] it cannot be verified.
        unverified_worker = {"involvedObject": {"name": "fixture-job-worker-0", "kind": "Pod", "uid": "gone"}}
        unrelated = [{"involvedObject": {"name": name}}
                     for name in ("fixture-job-canary-709a5b-worker-0", "fixture-job-ssh-copy",
                                  "fixture-job-worker-0-bak", "fixture-job-worker-x")] + [unverified_worker]
        for matches in (relevant, []):
            with self.subTest(matches=bool(matches)):
                self.fixture(pods_json=[], events=[*matches, *unrelated])
                requests = self.cleanup_requests_before_delete(INPUT_LOG_DIR=str(log_path))
                self.assertEqual([args[:2] for args in requests], [args[:2] for args in self.snapshot_requests([])])
                events = snap_dir / "pod-events.json"
                self.assertEqual(json.loads(events.read_text()), matches)
                self.assertEqual(events.stat().st_mode & 0o777, 0o600)
                self.assertEqual(list(snap_dir.glob("pod-status*.json")), [])

    def test_cleanup_pre_delete_snapshot_skips_when_report_snapshot_exists(self):
        log_dir = self.root.resolve() / "logs"
        snap_dir = log_dir / "fixture-job"
        snap_dir.mkdir(parents=True)
        snapshot = snap_dir / "pod-status.json"
        snapshot.write_text('{"report-job":true}\n')
        (snap_dir / ".pod-snapshot-stamp").write_text("1234:1")
        before = snapshot.stat()

        self.assertEqual(self.cleanup_requests_before_delete(INPUT_LOG_DIR=str(log_dir)), [])
        self.assertEqual(snapshot.read_text(), '{"report-job":true}\n')
        self.assertEqual(snapshot.stat().st_ino, before.st_ino)
        self.assertEqual(snapshot.stat().st_mtime_ns, before.st_mtime_ns)

    def test_cleanup_snapshot_stamp_scopes_report_to_one_run_attempt(self):
        log_dir = self.root.resolve() / "logs"
        snapshot = log_dir / "fixture-job" / "pod-status.json"
        stamp = snapshot.parent / ".pod-snapshot-stamp"
        self.fake("kubectl")
        self.fake("timeout")
        old = {"metadata": {"name": "fixture-job-worker-0", "uid": "old"}}
        fresh = {"metadata": {"name": "fixture-job-worker-0", "uid": "fresh"}}
        env = dict(self.env, INPUT_LOG_DIR=str(log_dir), JOB_START_TIME="1764460800", JOB_STATUS="failed")
        for run_id, attempt, remove_stamp in (("1235", "1", False), ("1234", "2", False), ("1234", "1", True)):
            with self.subTest(run_id=run_id, attempt=attempt, missing_stamp=remove_stamp):
                self.fixture(pods_json=[old], events=[])
                result = subprocess.run([self.bash, str(ACTION / "scripts" / "report-job.sh")],
                                        env=env, text=True, capture_output=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(stamp.read_text(), "1234:1")
                self.fixture(pods_json=[fresh], events=[])
                self.assertEqual(self.cleanup_requests_before_delete(INPUT_LOG_DIR=str(log_dir)), [])
                self.assertEqual(json.loads(snapshot.read_text()), old)
                if remove_stamp:
                    stamp.unlink()
                requests = self.cleanup_requests_before_delete(INPUT_LOG_DIR=str(log_dir),
                                                               GITHUB_RUN_ID=run_id, GITHUB_RUN_ATTEMPT=attempt)
                self.assertEqual([args[:2] for args in requests], [args[:2] for args in self.snapshot_requests([fresh])])
                self.assertEqual(json.loads(snapshot.read_text()), fresh)
                self.assertEqual(stamp.read_text(), f"{run_id}:{attempt}")

    def test_cleanup_snapshot_scopes_stamp_to_invocation_and_filters_pod_uids(self):
        self.fake("kubectl")
        self.fake("timeout")
        report = [self.bash, str(ACTION / "scripts" / "report-job.sh")]
        worker = "fixture-job-worker-0"
        annotation = "cluster-run.t-head.cn/invocation-id"
        old = {"metadata": {"name": worker, "uid": "old-uid", "annotations": {annotation: "first"}}}
        fresh = {"metadata": {"name": worker, "uid": "new-uid", "annotations": {annotation: "second"}}}
        legacy = {"metadata": {"name": "fixture-job-worker-1", "uid": "legacy-uid"}}
        stale_event = {"involvedObject": {"name": worker, "kind": "Pod", "uid": "old-uid"}}
        fresh_event = {"involvedObject": {"name": worker, "kind": "Pod", "uid": "new-uid"}}
        no_uid = {"involvedObject": {"name": worker, "kind": "Pod"}}
        job_event = {"involvedObject": {"name": "fixture-job", "kind": "PodGroup", "uid": "group-uid"}}
        unrelated = {"involvedObject": {"name": "fixture-job-worker-1-backup", "uid": "new-uid"}}
        paths = {"python": self.env["PATH"], "jq": self.snapshot_path_without_python3()}
        for backend, path in paths.items():
            with self.subTest(backend=backend):
                log_dir = self.root.resolve() / backend
                snap_dir = log_dir / "fixture-job"
                snapshot = snap_dir / "pod-status.json"
                worker_file = snap_dir / "pod-status-worker-0.json"
                stamp = snap_dir / ".pod-snapshot-stamp"
                self.fixture(pods_json=[old], events=[])
                env = dict(self.env, PATH=path, INPUT_LOG_DIR=str(log_dir), JOB_START_TIME="1764460800",
                           JOB_STATUS="failed", CLUSTER_RUN_INVOCATION_ID="first")
                result = subprocess.run(report, env=env, text=True, capture_output=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(json.loads(snapshot.read_text()), old)
                self.assertEqual(json.loads(worker_file.read_text()), old)
                self.assertEqual(stamp.read_text(), "1234:1:first")
                for file in (snapshot, worker_file, stamp):
                    self.assertEqual(file.stat().st_mode & 0o777, 0o600)

                # Simulate a staging failure with the older files still present:
                # neither submit nor monitor has run for the second invocation.
                self.fixture(pods_json=[fresh, legacy],
                             events=[stale_event, fresh_event, no_uid, job_event, unrelated])
                cleanup_env = dict(PATH=path, INPUT_LOG_DIR=str(log_dir), CLUSTER_RUN_INVOCATION_ID="second")
                requests = self.cleanup_requests_before_delete(**cleanup_env)
                self.assertEqual([args[:2] for args in requests], [args[:2] for args in self.snapshot_requests([fresh])])
                self.assertEqual(json.loads(snapshot.read_text()), fresh)
                self.assertEqual(json.loads(worker_file.read_text()), fresh)
                # no_uid cannot be tied to the observed Pod; legacy carries no invocation annotation.
                self.assertEqual(json.loads((snap_dir / "pod-events.json").read_text()),
                                 [job_event, fresh_event])
                self.assertFalse((snap_dir / "pod-status-worker-1.json").exists())
                self.assertEqual(stamp.read_text(), "1234:1:second")
                self.assertEqual(self.cleanup_requests_before_delete(**cleanup_env), [])

    def test_cleanup_excludes_stale_uid_worker_events_when_pods_empty_or_partial_and_skips_when_submit_skipped(self):
        self.fake("kubectl")
        self.fake("timeout")
        w0 = {"metadata": {"name": "fixture-job-worker-0", "uid": "new-0",
                         "annotations": {"cluster-run.t-head.cn/invocation-id": "partial-case"}}}
        stale_w0 = {"involvedObject": {"kind": "Pod", "name": "fixture-job-worker-0", "uid": "old-0"}}
        stale_w1 = {"involvedObject": {"kind": "Pod", "name": "fixture-job-worker-1", "uid": "old-1"}}
        fresh_w0 = {"involvedObject": {"kind": "Pod", "name": "fixture-job-worker-0", "uid": "new-0"}}
        group_ev = {"involvedObject": {"kind": "PodGroup", "name": "fixture-job", "uid": "pg-uid"}}
        paths = {"python": self.env["PATH"], "jq": self.snapshot_path_without_python3()}
        for backend, path in paths.items():
            # 1. Empty pods=[] rejects stale-UID worker event while preserving job-level PodGroup event.
            with self.subTest(backend=backend, scenario="empty_pods"):
                log_dir = self.root.resolve() / f"{backend}-empty"
                self.fixture(pods_json=[], events=[stale_w0, group_ev])
                requests = self.cleanup_requests_before_delete(
                    PATH=path, INPUT_LOG_DIR=str(log_dir), CLUSTER_RUN_INVOCATION_ID="empty-case"
                )
                self.assertEqual([args[:2] for args in requests], [args[:2] for args in self.snapshot_requests([])])
                self.assertEqual(json.loads((log_dir / "fixture-job" / "pod-events.json").read_text()), [group_ev])

            # 2. Partial workers=[w0] rejects unobserved stale_w1(old-1) and keeps fresh_w0(new-0).
            with self.subTest(backend=backend, scenario="partial_workers"):
                log_dir = self.root.resolve() / f"{backend}-partial"
                self.fixture(pods_json=[w0], events=[stale_w1, fresh_w0])
                requests = self.cleanup_requests_before_delete(
                    PATH=path, INPUT_LOG_DIR=str(log_dir), CLUSTER_RUN_INVOCATION_ID="partial-case"
                )
                self.assertEqual([args[:2] for args in requests], [args[:2] for args in self.snapshot_requests([w0])])
                self.assertEqual(json.loads((log_dir / "fixture-job" / "pod-events.json").read_text()), [fresh_w0])

            # 3. CLUSTER_RUN_SUBMIT_OUTCOME=skipped clears stale snapshots and issues zero snapshot kubectl queries.
            with self.subTest(backend=backend, scenario="submit_skipped"):
                log_dir = self.root.resolve() / f"{backend}-skipped"
                snap_dir = log_dir / "fixture-job"
                snap_dir.mkdir(parents=True)
                (snap_dir / "pod-status.json").write_text('{"old":true}')
                (snap_dir / ".pod-snapshot-stamp").write_text("1234:1:old")
                self.fixture(pods_json=[w0], events=[fresh_w0])
                requests = self.cleanup_requests_before_delete(
                    PATH=path, INPUT_LOG_DIR=str(log_dir),
                    CLUSTER_RUN_INVOCATION_ID="skipped-case", CLUSTER_RUN_SUBMIT_OUTCOME="skipped",
                )
                self.assertEqual(requests, [])
                self.assertFalse((snap_dir / "pod-status.json").exists())
                self.assertFalse((snap_dir / ".pod-snapshot-stamp").exists())

        action_text = (ACTION / "action.yml").read_text()
        self.assertIn("CLUSTER_RUN_SUBMIT_OUTCOME: ${{ steps.submit.outcome }}", action_text)
        self.assertIn("CLUSTER_RUN_WORKERS_SUBMITTED: ${{ steps.submit.outputs.workers_submitted }}", action_text)

    def test_cleanup_preserves_nonzero_worker_snapshot_skips_unsubmitted_workers_and_filters_pod_invocation(self):
        self.fake("kubectl")
        self.fake("timeout")
        w1 = {"metadata": {"name": "fixture-job-worker-1", "uid": "cur-1",
                         "annotations": {"cluster-run.t-head.cn/invocation-id": "w1-inv"}}}
        old_pod = {"metadata": {"name": "fixture-job-worker-0", "uid": "old-0",
                                "annotations": {"cluster-run.t-head.cn/invocation-id": "prev-inv"}}}
        cur_pod = {"metadata": {"name": "fixture-job-worker-0", "uid": "cur-0",
                                "annotations": {"cluster-run.t-head.cn/invocation-id": "cur-inv"}}}
        old_ev = {"involvedObject": {"kind": "Pod", "name": "fixture-job-worker-0", "uid": "old-0"}}
        cur_ev = {"involvedObject": {"kind": "Pod", "name": "fixture-job-worker-0", "uid": "cur-0"}}
        report = [self.bash, str(ACTION / "scripts" / "report-job.sh")]
        paths = {"python": self.env["PATH"], "jq": self.snapshot_path_without_python3()}
        for backend, path in paths.items():
            # 1. report-job wrote only pod-status-worker-1.json (no worker-0); cleanup with pods=[] must preserve it.
            with self.subTest(backend=backend, scenario="worker1_only_preserved"):
                log_dir = self.root.resolve() / f"{backend}-w1only"
                snap_dir = log_dir / "fixture-job"
                self.fixture(pods_json=[w1], events=[])
                rep_env = dict(self.env, PATH=path, INPUT_LOG_DIR=str(log_dir), JOB_START_TIME="1764460800",
                               JOB_STATUS="failed", CLUSTER_RUN_INVOCATION_ID="w1-inv")
                res = subprocess.run(report, env=rep_env, text=True, capture_output=True, timeout=20)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                w1_file = snap_dir / "pod-status-worker-1.json"
                self.assertEqual(json.loads(w1_file.read_text()), w1)
                self.assertEqual((snap_dir / ".pod-snapshot-stamp").read_text(), "1234:1:w1-inv")
                self.fixture(pods_json=[], events=[])
                requests = self.cleanup_requests_before_delete(
                    PATH=path, INPUT_LOG_DIR=str(log_dir), CLUSTER_RUN_INVOCATION_ID="w1-inv"
                )
                self.assertEqual(requests, [])
                self.assertEqual(json.loads(w1_file.read_text()), w1)
                self.assertEqual(list(snap_dir.glob(".pod-snapfile-*")), [])

            # 2. CLUSTER_RUN_WORKERS_SUBMITTED=false clears stale snapshots with zero kubectl snapshot calls.
            with self.subTest(backend=backend, scenario="workers_not_submitted"):
                log_dir = self.root.resolve() / f"{backend}-unsub"
                snap_dir = log_dir / "fixture-job"
                snap_dir.mkdir(parents=True)
                (snap_dir / "pod-status.json").write_text('{"old":true}')
                (snap_dir / ".pod-snapshot-stamp").write_text("1234:1:prev")
                self.fixture(pods_json=[old_pod], events=[old_ev])
                requests = self.cleanup_requests_before_delete(
                    PATH=path, INPUT_LOG_DIR=str(log_dir), CLUSTER_RUN_INVOCATION_ID="cur-inv",
                    CLUSTER_RUN_WORKERS_SUBMITTED="false",
                )
                self.assertEqual(requests, [])
                self.assertFalse((snap_dir / "pod-status.json").exists())
                self.assertFalse((snap_dir / ".pod-snapshot-stamp").exists())

            # 3. Pods annotated with a prior invocation-id are filtered out from capture & events.
            with self.subTest(backend=backend, scenario="invocation_annotation_filter"):
                log_dir = self.root.resolve() / f"{backend}-invfilter"
                self.fixture(pods_json=[old_pod, cur_pod], events=[old_ev, cur_ev])
                requests = self.cleanup_requests_before_delete(
                    PATH=path, INPUT_LOG_DIR=str(log_dir), CLUSTER_RUN_INVOCATION_ID="cur-inv",
                    CLUSTER_RUN_WORKERS_SUBMITTED="true",
                )
                self.assertEqual([args[:2] for args in requests], [args[:2] for args in self.snapshot_requests([cur_pod])])
                snap_dir = log_dir / "fixture-job"
                self.assertEqual(json.loads((snap_dir / "pod-status.json").read_text()), cur_pod)
                self.assertEqual(json.loads((snap_dir / "pod-events.json").read_text()), [cur_ev])
                self.assertEqual(list(snap_dir.glob(".pod-snapfile-*")), [])

        submit_text = (ACTION / "scripts" / "submit.sh").read_text()
        self.assertIn('set_output "workers_submitted" "false"', submit_text)
        self.assertIn('set_output "workers_submitted" "true"', submit_text)
        self.assertIn('cluster-run.t-head.cn/invocation-id', submit_text)

    def test_submit_pod_manifest_valid_yaml_on_bash32_and_cleanup_clears_when_workers_submitted_empty(self):
        # 1. Verify non-empty CLUSTER_RUN_INVOCATION_ID produces valid YAML without literal $'\n' on Bash 3.2.
        action = self.root.resolve() / "action-yaml"
        scripts = action / "scripts"
        manifests = self.root.resolve() / "manifests-yaml"
        scripts.mkdir(parents=True)
        (action / "action.yml").touch()
        submit_src = (ACTION / "scripts" / "submit.sh").read_text()
        submit_reloc = submit_src.replace("/tmp/training-manifests", str(manifests)).replace(
            'RUN_DIR_HOST="/wl_nas/devops/', f'RUN_DIR_HOST="{self.nas}/'
        )
        (scripts / "submit.sh").write_text(submit_reloc)
        shutil.copyfile(ACTION / "scripts" / "report-job.sh", scripts / "report-job.sh")
        log_dir = self.root.resolve() / "yaml-logs"
        (log_dir / "fixture-job").mkdir(parents=True)
        self.fake("kubectl")
        self.fake("timeout")
        self.fixture(inspect_submit=True, pods_json=[])
        inv_id = "11111111-2222-3333-4444-555555555555"
        env = dict(self.env, GITHUB_ACTION_PATH=str(action.resolve()), GITHUB_REPOSITORY="fixture/repo",
                   GITHUB_JOB_NAME="submit", GITHUB_RUN_ID="1235", INPUT_LOG_DIR=str(log_dir),
                   INPUT_NAMESPACE="fixture", INPUT_IMAGE="fixture:latest", INPUT_COMMAND="true",
                   INPUT_NNODES="0", CLUSTER_RUN_INVOCATION_ID=inv_id,
                   GITHUB_OUTPUT=str(self.root / "submit-outputs"))
        result = subprocess.run([self.bash, str(scripts / "submit.sh")], env=env, text=True,
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
        outputs = dict(line.split("=", 1) for line in
                       (self.root / "submit-outputs").read_text().splitlines() if "=" in line)
        self.assertEqual(outputs["workers_submitted"], "false")
        manifest = manifests / "pod-worker-0.yaml"
        manifest_text = manifest.read_text()
        self.assertNotIn("$'\\n'", manifest_text)
        self.assertIn(f'cluster-run.t-head.cn/invocation-id: "{inv_id}"', manifest_text)
        if shutil.which("ruby"):
            parse = subprocess.run(
                ["ruby", "-ryaml", "-e", "doc = YAML.safe_load(File.read(ARGV[0])); raise unless doc.dig('metadata', 'namespace') == 'fixture' && doc.dig('metadata', 'annotations', 'cluster-run.t-head.cn/invocation-id') == ARGV[1]",
                 str(manifest), inv_id],
                text=True, capture_output=True, timeout=10,
            )
            self.assertEqual(parse.returncode, 0, parse.stdout + parse.stderr)

        # 2. Empty CLUSTER_RUN_WORKERS_SUBMITTED with failed submit outcome clears stale snapshots and issues 0 queries.
        snap_dir = self.root.resolve() / "empty-submit-out" / "fixture-job"
        snap_dir.mkdir(parents=True)
        (snap_dir / "pod-status.json").write_text('{"old":true}')
        (snap_dir / ".pod-snapshot-stamp").write_text("1234:1:prev")
        self.fixture(pods_json=[{"metadata": {"name": "fixture-job-worker-0", "uid": "old-0"}}], events=[])
        requests = self.cleanup_requests_before_delete(
            INPUT_LOG_DIR=str(snap_dir.parent), CLUSTER_RUN_INVOCATION_ID="cur-inv",
            CLUSTER_RUN_SUBMIT_OUTCOME="failure", CLUSTER_RUN_WORKERS_SUBMITTED="",
        )
        self.assertEqual(requests, [])
        self.assertFalse((snap_dir / "pod-status.json").exists())
        self.assertFalse((snap_dir / ".pod-snapshot-stamp").exists())

    def test_snapshot_clear_without_python3_or_jq_does_not_follow_symlinks(self):
        self.fake("timeout")
        path = self.snapshot_path_without_python3(with_jq=False)
        log_dir = self.root.resolve() / "logs"
        snap_dir = log_dir / "fixture-job"
        outside = self.root.resolve() / "outside.json"
        outside.write_text("outside")
        snap_dir.mkdir(parents=True)
        (snap_dir / ".pod-snapshot-stamp").write_text("1234:1")
        (snap_dir / "pod-status-worker-0.json").write_text("old worker")
        (snap_dir / "pod-status.json").symlink_to(outside)
        (snap_dir / "pod-events.json").symlink_to(self.root / "missing")
        env = dict(self.env, PATH=path, INPUT_LOG_DIR=str(log_dir))
        clear = [self.bash, str(ACTION / "scripts" / "report-job.sh"), "--snapshot-clear"]
        result = subprocess.run(clear, env=env, text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(list(snap_dir.iterdir()), [])
        self.assertEqual(outside.read_text(), "outside")

        snap_dir.rmdir()
        outside_dir = self.root.resolve() / "outside-dir"
        outside_dir.mkdir()
        outside_snapshot = outside_dir / "pod-status.json"
        outside_snapshot.write_text("outside")
        snap_dir.symlink_to(outside_dir, target_is_directory=True)
        result = subprocess.run(clear, env=env, text=True, capture_output=True, timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(outside_snapshot.read_text(), "outside")
        self.assertEqual(self.cleanup_requests_before_delete(PATH=path, INPUT_LOG_DIR=str(log_dir)), [])

    def test_submit_clears_old_snapshots_before_first_worker_create(self):
        # Relocate the manifest directory so the fixture never uses the runner's.
        action = self.root.resolve() / "action"
        scripts = action / "scripts"
        scripts.mkdir(parents=True)
        (action / "action.yml").touch()
        submit = (ACTION / "scripts" / "submit.sh").read_text()
        submit_reloc = submit.replace("/tmp/training-manifests", str(self.root / "manifests")).replace(
            'RUN_DIR_HOST="/wl_nas/devops/', f'RUN_DIR_HOST="{self.nas}/'
        )
        (scripts / "submit.sh").write_text(submit_reloc)
        shutil.copyfile(ACTION / "scripts" / "report-job.sh", scripts / "report-job.sh")
        log_dir = self.root.resolve() / "logs"
        snap_dir = log_dir / "fixture-job"
        snap_dir.mkdir(parents=True)
        outside = self.root / "outside.json"
        outside.write_text("outside")
        (snap_dir / "pod-status.json").symlink_to(outside)
        (snap_dir / "pod-status-worker-5.json").write_text("old worker")
        (snap_dir / "pod-events.json").write_text("old events")
        (snap_dir / ".pod-snapshot-stamp").write_text("1234:1")
        (snap_dir / "submit.log").touch()
        self.fake("kubectl")
        self.fake("timeout")
        self.fixture(inspect_submit=True, pods_json=[])
        env = dict(self.env, GITHUB_ACTION_PATH=str(action.resolve()), GITHUB_REPOSITORY="fixture/repo",
                   GITHUB_JOB_NAME="submit", GITHUB_RUN_ID="1235", INPUT_LOG_DIR=str(log_dir),
                   INPUT_IMAGE="fixture:latest", INPUT_COMMAND="true", INPUT_NNODES="0")
        result = subprocess.run([self.bash, str(scripts / "submit.sh")], env=env, text=True,
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
        self.assertEqual(json.loads((self.root / "snapshots-at-create.json").read_text()), ["submit.log"])
        self.assertEqual(outside.read_text(), "outside")

    def test_cleanup_pre_delete_snapshot_rejects_symlinks(self):
        root = self.root.resolve()
        outside_dir = root / "outside"
        outside_dir.mkdir()
        outside = outside_dir / "pod-status.json"
        outside.write_text('{"untouched":true}')
        worker = {"metadata": {"name": "fixture-job-worker-0"}}
        self.fixture(pods_json=[worker], events=[])

        log_dir = root / "logs"
        log_dir.mkdir()
        (log_dir / "fixture-job").symlink_to(outside_dir, target_is_directory=True)
        with self.subTest(symlink="job directory"):
            self.assertEqual(self.cleanup_requests_before_delete(INPUT_LOG_DIR=str(log_dir)), [])
            self.assertEqual(list(outside_dir.iterdir()), [outside])
            self.assertEqual(outside.read_text(), '{"untouched":true}')

        outer_link = root / "linked-logs"
        outer_link.symlink_to(outside_dir, target_is_directory=True)
        with self.subTest(symlink="log path ancestor"):
            self.assertEqual(self.cleanup_requests_before_delete(INPUT_LOG_DIR=str(outer_link / "child")), [])
            self.assertEqual(list(outside_dir.iterdir()), [outside])

        log_dir = root / "file-link-logs"
        snap_dir = log_dir / "fixture-job"
        snap_dir.mkdir(parents=True)
        snapshot = snap_dir / "pod-status.json"
        snapshot.symlink_to(outside)
        with self.subTest(symlink="snapshot file"):
            self.assertEqual([args[:2] for args in self.cleanup_requests_before_delete(INPUT_LOG_DIR=str(log_dir))],
                             [args[:2] for args in self.snapshot_requests([worker])])
            self.assertFalse(snapshot.is_symlink())
            self.assertEqual(json.loads(snapshot.read_text()), worker)
            self.assertEqual(outside.read_text(), '{"untouched":true}')

    def test_cleanup_snapshot_keeps_directory_pinned_during_api_request(self):
        self.assert_cleanup_snapshot_keeps_directory_pinned()

    def test_cleanup_without_python3_keeps_directory_pinned_during_api_request(self):
        self.assert_cleanup_snapshot_keeps_directory_pinned(PATH=self.snapshot_path_without_python3())

    def assert_cleanup_snapshot_keeps_directory_pinned(self, **extra_env):
        root = self.root.resolve()
        log_dir = root / "logs"
        outside = root / "outside"
        outside.mkdir()
        status = outside / "pod-status.json"
        status.write_text("outside")
        worker = {"metadata": {"name": "fixture-job-worker-0"}}
        self.fixture(pods_json=[worker], events=[], swap_snapshot_dir=True)
        requests = self.cleanup_requests_before_delete(INPUT_LOG_DIR=str(log_dir), **extra_env)
        self.assertEqual([args[:2] for args in requests], [args[:2] for args in self.snapshot_requests([worker])])
        self.assertEqual(list(outside.iterdir()), [status])
        self.assertEqual(status.read_text(), "outside")
        self.assertEqual(json.loads((root / "pinned-log-dir" / "pod-status.json").read_text()), worker)

    def test_cleanup_pre_delete_snapshot_failure_does_not_block_delete(self):
        self.fixture(pods_json=[{"metadata": {"name": "fixture-job-worker-0"}}], pods_json_status=37)
        log_dir = self.root.resolve() / "logs"
        requests = self.cleanup_requests_before_delete(INPUT_LOG_DIR=str(log_dir))
        self.assertEqual(requests, [["get", "pods", "-n", "fixture", "-l", "ppu-job=fixture-job", "-o", "json"]])
        self.assertFalse((log_dir / "fixture-job" / "pod-status.json").exists())

    def test_cleanup_pre_delete_snapshot_skipped_without_log_dir(self):
        self.assertEqual(self.cleanup_requests_before_delete(), [])

    def test_cleanup_clears_source_stage_dir_env(self):
        log_dir = self.root.resolve() / "clr-logs"
        env_file = self.root / "clr-env"
        env_file.write_text("SOURCE_STAGE_DIR=/wl_nas/devops/x/source.tar.gz\n")
        env = dict(self.env, INPUT_LOG_DIR=str(log_dir), GITHUB_ENV=str(env_file))
        result = subprocess.run(self.wrapper("cleanup", "cleanup.log", "echo ok"),
                                env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(env_file.read_text().endswith("SOURCE_STAGE_DIR=\n"))

    def test_log_dir_empty_handoff_value_preserves_child_rc(self):
        log_dir = self.root.resolve() / "empty-logs"
        out_file = self.root / "empty-out"
        env = dict(self.env, INPUT_LOG_DIR=str(log_dir), GITHUB_OUTPUT=str(out_file))
        cmd = "echo 'task_racks=' >> \"$GITHUB_OUTPUT\"; exit 3"
        result = subprocess.run(self.wrapper("submit", "submit.log", cmd),
                                env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 3)
        self.assertIn("::error::[cluster-run] phase=submit status=failed rc=3", result.stdout)

    def test_log_dir_mask_escapes_workflow_command_encoding(self):
        capture = self.root / "esc-capture"
        out_file = self.root / "esc-out"
        text = (ACTION / "scripts" / "report-job.sh").read_text()
        import re
        func = re.search(r"set_output\(\) \{.*?\n\}", text, re.DOTALL).group(0)
        script_path = self.root / "esc-test.sh"
        script_path.write_text(func + '\nset_output queue_reason "bad%0Avalue"\n')
        env = dict(self.env, INPUT_LOG_DIR=str(self.root / "esc-logs"), GITHUB_OUTPUT=str(out_file))
        result = subprocess.run([self.bash, "-c", f'exec 3>"{capture}"; exec {shlex.quote(self.bash)} "{script_path}"'],
                                env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("::add-mask::bad%250Avalue", capture.read_text())

    def test_cleanup_env_reset_survives_child_sigkill(self):
        log_dir = self.root.resolve() / "killclr-logs"
        env_file = self.root / "killclr-env"
        env_file.write_text("SOURCE_STAGE_DIR=/wl_nas/devops/x/source.tar.gz\n")
        env = dict(self.env, INPUT_LOG_DIR=str(log_dir), GITHUB_ENV=str(env_file))
        result = subprocess.run(self.wrapper("cleanup", "cleanup.log", "kill -9 $$"),
                                env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 137)
        self.assertTrue(env_file.read_text().endswith("SOURCE_STAGE_DIR=\n"))

    def snapshot_capture_job(self):
        job = self.workflow["jobs"]["snapshot-capture-check"]
        self.assertEqual(job["needs"], "checks")
        self.assertEqual(job["runs-on"], "sail-cluster-c-thead")
        self.assertEqual(job["if"], "github.event_name == 'push' || "
                                   "github.event.pull_request.head.repo.full_name == github.repository")
        return {step["name"]: step for step in job["steps"]}

    def test_ci_covers_pre_delete_capture_without_report_snapshot(self):
        steps = self.snapshot_capture_job()
        submit = next(step for name, step in steps.items() if name.startswith("Submit a real worker"))
        self.assertIn("scripts/submit.sh", submit["run"])
        # The dropped-stream shape: monitor and the report publish never run.
        self.assertNotIn("monitor.sh", submit["run"])
        self.assertIn("--snapshot-clear", submit["run"])
        self.assertIn("test ! -e", submit["run"])
        cleanup = next(step for name, step in steps.items() if name.startswith("Delete the worker"))
        self.assertIn("scripts/cleanup.sh", cleanup["run"])
        self.assertEqual(cleanup["env"]["SNAPSHOT_TIMEOUT"], "12")
        self.assertEqual(cleanup["env"]["INPUT_JOB_STATUS"], "failed")
        self.assertEqual(cleanup["env"]["CLUSTER_RUN_WORKERS_SUBMITTED"],
                         "${{ steps.submit.outputs.workers_submitted }}")
        self.assertIn("steps.submit.outputs.job_name != ''", cleanup["if"])
        assertions = next(step for name, step in steps.items() if name.startswith("Assert the evidence"))
        for needle in ("pod-status.json", "pod-status-worker-0.json", "pod-events.json",
                       ".pod-snapshot-stamp", "Pre-deletion pod snapshot (report-job snapshot missing)",
                       "involvedObject.uid == $uid", "kubectl get pods", "CLEANUP_SECONDS"):
            self.assertIn(needle, assertions["run"])
        self.assertIn("LOG_DIR", assertions["env"])

    def test_ci_capture_assertions_accept_real_evidence_and_reject_gaps(self):
        steps = self.snapshot_capture_job()
        script = next(step["run"] for name, step in steps.items() if name.startswith("Assert the evidence"))
        script = script.replace("/wl_nas/devops", str(self.nas))
        self.fake("kubectl")
        self.fixture(pods="")
        stat = self.bin / "stat"
        stat.write_text("#!/usr/bin/env python3\n"
                        "import os, sys\n"
                        "args = sys.argv[1:]\n"
                        "fmt = args[args.index('-c') + 1]\n"
                        "mode = os.stat(args[-1]).st_mode & 0o7777\n"
                        "print(format(mode, 'o') if fmt == '%a' else str(mode))\n")
        stat.chmod(0o755)

        log_dir = self.root / "logs"
        job_dir = log_dir / "fixture-job"
        job_dir.mkdir(parents=True)
        job_dir.chmod(0o700)
        worker = {"metadata": {"name": "fixture-job-worker-0", "uid": "uid-1"},
                  "spec": {"nodeName": "fixture-node"},
                  "status": {"phase": "Running", "containerStatuses": [
                      {"name": "worker", "imageID": "docker-pullable://fixture@sha256:abc"}]}}
        events = [{"involvedObject": {"name": "fixture-job-worker-0", "uid": "uid-1"}, "reason": "Started"}]
        marker = "[cleanup] Pre-deletion pod snapshot (report-job snapshot missing): {\"pod\": \"fixture-job-worker-0\"}"
        record_dir = self.nas / "ppu-dashboard" / "tasks"
        record_dir.mkdir(parents=True)
        record = record_dir / "fixture-job.json"

        def write_evidence():
            for name, payload in (("pod-status.json", worker), ("pod-status-worker-0.json", worker),
                                  ("pod-events.json", events)):
                path = job_dir / name
                path.write_text(json.dumps(payload) + "\n")
                path.chmod(0o600)
            (job_dir / ".pod-snapshot-stamp").write_text("1234:1:inv-1")
            (job_dir / "cleanup.log").write_text(marker + "\n")
            record.write_text(json.dumps({"status": "failed", "end_time": "2026-12-11T00:00:00+0000"}))

        env = dict(self.env, LOG_DIR=str(log_dir), JOB_NAME="fixture-job",
                   CLUSTER_RUN_INVOCATION_ID="inv-1", CLEANUP_SECONDS="20", TEST_NAMESPACE="fixture")
        write_evidence()
        result = self.shell(script, env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        def break_evidence(change):
            write_evidence()
            change()
            result = self.shell(script, env)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

        for name in ("pod-status.json", "pod-status-worker-0.json", "pod-events.json", ".pod-snapshot-stamp"):
            break_evidence(lambda name=name: (job_dir / name).unlink())
        break_evidence(lambda: (job_dir / "cleanup.log").write_text("[cleanup] Deleting pods\n"))
        break_evidence(lambda: (job_dir / ".pod-snapshot-stamp").write_text("1234:1:other-invocation"))
        break_evidence(lambda: (job_dir / "pod-status.json").chmod(0o644))
        break_evidence(lambda: (job_dir / "pod-events.json").write_text(json.dumps(
            [{"involvedObject": {"name": "fixture-job-worker-0", "uid": "recycled-uid"}}]) + "\n"))
        break_evidence(lambda: (job_dir / "pod-events.json").write_text(json.dumps(
            [{"involvedObject": {"name": "other-job-worker-0", "uid": "uid-1"}}]) + "\n"))
        break_evidence(lambda: record.write_text(json.dumps({"status": "running", "end_time": ""})))
        write_evidence()
        result = self.shell(script, dict(env, CLEANUP_SECONDS="200"))
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_yaml_inline_bash_syntax(self):
        scripts = [step["run"] for step in self.action["runs"]["steps"] if "run" in step]
        scripts += [step["run"] for job in self.workflow["jobs"].values()
                    for step in job["steps"] if "run" in step]
        scripts += [self.workflow["env"][name] for name in ("SMOKE_COMMAND", "MASTER_SMOKE_COMMAND")]
        scripts += [entry[key] for entry in self.master_job()["strategy"]["matrix"]["include"]
                    for key in ("setup", "workload")]
        for script in scripts:
            result = subprocess.run([self.bash, "-n"], input=script, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--fake":
        raise SystemExit(fake_command(sys.argv[2], sys.argv[3:]))
    unittest.main()
