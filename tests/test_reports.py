from __future__ import annotations

import json
import unittest
from copy import deepcopy

from project_pulse.reports import (
    build_json_report,
    build_markdown_report,
    format_bytes,
    render_terminal_summary,
)


def report_fixture() -> dict:
    return {
        "version": 1,
        "root": "C:/Work",
        "scanned_at": "2026-08-30T12:00:00Z",
        "headline": "1 project needs a first recovery checkpoint.",
        "summary": {
            "total_projects": 1,
            "rescue_projects": 1,
            "watch_projects": 0,
            "unborn_projects": 1,
            "dirty_projects": 1,
            "remote_projects": 0,
            "protected_projects": 0,
            "backup_coverage": 0,
            "visible_untracked_bytes": 1500,
            "visible_changes": 2,
        },
        "repositories": [
            {
                "name": "alpha|beta",
                "path": "C:/Work/alpha beta",
                "attention_score": 74,
                "attention_level": "rescue",
                "status": {"total": 2, "untracked": 2, "conflicted": 0},
                "content": {"file_count": 2, "total_bytes": 1500},
                "git": {
                    "commit_count": 0,
                    "branch": "master",
                    "remote_count": 0,
                    "remote_evidence_verified": True,
                },
                "next_action": {
                    "title": "Create the first recovery checkpoint",
                    "description": "Review the working set first.",
                    "commands": ["git -C 'C:/Work/alpha beta' status --short"],
                    "caution": "Review before staging.",
                },
                "factors": [
                    {
                        "label": "No recovery checkpoint",
                        "weight": 48,
                        "detail": "Two files exist before the first commit.",
                    }
                ],
                "strengths": ["README present"],
            }
        ],
        "errors": [],
    }


class ReportTests(unittest.TestCase):
    def test_markdown_report_contains_evidence_actions_and_escaped_table_cell(self) -> None:
        report = build_markdown_report(report_fixture())

        self.assertIn("# Project Pulse workspace report", report)
        self.assertIn("alpha\\|beta", report)
        self.assertIn("Attention:** 74/100", report)
        self.assertIn("```powershell", report)
        self.assertIn("Review before staging", report)
        self.assertTrue(report.endswith("\n"))

    def test_json_report_round_trips(self) -> None:
        fixture = report_fixture()
        report = build_json_report(fixture)

        self.assertEqual(json.loads(report), fixture)
        self.assertTrue(report.endswith("\n"))

    def test_markdown_report_includes_remote_payload_and_optional_step_evidence(self) -> None:
        fixture = report_fixture()
        repo = fixture["repositories"][0]
        repo["untracked_bytes"] = 1500
        repo["git"].update(
            {
                "remote_count": 2,
                "remote_name": "origin",
                "remote_names": ["origin", "offsite", "empty-section"],
                "configured_remote_names": ["origin", "offsite"],
            }
        )
        repo["next_action"]["optional_steps"] = [
            {
                "title": "Attach a backup destination",
                "description": "Replace the placeholder before running either command.",
                "commands": ["git remote add origin '<YOUR_REMOTE_URL>'"],
                "caution": "Confirm repository visibility first.",
            }
        ]

        report = build_markdown_report(fixture)

        self.assertIn("Projects with zero commits", report)
        self.assertIn("**Configured remotes:** ` origin `, ` offsite `", report)
        self.assertNotIn("empty-section", report)
        self.assertIn("**Visible untracked payload:** 1.5 KB", report)
        self.assertIn("### Optional next step: Attach a backup destination", report)
        self.assertIn("git remote add origin '<YOUR_REMOTE_URL>'", report)

    def test_reports_never_turn_unverified_remote_evidence_into_absence(self) -> None:
        fixture = report_fixture()
        fixture["repositories"][0]["git"]["remote_evidence_verified"] = False

        markdown = build_markdown_report(fixture)
        terminal = render_terminal_summary(fixture)

        self.assertIn("Remote configuration checks unverified | 1", markdown)
        self.assertIn("remote count unverified", markdown)
        self.assertIn("Configured remotes:** unverified", markdown)
        self.assertNotIn("0 remote(s)", markdown)
        self.assertIn("unknown", terminal)

    def test_format_bytes_uses_readable_decimal_units(self) -> None:
        self.assertEqual(format_bytes(999), "999 B")
        self.assertEqual(format_bytes(1500), "1.5 KB")
        self.assertEqual(format_bytes(2_500_000), "2.5 MB")

    def test_markdown_report_contains_untrusted_text_without_context_injection(self) -> None:
        fixture = deepcopy(report_fixture())
        fixture["root"] = "C:/root\r\n# forged root"
        fixture["headline"] = "Review\n# forged result"
        repo = fixture["repositories"][0]
        repo["name"] = "alpha\n# forged heading\r```"
        repo["path"] = "C:/Work/```danger\r\nnext"
        repo["git"]["branch"] = "main`tick\n# forged branch"
        repo["next_action"]["title"] = "Run\n## forged action"
        repo["next_action"]["description"] = "Describe\r\n# forged description"
        repo["next_action"]["commands"] = [
            "git status\n```powershell\nWrite-Output forged\x1b[31m"
        ]
        repo["next_action"]["caution"] = "Caution\r> forged quote"
        repo["factors"][0]["label"] = "Label\n# forged factor"
        repo["factors"][0]["detail"] = "Detail\r\n* forged item"
        repo["strengths"] = ["Safe\n# forged strength"]
        fixture["errors"] = [
            {
                "path": "bad```path\nnext",
                "message": "failure\r\n# forged warning\x1b[31m",
            }
        ]

        report = build_markdown_report(fixture)

        self.assertNotIn("\r", report)
        self.assertNotIn("\x1b", report)
        self.assertNotIn("\n# forged", report)
        self.assertNotIn("\n## forged", report)
        self.assertNotIn("\n```powershell\nWrite-Output forged", report)
        self.assertIn("````powershell", report.splitlines())
        self.assertIn(r"git status\n```powershell\nWrite-Output forged\x1b[31m", report)
        self.assertIn(r"C:/Work/```danger\r\nnext", report)

    def test_terminal_summary_neutralizes_ansi_osc_and_line_controls(self) -> None:
        fixture = deepcopy(report_fixture())
        fixture["headline"] = "Headline\nforged"
        fixture["root"] = "C:/root\r\nforged"
        repo = fixture["repositories"][0]
        repo["name"] = "alpha\x1b]52;c;copied\x07\nnext\x9b31m"
        repo["next_action"]["title"] = "Move\r\nforged\x1b[31m"

        summary = render_terminal_summary(fixture)

        self.assertNotIn("\x1b", summary)
        self.assertNotIn("\x07", summary)
        self.assertNotIn("\x9b", summary)
        self.assertNotIn("\r", summary)
        self.assertIn(r"Headline\nforged", summary)
        self.assertIn(r"Root: C:/root\r\nforged", summary)
        self.assertIn(r"\x1b", summary)
        self.assertIn(r"\x07", summary)
        self.assertEqual(len(summary.splitlines()), 8)


if __name__ == "__main__":
    unittest.main()
