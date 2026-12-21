#!/usr/bin/env python3
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "archive-logs.sh"


class ArchiveLogsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="archive-logs-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.logs = self.root / "logs"
        self.logs.mkdir()
        self.store = self.root / "store"
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.logs / "_setup").mkdir()
        (self.logs / "job-a").mkdir()
        (self.logs / "job-a" / "monitor.log").write_text("worker-output\n")
        (self.logs / "job-a" / "pod-status.json").write_text('{"items":[]}\n')
        (self.logs / "_setup" / "setup-1.log").write_text("setup\n")
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "GITHUB_RUN_ID": "100",
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_WORKSPACE": str(self.workspace),
            "INPUT_LOG_DIR": str(self.logs),
            "INPUT_SUBPATH": "sglang/logs",
            "PPU_CI_PRIVATE_RESULTS_ROOT": str(self.store),
            "RUNNER_NAME": "test-runner-1",
            "GITHUB_OUTPUT": str(self.root / "outputs"),
        }

    def run_action(self, **env):
        return subprocess.run(["bash", str(SCRIPT)], env=dict(self.env, **env),
                              text=True, capture_output=True, timeout=60)

    def dest(self):
        return self.store / "sglang" / "logs" / "100-2" / "test-runner-1"

    def test_archives_tree_with_private_modes(self):
        result = self.run_action()
        self.assertEqual(result.returncode, 0, result.stderr)
        monitor = self.dest() / "job-a" / "monitor.log"
        self.assertEqual(monitor.read_text(), "worker-output\n")
        self.assertTrue((self.dest() / "_setup" / "setup-1.log").is_file())
        self.assertTrue((self.dest() / "job-a" / "pod-status.json").is_file())
        self.assertEqual(self.dest().stat().st_mode & 0o777, 0o700)
        self.assertEqual(monitor.stat().st_mode & 0o777, 0o600)
        echoed = [line for line in result.stdout.splitlines() if not line.startswith("::add-mask::")]
        self.assertFalse(any(str(self.store) in line for line in echoed), result.stdout)

    def test_unset_root_is_a_noop(self):
        result = self.run_action(PPU_CI_PRIVATE_RESULTS_ROOT="")
        self.assertEqual(result.returncode, 0)
        self.assertFalse(self.store.exists())
        self.assertIn("::warning::", result.stdout)

    def test_missing_log_dir_is_a_noop(self):
        result = self.run_action(INPUT_LOG_DIR=str(self.root / "absent"))
        self.assertEqual(result.returncode, 0)
        self.assertFalse(self.store.exists())

    def test_relative_root_is_rejected(self):
        result = self.run_action(PPU_CI_PRIVATE_RESULTS_ROOT="relative/store")
        self.assertEqual(result.returncode, 0)
        self.assertFalse((self.root / "relative").exists())

    def test_traversal_subpath_is_rejected(self):
        for subpath in ("../escape", "a/../../escape", "/absolute"):
            with self.subTest(subpath=subpath):
                result = self.run_action(INPUT_SUBPATH=subpath)
                self.assertEqual(result.returncode, 0)
                self.assertFalse(self.store.exists())
                self.assertIn("::warning::", result.stdout)

    def test_log_dir_inside_workspace_is_rejected(self):
        inside = self.workspace / "logs"
        inside.mkdir()
        result = self.run_action(INPUT_LOG_DIR=str(inside))
        self.assertEqual(result.returncode, 0)
        self.assertFalse(self.store.exists())

    def test_symlinked_component_is_rejected(self):
        outside = self.root / "outside"
        outside.mkdir()
        linked = self.root / "linked"
        linked.symlink_to(outside, target_is_directory=True)
        result = self.run_action(INPUT_LOG_DIR=str(linked))
        self.assertEqual(result.returncode, 0)
        self.assertFalse(self.store.exists())

    def test_destination_collision_with_file_only_warns(self):
        self.store.mkdir(parents=True)
        (self.store / "sglang" / "logs" / "100-2").mkdir(parents=True)
        (self.store / "sglang" / "logs" / "100-2" / "test-runner-1").write_text("not a directory")
        result = self.run_action()
        self.assertEqual(result.returncode, 0)
        self.assertIn("::warning::archive-logs: destination has a symlinked or non-directory component",
                      result.stdout)

    def test_existing_archive_is_topped_up_not_duplicated(self):
        self.assertEqual(self.run_action().returncode, 0)
        (self.logs / "job-a" / "cleanup.log").write_text("cleanup\n")
        self.assertEqual(self.run_action().returncode, 0)
        self.assertEqual((self.dest() / "job-a" / "cleanup.log").read_text(), "cleanup\n")
        self.assertEqual(len(list(self.dest().rglob("monitor.log"))), 1)

    def test_root_and_dot_segments_are_rejected(self):
        for log_dir in ("/", str(self.logs) + "/../logs"):
            with self.subTest(log_dir=log_dir):
                result = self.run_action(INPUT_LOG_DIR=log_dir)
                self.assertEqual(result.returncode, 0)
                self.assertFalse(self.store.exists())

    def test_symlinks_inside_logs_are_not_archived(self):
        outside = self.root / "secret.txt"
        outside.write_text("secret")
        (self.logs / "job-a" / "linked.txt").symlink_to(outside)
        result = self.run_action()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.dest() / "job-a" / "linked.txt").exists())
        self.assertFalse((self.dest() / "job-a" / "linked.txt").is_symlink())

    def test_destination_is_reported_as_an_output(self):
        result = self.run_action()
        self.assertEqual(result.returncode, 0, result.stderr)
        outputs = (self.root / "outputs").read_text()
        reported = next(line.split("=", 1)[1] for line in outputs.splitlines() if line.startswith("destination="))
        self.assertEqual(os.path.realpath(reported), os.path.realpath(self.dest()))

    def test_distinct_runners_do_not_overwrite_each_other(self):
        self.assertEqual(self.run_action().returncode, 0)
        (self.logs / "_setup" / "setup-1.log").write_text("other-runner\n")
        self.assertEqual(self.run_action(RUNNER_NAME="test-runner-2").returncode, 0)
        other = self.store / "sglang" / "logs" / "100-2" / "test-runner-2" / "_setup" / "setup-1.log"
        self.assertEqual(other.read_text(), "other-runner\n")
        self.assertEqual((self.dest() / "_setup" / "setup-1.log").read_text(), "setup\n")

    def test_log_dir_ancestor_of_workspace_is_rejected(self):
        result = self.run_action(INPUT_LOG_DIR=str(self.root))
        self.assertEqual(result.returncode, 0)
        self.assertFalse(self.store.exists())
        self.assertIn("must not contain each other", result.stdout)

    def test_destination_overlapping_log_dir_is_rejected(self):
        result = self.run_action(PPU_CI_PRIVATE_RESULTS_ROOT=str(self.logs))
        self.assertEqual(result.returncode, 0)
        self.assertIn("must not overlap", result.stdout)

    def test_bare_root_emits_no_mask(self):
        result = self.run_action(PPU_CI_PRIVATE_RESULTS_ROOT="/")
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("::add-mask::", result.stdout)

    def test_existing_destination_symlink_is_removed_on_topup(self):
        self.assertEqual(self.run_action().returncode, 0)
        outside = self.root / "outside.txt"
        outside.write_text("outside")
        link = self.dest() / "job-a" / "stale-link"
        link.symlink_to(outside)
        self.assertEqual(self.run_action().returncode, 0)
        self.assertFalse(link.is_symlink())
        self.assertFalse(link.exists())

    def test_partial_copy_failure_still_hardens_and_cleans(self):
        self.assertEqual(self.run_action().returncode, 0)
        (self.logs / "job-a" / "cleanup.log").write_text("cleanup\n")
        (self.dest() / "job-a" / "cleanup.log").mkdir()
        outside = self.root / "outside.txt"
        outside.write_text("outside")
        link = self.dest() / "job-a" / "stale-link"
        link.symlink_to(outside)
        result = self.run_action()
        self.assertEqual(result.returncode, 0)
        self.assertIn("archival failed", result.stdout)
        self.assertFalse(link.is_symlink())
        monitor = self.dest() / "job-a" / "monitor.log"
        self.assertEqual(monitor.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
