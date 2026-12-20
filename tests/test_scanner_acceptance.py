from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from project_pulse.scanner import (
    _git_argv,
    _git_env,
    discover_repositories,
    run_git as inspect_git,
    scan_repository,
    scan_workspace,
)
from tests.helpers import commit_all, git_available, init_repo, run_git


@unittest.skipUnless(git_available(), "Git is required for scanner acceptance tests")
class ScannerSafetyAcceptanceTests(unittest.TestCase):
    def test_linked_worktree_git_file_is_discovered_and_scanned(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = init_repo(root / "primary")
            (primary / "README.md").write_text("checkpoint\n", encoding="utf-8")
            commit_all(primary)
            linked = root / "linked"
            result = run_git(primary, "worktree", "add", "-b", "linked-branch", str(linked))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((linked / ".git").is_file())

            discovered = discover_repositories(root, max_depth=1, max_repos=10)
            scanned = scan_repository(linked)

            self.assertEqual({path.name for path in discovered}, {"primary", "linked"})
            self.assertEqual(scanned["git"]["branch"], "linked-branch")
            self.assertEqual(scanned["git"]["commit_count"], 1)
            self.assertTrue(scanned["git"]["operation_verified"])

    def test_execution_boundary_rejects_mutating_and_network_git_forms(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "allowlist")
            for args in (
                ["fetch"],
                ["add", "-A"],
                ["remote", "update"],
                ["stash", "push"],
                ["symbolic-ref", "HEAD", "refs/heads/changed"],
                ["log", "--output=sentinel", "-1"],
                ["rev-list", "--objects", "--all"],
                ["rev-parse", "--path-format=absolute", "--git-dir"],
            ):
                with self.subTest(args=args):
                    with self.assertRaises(ValueError):
                        inspect_git(repo, args)
                    with self.assertRaises(ValueError):
                        _git_argv(repo, args)
            self.assertEqual(_git_env()["GIT_NO_LAZY_FETCH"], "1")

    def test_status_neutralizes_repository_configured_clean_filter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = init_repo(root / "filter-safe")
            marker = root / "filter-ran.txt"
            command = f"tee {shlex.quote(marker.as_posix())}"
            (repo / ".gitattributes").write_text("*.probe filter=probe\n", encoding="utf-8")
            tracked = repo / "tracked.probe"
            tracked.write_text("base\n", encoding="utf-8")
            commit_all(repo)
            run_git(repo, "config", "filter.probe.clean", command)
            run_git(repo, "config", "filter.probe.required", "true")
            marker.unlink(missing_ok=True)
            time.sleep(1.1)
            tracked.write_text("evil\n", encoding="utf-8")

            result = scan_repository(repo)

            self.assertFalse(marker.exists())
            self.assertEqual(result["status"]["unstaged"], 1)

    def test_parent_status_does_not_execute_dirty_submodule_filter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = init_repo(root / "source")
            (source / ".gitattributes").write_text(
                "*.probe filter=probe\n", encoding="utf-8"
            )
            tracked = source / "tracked.probe"
            tracked.write_text("base\n", encoding="utf-8")
            commit_all(source, "submodule source")

            parent = init_repo(root / "parent")
            (parent / "README.md").write_text("parent\n", encoding="utf-8")
            commit_all(parent, "parent")
            added = subprocess.run(
                [
                    "git",
                    "-c",
                    "protocol.file.allow=always",
                    "-C",
                    str(parent),
                    "submodule",
                    "add",
                    str(source),
                    "sub",
                ],
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                shell=False,
            )
            self.assertEqual(added.returncode, 0, added.stderr)
            commit_all(parent, "add submodule")

            submodule = parent / "sub"
            marker = parent / "SCANNER_WROTE.txt"
            run_git(
                submodule,
                "config",
                "filter.probe.clean",
                f"tee {shlex.quote(marker.as_posix())}",
            )
            run_git(submodule, "config", "filter.probe.required", "true")
            time.sleep(1.1)
            (submodule / "tracked.probe").write_text("evil\n", encoding="utf-8")
            marker.unlink(missing_ok=True)

            result = scan_repository(parent)

            self.assertFalse(marker.exists())
            self.assertEqual(result["status"]["total"], 0)

    def test_remote_evidence_preserves_names_but_never_url_values(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "remote-evidence")
            secret = "credential-must-not-leak"
            run_git(
                repo,
                "remote",
                "add",
                "origin",
                f"https://user:{secret}@example.invalid/repository.git",
            )
            run_git(repo, "remote", "add", "backup", "file:///tmp/backup.git")
            run_git(repo, "config", "remote.blank.url", "")

            result = scan_repository(repo)
            git = result["git"]

            self.assertTrue(git["remote_evidence_verified"])
            self.assertEqual(git["remote_count"], 2)
            self.assertEqual(set(git["configured_remote_names"]), {"origin", "backup"})
            self.assertEqual(set(git["remote_names"]), {"origin", "backup", "blank"})
            self.assertNotIn(secret, str(result))
            self.assertNotIn("example.invalid", str(result))

    def test_active_operation_routes_to_review_only_plan(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "mid-merge")
            (repo / "README.md").write_text("checkpoint\n", encoding="utf-8")
            commit_all(repo)
            head = run_git(repo, "rev-parse", "HEAD").stdout.strip()
            (repo / ".git" / "MERGE_HEAD").write_text(head + "\n", encoding="ascii")

            result = scan_repository(repo)

            self.assertEqual(result["git"]["operation"], "merge")
            self.assertTrue(result["git"]["operation_verified"])
            self.assertEqual(result["next_action"]["code"], "review_git_operation")
            commands = "\n".join(result["next_action"]["commands"])
            self.assertNotIn(" add ", commands)
            self.assertNotIn(" commit ", commands)
            self.assertNotIn(" push", commands)

    def test_zero_commit_contract_and_optional_remote_plan(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = init_repo(root / "first-checkpoint")
            (repo / "work.txt").write_text("valuable\n", encoding="utf-8")

            workspace = scan_workspace(root, max_depth=1)
            result = workspace["repositories"][0]

            self.assertEqual(workspace["summary"]["zero_commit_projects"], 1)
            self.assertEqual(workspace["summary"]["unborn_projects"], 1)
            optional = result["next_action"]["optional_steps"]
            self.assertEqual(len(optional), 1)
            self.assertEqual(optional[0]["code"], "attach_remote")
            self.assertIn("'<YOUR_REMOTE_URL>'", optional[0]["commands"][0])

    def test_dirty_plan_reviews_cached_diff_and_offers_remote_step(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "dirty")
            tracked = repo / "tracked.txt"
            tracked.write_text("first\n", encoding="utf-8")
            commit_all(repo)
            tracked.write_text("changed\n", encoding="utf-8")
            run_git(repo, "add", "tracked.txt")

            result = scan_repository(repo)

            self.assertEqual(result["next_action"]["code"], "checkpoint_changes")
            self.assertTrue(
                any("diff --cached --stat" in command for command in result["next_action"]["commands"])
            )
            self.assertEqual(result["next_action"]["optional_steps"][0]["code"], "attach_remote")

    def test_publish_plan_terminates_options_before_unusual_remote_name(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "option-remote")
            (repo / "README.md").write_text("checkpoint\n", encoding="utf-8")
            commit_all(repo)
            run_git(repo, "config", "remote.-backup.url", "file:///tmp/backup.git")

            result = scan_repository(repo)

            self.assertEqual(result["next_action"]["code"], "publish_branch")
            self.assertIn("push -u -- '-backup'", result["next_action"]["commands"][-1])

    def test_payload_tier_retains_eight_points_at_twenty_five_megabytes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "payload")
            (repo / ".gitignore").write_text("ignored.bin\n", encoding="utf-8")
            with (repo / "visible.bin").open("wb") as handle:
                handle.seek(25_000_000 - 1)
                handle.write(b"x")
            with (repo / "ignored.bin").open("wb") as handle:
                handle.seek(100_000_000 - 1)
                handle.write(b"x")

            result = scan_repository(repo)
            factor = next(item for item in result["factors"] if item["code"] == "large_untracked")

            self.assertEqual(factor["weight"], 8)
            self.assertGreaterEqual(result["untracked_bytes"], 25_000_000)
            self.assertLess(result["untracked_bytes"], 26_000_000)

    def test_general_git_output_limit_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "bounded")
            (repo / "README.md").write_text("content\n", encoding="utf-8")
            commit_all(repo)

            with self.assertRaises(RuntimeError):
                inspect_git(
                    repo,
                    ["log", "-1", "--format=%ct%x00%s", "HEAD", "--branches", "--tags"],
                    byte_limit=1,
                )

    @unittest.skipUnless(os.name == "nt", "PowerShell quoting is Windows-specific")
    def test_generated_read_only_command_executes_in_powershell_with_metacharacter_path(self) -> None:
        shell = shutil.which("pwsh") or shutil.which("powershell")
        if not shell:
            self.skipTest("PowerShell is not available")
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "quote ' & [] $ space")
            (repo / "work.txt").write_text("valuable\n", encoding="utf-8")
            result = scan_repository(repo)
            command = result["next_action"]["commands"][0]

            completed = subprocess.run(
                [shell, "-NoProfile", "-Command", command],
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn("?? work.txt", completed.stdout)

    @unittest.skipUnless(os.name == "posix", "Raw non-UTF filename bytes are POSIX-specific")
    def test_non_utf_filename_keeps_payload_size_and_safe_display(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "non-utf")
            raw_path = os.fsencode(repo) + b"/asset-\xff.bin"
            descriptor = os.open(raw_path, os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                os.write(descriptor, b"abc")
            finally:
                os.close(descriptor)

            result = scan_repository(repo)
            display_path = result["status"]["paths"][0]["path"]

            self.assertEqual(result["untracked_bytes"], 3)
            self.assertIn(r"\udcff", display_path)
            json.dumps(result, ensure_ascii=False).encode("utf-8")


if __name__ == "__main__":
    unittest.main()
