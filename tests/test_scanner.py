from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from project_pulse.scanner import (
    _git_env,
    _git_argv,
    _repository_id,
    discover_repositories,
    inspect_content,
    parse_porcelain,
    run_git_status,
    scan_repository,
    scan_workspace,
)

from tests.helpers import commit_all, git_available, init_bare_repo, init_repo, run_git


@unittest.skipUnless(git_available(), "Git is required for repository integration tests")
class ScannerIntegrationTests(unittest.TestCase):
    def test_unborn_project_is_ranked_as_rescue_with_review_first_action(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "fragile-project")
            (repo / "README.md").write_text("# Fragile project\n", encoding="utf-8")
            (repo / "app.py").write_text("print('work')\n", encoding="utf-8")

            result = scan_repository(repo)

            self.assertEqual(result["git"]["commit_count"], 0)
            self.assertEqual(result["status"]["untracked"], 2)
            self.assertEqual(result["attention_level"], "rescue")
            self.assertGreaterEqual(result["attention_score"], 70)
            self.assertEqual(result["next_action"]["code"], "initial_checkpoint")
            self.assertIn("status --short", result["next_action"]["commands"][0])
            self.assertIn("Review", result["next_action"]["caution"])

    def test_hidden_untracked_work_still_triggers_first_checkpoint_rescue(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "hidden-work")
            hidden = repo / ".private"
            hidden.mkdir()
            (hidden / "work.txt").write_text("important\n", encoding="utf-8")

            result = scan_repository(repo)

            self.assertEqual(result["content"]["file_count"], 0)
            self.assertEqual(result["status"]["untracked"], 1)
            self.assertEqual(result["attention_level"], "rescue")
            self.assertEqual(result["next_action"]["code"], "initial_checkpoint")

    def test_empty_commit_without_remote_is_not_reported_as_steady(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "empty-history")
            run_git(repo, "commit", "--allow-empty", "-m", "empty checkpoint")

            result = scan_repository(repo)

            self.assertGreaterEqual(result["attention_score"], 15)
            self.assertTrue(any(factor["code"] == "no_remote" for factor in result["factors"]))
            self.assertEqual(result["next_action"]["code"], "attach_remote")

    def test_clean_committed_remote_project_is_low_risk_and_detects_signals(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "protected-project")
            (repo / "README.md").write_text("# Protected\n", encoding="utf-8")
            (repo / "LICENSE").write_text("Example license\n", encoding="utf-8")
            (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
            (repo / "tests").mkdir()
            (repo / "tests" / "test_app.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
            workflow = repo / ".github" / "workflows"
            workflow.mkdir(parents=True)
            (workflow / "test.yml").write_text("name: tests\n", encoding="utf-8")
            commit_all(repo)
            bare = init_bare_repo(Path(directory) / "protected-remote.git")
            run_git(repo, "remote", "add", "origin", str(bare))
            run_git(repo, "push", "-u", "origin", "HEAD")

            result = scan_repository(repo)

            self.assertEqual(result["git"]["commit_count"], 1)
            self.assertEqual(result["git"]["remote_count"], 1)
            self.assertIsNotNone(result["git"]["upstream"])
            self.assertEqual(result["status"]["total"], 0)
            self.assertLess(result["attention_score"], 15)
            self.assertEqual(result["attention_level"], "steady")
            self.assertTrue(result["content"]["has_readme"])
            self.assertTrue(result["content"]["has_tests"])
            self.assertTrue(result["content"]["has_ci"])
            self.assertTrue(result["content"]["has_license"])
            self.assertTrue(result["git"]["local_history_verified"])
            self.assertTrue(result["git"]["upstream_delta_verified"])

    def test_configured_but_unpublished_remote_is_not_treated_as_backup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "unpublished-project")
            (repo / "README.md").write_text("# Unpublished\n", encoding="utf-8")
            commit_all(repo)
            secret = "super-secret-token"
            run_git(repo, "remote", "add", "origin", f"https://user:{secret}@example.invalid/repo.git")

            result = scan_repository(repo)

            self.assertIsNone(result["git"]["upstream"])
            self.assertNotIn("remote_url", result["git"])
            self.assertNotIn(secret, str(result))
            self.assertEqual(result["next_action"]["code"], "publish_branch")
            self.assertGreaterEqual(result["attention_score"], 15)

    def test_copyable_push_command_quotes_shell_metacharacters_in_branch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "quoted-branch")
            (repo / "README.md").write_text("# Quoted\n", encoding="utf-8")
            commit_all(repo)
            run_git(repo, "branch", "-m", "main;calc.exe")

            result = scan_repository(repo)

            push_command = result["next_action"]["commands"][-1]
            self.assertIn("origin 'main;calc.exe'", push_command)
            self.assertNotIn("origin main;calc.exe", push_command)

    def test_staged_unstaged_and_untracked_states_are_counted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "working-project")
            (repo / "README.md").write_text("first\n", encoding="utf-8")
            commit_all(repo)
            (repo / "README.md").write_text("changed\n", encoding="utf-8")
            (repo / "staged.txt").write_text("staged\n", encoding="utf-8")
            run_git(repo, "add", "staged.txt")
            (repo / "untracked.txt").write_text("new\n", encoding="utf-8")

            result = scan_repository(repo)

            self.assertEqual(result["status"]["staged"], 1)
            self.assertEqual(result["status"]["unstaged"], 1)
            self.assertEqual(result["status"]["untracked"], 1)
            self.assertEqual(result["status"]["total"], 3)
            self.assertEqual(result["next_action"]["code"], "checkpoint_changes")
            self.assertIn("status --short", result["next_action"]["commands"][0])
            self.assertIsNotNone(result["next_action"]["caution"])

    def test_local_only_commits_are_reviewed_before_push(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "ahead-project")
            (repo / "README.md").write_text("first\n", encoding="utf-8")
            commit_all(repo)
            bare = init_bare_repo(Path(directory) / "ahead-remote.git")
            run_git(repo, "remote", "add", "origin", str(bare))
            run_git(repo, "push", "-u", "origin", "HEAD")
            (repo / "README.md").write_text("second\n", encoding="utf-8")
            commit_all(repo, "second checkpoint")

            result = scan_repository(repo)

            self.assertEqual(result["git"]["ahead"], 1)
            self.assertEqual(result["next_action"]["code"], "push_local_commits")
            self.assertIn("status --short --branch", result["next_action"]["commands"][0])
            self.assertIn("@{upstream}..HEAD", result["next_action"]["commands"][1])
            self.assertIsNotNone(result["next_action"]["caution"])

    def test_local_only_non_current_branch_prevents_protected_status(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = init_repo(root / "branch-project")
            (repo / "README.md").write_text("main\n", encoding="utf-8")
            commit_all(repo)
            bare = init_bare_repo(root / "branch-remote.git")
            run_git(repo, "remote", "add", "origin", str(bare))
            run_git(repo, "push", "-u", "origin", "HEAD")
            main_branch = run_git(repo, "branch", "--show-current").stdout.strip()
            run_git(repo, "checkout", "-b", "local-experiment")
            (repo / "experiment.txt").write_text("local only\n", encoding="utf-8")
            commit_all(repo, "local experiment")
            run_git(repo, "checkout", main_branch)

            result = scan_workspace(root, max_depth=2)
            scanned = next(item for item in result["repositories"] if item["name"] == "branch-project")

            self.assertEqual(scanned["git"]["ahead"], 0)
            self.assertEqual(scanned["git"]["local_only_commits"], 1)
            self.assertEqual(scanned["next_action"]["code"], "review_local_refs")
            self.assertEqual(result["summary"]["protected_projects"], 0)

    def test_unborn_head_still_verifies_local_history_on_other_branches(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "orphan-head")
            (repo / "README.md").write_text("valuable history\n", encoding="utf-8")
            commit_all(repo)
            run_git(repo, "switch", "--orphan", "scratch")

            result = scan_repository(repo)

            self.assertEqual(result["git"]["commit_count"], 0)
            self.assertEqual(result["git"]["repository_commit_count"], 1)
            self.assertEqual(result["git"]["local_only_commits"], 1)
            self.assertTrue(result["git"]["local_history_verified"])
            self.assertNotEqual(result["next_action"]["code"], "maintain")
            self.assertEqual(result["next_action"]["code"], "attach_remote")

    def test_stashed_work_disqualifies_coverage_and_routes_to_review(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = init_repo(root / "stashed-project")
            (repo / "README.md").write_text("checkpoint\n", encoding="utf-8")
            commit_all(repo)
            bare = init_bare_repo(root / "stashed-remote.git")
            run_git(repo, "remote", "add", "origin", str(bare))
            run_git(repo, "push", "-u", "origin", "HEAD")
            (repo / "README.md").write_text("hidden work\n", encoding="utf-8")
            run_git(repo, "stash", "push", "-m", "unfinished work")

            result = scan_workspace(root, max_depth=2)
            scanned = result["repositories"][0]

            self.assertEqual(scanned["git"]["stash_count"], 1)
            self.assertTrue(scanned["git"]["stash_verified"])
            self.assertEqual(scanned["next_action"]["code"], "review_stashes")
            self.assertTrue(any(factor["code"] == "stash" for factor in scanned["factors"]))
            self.assertEqual(result["summary"]["protected_projects"], 0)
            self.assertEqual(result["summary"]["backup_coverage"], 0)
            self.assertNotIn("clean local safety loop", result["headline"])

    def test_corrupt_stash_inventory_fails_closed_for_action_and_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = init_repo(root / "corrupt-stash")
            (repo / "README.md").write_text("checkpoint\n", encoding="utf-8")
            commit_all(repo)
            bare = init_bare_repo(root / "corrupt-stash-remote.git")
            run_git(repo, "remote", "add", "origin", str(bare))
            run_git(repo, "push", "-u", "origin", "HEAD")
            (repo / "README.md").write_text("valuable stashed work\n", encoding="utf-8")
            run_git(repo, "stash", "push", "-m", "valuable")
            (repo / ".git" / "refs" / "stash").write_text("f" * 40 + "\n", encoding="ascii")

            result = scan_workspace(root, max_depth=2)
            scanned = result["repositories"][0]

            self.assertFalse(scanned["git"]["stash_verified"])
            self.assertEqual(scanned["git"]["stash_count"], 0)
            self.assertTrue(
                any(factor["code"] == "stash_unverified" for factor in scanned["factors"])
            )
            self.assertEqual(scanned["next_action"]["code"], "verify_git_integrity")
            self.assertEqual(result["summary"]["protected_projects"], 0)
            self.assertEqual(result["summary"]["backup_coverage"], 0)
            self.assertNotIn("clean local safety loop", result["headline"])

    def test_diverged_branch_requires_reconciliation_before_push(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = init_repo(root / "scan" / "diverged-project")
            (repo / "README.md").write_text("base\n", encoding="utf-8")
            commit_all(repo)
            bare = init_bare_repo(root / "diverged-remote.git")
            run_git(repo, "remote", "add", "origin", str(bare))
            run_git(repo, "push", "-u", "origin", "HEAD")
            peer = root / "peer"
            subprocess.run(
                ["git", "clone", str(bare), str(peer)],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
            )
            run_git(peer, "config", "user.email", "pulse-tests@example.invalid")
            run_git(peer, "config", "user.name", "Project Pulse Tests")
            (repo / "local.txt").write_text("local\n", encoding="utf-8")
            commit_all(repo, "local branch work")
            (peer / "remote.txt").write_text("remote\n", encoding="utf-8")
            commit_all(peer, "remote branch work")
            run_git(peer, "push")
            run_git(repo, "fetch", "origin")

            result = scan_repository(repo)

            self.assertEqual(result["git"]["ahead"], 1)
            self.assertEqual(result["git"]["behind"], 1)
            self.assertTrue(any(factor["code"] == "diverged" for factor in result["factors"]))
            self.assertEqual(result["next_action"]["code"], "reconcile_divergence")
            self.assertFalse(any(command.rstrip().endswith(" push") for command in result["next_action"]["commands"]))

    def test_inherited_git_environment_cannot_redirect_or_write_during_scan(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "environment-safe")
            (repo / "README.md").write_text("safe\n", encoding="utf-8")
            commit_all(repo)
            trace = repo / "git-trace.log"
            trace2 = repo / "git-trace2.json"
            poisoned_git_dir = repo / "redirected.git"

            with patch.dict(
                os.environ,
                {
                    "GIT_TRACE": str(trace),
                    "GIT_TRACE2_EVENT": str(trace2),
                    "GIT_DIR": str(poisoned_git_dir),
                    "GIT_WORK_TREE": str(repo / "wrong-worktree"),
                    "GIT_INDEX_FILE": str(repo / "wrong-index"),
                },
            ):
                result = scan_repository(repo)

            self.assertEqual(result["git"]["commit_count"], 1)
            self.assertFalse(trace.exists())
            self.assertFalse(trace2.exists())
            self.assertFalse(poisoned_git_dir.exists())
            self.assertFalse((repo / "wrong-index").exists())

    def test_scan_leaves_worktree_and_git_metadata_bytes_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "read-only-proof")
            readme = repo / "README.md"
            readme.write_text("checkpoint\n", encoding="utf-8")
            commit_all(repo)
            readme.write_text("unfinished edit\n", encoding="utf-8")
            (repo / "untracked.txt").write_text("local work\n", encoding="utf-8")

            def snapshot() -> dict[str, bytes]:
                return {
                    path.relative_to(repo).as_posix(): path.read_bytes()
                    for path in repo.rglob("*")
                    if path.is_file() and not path.is_symlink()
                }

            before = snapshot()
            result = scan_repository(repo)
            after = snapshot()

            self.assertEqual(before, after)
            self.assertEqual(result["status"]["total"], 2)

    def test_workspace_headline_does_not_call_unbacked_history_clean(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = init_repo(root / "local-only")
            (repo / "README.md").write_text("local\n", encoding="utf-8")
            commit_all(repo)

            result = scan_workspace(root, max_depth=1)

            self.assertEqual(result["summary"]["backup_coverage"], 0)
            self.assertEqual(result["summary"]["watch_projects"], 1)
            self.assertNotIn("clean local safety loop", result["headline"])
            self.assertIn("review", result["headline"])

    def test_detached_head_is_named_and_anchored_before_backup_actions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "detached-project")
            (repo / "README.md").write_text("detached\n", encoding="utf-8")
            commit_all(repo)
            run_git(repo, "checkout", "--detach")

            result = scan_repository(repo)

            self.assertTrue(result["git"]["detached"])
            self.assertEqual(result["git"]["branch"], "detached HEAD")
            self.assertEqual(result["next_action"]["code"], "anchor_detached_head")
            self.assertIn("status --short --branch", result["next_action"]["commands"][0])

    def test_status_output_is_bounded_before_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = init_repo(Path(directory) / "large-status")
            for index in range(30):
                (repo / f"untracked-{index:02}.txt").write_text("data\n", encoding="utf-8")

            result, truncated = run_git_status(repo, byte_limit=80)

            self.assertTrue(truncated)
            self.assertLessEqual(len(result.stdout), 80)

    def test_broken_local_ref_fails_closed_in_score_and_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = init_repo(root / "broken-history")
            (repo / "README.md").write_text("safe main\n", encoding="utf-8")
            commit_all(repo)
            bare = init_bare_repo(root / "broken-history-remote.git")
            run_git(repo, "remote", "add", "origin", str(bare))
            run_git(repo, "push", "-u", "origin", "HEAD")
            refs = repo / ".git" / "refs" / "heads"
            (refs / "broken").write_text("f" * 40 + "\n", encoding="ascii")

            result = scan_workspace(root, max_depth=2)
            scanned = result["repositories"][0]

            self.assertFalse(scanned["git"]["local_history_verified"])
            self.assertTrue(any(factor["code"] == "history_unverified" for factor in scanned["factors"]))
            self.assertEqual(scanned["next_action"]["code"], "verify_git_integrity")
            self.assertEqual(result["summary"]["protected_projects"], 0)
            self.assertEqual(result["summary"]["backup_coverage"], 0)

    def test_unreadable_repository_counts_against_coverage_and_clean_headline(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            protected = init_repo(root / "a-protected")
            (protected / "README.md").write_text("protected\n", encoding="utf-8")
            commit_all(protected)
            bare = init_bare_repo(root / "a-protected-remote.git")
            run_git(protected, "remote", "add", "origin", str(bare))
            run_git(protected, "push", "-u", "origin", "HEAD")
            (root / "z-invalid" / ".git").mkdir(parents=True)

            result = scan_workspace(root, max_depth=2)

            self.assertEqual(result["summary"]["total_projects"], 2)
            self.assertEqual(result["summary"]["analyzed_projects"], 1)
            self.assertEqual(result["summary"]["failed_projects"], 1)
            self.assertEqual(result["summary"]["protected_projects"], 1)
            self.assertEqual(result["summary"]["backup_coverage"], 50)
            self.assertEqual(len(result["errors"]), 1)
            self.assertIn("could not be verified", result["headline"])

    def test_repository_cap_is_reported_partial_and_never_full_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            protected = init_repo(root / "a-protected")
            (protected / "README.md").write_text("protected\n", encoding="utf-8")
            commit_all(protected)
            bare = init_bare_repo(root / "a-protected-remote.git")
            run_git(protected, "remote", "add", "origin", str(bare))
            run_git(protected, "push", "-u", "origin", "HEAD")
            fragile = init_repo(root / "z-fragile")
            (fragile / "work.txt").write_text("not scanned\n", encoding="utf-8")

            result = scan_workspace(root, max_depth=2, max_repos=1)

            self.assertTrue(result["discovery_truncated"])
            self.assertTrue(result["total_projects_is_lower_bound"])
            self.assertEqual(result["summary"]["analyzed_projects"], 1)
            self.assertEqual(result["summary"]["unscanned_projects"], 1)
            self.assertEqual(result["summary"]["backup_coverage"], 0)
            self.assertIn("partial", result["headline"])

    def test_workspace_summary_counts_only_fully_protected_projects(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            protected = init_repo(root / "protected")
            (protected / "README.md").write_text("# Protected\n", encoding="utf-8")
            commit_all(protected)
            bare = init_bare_repo(root / "protected-remote.git")
            run_git(protected, "remote", "add", "origin", str(bare))
            run_git(protected, "push", "-u", "origin", "HEAD")
            fragile = init_repo(root / "fragile")
            (fragile / "notes.md").write_text("unfinished\n", encoding="utf-8")

            result = scan_workspace(root, max_depth=2)

            self.assertEqual(result["summary"]["total_projects"], 2)
            self.assertEqual(result["summary"]["protected_projects"], 1)
            self.assertEqual(result["summary"]["backup_coverage"], 50)
            self.assertEqual(result["repositories"][0]["name"], "fragile")
            self.assertEqual(result["headline"], "1 project needs a first recovery checkpoint.")

    def test_discovery_error_marks_scan_partial_and_fails_coverage_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            protected = init_repo(root / "protected")
            (protected / "README.md").write_text("protected\n", encoding="utf-8")
            commit_all(protected)
            bare = init_bare_repo(root / "protected-remote.git")
            run_git(protected, "remote", "add", "origin", str(bare))
            run_git(protected, "push", "-u", "origin", "HEAD")
            blocked = root / "blocked"
            blocked.mkdir()
            original_iterdir = Path.iterdir

            def guarded_iterdir(path: Path):
                if path == blocked:
                    raise PermissionError("blocked by scanner test")
                return original_iterdir(path)

            with patch.object(Path, "iterdir", new=guarded_iterdir):
                result = scan_workspace(root, max_depth=2)

            self.assertTrue(result["discovery_incomplete"])
            self.assertTrue(result["total_projects_is_lower_bound"])
            self.assertEqual(result["summary"]["discovery_warnings"], 1)
            self.assertEqual(len(result["discovery_warnings"]), 1)
            self.assertEqual(result["summary"]["protected_projects"], 1)
            self.assertEqual(result["summary"]["backup_coverage"], 0)
            self.assertIn("partial", result["headline"])

    def test_unverified_remote_evidence_is_counted_separately(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = init_repo(root / "remote-unknown")
            (repo / "README.md").write_text("unknown remote state\n", encoding="utf-8")

            with patch(
                "project_pulse.scanner._parse_remote",
                return_value={
                    "count": 0,
                    "preferred": None,
                    "names": [],
                    "configured_names": [],
                    "verified": False,
                },
            ):
                result = scan_workspace(root, max_depth=1)

            self.assertEqual(result["summary"]["remote_projects"], 0)
            self.assertEqual(
                result["summary"]["remote_evidence_unverified_projects"], 1
            )
            self.assertTrue(
                any(
                    factor["code"] == "remote_unverified"
                    for factor in result["repositories"][0]["factors"]
                )
            )

    def test_relative_paths_disambiguate_same_named_repositories_deterministically(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            init_repo(root / "team-b" / "app")
            init_repo(root / "team-a" / "app")

            first = scan_workspace(root, max_depth=2, workers=2)
            second = scan_workspace(root, max_depth=2, workers=2)

            expected = ["team-a/app", "team-b/app"]
            self.assertEqual([item["relative_path"] for item in first["repositories"]], expected)
            self.assertEqual([item["relative_path"] for item in second["repositories"]], expected)


class ScannerUnitTests(unittest.TestCase):
    def test_parse_porcelain_handles_rename_source_record_and_conflict(self) -> None:
        raw = b" M changed.txt\0?? new.txt\0R  renamed.txt\0old.txt\0UU conflict.txt\0"

        result = parse_porcelain(raw)

        self.assertEqual(result.total, 4)
        self.assertEqual(result.unstaged, 1)
        self.assertEqual(result.untracked, 1)
        self.assertEqual(result.staged, 1)
        self.assertEqual(result.conflicted, 1)
        self.assertEqual([item["path"] for item in result.paths], ["changed.txt", "new.txt", "renamed.txt", "conflict.txt"])

    def test_discovery_stops_at_repo_boundaries_and_skips_dependencies(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "alpha" / ".git").mkdir(parents=True)
            (root / "nested" / "beta" / ".git").mkdir(parents=True)
            (root / "node_modules" / "hidden" / ".git").mkdir(parents=True)
            (root / "alpha" / "embedded" / ".git").mkdir(parents=True)

            result = discover_repositories(root, max_depth=3)

            names = {path.name for path in result}
            self.assertEqual(names, {"alpha", "beta"})

    def test_discovery_does_not_descend_when_scan_root_is_a_repository(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".git").mkdir()
            (root / "nested" / ".git").mkdir(parents=True)

            result = discover_repositories(root, max_depth=8)

            self.assertEqual(result, [root.resolve()])

    def test_inaccessible_git_marker_marks_discovery_partial(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidate = root / "blocked"
            candidate.mkdir()
            marker = candidate / ".git"
            original_is_dir = Path.is_dir

            def guarded_is_dir(path: Path) -> bool:
                if path == marker:
                    raise PermissionError("marker denied by scanner test")
                return original_is_dir(path)

            with patch.object(Path, "is_dir", new=guarded_is_dir):
                result = scan_workspace(root, max_depth=2)

            self.assertTrue(result["discovery_incomplete"])
            self.assertTrue(result["total_projects_is_lower_bound"])
            self.assertEqual(result["summary"]["discovery_warnings"], 1)
            self.assertEqual(result["summary"]["backup_coverage"], 0)
            self.assertEqual(result["discovery_warnings"][0]["path"], str(marker))
            self.assertIn("Git marker could not be inspected", result["discovery_warnings"][0]["message"])

    def test_content_inventory_stops_at_nested_repository_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory) / "parent"
            repo.mkdir()
            (repo / ".git").mkdir()
            (repo / "README.md").write_text("parent\n", encoding="utf-8")
            nested = repo / "nested"
            (nested / ".git").mkdir(parents=True)
            (nested / "child.py").write_text("print('child')\n", encoding="utf-8")

            result = inspect_content(repo)

            self.assertEqual(result.file_count, 1)
            self.assertTrue(result.has_readme)
            self.assertFalse(any(language["name"] == "Python" for language in result.languages))

    def test_inaccessible_nested_git_marker_prunes_inventory_and_warns(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory) / "parent"
            repo.mkdir()
            (repo / ".git").mkdir()
            (repo / "README.md").write_text("parent\n", encoding="utf-8")
            nested = repo / "nested"
            nested.mkdir()
            (nested / "secret.py").write_text("print('hidden')\n", encoding="utf-8")
            marker = nested / ".git"
            original_is_dir = Path.is_dir

            def guarded_is_dir(path: Path) -> bool:
                if path == marker:
                    raise PermissionError("nested marker denied by scanner test")
                return original_is_dir(path)

            with patch.object(Path, "is_dir", new=guarded_is_dir):
                result = inspect_content(repo)

            self.assertTrue(result.evidence_incomplete)
            self.assertEqual(result.file_count, 1)
            self.assertTrue(result.has_readme)
            self.assertFalse(any(item["name"] == "Python" for item in result.languages))
            self.assertTrue(
                any("Git marker could not be inspected" in warning for warning in result.warnings)
            )

    def test_parse_porcelain_respects_path_evidence_limit(self) -> None:
        raw = b"?? a\0?? b\0?? c\0"

        result = parse_porcelain(raw, path_limit=2)

        self.assertEqual(result.total, 3)
        self.assertEqual(len(result.paths), 2)
        self.assertTrue(result.truncated)

    def test_git_invocation_disables_repo_configured_execution_paths(self) -> None:
        argv = _git_argv(Path("C:/workspace/repo"), ["status", "--short"])

        self.assertIn("core.fsmonitor=false", argv)
        self.assertIn(f"core.hooksPath={os.devnull}", argv)
        self.assertIn("maintenance.auto=false", argv)
        self.assertIn("gc.auto=0", argv)

    def test_git_environment_uses_only_explicit_safe_git_variables(self) -> None:
        poisoned = {
            "GIT_TRACE": "trace.log",
            "GIT_TRACE2_EVENT": "trace2.json",
            "GIT_DIR": "redirected.git",
            "GIT_WORK_TREE": "wrong-tree",
            "GIT_INDEX_FILE": "wrong-index",
            "GIT_OBJECT_DIRECTORY": "wrong-objects",
            "GIT_CONFIG_COUNT": "1",
        }
        with patch.dict(os.environ, poisoned):
            env = _git_env()

        self.assertFalse(any(key in env for key in poisoned))
        self.assertEqual(env["GIT_OPTIONAL_LOCKS"], "0")
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "0")

    def test_scan_metadata_reports_effective_safety_caps(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = scan_workspace(Path(directory), max_depth=99, max_repos=999)

            self.assertEqual(result["max_depth"], 8)
            self.assertEqual(result["max_repos"], 500)
            self.assertEqual(result["summary"]["backup_coverage"], 0)

    def test_repository_ids_preserve_case_on_case_sensitive_platforms(self) -> None:
        with patch("project_pulse.scanner.os.path.normcase", side_effect=lambda value: value):
            upper = _repository_id(Path("/work/Foo"))
            lower = _repository_id(Path("/work/foo"))

        self.assertNotEqual(upper, lower)


if __name__ == "__main__":
    unittest.main()
