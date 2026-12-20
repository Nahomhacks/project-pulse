from __future__ import annotations

import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from project_pulse import __version__
from project_pulse.cli import main
from project_pulse.scanner import GitUnavailableError


def scan_fixture(
    *,
    analyzed: int = 1,
    failed: int = 0,
    discovery_truncated: bool = False,
    unscanned: int = 0,
) -> dict:
    errors = [
        {"path": f"C:/broken-{index}", "message": "Git inspection failed"}
        for index in range(failed)
    ]
    return {
        "version": 1,
        "root": "C:/Work",
        "scanned_at": "2026-08-30T12:00:00Z",
        "headline": "Synthetic CLI scan",
        "discovery_truncated": discovery_truncated,
        "total_projects_is_lower_bound": discovery_truncated,
        "summary": {
            "total_projects": analyzed + failed + unscanned,
            "analyzed_projects": analyzed,
            "failed_projects": failed,
            "unscanned_projects": unscanned,
        },
        "repositories": [{"name": f"repo-{index}"} for index in range(analyzed)],
        "errors": errors,
    }


class CliTests(unittest.TestCase):
    def run_scan(self, scan: dict, *arguments: str) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch("project_pulse.cli.scan_workspace", return_value=scan),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            exit_code = main(["scan", "--format", "json", *arguments])
        return exit_code, stdout.getvalue(), stderr.getvalue()

    def test_complete_scan_exits_zero(self) -> None:
        exit_code, output, error = self.run_scan(scan_fixture())

        self.assertEqual(exit_code, 0)
        self.assertEqual(json.loads(output)["headline"], "Synthetic CLI scan")
        self.assertEqual(error, "")

    def test_partial_scan_is_zero_by_default_and_one_in_strict_mode(self) -> None:
        scan = scan_fixture(analyzed=1, failed=1)

        normal_code, _, normal_error = self.run_scan(scan)
        strict_code, _, strict_error = self.run_scan(scan, "--strict")

        self.assertEqual(normal_code, 0)
        self.assertEqual(normal_error, "")
        self.assertEqual(strict_code, 1)
        self.assertIn("result is partial", strict_error)

    def test_discovery_incomplete_scan_exits_one_in_strict_mode(self) -> None:
        scan = scan_fixture(analyzed=1, discovery_truncated=True, unscanned=1)

        exit_code, _, error = self.run_scan(scan, "--strict")

        self.assertEqual(exit_code, 1)
        self.assertIn("result is partial", error)

    def test_zero_analyzed_with_failures_exits_two_even_without_strict(self) -> None:
        exit_code, output, error = self.run_scan(scan_fixture(analyzed=0, failed=2))

        self.assertEqual(exit_code, 2)
        self.assertEqual(json.loads(output)["summary"]["failed_projects"], 2)
        self.assertIn("no discovered repository could be analyzed", error)

    def test_git_unavailable_exits_two(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch(
                "project_pulse.cli.scan_workspace",
                side_effect=GitUnavailableError("Git is unavailable"),
            ),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            exit_code = main(["scan", "--format", "json"])

        self.assertEqual(exit_code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("Git is unavailable", stderr.getvalue())

    def test_json_output_file_is_written_before_successful_exit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output_path = Path(directory) / "pulse.json"
            exit_code, output, error = self.run_scan(
                scan_fixture(), "--output", str(output_path)
            )

            self.assertEqual(exit_code, 0)
            self.assertEqual(error, "")
            self.assertIn("Wrote json report", output)
            self.assertEqual(json.loads(output_path.read_text(encoding="utf-8"))["version"], 1)

    def test_package_version_matches_project_metadata(self) -> None:
        pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
        text = pyproject.read_text(encoding="utf-8")
        project = re.search(r"(?ms)^\[project\]\s*(.*?)(?=^\[|\Z)", text)
        self.assertIsNotNone(project)
        version = re.search(r'(?m)^version\s*=\s*"([^"]+)"\s*$', project.group(1))
        self.assertIsNotNone(version)
        self.assertEqual(version.group(1), __version__)


if __name__ == "__main__":
    unittest.main()
