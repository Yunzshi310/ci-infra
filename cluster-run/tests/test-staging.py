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
    if tool == "tar":
        if fixture.get("tar_status"):
            return fixture["tar_status"]
        return subprocess.run([os.environ["STAGING_REAL_TAR"], *args]).returncode
    if tool == "timeout":
        return subprocess.run(args[2:], env={**os.environ, "STAGING_API_TIMEOUT": args[1]}).returncode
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
        if args[0] == "delete":
            return 0
        if args[0] == "get" and args[1] in ("svc", "podgroups.scheduling.x-k8s.io", "secret", "secrets"):
            if fixture.get("remaining_resource") == args[1]:
                print(args[1] + "/remaining")
            return fixture.get("resource_query_status", 0)
        if args[:2] == ["get", "pods"]:
            print(fixture.get("pods", ""), end="")
            return fixture.get("query_status", 0)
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
                    and key not in ("BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", "TAR_OPTIONS")}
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
        env = dict(
            self.env,
            ARTIFACT_PATHS=paths,
            GITHUB_ACTION_PATH=str(ACTION),
            CLUSTER_RUN_NAS_DEVOPS_DIR=str(self.nas),
            CLUSTER_RUN_STAGE_TMP_PREFIX=str(self.root / "source-"),
        )
        script = self.step("Stage source to NAS")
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
        script = self.step("Setup kubectl").replace("/opt/bin", str(self.root / "opt" / "bin"))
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
                   if "kubectl get pods" in step.get("run", "") and "-o json" not in step.get("run", "")]
        self.assertTrue(scripts)
        env = dict(self.env)
        for script in scripts:
            step = next(step for job in self.workflow["jobs"].values() for step in job["steps"]
                        if step.get("run") == script)
            for key in step.get("env", {}):
                if "OUTCOME" in key:
                    env[key] = "failure" if '[ "$ALLOCATION_OUTCOME" = failure ]' in script else "success"
                elif key == "ALLOCATION_STATUS":
                    env[key] = "timeout" if '[ "$ALLOCATION_STATUS" = timeout ]' in script else "succeeded"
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
                    "host_volumes", "extra_env", "master_port", "cleanup_policy", "source_dir",
                    "node_selector", "container_options", "artifact_paths", "job_suffix", "dmesg_policy",
                    "rack_policy", "rack_count", "log_dir"}
        self.assertEqual(set(self.action["inputs"]) - existing, {"launch_mode", "setup_command", "ssh_port"})
        for key, default in (("launch_mode", "each-node"), ("setup_command", ""), ("ssh_port", "2222")):
            self.assertEqual(str(self.action["inputs"][key]["default"]), default)
            self.assertIs(self.action["inputs"][key].get("required", False), False)
        steps = {step["id"]: step for step in self.action["runs"]["steps"] if "id" in step}
        for key in ("launch_mode", "setup_command", "ssh_port"):
            self.assertEqual(steps["submit"]["env"]["INPUT_" + key.upper()], "${{ inputs." + key + " }}")
        for name in ("monitor", "cleanup"):
            self.assertEqual(steps[name]["env"]["INPUT_LAUNCH_MODE"], "${{ inputs.launch_mode }}")
            self.assertEqual(steps[name]["env"]["MASTER_RUNTIME_DIR"], "${{ steps.submit.outputs.master_runtime_dir }}")
        self.assertEqual(steps["monitor"]["env"]["JOB_DEADLINE"], "${{ steps.submit.outputs.deadline }}")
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
        self.assertEqual(job["runs-on"], "k8s-runner-group-cpu-thead")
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
        prefix = str(self.root / "master-ci-")
        script = step["run"].replace("/wl_nas/devops/master-ci-", prefix)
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

    def test_log_dir_input_contract_and_step_wiring(self):
        log_input = self.action["inputs"]["log_dir"]
        self.assertEqual(log_input["default"], "")
        self.assertIs(log_input.get("required", False), False)
        steps = {step["name"]: step for step in self.action["runs"]["steps"] if "name" in step}
        expected_steps = [
            "Setup kubectl",
            "Validate inputs and check PodGroup CRD",
            "Stage source to NAS",
            "Cleanup resources",
            "Print PPU usage summary",
            "Print dmesg logs",
        ]
        submit_step = next(step for step in self.action["runs"]["steps"] if step.get("id") == "submit")
        monitor_step = next(step for step in self.action["runs"]["steps"] if step.get("id") == "monitor")
        for step in [steps[name] for name in expected_steps] + [submit_step, monitor_step]:
            self.assertEqual(step["env"]["INPUT_LOG_DIR"], "${{ inputs.log_dir }}")
        self.assertIn("with-log-dir.sh\" stage stage.log --", steps["Stage source to NAS"]["run"])
        self.assertIn("stage-source.sh", steps["Stage source to NAS"]["run"])
        self.assertIn("with-log-dir.sh\" submit submit.log --keepalive --", submit_step["run"])
        self.assertIn("with-log-dir.sh\" monitor monitor.log --keepalive --", monitor_step["run"])
        self.assertIn("with-log-dir.sh\" cleanup cleanup.log --", steps["Cleanup resources"]["run"])
        self.assertIn("with-log-dir.sh\" summary summary.log --", steps["Print PPU usage summary"]["run"])
        self.assertIn("with-log-dir.sh\" dmesg dmesg.log --", steps["Print dmesg logs"]["run"])
        self.assertEqual(steps["Cleanup resources"]["env"]["GITHUB_RUN_ID"], "${{ github.run_id }}")
        self.assertEqual(steps["Cleanup resources"]["env"]["GITHUB_RUN_ATTEMPT"], "${{ github.run_attempt }}")
        for step in self.action["runs"]["steps"]:
            inline = step.get("run", "")
            self.assertNotIn("/wl_nas", inline)
            self.assertNotIn("/nas_aisw", inline)

    def test_setup_kubectl_redirects_server_diagnostics_when_log_dir_set(self):
        resolved_root = self.root.resolve()
        log_dir = resolved_root / "setup-logs"
        log_dir.mkdir(mode=0o700)
        script = self.setup_script()
        host = self.root / "opt" / "bin"
        host.mkdir(parents=True)
        fake_kube = host / "kubectl"
        fake_kube.write_text(
            "#!/bin/sh\n"
            "echo 'api.fixture.internal client/server stdout'\n"
            "echo 'api.fixture.internal client/server stderr' >&2\n"
            "exit 0\n"
        )
        fake_kube.chmod(0o755)
        res = self.shell(
            script,
            dict(self.env, GITHUB_ACTION_PATH=str(ACTION), INPUT_LOG_DIR=str(log_dir)),
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotIn("api.fixture.internal", res.stdout + res.stderr)
        self.assertEqual(
            res.stdout.splitlines(),
            ["[cluster-run] phase=setup status=started", "[cluster-run] phase=setup status=completed"],
        )
        self.assertEqual(res.stderr, "")
        setup_logs = sorted(log_dir.glob("setup-1234-1-*.log"))
        self.assertEqual(len(setup_logs), 1)
        setup_text = setup_logs[0].read_text()
        self.assertIn("api.fixture.internal client/server stdout", setup_text)
        self.assertIn("api.fixture.internal client/server stderr", setup_text)
        self.assertEqual(setup_logs[0].stat().st_mode & 0o777, 0o600)

        # Failing to open setup-<run>-<attempt>-<pid>.log emits a path-free ::error:: without leaking log_dir.
        fail_wrapper = (
            'touch "$INPUT_LOG_DIR/setup-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}-$$.log"\n'
            'chmod 0444 "$INPUT_LOG_DIR/setup-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}-$$.log"\n'
            + script
        )
        (self.bin / "touch").symlink_to(shutil.which("touch"))
        fail_res = self.shell(
            fail_wrapper,
            dict(self.env, GITHUB_ACTION_PATH=str(ACTION), INPUT_LOG_DIR=str(log_dir)),
        )
        self.assertNotEqual(fail_res.returncode, 0)
        self.assertIn("::error::Unable to open setup log file", fail_res.stdout + fail_res.stderr)
        self.assertNotIn(str(log_dir), fail_res.stdout + fail_res.stderr)

    def test_preflight_validates_log_dir_without_cluster_side_effects(self):
        self.fake("kubectl")
        self.fake("timeout")
        script = self.step("Validate inputs and check PodGroup CRD")
        resolved_root = self.root.resolve()
        outside = resolved_root / "private-logs" / "nested"
        symlink_dir = resolved_root / "symlink-logs"
        symlink_dir.symlink_to(resolved_root)
        regular_file = resolved_root / "not-a-dir"
        regular_file.write_text("file\n")
        phys_ws = resolved_root / "phys-workspace"
        phys_ws.mkdir()
        link_ws = resolved_root / "link-workspace"
        link_ws.symlink_to(phys_ws)
        env = dict(self.env, INPUT_IMAGE="fixture:latest", INPUT_COMMAND="exit 0", INPUT_NNODES="0",
                   INPUT_LAUNCH_MODE="each-node", INPUT_SSH_PORT="2222", INPUT_SETUP_COMMAND="",
                   GITHUB_WORKSPACE=str(self.workspace.resolve()))
        cases = (
            ("", 0),
            (str(outside), 0),
            ("relative-logs", 1),
            ("/", 1),
            ("/tmp/../logs", 1),
            ("/tmp/./logs", 1),
            ("line1\n/tmp/logs", 1),
            ("/tmp/tab\tlogs", 1),
            (str(self.workspace.resolve()), 1),
            (str(self.workspace.resolve() / "logs"), 1),
            (str(symlink_dir), 1),
            (str(symlink_dir / "child"), 1),
            (str(regular_file), 1),
            (str(regular_file / "child"), 1),
        )
        for candidate, expected in cases:
            with self.subTest(log_dir=candidate):
                result = self.shell(script, dict(env, INPUT_LOG_DIR=candidate))
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                if expected:
                    self.assertIn("::error::", result.stdout + result.stderr)
        sym_ws_res = self.shell(
            script,
            dict(env, GITHUB_WORKSPACE=str(link_ws), INPUT_LOG_DIR=str(phys_ws / "private")),
        )
        self.assertNotEqual(sym_ws_res.returncode, 0)
        self.assertIn("GITHUB_WORKSPACE", sym_ws_res.stdout + sym_ws_res.stderr)

        no_py_bin = resolved_root / "preflight-no-py"
        no_py_bin.mkdir()
        for tool in ("mkdir", "rm", "sed", "tr", "kubectl", "timeout"):
            found = shutil.which(tool)
            if found:
                (no_py_bin / tool).symlink_to(found)
        no_py_res = self.shell(
            script,
            dict(env, PATH=str(no_py_bin), INPUT_LOG_DIR=str(outside)),
        )
        self.assertNotEqual(no_py_res.returncode, 0)
        self.assertIn("python3 is required", no_py_res.stdout + no_py_res.stderr)
        self.assertFalse(outside.exists(), "Preflight must not create log_dir")
        self.assertFalse((self.root / "calls.jsonl").exists(), "Standalone preflight must not contact a cluster")

    def test_stage_with_log_dir_keeps_console_and_github_env_private(self):
        resolved_root = self.root.resolve()
        resolved_nas = resolved_root / "nas-resolved"
        resolved_nas.mkdir()
        log_dir = resolved_root / "private-stage-logs"
        script = self.step("Stage source to NAS")
        (self.workspace / "tracked.txt").write_text("stage-fixture\n")
        env = dict(
            self.env,
            ARTIFACT_PATHS="",
            GITHUB_ACTION_PATH=str(ACTION),
            GITHUB_ENV=str(resolved_root / "outer-env"),
            GITHUB_WORKSPACE=str(self.workspace.resolve()),
            RUNNER_TEMP=str(resolved_root / "runner-temp"),
            CLUSTER_RUN_NAS_DEVOPS_DIR=str(resolved_nas),
            CLUSTER_RUN_STAGE_TMP_PREFIX=str(resolved_root / "source-"),
            INPUT_LOG_DIR=str(log_dir),
        )
        (resolved_root / "runner-temp").mkdir()
        result = self.shell(script, env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        combined = result.stdout + result.stderr
        self.assertEqual(
            result.stdout.splitlines(),
            ["[cluster-run] phase=stage status=started", "[cluster-run] phase=stage status=completed"],
        )
        self.assertEqual(result.stderr, "")
        self.assertNotIn(str(resolved_nas), combined)
        self.assertNotIn("source.tar.gz", combined)
        self.assertFalse((resolved_root / "outer-env").exists(), "Outer GITHUB_ENV must remain untouched")
        staged = resolved_nas / "1234-1" / "fixture-job" / "source.tar.gz"
        self.assertTrue(staged.is_file())
        job_log_dir = log_dir / "fixture-job"
        self.assertEqual((job_log_dir / ".state" / "source_stage_dir").read_text(), str(staged))
        stage_log = (job_log_dir / "stage.log").read_text()
        self.assertIn(str(staged), stage_log)
        self.assertEqual((job_log_dir / ".state" / "source_stage_dir").stat().st_mode & 0o777, 0o600)
        self.assertEqual((job_log_dir / "stage.log").stat().st_mode & 0o777, 0o600)
        self.assertEqual(staged.stat().st_mode & 0o777, 0o644)
        with tarfile.open(staged) as archive:
            self.assertIn("./tracked.txt", archive.getnames())

        # Failure inside Stage source to NAS writes stderr diagnostics to stage.log only,
        # emits ::error:: to console, and clears per-job source_stage_dir state.
        err_tar_dir = resolved_root / "err-tar-bin"
        err_tar_dir.mkdir()
        err_tar = err_tar_dir / "tar"
        err_tar.write_text(
            "#!/bin/sh\n"
            "echo 'tar: /private/nas/secret.tar: Cannot open' >&2\n"
            "exit 23\n"
        )
        err_tar.chmod(0o755)
        failed = self.shell(script, dict(env, PATH=str(err_tar_dir) + os.pathsep + env["PATH"]))
        self.assertEqual(failed.returncode, 23, failed.stdout + failed.stderr)
        self.assertNotIn("/private/nas/secret.tar", failed.stdout + failed.stderr)
        self.assertIn("::error::[cluster-run] phase=stage status=failed rc=23", failed.stdout + failed.stderr)
        self.assertIn("tar: /private/nas/secret.tar: Cannot open", (job_log_dir / "stage.log").read_text())
        self.assertFalse((job_log_dir / ".state" / "source_stage_dir").exists())

    def test_with_log_dir_wrapper_redacts_streams_snapshots_pod_and_forwards_signals(self):
        resolved_root = self.root.resolve()
        wrapper_script = str(ACTION / "scripts" / "with-log-dir.sh")
        passthrough = subprocess.run(
            [self.bash, wrapper_script, "submit", "submit.log", "--",
             self.bash, "-c", "printf 'transparent-stdout\\n'"],
            env={**self.env, "INPUT_LOG_DIR": ""},
            text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(passthrough.returncode, 0, passthrough.stderr)
        self.assertEqual(passthrough.stdout, "transparent-stdout\n")

        log_dir = resolved_root / "private-run-logs"
        log_dir.mkdir(mode=0o700)
        job_dir = log_dir / "fixture-job"
        state_dir = job_dir / ".state"
        state_dir.mkdir(parents=True, mode=0o700)
        staged = resolved_root / "staged" / "source.tar.gz"
        staged.parent.mkdir(mode=0o700)
        staged.write_bytes(b"tarball")
        (state_dir / "source_stage_dir").write_text(str(staged))
        (state_dir / "source_stage_dir").chmod(0o600)
        gha_out = resolved_root / "gha-output"
        gha_out.write_text("")
        private_marker = "/private-fixture/path node-fixture-01"

        self.fake("timeout")
        (self.bin / "kubectl").write_text(
            "#!/usr/bin/env bash\n"
            "if [ \"$1\" = get ] && [ \"$2\" = pods ] && [ \"$3\" = fixture-job-worker-0 ]; then\n"
            "  printf '{\"metadata\":{\"name\":\"fixture-job-worker-0\"},\"status\":{\"containerStatuses\":[{\"name\":\"worker\",\"imageID\":\"docker-pullable://example.invalid/runtime@sha256:%064d\"}]}}\\n' 0\n"
            "  exit 0\n"
            "fi\n"
            "exit 1\n"
        )
        (self.bin / "kubectl").chmod(0o755)

        fake_monitor = resolved_root / "fake-monitor.sh"
        fake_monitor.write_text(
            "#!/usr/bin/env bash\n"
            "echo \"worker secret: $PRIVATE_MARKER stage=$SOURCE_STAGE_DIR\" >&1\n"
            "echo \"worker stderr: $PRIVATE_MARKER\" >&2\n"
            "umask > \"$INPUT_LOG_DIR/child-umask.txt\"\n"
            "touch \"$INPUT_LOG_DIR/child-file.txt\"\n"
            "sleep 1.4\n"
            "echo 'job_status=succeeded' >> \"$GITHUB_OUTPUT\"\n"
        )
        fake_monitor.chmod(0o755)

        stale_stage = resolved_root / "stale" / "1233-1" / "source.tar.gz"
        stale_stage.parent.mkdir(parents=True, mode=0o700)
        stale_stage.write_bytes(b"stale")
        runner_temp = resolved_root / "runner-temp"
        runner_temp.mkdir(exist_ok=True)
        run_env = {
            **self.env,
            "INPUT_LOG_DIR": str(log_dir),
            "INPUT_NAMESPACE": "ppu-sched",
            "JOB_NAME": "fixture-job",
            "RUNNER_TEMP": str(runner_temp),
            "SOURCE_STAGE_DIR": str(stale_stage),
            "GITHUB_OUTPUT": str(gha_out),
            "PRIVATE_MARKER": private_marker,
            "CLUSTER_RUN_KEEPALIVE_SECONDS": "1",
        }
        monitor_res = subprocess.run(
            [self.bash, "-c", f"umask 0022 && exec {shlex.quote(self.bash)} {shlex.quote(wrapper_script)} monitor monitor.log --keepalive -- {shlex.quote(str(fake_monitor))}"],
            env=run_env, text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(monitor_res.returncode, 0, monitor_res.stdout + monitor_res.stderr)
        combined = monitor_res.stdout + monitor_res.stderr
        self.assertNotIn(private_marker, combined)
        self.assertNotIn(str(staged), combined)
        self.assertIn("[cluster-run] phase=monitor status=started", monitor_res.stdout)
        self.assertIn("[cluster-run] keepalive phase=monitor elapsed_s=1", monitor_res.stdout)
        self.assertIn("[cluster-run] phase=monitor status=completed", monitor_res.stdout)
        monitor_log = (job_dir / "monitor.log").read_text()
        self.assertIn(private_marker, monitor_log)
        self.assertIn(f"stage={staged}", monitor_log)
        self.assertNotIn(str(stale_stage), monitor_log)
        self.assertEqual((log_dir / "child-umask.txt").read_text().strip(), "0022")
        self.assertEqual((log_dir / "child-file.txt").stat().st_mode & 0o777, 0o644)
        self.assertEqual((job_dir / "monitor.log").stat().st_mode & 0o777, 0o600)
        self.assertEqual(log_dir.stat().st_mode & 0o777, 0o700)
        self.assertEqual(job_dir.stat().st_mode & 0o777, 0o700)
        self.assertIn("job_status=succeeded", gha_out.read_text())

        fake_cleanup = resolved_root / "fake-cleanup.sh"
        fake_cleanup.write_text(
            "#!/usr/bin/env bash\n"
            "test -s \"$INPUT_LOG_DIR/fixture-job/pod-status.json\"\n"
            "echo \"cleanup secret: $PRIVATE_MARKER\"\n"
            "rm -f -- \"$SOURCE_STAGE_DIR\"\n"
        )
        fake_cleanup.chmod(0o755)
        cleanup_res = subprocess.run(
            [self.bash, wrapper_script, "cleanup", "cleanup.log", "--", str(fake_cleanup)],
            env=run_env, text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(cleanup_res.returncode, 0, cleanup_res.stdout + cleanup_res.stderr)
        self.assertNotIn(private_marker, cleanup_res.stdout + cleanup_res.stderr)
        self.assertTrue((job_dir / "pod-status.json").is_file())
        self.assertTrue(stale_stage.is_file(), "Stale outer SOURCE_STAGE_DIR must not be touched")
        pod_doc = json.loads((job_dir / "pod-status.json").read_text())
        self.assertEqual(pod_doc["metadata"]["name"], "fixture-job-worker-0")
        self.assertFalse((state_dir / "source_stage_dir").exists())

        # Reused job directory: failed worker-0 query removes prior pod-status.json, and unopenable
        # cleanup.log (pre-existing directory) must still run cleanup.sh.
        missing_job_dir = log_dir / "missing-job"
        missing_job_dir.mkdir(mode=0o700)
        (missing_job_dir / "pod-status.json").write_text('{"stale":true}\n')
        (missing_job_dir / "cleanup.log").mkdir()
        cleanup_called = resolved_root / "cleanup-called"
        fake_cleanup_fallback = resolved_root / "fake-cleanup-fallback.sh"
        fake_cleanup_fallback.write_text(
            "#!/usr/bin/env bash\n"
            f"echo deleted > {shlex.quote(str(cleanup_called))}\n"
        )
        fake_cleanup_fallback.chmod(0o755)
        res_fallback = subprocess.run(
            [self.bash, wrapper_script, "cleanup", "cleanup.log", "--", str(fake_cleanup_fallback)],
            env={**run_env, "JOB_NAME": "missing-job"},
            text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(res_fallback.returncode, 0, res_fallback.stdout + res_fallback.stderr)
        self.assertTrue(cleanup_called.is_file())
        self.assertFalse((missing_job_dir / "pod-status.json").exists())
        self.assertIn("::warning::", res_fallback.stdout)
        self.assertNotIn(str(log_dir), res_fallback.stdout + res_fallback.stderr)
        (missing_job_dir / "cleanup.log").rmdir()

        # Without .stage-env, SOURCE_STAGE_DIR must still be cleared (never inherit stale_stage),
        # and even an invalid/unopenable log_dir during cleanup must still invoke cleanup.sh.
        hermetic_file = resolved_root / "hermetic-stage-env.txt"
        fake_hermetic_cleanup = resolved_root / "fake-hermetic-cleanup.sh"
        fake_hermetic_cleanup.write_text(
            "#!/usr/bin/env bash\n"
            f"printf '%s\\n' \"${{SOURCE_STAGE_DIR:-}}\" > {shlex.quote(str(hermetic_file))}\n"
        )
        fake_hermetic_cleanup.chmod(0o755)
        bad_cleanup_dir = resolved_root / "not-a-log-dir"
        bad_cleanup_dir.write_text("file\n")
        res_bad_dir = subprocess.run(
            [self.bash, wrapper_script, "cleanup", "cleanup.log", "--", str(fake_hermetic_cleanup)],
            env={**run_env, "INPUT_LOG_DIR": str(bad_cleanup_dir), "JOB_NAME": "missing-job"},
            text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(res_bad_dir.returncode, 0, res_bad_dir.stdout + res_bad_dir.stderr)
        self.assertEqual(hermetic_file.read_text(), "\n")
        self.assertTrue(stale_stage.is_file())
        self.assertIn("::warning::", res_bad_dir.stdout)
        self.assertNotIn(str(bad_cleanup_dir), res_bad_dir.stdout + res_bad_dir.stderr)

        # rm failure on pod-status.json during cleanup must still execute cleanup.sh.
        rm_fail_bin = resolved_root / "rm-fail-bin"
        rm_fail_bin.mkdir()
        fake_rm = rm_fail_bin / "rm"
        fake_rm.write_text("#!/usr/bin/env bash\nexit 1\n")
        fake_rm.chmod(0o755)
        rm_cleanup_done = resolved_root / "rm-cleanup-done"
        fake_rm_cleanup = resolved_root / "fake-rm-cleanup.sh"
        fake_rm_cleanup.write_text(
            "#!/usr/bin/env bash\n"
            f"echo cleaned > {shlex.quote(str(rm_cleanup_done))}\n"
        )
        fake_rm_cleanup.chmod(0o755)
        res_rm_fail = subprocess.run(
            [self.bash, wrapper_script, "cleanup", "cleanup.log", "--", str(fake_rm_cleanup)],
            env={**run_env, "PATH": str(rm_fail_bin) + os.pathsep + run_env["PATH"], "JOB_NAME": "missing-job"},
            text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(res_rm_fail.returncode, 0, res_rm_fail.stdout + res_rm_fail.stderr)
        self.assertTrue(rm_cleanup_done.is_file())

        # Missing python3 fails closed on non-cleanup phases and still runs cleanup.
        no_py_bin = resolved_root / "no-py-bin"
        no_py_bin.mkdir()
        for tool in ("mkdir", "chmod", "rm", "mv", "timeout", "kubectl", "bash"):
            found = shutil.which(tool, path=run_env["PATH"])
            if found:
                (no_py_bin / tool).symlink_to(found)
        no_py_submit = subprocess.run(
            [self.bash, wrapper_script, "submit", "submit.log", "--", self.bash, "-c", "echo ok"],
            env={**run_env, "PATH": str(no_py_bin)},
            text=True, capture_output=True, timeout=15,
        )
        self.assertNotEqual(no_py_submit.returncode, 0)
        self.assertIn("python3 is required", no_py_submit.stderr)
        no_py_cleanup_done = resolved_root / "no-py-cleanup-done"
        fake_no_py_cleanup = resolved_root / "fake-no-py-cleanup.sh"
        fake_no_py_cleanup.write_text(
            "#!/usr/bin/env bash\n"
            f"echo cleaned > {shlex.quote(str(no_py_cleanup_done))}\n"
        )
        fake_no_py_cleanup.chmod(0o755)
        no_py_cleanup = subprocess.run(
            [self.bash, wrapper_script, "cleanup", "cleanup.log", "--", str(fake_no_py_cleanup)],
            env={**run_env, "PATH": str(no_py_bin), "JOB_NAME": "missing-job"},
            text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(no_py_cleanup.returncode, 0, no_py_cleanup.stdout + no_py_cleanup.stderr)
        self.assertTrue(no_py_cleanup_done.is_file())
        self.assertIn("::warning::", no_py_cleanup.stdout)

        # Pre-existing 0644 log file is tightened to 0600 on write.
        pre_log = job_dir / "summary.log"
        pre_log.write_text("old\n")
        pre_log.chmod(0o644)
        tighten_res = subprocess.run(
            [self.bash, wrapper_script, "summary", "summary.log", "--", self.bash, "-c", "echo ok"],
            env=run_env, text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(tighten_res.returncode, 0, tighten_res.stdout + tighten_res.stderr)
        self.assertEqual(pre_log.stat().st_mode & 0o777, 0o600)

        # chmod 0700 failure fails closed on non-cleanup phases.
        fail_chmod = resolved_root / "fail-chmod"
        fail_chmod.mkdir()
        fake_chmod = resolved_root / "chmod-bin" / "chmod"
        fake_chmod.parent.mkdir()
        fake_chmod.write_text("#!/usr/bin/env bash\nexit 1\n")
        fake_chmod.chmod(0o755)
        chmod_res = subprocess.run(
            [self.bash, wrapper_script, "--init-dir"],
            env={**self.env, "PATH": str(fake_chmod.parent) + os.pathsep + self.env["PATH"],
                 "INPUT_LOG_DIR": str(fail_chmod)},
            text=True, capture_output=True, timeout=15,
        )
        self.assertNotEqual(chmod_res.returncode, 0)
        self.assertIn("0700", chmod_res.stderr)

        # SIGTERM during pod-status.json snapshot interrupts snapshot only and still runs cleanup.sh.
        snap_sync = resolved_root / "snap-started"
        snap_cleanup_done = resolved_root / "snap-cleanup-done"
        slow_kubectl = resolved_root / "slow-bin" / "kubectl"
        slow_kubectl.parent.mkdir()
        slow_kubectl.write_text(
            "#!/usr/bin/env bash\n"
            f"echo started > {shlex.quote(str(snap_sync))}\n"
            "sleep 5\n"
        )
        slow_kubectl.chmod(0o755)
        (resolved_root / "slow-bin" / "timeout").symlink_to(self.bin / "timeout")
        fake_snap_cleanup = resolved_root / "fake-snap-cleanup.sh"
        fake_snap_cleanup.write_text(
            "#!/usr/bin/env bash\n"
            f"echo cleaned > {shlex.quote(str(snap_cleanup_done))}\n"
        )
        fake_snap_cleanup.chmod(0o755)
        snap_proc = subprocess.Popen(
            [self.bash, wrapper_script, "cleanup", "cleanup.log", "--", str(fake_snap_cleanup)],
            env={**run_env, "PATH": str(slow_kubectl.parent) + os.pathsep + run_env["PATH"]},
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not snap_sync.is_file():
            time.sleep(0.05)
        snap_proc.send_signal(signal.SIGTERM)
        snap_out, snap_err = snap_proc.communicate(timeout=10)
        self.assertEqual(snap_proc.returncode, 0, snap_out + snap_err)
        self.assertTrue(snap_cleanup_done.is_file(), "cleanup.sh must still run after SIGTERM during snapshot")

        # Both SIGTERM and SIGINT must reach trapped Bash child script and propagate rc=42.
        for sig, label in ((signal.SIGTERM, "term"), (signal.SIGINT, "int")):
            with self.subTest(signal=label):
                sig_marker = resolved_root / f"sig-child-done-{label}"
                sig_log_name = f"sig-{label}.log"
                fake_sig = resolved_root / f"fake-signal-{label}.sh"
                fake_sig.write_text(
                    "#!/usr/bin/env bash\n"
                    f"trap 'echo {label} > {shlex.quote(str(sig_marker))}; exit 42' TERM INT\n"
                    "echo ready\n"
                    "while true; do sleep 1; done\n"
                    "exit 7\n"
                )
                fake_sig.chmod(0o755)
                sig_proc = subprocess.Popen(
                    [self.bash, wrapper_script, "submit", sig_log_name, "--keepalive", "--", str(fake_sig)],
                    env=run_env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    p = job_dir / sig_log_name
                    if p.is_file() and "ready" in p.read_text():
                        break
                    time.sleep(0.05)
                sig_proc.send_signal(sig)
                sig_out, sig_err = sig_proc.communicate(timeout=10)
                self.assertEqual(sig_proc.returncode, 42, sig_out + sig_err)
                self.assertTrue(sig_marker.is_file())
                self.assertIn("[cluster-run] phase=submit status=cancelled rc=42", sig_out)

    def test_with_log_dir_concurrent_jobs_isolation_and_private_handoffs(self):
        resolved_root = self.root.resolve()
        resolved_nas = resolved_root / "nas-concurrent"
        resolved_nas.mkdir()
        log_dir = resolved_root / "shared-log-dir"
        runner_temp = resolved_root / "runner-temp"
        runner_temp.mkdir()
        wrapper_script = str(ACTION / "scripts" / "with-log-dir.sh")
        stage_script = str(ACTION / "scripts" / "stage-source.sh")
        (self.workspace / "tracked.txt").write_text("concurrent-fixture\n")

        self.fake("timeout")
        (self.bin / "kubectl").write_text(
            "#!/usr/bin/env bash\n"
            "if [ \"$1\" = get ] && [ \"$2\" = pods ]; then\n"
            "  printf '{\"metadata\":{\"name\":\"%s\"},\"status\":{\"containerStatuses\":[]}}\\n' \"$3\"\n"
            "  exit 0\n"
            "fi\n"
            "exit 1\n"
        )
        (self.bin / "kubectl").chmod(0o755)

        def base_env(job_name, run_id, out_path):
            return {
                **self.env,
                "INPUT_LOG_DIR": str(log_dir),
                "INPUT_NAMESPACE": "ppu-sched",
                "JOB_NAME": job_name,
                "GITHUB_RUN_ID": str(run_id),
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_OUTPUT": str(out_path),
                "GITHUB_ENV": str(resolved_root / f"outer-env-{job_name}"),
                "GITHUB_WORKSPACE": str(self.workspace.resolve()),
                "RUNNER_TEMP": str(runner_temp),
                "CLUSTER_RUN_NAS_DEVOPS_DIR": str(resolved_nas),
                "CLUSTER_RUN_STAGE_TMP_PREFIX": str(resolved_root / "source-"),
            }

        out_a = resolved_root / "out-a"
        out_b = resolved_root / "out-b"
        out_a.write_text("")
        out_b.write_text("")
        env_a = base_env("job-a", 2001, out_a)
        env_b = base_env("job-b", 2002, out_b)

        # Interleave stage for job-a then job-b in the same INPUT_LOG_DIR.
        self.assertEqual(subprocess.run(
            [self.bash, wrapper_script, "stage", "stage.log", "--", self.bash, stage_script],
            env=env_a, text=True, capture_output=True, timeout=20,
        ).returncode, 0)
        self.assertEqual(subprocess.run(
            [self.bash, wrapper_script, "stage", "stage.log", "--", self.bash, stage_script],
            env=env_b, text=True, capture_output=True, timeout=20,
        ).returncode, 0)

        tar_a = resolved_nas / "2001-1" / "job-a" / "source.tar.gz"
        tar_b = resolved_nas / "2002-1" / "job-b" / "source.tar.gz"
        self.assertTrue(tar_a.is_file())
        self.assertTrue(tar_b.is_file())

        # job-a submit emits both public outputs and private master_runtime_dir / queue_reason.
        submit_rec = resolved_root / "job-a-submit-stage.txt"
        fake_submit = resolved_root / "fake-submit.sh"
        fake_submit.write_text(
            "#!/usr/bin/env bash\n"
            f"printf '%s\\n' \"$SOURCE_STAGE_DIR\" > {shlex.quote(str(submit_rec))}\n"
            "{\n"
            "  echo 'job_status=scheduled'\n"
            "  echo 'start_time=100'\n"
            "  echo 'deadline=200'\n"
            "  echo 'master_runtime_dir=/wl_nas/devops/runtime/master/job-a-1'\n"
            "  echo 'queue_reason=node-internal-01 Insufficient PPU'\n"
            "} >> \"$GITHUB_OUTPUT\"\n"
        )
        fake_submit.chmod(0o755)
        sub_res = subprocess.run(
            [self.bash, wrapper_script, "submit", "submit.log", "--", str(fake_submit)],
            env=env_a, text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(sub_res.returncode, 0, sub_res.stdout + sub_res.stderr)
        self.assertEqual(submit_rec.read_text().strip(), str(tar_a))
        public_a = out_a.read_text()
        self.assertIn("job_status=scheduled", public_a)
        self.assertNotIn("master_runtime_dir", public_a)
        self.assertNotIn("queue_reason", public_a)
        self.assertNotIn("node-internal-01", public_a)

        # job-a monitor updates queue_reason privately; job-a cleanup gets own archive + master_runtime_dir.
        fake_mon = resolved_root / "fake-mon.sh"
        fake_mon.write_text(
            "#!/usr/bin/env bash\n"
            "test \"$MASTER_RUNTIME_DIR\" = '/wl_nas/devops/runtime/master/job-a-1'\n"
            "echo 'job_status=succeeded' >> \"$GITHUB_OUTPUT\"\n"
            "echo 'queue_reason=node-internal-02 memory pressure' >> \"$GITHUB_OUTPUT\"\n"
        )
        fake_mon.chmod(0o755)
        self.assertEqual(subprocess.run(
            [self.bash, wrapper_script, "monitor", "monitor.log", "--", str(fake_mon)],
            env=env_a, text=True, capture_output=True, timeout=15,
        ).returncode, 0)
        self.assertNotIn("queue_reason", out_a.read_text())
        self.assertNotIn("node-internal-02", out_a.read_text())

        cleanup_rec = resolved_root / "job-a-cleanup-env.txt"
        fake_clean = resolved_root / "fake-clean.sh"
        fake_clean.write_text(
            "#!/usr/bin/env bash\n"
            f"printf '%s|%s\\n' \"$SOURCE_STAGE_DIR\" \"${{MASTER_RUNTIME_DIR:-}}\" > {shlex.quote(str(cleanup_rec))}\n"
            "rm -f -- \"$SOURCE_STAGE_DIR\"\n"
        )
        fake_clean.chmod(0o755)
        self.assertEqual(subprocess.run(
            [self.bash, wrapper_script, "cleanup", "cleanup.log", "--", str(fake_clean)],
            env=env_a, text=True, capture_output=True, timeout=15,
        ).returncode, 0)
        self.assertEqual(cleanup_rec.read_text().strip(), f"{tar_a}|/wl_nas/devops/runtime/master/job-a-1")
        self.assertFalse(tar_a.exists())
        self.assertTrue(tar_b.is_file(), "job-a cleanup must never delete job-b archive")
        self.assertEqual(json.loads((log_dir / "job-a" / "pod-status.json").read_text())["metadata"]["name"], "job-a-worker-0")

        # summary receives private QUEUE_REASON in summary.log only.
        fake_sum = resolved_root / "fake-sum.sh"
        fake_sum.write_text("#!/usr/bin/env bash\nprintf 'summary_reason=%s\\n' \"${QUEUE_REASON:-}\"\n")
        fake_sum.chmod(0o755)
        sum_res = subprocess.run(
            [self.bash, wrapper_script, "summary", "summary.log", "--", str(fake_sum)],
            env=env_a, text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(sum_res.returncode, 0)
        self.assertNotIn("node-internal-02", sum_res.stdout + sum_res.stderr)
        self.assertIn("summary_reason=node-internal-02 memory pressure", (log_dir / "job-a" / "summary.log").read_text())

    def test_with_log_dir_cleanup_recovery_and_unreadable_state(self):
        resolved_root = self.root.resolve()
        resolved_nas = resolved_root / "nas-recovery"
        resolved_nas.mkdir()
        log_dir = resolved_root / "recovery-logs"
        runner_temp = resolved_root / "runner-temp-rec"
        runner_temp.mkdir()
        wrapper_script = str(ACTION / "scripts" / "with-log-dir.sh")
        stage_script = str(ACTION / "scripts" / "stage-source.sh")
        (self.workspace / "tracked.txt").write_text("recovery-fixture\n")

        self.fake("timeout")
        (self.bin / "kubectl").write_text("#!/usr/bin/env bash\nexit 0\n")
        (self.bin / "kubectl").chmod(0o755)

        rec_env = {
            **self.env,
            "INPUT_LOG_DIR": str(log_dir),
            "INPUT_NAMESPACE": "ppu-sched",
            "JOB_NAME": "job-rec",
            "GITHUB_RUN_ID": "3001",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_WORKSPACE": str(self.workspace.resolve()),
            "RUNNER_TEMP": str(runner_temp),
            "CLUSTER_RUN_NAS_DEVOPS_DIR": str(resolved_nas),
            "CLUSTER_RUN_STAGE_TMP_PREFIX": str(resolved_root / "source-"),
        }
        self.assertEqual(subprocess.run(
            [self.bash, wrapper_script, "stage", "stage.log", "--", self.bash, stage_script],
            env=rec_env, text=True, capture_output=True, timeout=20,
        ).returncode, 0)

        tar_rec = resolved_nas / "3001-1" / "job-rec" / "source.tar.gz"
        tar_other = resolved_nas / "3001-1" / "job-other" / "source.tar.gz"
        tar_other.parent.mkdir(parents=True)
        tar_other.write_bytes(b"other-archive")
        self.assertTrue(tar_rec.is_file())

        # Corrupt permissions (0000) on BOTH primary & backup state files:
        # submit fails closed without exposing state filename; cleanup still starts and deletes tar_rec.
        uid = os.getuid()
        primary_state = log_dir / "job-rec" / ".state" / "source_stage_dir"
        backup_state = runner_temp / f".cluster-run-state-{uid}" / "3001-1-job-rec" / "source_stage_dir"
        primary_state.chmod(0o000)
        backup_state.chmod(0o000)
        if os.geteuid() != 0:
            bad_sub = subprocess.run(
                [self.bash, wrapper_script, "submit", "submit.log", "--", self.bash, "-c", "exit 0"],
                env=rec_env, text=True, capture_output=True, timeout=15,
            )
            self.assertNotEqual(bad_sub.returncode, 0)
            self.assertIn("Unable to read private cluster-run state", bad_sub.stderr)
            self.assertNotIn("source_stage_dir", bad_sub.stderr)
            self.assertNotIn(str(log_dir), bad_sub.stderr)

        # Make log_dir and backup state completely unavailable, then run real cleanup.sh logic
        # (with dashboard path redirected) via with-log-dir cleanup: pod delete runs and tar_rec is deleted.
        shutil.rmtree(log_dir)
        shutil.rmtree(runner_temp / f".cluster-run-state-{uid}")
        bad_log_file = resolved_root / "blocked-log-dir"
        bad_log_file.write_text("blocked\n")
        patched_cleanup = resolved_root / "patched-cleanup.sh"
        cleanup_src = (ACTION / "scripts" / "cleanup.sh").read_text()
        cleanup_src = cleanup_src.replace("/wl_nas/devops/ppu-dashboard", str(resolved_root / "dash"))
        patched_cleanup.write_text(cleanup_src)
        patched_cleanup.chmod(0o755)
        rec_cleanup = subprocess.run(
            [self.bash, wrapper_script, "cleanup", "cleanup.log", "--", self.bash, str(patched_cleanup)],
            env={
                **rec_env,
                "INPUT_LOG_DIR": str(bad_log_file),
                "INPUT_NNODES": "0",
                "INPUT_JOB_STATUS": "failed",
                "INPUT_WORKFLOW_STATUS": "failure",
                "SOURCE_STAGE_DIR": str(resolved_root / "unrelated-stale.tar.gz"),
            },
            text=True, capture_output=True, timeout=20,
        )
        self.assertEqual(rec_cleanup.returncode, 0, rec_cleanup.stdout + rec_cleanup.stderr)
        self.assertIn("::warning::", rec_cleanup.stdout)
        self.assertNotIn(str(resolved_nas), rec_cleanup.stdout + rec_cleanup.stderr)
        self.assertFalse(tar_rec.exists(), "Deterministic recovery must remove this job's NAS archive")
        self.assertTrue(tar_other.is_file(), "Other job's NAS archive must stay untouched")

        # When job_log_dir is read-only so .pod-status.tmp cannot be opened, stderr stays out of console.
        ro_log_dir = resolved_root / "ro-snap-logs"
        ro_job_dir = ro_log_dir / "job-ro"
        ro_job_dir.mkdir(parents=True, mode=0o700)
        (ro_job_dir / "cleanup.log").write_text("")
        (ro_job_dir / "cleanup.log").chmod(0o600)
        ro_job_dir.chmod(0o500)
        try:
            ro_res = subprocess.run(
                [self.bash, wrapper_script, "cleanup", "cleanup.log", "--", self.bash, "-c", "exit 0"],
                env={**rec_env, "INPUT_LOG_DIR": str(ro_log_dir), "JOB_NAME": "job-ro"},
                text=True, capture_output=True, timeout=15,
            )
            self.assertEqual(ro_res.returncode, 0, ro_res.stdout + ro_res.stderr)
            self.assertEqual(ro_res.stderr, "")
            self.assertNotIn(".pod-status.tmp", ro_res.stdout + ro_res.stderr)
        finally:
            ro_job_dir.chmod(0o700)

    def test_stage_source_concurrent_same_run_id_uses_unique_local_tarballs(self):
        resolved_root = self.root.resolve()
        resolved_nas = resolved_root / "nas-same-run"
        resolved_nas.mkdir()
        log_dir = resolved_root / "same-run-logs"
        runner_temp = resolved_root / "runner-temp-same-run"
        runner_temp.mkdir()
        wrapper_script = str(ACTION / "scripts" / "with-log-dir.sh")
        stage_script = str(ACTION / "scripts" / "stage-source.sh")
        ws_a = resolved_root / "ws-m1"
        ws_b = resolved_root / "ws-m2"
        ws_a.mkdir()
        ws_b.mkdir()
        (ws_a / "identity.txt").write_text("matrix-job-m1\n")
        (ws_b / "identity.txt").write_text("matrix-job-m2\n")

        def m_env(job_name, ws):
            return {
                **self.env,
                "INPUT_LOG_DIR": str(log_dir),
                "JOB_NAME": job_name,
                "GITHUB_RUN_ID": "2001",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_WORKSPACE": str(ws),
                "GITHUB_ENV": str(resolved_root / f"outer-env-{job_name}"),
                "RUNNER_TEMP": str(runner_temp),
                "CLUSTER_RUN_NAS_DEVOPS_DIR": str(resolved_nas),
                "CLUSTER_RUN_STAGE_TMP_PREFIX": str(resolved_root / "shared-tmp-"),
            }

        proc_a = subprocess.Popen(
            [self.bash, wrapper_script, "stage", "stage.log", "--", self.bash, stage_script],
            env=m_env("job-m1", ws_a), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        proc_b = subprocess.Popen(
            [self.bash, wrapper_script, "stage", "stage.log", "--", self.bash, stage_script],
            env=m_env("job-m2", ws_b), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        out_a, err_a = proc_a.communicate(timeout=30)
        out_b, err_b = proc_b.communicate(timeout=30)
        self.assertEqual(proc_a.returncode, 0, out_a + err_a)
        self.assertEqual(proc_b.returncode, 0, out_b + err_b)
        self.assertEqual(list(resolved_root.glob("shared-tmp-*")), [])

        for job_name, expected in (("job-m1", "matrix-job-m1"), ("job-m2", "matrix-job-m2")):
            tar_path = resolved_nas / "2001-1" / job_name / "source.tar.gz"
            self.assertTrue(tar_path.is_file())
            with tarfile.open(tar_path, "r:gz") as tf:
                names = [m.name.lstrip("./") for m in tf.getmembers()]
                self.assertIn("identity.txt", names)
                content = tf.extractfile("./identity.txt" if "./identity.txt" in [m.name for m in tf.getmembers()] else "identity.txt").read().decode()
                self.assertEqual(content.strip(), expected)

    def test_with_log_dir_fail_closed_persistence_and_master_cleanup(self):
        resolved_root = self.root.resolve()
        log_dir = resolved_root / "fc-logs"
        runner_temp = resolved_root / "fc-runner-temp"
        runner_temp.mkdir()
        wrapper_script = str(ACTION / "scripts" / "with-log-dir.sh")
        uid = os.getuid()
        base_env = {
            **self.env,
            "INPUT_LOG_DIR": str(log_dir),
            "JOB_NAME": "job-fc",
            "GITHUB_RUN_ID": "4001",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_WORKSPACE": str(self.workspace.resolve()),
            "RUNNER_TEMP": str(runner_temp),
        }

        if os.geteuid() != 0:
            # 1. stage must fail closed when child deletes state targets / makes both state dirs unwritable.
            ro_stage_child = resolved_root / "child-lock-state.sh"
            ro_state_log = log_dir / "job-fc" / ".state"
            ro_state_run = runner_temp / f".cluster-run-state-{uid}" / "4001-1-job-fc"
            ro_stage_child.write_text(
                "#!/usr/bin/env bash\n"
                "echo 'SOURCE_STAGE_DIR=/wl_nas/devops/4001-1/job-fc/source.tar.gz' >> \"$GITHUB_ENV\"\n"
                f"chmod 0500 {shlex.quote(str(ro_state_log))} {shlex.quote(str(ro_state_run))}\n"
            )
            ro_stage_child.chmod(0o755)
            try:
                st_res = subprocess.run(
                    [self.bash, wrapper_script, "stage", "stage.log", "--", str(ro_stage_child)],
                    env=base_env, text=True, capture_output=True, timeout=15,
                )
                self.assertNotEqual(st_res.returncode, 0)
                self.assertIn("unable to persist private source_stage_dir state", st_res.stdout + st_res.stderr)
                self.assertNotIn(str(log_dir), st_res.stdout + st_res.stderr)
            finally:
                ro_state_log.chmod(0o700)
                ro_state_run.chmod(0o700)

            # 2. submit must fail closed if outer GITHUB_OUTPUT cannot be written (drops job_status).
            locked_out_dir = resolved_root / "locked-out-dir"
            locked_out_dir.mkdir(mode=0o500)
            try:
                sub_fail = subprocess.run(
                    [self.bash, wrapper_script, "submit", "submit.log", "--", self.bash, "-c",
                     "echo 'job_status=scheduled' >> \"$GITHUB_OUTPUT\""],
                    env={**base_env, "GITHUB_OUTPUT": str(locked_out_dir / "out.txt")},
                    text=True, capture_output=True, timeout=15,
                )
                self.assertNotEqual(sub_fail.returncode, 0)
                self.assertIn("unable to persist step outputs or private state", sub_fail.stdout + sub_fail.stderr)
                self.assertNotIn(str(locked_out_dir), sub_fail.stdout + sub_fail.stderr)
            finally:
                locked_out_dir.chmod(0o700)

        # 3. master cleanup recovers deterministic master_runtime_dir when storage is lost, and fails closed if unverified.
        self.fake("timeout")
        (self.bin / "kubectl").write_text("#!/usr/bin/env bash\nexit 0\n")
        (self.bin / "kubectl").chmod(0o755)
        master_root = resolved_root / "master-rt"
        own_rt = master_root / "job-fc-4001-1-0123456789abcdef"
        other_rt = master_root / "job-other-4001-1-fedcba9876543210"
        own_rt.mkdir(parents=True)
        other_rt.mkdir(parents=True)
        (own_rt / "token").write_text("secret\n")
        (other_rt / "token").write_text("other\n")
        patched_cleanup = resolved_root / "patched-master-cleanup.sh"
        cleanup_src = (ACTION / "scripts" / "cleanup.sh").read_text()
        cleanup_src = cleanup_src.replace("/wl_nas/devops/ppu-dashboard", str(resolved_root / "dash"))
        cleanup_src = cleanup_src.replace("/wl_nas/devops/runtime/master", str(master_root))
        patched_cleanup.write_text(cleanup_src)
        patched_cleanup.chmod(0o755)

        blocked_file = resolved_root / "blocked-log-master"
        blocked_file.write_text("x\n")
        rec_master = subprocess.run(
            [self.bash, wrapper_script, "cleanup", "cleanup.log", "--", self.bash, str(patched_cleanup)],
            env={
                **base_env,
                "INPUT_LOG_DIR": str(blocked_file),
                "RUNNER_TEMP": str(resolved_root / "missing-runner-temp"),
                "CLUSTER_RUN_MASTER_RUNTIME_ROOT": str(master_root),
                "INPUT_LAUNCH_MODE": "master",
                "INPUT_NNODES": "2",
                "INPUT_NAMESPACE": "ppu-sched",
            },
            text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(rec_master.returncode, 0, rec_master.stdout + rec_master.stderr)
        self.assertFalse(own_rt.exists(), "Deterministic master_runtime_dir must be removed")
        self.assertTrue(other_rt.is_dir(), "Other job master_runtime_dir must stay untouched")

        if os.geteuid() != 0:
            # Now make master_runtime_dir state unreadable (0000) when no master dir can be matched -> must run cleanup.sh and exit non-zero.
            marker_ran = resolved_root / "cleanup-still-ran"
            spy_clean = resolved_root / "spy-clean.sh"
            spy_clean.write_text(f"#!/usr/bin/env bash\ntouch {shlex.quote(str(marker_ran))}\nexit 0\n")
            spy_clean.chmod(0o755)
            bad_m_dir = resolved_root / "unreadable-master-logs"
            (bad_m_dir / "job-fc" / ".state").mkdir(parents=True, mode=0o700)
            m_state = bad_m_dir / "job-fc" / ".state" / "master_runtime_dir"
            m_state.write_text("/nonexistent")
            m_state.chmod(0o000)
            shutil.rmtree(runner_temp / f".cluster-run-state-{uid}", ignore_errors=True)
            try:
                fail_master = subprocess.run(
                    [self.bash, wrapper_script, "cleanup", "cleanup.log", "--", str(spy_clean)],
                    env={
                        **base_env,
                        "INPUT_LOG_DIR": str(bad_m_dir),
                        "CLUSTER_RUN_MASTER_RUNTIME_ROOT": str(master_root),
                        "INPUT_LAUNCH_MODE": "master",
                        "INPUT_NNODES": "2",
                    },
                    text=True, capture_output=True, timeout=15,
                )
                self.assertTrue(marker_ran.is_file(), "cleanup.sh must still run on unreadable master state")
                self.assertNotEqual(fail_master.returncode, 0)
                self.assertIn("unable to verify master runtime directory cleanup", fail_master.stdout + fail_master.stderr)
                self.assertNotIn(str(bad_m_dir), fail_master.stdout + fail_master.stderr)
            finally:
                if m_state.exists():
                    m_state.chmod(0o600)

        # Both-stores-lost master cleanup (no matching NAS runtime dir, no runner_state_dir) -> runs child & exits non-zero.
        lost_marker = resolved_root / "cleanup-lost-ran"
        lost_spy = resolved_root / "lost-spy.sh"
        lost_spy.write_text(f"#!/usr/bin/env bash\ntouch {shlex.quote(str(lost_marker))}\nexit 0\n")
        lost_spy.chmod(0o755)
        lost_res = subprocess.run(
            [self.bash, wrapper_script, "cleanup", "cleanup.log", "--", str(lost_spy)],
            env={
                **base_env,
                "INPUT_LOG_DIR": str(blocked_file),
                "RUNNER_TEMP": str(resolved_root / "missing-runner-temp-2"),
                "CLUSTER_RUN_MASTER_RUNTIME_ROOT": str(master_root),
                "INPUT_LAUNCH_MODE": "master",
                "INPUT_NNODES": "2",
            },
            text=True, capture_output=True, timeout=15,
        )
        self.assertTrue(lost_marker.is_file(), "cleanup.sh must still run when both stores are unavailable")
        self.assertNotEqual(lost_res.returncode, 0)
        self.assertIn("unable to verify master runtime directory cleanup", lost_res.stdout + lost_res.stderr)

        # Positive control 1: early failure after stage when log_dir fails but runner_state_dir exists cleanly without master_runtime_dir -> rc=0.
        runner_state_early = runner_temp / f".cluster-run-state-{uid}" / "4001-1-job-fc"
        runner_state_early.mkdir(parents=True, mode=0o700, exist_ok=True)
        runner_state_early.chmod(0o700)
        ok_early_after_stage = subprocess.run(
            [self.bash, wrapper_script, "cleanup", "cleanup.log", "--", self.bash, "-c", "exit 0"],
            env={
                **base_env,
                "INPUT_LOG_DIR": str(blocked_file),
                "RUNNER_TEMP": str(runner_temp),
                "CLUSTER_RUN_MASTER_RUNTIME_ROOT": str(master_root),
                "INPUT_LAUNCH_MODE": "master",
                "INPUT_NNODES": "2",
            },
            text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(ok_early_after_stage.returncode, 0, ok_early_after_stage.stdout + ok_early_after_stage.stderr)

        # Positive control 2: pre-stage early failure with healthy empty log_dir and empty runner_temp -> rc=0.
        fresh_log_dir = resolved_root / "fresh-empty-log-dir"
        fresh_runner_temp = resolved_root / "fresh-empty-runner-temp"
        fresh_log_dir.mkdir(mode=0o700)
        fresh_runner_temp.mkdir(mode=0o700)
        ok_pre_stage = subprocess.run(
            [self.bash, wrapper_script, "cleanup", "cleanup.log", "--", self.bash, "-c", "exit 0"],
            env={
                **base_env,
                "INPUT_LOG_DIR": str(fresh_log_dir),
                "RUNNER_TEMP": str(fresh_runner_temp),
                "CLUSTER_RUN_MASTER_RUNTIME_ROOT": str(master_root),
                "INPUT_LAUNCH_MODE": "master",
                "INPUT_NNODES": "2",
            },
            text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(ok_pre_stage.returncode, 0, ok_pre_stage.stdout + ok_pre_stage.stderr)

    def test_with_log_dir_bash32_no_unbound_variable_on_rejections(self):
        bash32 = "/bin/bash" if Path("/bin/bash").is_file() else self.bash
        resolved_ws = self.workspace.resolve()
        wrapper_script = str(ACTION / "scripts" / "with-log-dir.sh")
        for bad_path in (str(resolved_ws), str(resolved_ws / "sub"), "/", "rel/path", "/tmp/../etc"):
            for cmd_args in (["--init-dir"], ["submit", "submit.log", "--", "/bin/true"]):
                with self.subTest(bad_path=bad_path, mode=cmd_args[0]):
                    res = subprocess.run(
                        [bash32, wrapper_script, *cmd_args],
                        env={**self.env, "GITHUB_WORKSPACE": str(resolved_ws), "INPUT_LOG_DIR": bad_path},
                        text=True, capture_output=True, timeout=10,
                    )
                    self.assertNotEqual(res.returncode, 0)
                    out = res.stdout + res.stderr
                    self.assertNotIn("unbound variable", out)
                    self.assertNotIn("No such file or directory", out)

    def test_with_log_dir_r2_dual_fault_output_and_unenumerable_master_root(self):
        resolved_root = self.root.resolve()
        wrapper_script = str(ACTION / "scripts" / "with-log-dir.sh")
        uid = os.getuid()

        # 1. submit fails outer GITHUB_OUTPUT append -> submit fails closed, YET private master_runtime_dir
        #    is already persisted so subsequent cleanup receives exact MASTER_RUNTIME_DIR.
        if os.geteuid() != 0:
            log_dir = resolved_root / "df-logs"
            runner_temp = resolved_root / "df-runner-temp"
            runner_temp.mkdir()
            locked_out_dir = resolved_root / "df-locked-out"
            locked_out_dir.mkdir(mode=0o500)
            rt_val = "/wl_nas/devops/runtime/master/job-df-5001-1-0123456789abcdef"
            clean_rec = resolved_root / "df-clean-master.txt"
            spy_clean = resolved_root / "df-spy-clean.sh"
            spy_clean.write_text(f"#!/usr/bin/env bash\nprintf '%s\\n' \"${{MASTER_RUNTIME_DIR:-}}\" > {shlex.quote(str(clean_rec))}\n")
            spy_clean.chmod(0o755)
            df_env = {
                **self.env,
                "INPUT_LOG_DIR": str(log_dir),
                "JOB_NAME": "job-df",
                "GITHUB_RUN_ID": "5001",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_WORKSPACE": str(self.workspace.resolve()),
                "RUNNER_TEMP": str(runner_temp),
                "GITHUB_OUTPUT": str(locked_out_dir / "out.txt"),
            }
            try:
                sub_res = subprocess.run(
                    [self.bash, wrapper_script, "submit", "submit.log", "--", self.bash, "-c",
                     f"echo 'job_status=scheduled' >> \"$GITHUB_OUTPUT\"; echo 'master_runtime_dir={rt_val}' >> \"$GITHUB_OUTPUT\""],
                    env=df_env, text=True, capture_output=True, timeout=15,
                )
                self.assertNotEqual(sub_res.returncode, 0)
                self.assertIn("unable to persist step outputs or private state", sub_res.stdout + sub_res.stderr)
                self.assertEqual((log_dir / "job-df" / ".state" / "master_runtime_dir").read_text(), rt_val)
                self.assertEqual((runner_temp / f".cluster-run-state-{uid}" / "5001-1-job-df" / "master_runtime_dir").read_text(), rt_val)

                clean_res = subprocess.run(
                    [self.bash, wrapper_script, "cleanup", "cleanup.log", "--", str(spy_clean)],
                    env={**df_env, "INPUT_LAUNCH_MODE": "master", "INPUT_NNODES": "2"},
                    text=True, capture_output=True, timeout=15,
                )
                self.assertEqual(clean_res.returncode, 0, clean_res.stdout + clean_res.stderr)
                self.assertEqual(clean_rec.read_text().strip(), rt_val)
            finally:
                locked_out_dir.chmod(0o700)

        # 2. runner_state_dir exists without master_runtime_dir AND master runtime root is unenumerable ->
        #    cleanup still executes child script AND exits non-zero.
        log_dir_2 = resolved_root / "df2-logs"
        log_dir_2.mkdir()
        runner_temp_2 = resolved_root / "df2-runner-temp"
        runner_state_dir_2 = runner_temp_2 / f".cluster-run-state-{uid}" / "5001-1-job-df2"
        runner_state_dir_2.mkdir(parents=True, mode=0o700)
        unreadable_root = resolved_root / "df2-unreadable-master-root"
        unreadable_root.mkdir(mode=0o000)
        missing_root = resolved_root / "df2-missing-master-root"
        try:
            roots = [missing_root] if os.geteuid() == 0 else [missing_root, unreadable_root]
            for label_i, bad_root in enumerate(roots):
                with self.subTest(bad_root=str(bad_root)):
                    ran_marker = resolved_root / f"df2-ran-{label_i}"
                    spy_2 = resolved_root / f"df2-spy-{label_i}.sh"
                    spy_2.write_text(f"#!/usr/bin/env bash\ntouch {shlex.quote(str(ran_marker))}\nexit 0\n")
                    spy_2.chmod(0o755)
                    res2 = subprocess.run(
                        [self.bash, wrapper_script, "cleanup", "cleanup.log", "--", str(spy_2)],
                        env={
                            **self.env,
                            "INPUT_LOG_DIR": str(log_dir_2),
                            "JOB_NAME": "job-df2",
                            "GITHUB_RUN_ID": "5001",
                            "GITHUB_RUN_ATTEMPT": "1",
                            "GITHUB_WORKSPACE": str(self.workspace.resolve()),
                            "RUNNER_TEMP": str(runner_temp_2),
                            "CLUSTER_RUN_MASTER_RUNTIME_ROOT": str(bad_root),
                            "INPUT_LAUNCH_MODE": "master",
                            "INPUT_NNODES": "2",
                        },
                        text=True, capture_output=True, timeout=15,
                    )
                    self.assertTrue(ran_marker.is_file())
                    self.assertNotEqual(res2.returncode, 0)
                    out2 = res2.stdout + res2.stderr
                    self.assertIn("unable to verify master runtime directory cleanup", out2)
                    self.assertNotIn(str(bad_root), out2)
                    self.assertNotIn(str(log_dir_2), out2)
        finally:
            unreadable_root.chmod(0o700)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--fake":
        raise SystemExit(fake_command(sys.argv[2], sys.argv[3:]))
    unittest.main()
