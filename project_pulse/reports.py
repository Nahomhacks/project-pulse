"""Portable reports for Project Pulse scan results."""

from __future__ import annotations

import json
import re
import string
import unicodedata
from typing import Any


_MARKDOWN_PUNCTUATION = frozenset(string.punctuation)


def format_bytes(value: int) -> str:
    size = float(max(0, value))
    units = ("B", "KB", "MB", "GB", "TB")
    for unit in units:
        if size < 1000 or unit == units[-1]:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1000
    return f"{size:.1f} TB"


def _visible_text(value: Any) -> str:
    """Render untrusted controls as visible text instead of terminal/Markdown syntax."""

    visible: list[str] = []
    for character in str(value):
        codepoint = ord(character)
        if character == "\n":
            visible.append(r"\n")
        elif character == "\r":
            visible.append(r"\r")
        elif character == "\t":
            visible.append(r"\t")
        elif unicodedata.category(character).startswith("C"):
            if codepoint <= 0xFF:
                visible.append(f"\\x{codepoint:02x}")
            elif codepoint <= 0xFFFF:
                visible.append(f"\\u{codepoint:04x}")
            else:
                visible.append(f"\\U{codepoint:08x}")
        elif character in {"\u2028", "\u2029"}:
            visible.append(f"\\u{codepoint:04x}")
        else:
            visible.append(character)
    return "".join(visible)


def _markdown_text(value: Any) -> str:
    """Escape untrusted text for a normal CommonMark text context."""

    return "".join(
        f"\\{character}" if character in _MARKDOWN_PUNCTUATION else character
        for character in _visible_text(value)
    )


def _cell(value: Any) -> str:
    return _markdown_text(value)


def _inline_code(value: Any) -> str:
    """Wrap untrusted single-line text in a backtick-safe code span."""

    content = _visible_text(value)
    longest_run = max((len(match.group(0)) for match in re.finditer(r"`+", content)), default=0)
    fence = "`" * max(1, longest_run + 1)
    return f"{fence} {content} {fence}"


def _code_block(values: list[Any], *, language: str) -> list[str]:
    """Build a fence longer than every untrusted backtick run in its content."""

    content = [_visible_text(value) for value in values]
    longest_run = max(
        (len(match.group(0)) for value in content for match in re.finditer(r"`+", value)),
        default=0,
    )
    fence = "`" * max(3, longest_run + 1)
    return [f"{fence}{language}", *content, fence]


def _remote_names(git: dict) -> list[str]:
    """Return credential-free configured remote names from either schema version."""

    names = git.get("configured_remote_names")
    if not isinstance(names, list):
        names = git.get("remote_names")
    if isinstance(names, list):
        return [str(name) for name in names if str(name)]
    preferred = git.get("remote_name")
    return [str(preferred)] if preferred else []


def build_markdown_report(scan: dict) -> str:
    """Create an evidence-focused Markdown rescue report."""

    summary = scan["summary"]
    remote_checks_unverified = summary.get(
        "remote_evidence_unverified_projects",
        sum(
            1
            for repo in scan["repositories"]
            if repo.get("git", {}).get("remote_evidence_verified", True) is False
        ),
    )
    lines = [
        "# Project Pulse workspace report",
        "",
        f"**Scan root:** {_inline_code(scan['root'])}  ",
        f"**Scanned:** {_markdown_text(scan['scanned_at'])}  ",
        f"**Scope:** Full analyzed set ({len(scan['repositories'])} project(s))  ",
        f"**Result:** {_markdown_text(scan['headline'])}",
        "",
        "## Safety snapshot",
        "",
        "| Signal | Value |",
        "| --- | ---: |",
        f"| Projects found | {summary['total_projects']}{'+' if scan.get('total_projects_is_lower_bound') else ''} |",
        f"| Projects analyzed | {summary.get('analyzed_projects', len(scan['repositories']))} |",
        f"| Projects that could not be verified | {summary.get('failed_projects', len(scan.get('errors', [])))} |",
        f"| Additional project(s) known to be unscanned | {summary.get('unscanned_projects', 0)} |",
        f"| Workspace locations not inspected | {summary.get('discovery_warnings', len(scan.get('discovery_warnings', [])))} |",
        f"| Repository evidence warnings | {summary.get('evidence_warnings', len(scan.get('evidence_warnings', [])))} |",
        f"| Projects needing rescue | {summary['rescue_projects']} |",
        f"| Projects with zero commits | {summary.get('zero_commit_projects', summary['unborn_projects'])} |",
        f"| Projects without a first checkpoint | {summary['unborn_projects']} |",
        f"| Projects with working-tree changes | {summary['dirty_projects']} |",
        f"| Remote configuration checks unverified | {remote_checks_unverified} |",
        f"| Locally covered projects | {summary['protected_projects']} |",
        f"| Local-only commits detected | {summary.get('local_only_commits', 0)} |",
        f"| Backup coverage | {summary['backup_coverage']}% |",
        f"| Visible changed paths | {summary['visible_changes']} |",
        f"| Visible untracked payload | {format_bytes(summary['visible_untracked_bytes'])} |",
        "",
        "## Rescue queue",
        "",
        "| Priority | Project | Attention | Branch | Changes | Recommended move |",
        "| ---: | --- | ---: | --- | ---: | --- |",
    ]
    for index, repo in enumerate(scan["repositories"], start=1):
        lines.append(
            "| {index} | {name} | {score}/100 | {branch} | {changes} | {action} |".format(
                index=index,
                name=_cell(repo["name"]),
                score=repo["attention_score"],
                branch=_cell(repo["git"]["branch"]),
                changes=repo["status"]["total"],
                action=_cell(repo["next_action"]["title"]),
            )
        )

    if not scan["repositories"]:
        lines.append("| — | No repositories found | — | — | — | Widen the scan root or depth |")

    for repo in scan["repositories"]:
        git = repo["git"]
        status = repo["status"]
        content = repo["content"]
        remote_verified = git.get("remote_evidence_verified", True) is not False
        if remote_verified:
            remote_names = _remote_names(git)
            remote_label = ", ".join(_inline_code(name) for name in remote_names) or "none"
            remote_count_label = f"{git['remote_count']} remote(s)"
        else:
            remote_label = "unverified — see score evidence"
            remote_count_label = "remote count unverified"
        lines.extend(
            [
                "",
                f"## {_markdown_text(repo['name'])}",
                "",
                _inline_code(repo["path"]),
                "",
                f"**Attention:** {repo['attention_score']}/100 ({repo['attention_level']})  ",
                f"**Git:** {git['commit_count']} commit(s), branch {_inline_code(git['branch'])}, "
                f"{remote_count_label}  ",
                f"**Configured remotes:** {remote_label}  ",
                f"**Working set:** {status['total']} changed path(s), "
                f"{status['untracked']} untracked, {status['conflicted']} conflicted  ",
                f"**Visible untracked payload:** {format_bytes(repo.get('untracked_bytes', 0))}  ",
                f"**Content:** {content['file_count']} file(s), {format_bytes(content['total_bytes'])}",
                "",
                f"### Next move: {_markdown_text(repo['next_action']['title'])}",
                "",
                _markdown_text(repo["next_action"]["description"]),
            ]
        )
        if repo["factors"]:
            lines.extend(["", "### Why it is ranked here", ""])
            for factor in repo["factors"]:
                lines.append(
                    f"- **{_markdown_text(factor['label'])} (+{factor['weight']}):** "
                    f"{_markdown_text(factor['detail'])}"
                )
        if repo["strengths"]:
            lines.extend(["", "### Existing strengths", ""])
            lines.extend(f"- {_markdown_text(strength)}" for strength in repo["strengths"])
        commands = repo["next_action"]["commands"]
        if commands:
            lines.extend(["", "### Review-first command sequence", ""])
            lines.extend(_code_block(commands, language="powershell"))
        if repo["next_action"].get("caution"):
            lines.extend(["", f"> Caution: {_markdown_text(repo['next_action']['caution'])}"])
        for optional in repo["next_action"].get("optional_steps", []):
            if not isinstance(optional, dict):
                continue
            lines.extend(
                [
                    "",
                    f"### Optional next step: {_markdown_text(optional.get('title', 'Continue the safety loop'))}",
                    "",
                    _markdown_text(optional.get("description", "")),
                ]
            )
            optional_commands = optional.get("commands", [])
            if isinstance(optional_commands, list) and optional_commands:
                lines.extend(["", "#### Optional command sequence", ""])
                lines.extend(_code_block(optional_commands, language="powershell"))
            if optional.get("caution"):
                lines.extend(["", f"> Caution: {_markdown_text(optional['caution'])}"])

    warnings = [
        *scan.get("errors", []),
        *scan.get("discovery_warnings", []),
        *scan.get("evidence_warnings", []),
    ]
    if warnings:
        lines.extend(["", "## Scan warnings", ""])
        for error in warnings:
            lines.append(f"- {_inline_code(error['path'])} — {_markdown_text(error['message'])}")
    if scan.get("discovery_truncated"):
        lines.extend(
            [
                "",
                "## Discovery warning",
                "",
                "- The repository limit was reached. At least one additional project was not analyzed, so coverage is intentionally partial.",
            ]
        )

    lines.extend(
        [
            "",
            "---",
            "",
            "Generated locally by Project Pulse. No repository was modified during this scan.",
            "",
        ]
    )
    return "\n".join(lines)


def build_json_report(scan: dict) -> str:
    """Return a stable, human-readable JSON snapshot."""

    return json.dumps(scan, indent=2, ensure_ascii=False, sort_keys=False) + "\n"


def render_terminal_summary(scan: dict) -> str:
    """Render a compact terminal-friendly scan summary."""

    lines = [_visible_text(scan["headline"]), f"Root: {_visible_text(scan['root'])}", ""]
    if not scan["repositories"]:
        lines.append(
            "No repositories could be safely analyzed."
            if scan.get("errors") or scan.get("discovery_warnings")
            else "No repositories found."
        )
        return "\n".join(lines)
    safe_names = [_visible_text(repo["name"]) for repo in scan["repositories"]]
    name_width = min(28, max(7, max(len(name) for name in safe_names)))
    lines.append(f"{'PROJECT':<{name_width}}  RISK  CHANGES  REMOTE  NEXT MOVE")
    lines.append(f"{'-' * name_width}  ----  -------  ------  ---------")
    for repo, safe_name in zip(scan["repositories"], safe_names, strict=True):
        name = safe_name[:name_width]
        remote = (
            "unknown"
            if repo["git"].get("remote_evidence_verified", True) is False
            else "yes" if repo["git"]["remote_count"] else "no"
        )
        lines.append(
            f"{name:<{name_width}}  {repo['attention_score']:>3}   "
            f"{repo['status']['total']:>5}    {remote:<6}  "
            f"{_visible_text(repo['next_action']['title'])}"
        )
    lines.extend(
        [
            "",
            f"Backup coverage: {scan['summary']['backup_coverage']}% | "
            f"Visible untracked payload: {format_bytes(scan['summary']['visible_untracked_bytes'])}",
        ]
    )
    return "\n".join(lines)
