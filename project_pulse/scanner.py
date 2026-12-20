"""Read-only Git repository discovery, inspection, and rescue scoring."""

from __future__ import annotations

import hashlib
import math
import os
import platform
import shlex
import shutil
import subprocess
import threading
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence


DISCOVERY_SKIP = {
    ".git",
    ".hg",
    ".svn",
    ".idea",
    ".vscode",
    ".venv",
    "venv",
    "node_modules",
    "vendor",
    "__pycache__",
    ".next",
    ".nuxt",
    "dist",
    "build",
    "coverage",
    "target",
}

CONTENT_SKIP = DISCOVERY_SKIP | {
    ".cache",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
}

LANGUAGE_BY_SUFFIX = {
    ".py": "Python",
    ".js": "JavaScript",
    ".mjs": "JavaScript",
    ".cjs": "JavaScript",
    ".jsx": "JavaScript",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".html": "HTML",
    ".css": "CSS",
    ".scss": "SCSS",
    ".rs": "Rust",
    ".go": "Go",
    ".java": "Java",
    ".kt": "Kotlin",
    ".swift": "Swift",
    ".c": "C",
    ".h": "C/C++",
    ".cc": "C/C++",
    ".cpp": "C/C++",
    ".cs": "C#",
    ".rb": "Ruby",
    ".php": "PHP",
    ".sh": "Shell",
    ".ps1": "PowerShell",
    ".sql": "SQL",
    ".md": "Markdown",
    ".json": "JSON",
    ".yaml": "YAML",
    ".yml": "YAML",
    ".toml": "TOML",
    ".docx": "Word",
    ".pdf": "PDF",
    ".png": "Images",
    ".jpg": "Images",
    ".jpeg": "Images",
    ".webp": "Images",
    ".svg": "Images",
}

CONFLICT_CODES = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}

_STATUS_ARGS = (
    "status",
    "--porcelain=v1",
    "-z",
    "--untracked-files=all",
    # Parent status otherwise descends into dirty submodules. A submodule can
    # configure its own clean/process filter, which would escape the parent's
    # filter neutralization and execute repository-controlled code during a
    # nominally read-only scan.
    "--ignore-submodules=all",
)
_REMOTE_URL_KEY_ARGS = (
    "config",
    "--null",
    "--get-regexp",
    r"^remote\..*\.(url|pushurl)$",
)
_FILTER_KEY_ARGS = (
    "config",
    "--null",
    "--name-only",
    "--get-regexp",
    r"^filter\..*\.(clean|process|smudge|required)$",
)
_MAX_FILTER_DRIVERS = 128
_MAX_EVIDENCE_WARNINGS = 20


class GitUnavailableError(RuntimeError):
    """Raised when Git cannot be found on the current machine."""


@dataclass
class StatusSummary:
    staged: int = 0
    unstaged: int = 0
    untracked: int = 0
    conflicted: int = 0
    total: int = 0
    paths: list[dict] = field(default_factory=list)
    truncated: bool = False


@dataclass
class ContentSummary:
    file_count: int = 0
    total_bytes: int = 0
    languages: list[dict] = field(default_factory=list)
    truncated: bool = False
    has_readme: bool = False
    has_tests: bool = False
    has_ci: bool = False
    has_license: bool = False
    has_gitignore: bool = False
    manifests: list[str] = field(default_factory=list)
    evidence_incomplete: bool = False
    warnings: list[str] = field(default_factory=list)


def _git_env() -> dict[str, str]:
    # Git honors a large family of environment variables that can redirect the
    # repository, index, object database, config, or trace output. Inheriting
    # those variables would make a nominally read-only scan inspect the wrong
    # repository or even create a trace file inside it. Preserve the ordinary
    # process environment Git needs to start, but rebuild the Git-specific
    # portion from a deliberately small allowlist.
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith("GIT_")
    }
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    # Partial/promisor clones may otherwise invoke a remote helper while a
    # seemingly local command walks a missing object. A scan must fail locally
    # instead of attempting that lazy fetch.
    env["GIT_NO_LAZY_FETCH"] = "1"
    # Preserve normal system-config semantics so attributes such as
    # core.autocrlf match the repository's ordinary Git view.
    env["GIT_CONFIG_NOSYSTEM"] = "0"
    return env


def _creation_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _validate_git_args(args: Sequence[str]) -> None:
    """Reject every Git form outside the scanner's local read-only contract."""

    values = tuple(args)
    if not values:
        raise ValueError("A Git inspection command is required.")
    command = values[0]
    revision_tails = (("--branches", "--tags"), ("HEAD", "--branches", "--tags"))
    allowed_forms = {
        _STATUS_ARGS,
        ("status", "--short"),  # argv-construction compatibility; run_git rejects it.
        ("remote",),
        ("symbolic-ref", "--short", "-q", "HEAD"),
        ("stash", "list", "--format=%gd"),
        _REMOTE_URL_KEY_ARGS,
        _FILTER_KEY_ARGS,
        ("for-each-ref", "--format=%(refname)", "refs/heads/"),
        ("rev-parse", "--git-dir"),
        ("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"),
        ("rev-list", "--count", "HEAD"),
    }
    for tail in revision_tails:
        allowed_forms.add(("rev-list", "--count", *tail))
        allowed_forms.add(("rev-list", "--count", *tail, "--not", "--remotes"))
        allowed_forms.add(("log", "-1", "--format=%ct%x00%s", *tail))
    allowed = values in allowed_forms or (
        len(values) == 4
        and values[:3] == ("rev-list", "--left-right", "--count")
        and values[3].startswith("HEAD...")
        and len(values[3]) <= 4096
        and "\0" not in values[3]
    )
    if not allowed:
        raise ValueError(f"Git command is outside the read-only scanner allowlist: {command}")


def _git_argv(
    repo: Path,
    args: Sequence[str],
    *,
    extra_config: Sequence[str] = (),
) -> list[str]:
    """Build a hardened Git invocation for repository-controlled config."""

    _validate_git_args(args)
    config = [
        f"safe.directory={repo}",
        "core.fsmonitor=false",
        f"core.hooksPath={os.devnull}",
        "core.untrackedCache=false",
        "maintenance.auto=false",
        "gc.auto=0",
        # Even if a future read-only command accidentally reaches transport
        # setup, Git must refuse every protocol and credential helper.
        "protocol.allow=never",
        "credential.helper=",
        "status.submoduleSummary=false",
        *extra_config,
    ]
    argv = [
        "git",
    ]
    for setting in config:
        argv.extend(("-c", setting))
    argv.extend(("-C", str(repo), *args))
    return argv


def _run_bounded_git_process(
    argv: Sequence[str],
    *,
    timeout: float,
    byte_limit: int,
    timeout_message: str,
) -> tuple[subprocess.CompletedProcess[bytes], bool]:
    """Run Git while bounding both captured streams before they reach memory."""

    try:
        process = subprocess.Popen(
            list(argv),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_git_env(),
            shell=False,
            creationflags=_creation_flags(),
        )
    except OSError as exc:
        raise RuntimeError(f"Git could not start: {exc}") from exc

    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    state = {"stdout_bytes": 0, "stderr_bytes": 0, "truncated": False}

    def read_stdout() -> None:
        assert process.stdout is not None
        try:
            while True:
                chunk = process.stdout.read(65_536)
                if not chunk:
                    break
                remaining = byte_limit - state["stdout_bytes"]
                if remaining > 0:
                    stdout_chunks.append(chunk[:remaining])
                    state["stdout_bytes"] += min(len(chunk), remaining)
                if len(chunk) > remaining:
                    state["truncated"] = True
                    try:
                        process.terminate()
                    except OSError:
                        pass
                    break
        except (OSError, ValueError):
            return

    def read_stderr() -> None:
        assert process.stderr is not None
        try:
            while True:
                chunk = process.stderr.read(16_384)
                if not chunk:
                    break
                remaining = 65_536 - state["stderr_bytes"]
                if remaining > 0:
                    stderr_chunks.append(chunk[:remaining])
                    state["stderr_bytes"] += min(len(chunk), remaining)
        except (OSError, ValueError):
            return

    readers = [
        threading.Thread(target=read_stdout, name="pulse-git-stdout", daemon=True),
        threading.Thread(target=read_stderr, name="pulse-git-stderr", daemon=True),
    ]
    for reader in readers:
        reader.start()
    try:
        returncode = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        process.kill()
        process.wait(timeout=2)
        for reader in readers:
            reader.join(timeout=1)
        if process.stdout:
            process.stdout.close()
        if process.stderr:
            process.stderr.close()
        raise RuntimeError(timeout_message) from exc
    for reader in readers:
        reader.join(timeout=2)
    if process.stdout:
        process.stdout.close()
    if process.stderr:
        process.stderr.close()
    return (
        subprocess.CompletedProcess(
            list(argv),
            returncode,
            b"".join(stdout_chunks),
            b"".join(stderr_chunks),
        ),
        bool(state["truncated"]),
    )


def run_git(
    repo: Path,
    args: Sequence[str],
    *,
    timeout: float = 8.0,
    byte_limit: int = 1_000_000,
) -> subprocess.CompletedProcess[bytes]:
    """Run an allowlisted local Git inspection with bounded output."""

    if not shutil.which("git"):
        raise GitUnavailableError("Git is not installed or is not available on PATH.")
    if args and args[0] == "status":
        raise ValueError("Status inspection must use run_git_status so filters and output are bounded.")
    completed, truncated = _run_bounded_git_process(
        _git_argv(repo, args),
        timeout=timeout,
        byte_limit=byte_limit,
        timeout_message=f"Git command timed out while inspecting {repo.name}.",
    )
    if truncated:
        raise RuntimeError(f"Git evidence exceeded the output limit while inspecting {repo.name}.")
    return completed


def _status_filter_overrides(repo: Path) -> list[str]:
    """Neutralize configured clean/process filters before status inspection."""

    result = run_git(repo, _FILTER_KEY_ARGS, byte_limit=262_144)
    if result.returncode == 1 and not result.stdout:
        return []
    if result.returncode != 0:
        raise RuntimeError(f"Git filter configuration could not be verified for {repo.name}.")
    drivers: set[str] = set()
    for raw_key in result.stdout.split(b"\0"):
        if not raw_key:
            continue
        try:
            key = raw_key.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise RuntimeError(f"Git filter configuration is not valid UTF-8 for {repo.name}.") from exc
        if not key.casefold().startswith("filter.") or "." not in key[7:]:
            continue
        drivers.add(key[7:].rsplit(".", 1)[0])
    if len(drivers) > _MAX_FILTER_DRIVERS:
        raise RuntimeError(f"Too many Git filter drivers to inspect {repo.name} safely.")
    overrides: list[str] = []
    for driver in sorted(drivers, key=lambda value: (value.casefold(), value)):
        overrides.extend(
            (
                f"filter.{driver}.clean=",
                f"filter.{driver}.process=",
                f"filter.{driver}.smudge=",
                f"filter.{driver}.required=false",
            )
        )
    return overrides


def run_git_status(
    repo: Path,
    *,
    timeout: float = 12.0,
    byte_limit: int = 8_000_000,
) -> tuple[subprocess.CompletedProcess[bytes], bool]:
    """Stream porcelain status into a bounded buffer.

    Git does not provide an output-row limit for porcelain status. Reading it
    through ``subprocess.run`` would allow a huge worktree to exhaust memory
    before the evidence-path limit applies, so this reader terminates Git once
    the byte ceiling is reached and marks the scan as truncated.
    """

    if not shutil.which("git"):
        raise GitUnavailableError("Git is not installed or is not available on PATH.")
    argv = _git_argv(repo, _STATUS_ARGS, extra_config=_status_filter_overrides(repo))
    completed, truncated = _run_bounded_git_process(
        argv,
        timeout=timeout,
        byte_limit=byte_limit,
        timeout_message=f"Git status timed out while inspecting {repo.name}.",
    )
    stdout = completed.stdout
    if truncated and stdout and not stdout.endswith(b"\0"):
        stdout = stdout.rsplit(b"\0", 1)[0] + b"\0" if b"\0" in stdout else b""
    completed = subprocess.CompletedProcess(argv, completed.returncode, stdout, completed.stderr)
    return completed, truncated


def _text(result: subprocess.CompletedProcess[bytes]) -> str:
    return result.stdout.decode("utf-8", errors="replace").strip()


def _first_line(result: subprocess.CompletedProcess[bytes], default: str = "") -> str:
    value = _text(result)
    return value.splitlines()[0] if value else default


def _is_repo(path: Path) -> bool:
    marker = path / ".git"
    return marker.is_dir() or marker.is_file()


def _repository_id(path: Path) -> str:
    # normcase folds aliases on Windows while preserving distinct casing on
    # case-sensitive platforms.
    normalized = os.path.normcase(str(path.resolve()))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]


def _canonical_key(path: Path) -> str:
    return os.path.normcase(str(path))


def _is_within(path: Path, boundary: Path) -> bool:
    try:
        path.relative_to(boundary)
        return True
    except ValueError:
        return False


def _append_content_warning(result: ContentSummary, message: str) -> None:
    result.evidence_incomplete = True
    if len(result.warnings) < _MAX_EVIDENCE_WARNINGS:
        result.warnings.append(message)


def _discover_repositories(
    root: Path,
    *,
    max_depth: int = 3,
    max_repos: int = 80,
) -> tuple[list[Path], bool, list[dict]]:
    """Find repositories, a cap sentinel, and unreadable discovery locations."""

    root = root.expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Scan root does not exist or is not a directory: {root}")
    max_depth = max(0, min(max_depth, 8))
    max_repos = max(1, min(max_repos, 500))
    found: list[Path] = []
    warnings: list[dict] = []
    queue: deque[tuple[Path, int]] = deque([(root, 0)])
    visited: set[str] = set()

    truncated = False
    while queue:
        current, depth = queue.popleft()
        try:
            canonical = current.resolve(strict=True)
        except OSError as exc:
            warnings.append({"path": str(current), "message": f"Path could not be resolved: {exc}"})
            continue
        if not _is_within(canonical, root):
            warnings.append(
                {
                    "path": str(current),
                    "message": "Directory resolves outside the configured scan root and was not inspected.",
                }
            )
            continue
        canonical_key = _canonical_key(canonical)
        if canonical_key in visited:
            continue
        visited.add(canonical_key)
        current = canonical
        try:
            is_repository = _is_repo(current)
        except OSError as exc:
            warnings.append(
                {
                    "path": str(current / ".git"),
                    "message": f"Git marker could not be inspected: {exc}",
                }
            )
            # Do not descend when a repository boundary cannot be verified.
            # Skipping the candidate and marking discovery partial is safer
            # than reading through a potentially inaccessible repository.
            continue
        if is_repository:
            if len(found) >= max_repos:
                truncated = True
                break
            found.append(current)
            continue
        if depth >= max_depth:
            continue
        try:
            entries = sorted(current.iterdir(), key=lambda path: (path.name.casefold(), path.name))
        except OSError as exc:
            warnings.append({"path": str(current), "message": f"Directory could not be inspected: {exc}"})
            continue
        children: list[Path] = []
        for entry in entries:
            try:
                if entry.is_dir() and not entry.is_symlink():
                    children.append(entry)
            except OSError as exc:
                warnings.append({"path": str(entry), "message": f"Path could not be inspected: {exc}"})
        for child in children:
            if child.name.casefold() in DISCOVERY_SKIP or child.name.startswith("."):
                continue
            queue.append((child, depth + 1))
    return found, truncated, warnings


def discover_repositories(
    root: Path,
    *,
    max_depth: int = 3,
    max_repos: int = 80,
) -> list[Path]:
    """Find bounded repository roots breadth-first without entering repositories."""

    found, _, _ = _discover_repositories(root, max_depth=max_depth, max_repos=max_repos)
    return found


def parse_porcelain(raw: bytes, *, path_limit: int = 5000) -> StatusSummary:
    """Parse ``git status --porcelain=v1 -z`` output safely."""

    summary = StatusSummary()
    records = raw.split(b"\0")
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if not record or len(record) < 3:
            continue
        code = record[:2].decode("ascii", errors="replace")
        path_bytes = record[3:] if record[2:3] == b" " else record[2:]
        filesystem_path = os.fsdecode(path_bytes)
        # Surrogateescape preserves undecodable filename bytes for local stat,
        # while the display form is guaranteed to round-trip through UTF-8 JSON.
        path = filesystem_path.encode("utf-8", errors="backslashreplace").decode("utf-8")

        # In -z mode rename/copy entries contain the destination first and a
        # second NUL-delimited source path. The destination is the useful item.
        if ("R" in code or "C" in code) and index < len(records):
            index += 1

        summary.total += 1
        if code == "??":
            summary.untracked += 1
            kind = "untracked"
        elif code in CONFLICT_CODES:
            summary.conflicted += 1
            kind = "conflicted"
        else:
            x, y = code[0], code[1]
            if x not in {" ", "?"}:
                summary.staged += 1
            if y not in {" ", "?"}:
                summary.unstaged += 1
            kind = "staged" if x not in {" ", "?"} and y == " " else "modified"

        if len(summary.paths) < path_limit:
            summary.paths.append(
                {
                    "path": path,
                    "code": code,
                    "kind": kind,
                    "_filesystem_path": filesystem_path,
                }
            )
        else:
            summary.truncated = True
    return summary


def inspect_content(repo: Path, *, max_files: int = 25_000) -> ContentSummary:
    """Collect bounded worktree content signals without following symlinks."""

    result = ContentSummary()
    language_counts: Counter[str] = Counter()
    manifest_names = {
        "package.json",
        "pyproject.toml",
        "requirements.txt",
        "cargo.toml",
        "go.mod",
        "pom.xml",
        "build.gradle",
        "gemfile",
        "composer.json",
    }

    boundary = repo.resolve()
    visited: set[str] = set()

    def on_walk_error(error: OSError) -> None:
        location = getattr(error, "filename", None) or str(repo)
        _append_content_warning(result, f"Directory could not be inventoried: {location}: {error}")

    for current, dirs, files in os.walk(repo, followlinks=False, onerror=on_walk_error):
        current_path = Path(current)
        try:
            canonical = current_path.resolve(strict=True)
        except OSError as exc:
            dirs[:] = []
            _append_content_warning(result, f"Path could not be resolved: {current_path}: {exc}")
            continue
        if not _is_within(canonical, boundary):
            dirs[:] = []
            _append_content_warning(
                result,
                f"Directory resolves outside the repository boundary and was skipped: {current_path}",
            )
            continue
        canonical_key = _canonical_key(canonical)
        if canonical_key in visited:
            dirs[:] = []
            continue
        visited.add(canonical_key)
        if current_path != repo:
            try:
                nested_repository = _is_repo(current_path)
            except OSError as exc:
                dirs[:] = []
                _append_content_warning(
                    result,
                    f"Git marker could not be inspected: {current_path / '.git'}: {exc}",
                )
                continue
            if nested_repository:
                # Nested repositories are independent safety boundaries. Their
                # files must not inflate the parent repository's inventory.
                dirs[:] = []
                continue
        dirs[:] = sorted(
            directory
            for directory in dirs
            if directory.casefold() not in CONTENT_SKIP
            and (not directory.startswith(".") or directory == ".github")
        )
        relative_dir = current_path.relative_to(repo)
        dir_parts = {part.casefold() for part in relative_dir.parts}
        if "tests" in dir_parts or "test" in dir_parts or "__tests__" in dir_parts:
            result.has_tests = True
        if relative_dir.as_posix().casefold() == ".github/workflows":
            result.has_ci = True

        for filename in sorted(files):
            if filename == ".git":
                continue
            if result.file_count >= max_files:
                result.truncated = True
                result.evidence_incomplete = True
                break
            path = Path(current) / filename
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                size = path.stat().st_size
            except (OSError, PermissionError) as exc:
                _append_content_warning(result, f"File could not be inventoried: {path}: {exc}")
                continue
            result.file_count += 1
            result.total_bytes += size
            lower_name = filename.casefold()
            suffix = path.suffix.casefold()
            language_counts[LANGUAGE_BY_SUFFIX.get(suffix, "Other")] += 1
            if lower_name.startswith("readme"):
                result.has_readme = True
            if lower_name.startswith("license") or lower_name.startswith("copying"):
                result.has_license = True
            if lower_name == ".gitignore":
                result.has_gitignore = True
            if lower_name in manifest_names and filename not in result.manifests:
                result.manifests.append(filename)
            if (
                lower_name.startswith("test_")
                or lower_name.endswith(".test.js")
                or lower_name.endswith(".test.mjs")
                or lower_name.endswith(".test.ts")
                or lower_name.endswith(".spec.js")
                or lower_name.endswith(".spec.ts")
            ):
                result.has_tests = True
        if result.truncated:
            break

    result.languages = [
        {"name": name, "files": count}
        for name, count in language_counts.most_common(6)
        if name != "Other" or len(language_counts) == 1
    ]
    result.manifests.sort(key=str.casefold)
    return result


def _parse_int(value: str, default: int = 0) -> int:
    try:
        return int(value.strip())
    except (TypeError, ValueError):
        return default


def _parse_remote(repo: Path) -> dict:
    """Return remote names and URL-presence evidence without reading URL values."""

    names_result = run_git(repo, ["remote"], byte_limit=262_144)
    keys_result = run_git(repo, _REMOTE_URL_KEY_ARGS, byte_limit=262_144)
    verified = names_result.returncode == 0 and keys_result.returncode in {0, 1}
    try:
        names_text = names_result.stdout.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        names_text = names_result.stdout.decode("utf-8", errors="backslashreplace")
        verified = False
    names = [line.strip() for line in names_text.splitlines() if line.strip()]

    configured_names: set[str] = set()
    if keys_result.returncode == 0:
        for record in keys_result.stdout.split(b"\0"):
            if not record:
                continue
            raw_key, separator, raw_value = record.partition(b"\n")
            if not separator or not raw_value:
                continue
            try:
                key = raw_key.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                verified = False
                continue
            # The URL value is used only as a non-empty presence bit. Never
            # decode it, include it in an error, or add it to the API model.
            del raw_value
            lowered = key.casefold()
            suffix = ".pushurl" if lowered.endswith(".pushurl") else ".url"
            if not lowered.startswith("remote.") or not lowered.endswith(suffix):
                continue
            configured_names.add(key[len("remote.") : -len(suffix)])

    configured = [name for name in names if name in configured_names]
    preferred = "origin" if "origin" in configured else (configured[0] if configured else None)
    return {
        "count": len(configured) if verified else 0,
        "preferred": preferred if verified else None,
        "names": names,
        "configured_names": configured if verified else [],
        "verified": verified,
    }


def _large_untracked(
    repo: Path,
    status: StatusSummary,
) -> tuple[int, list[dict], bool, list[str]]:
    total = 0
    items: list[dict] = []
    incomplete = status.truncated
    warnings: list[str] = []
    for item in status.paths:
        if item["kind"] != "untracked":
            continue
        path = repo / item.get("_filesystem_path", item["path"])
        try:
            if path.is_symlink():
                continue
            if not path.is_file():
                incomplete = True
                if len(warnings) < _MAX_EVIDENCE_WARNINGS:
                    warnings.append(f"Untracked payload disappeared before sizing: {path}")
                continue
            size = path.stat().st_size
        except (OSError, PermissionError) as exc:
            incomplete = True
            if len(warnings) < _MAX_EVIDENCE_WARNINGS:
                warnings.append(f"Untracked payload size could not be read: {path}: {exc}")
            continue
        total += size
        if size >= 1_000_000:
            items.append({"path": item["path"], "bytes": size})
    items.sort(key=lambda value: value["bytes"], reverse=True)
    return total, items[:5], incomplete, warnings


def _detect_git_operation(git_dir: Path) -> tuple[str | None, bool, list[str]]:
    """Detect local sequencer state without asking Git to mutate or continue it."""

    markers = (
        ("rebase", git_dir / "rebase-merge", True),
        ("rebase", git_dir / "rebase-apply", True),
        ("merge", git_dir / "MERGE_HEAD", False),
        ("cherry-pick", git_dir / "CHERRY_PICK_HEAD", False),
        ("revert", git_dir / "REVERT_HEAD", False),
        ("bisect", git_dir / "BISECT_START", False),
    )
    warnings: list[str] = []
    for operation, marker, directory in markers:
        try:
            active = marker.is_dir() if directory else marker.is_file()
        except OSError as exc:
            warnings.append(f"Git operation marker could not be inspected: {marker}: {exc}")
            return None, False, warnings
        if active:
            return operation, True, warnings
    return None, True, warnings


def _shell_quote_value(value: str) -> str:
    if os.name == "nt":
        return "'" + value.replace("'", "''") + "'"
    return shlex.quote(value)


def _shell_quote(path: Path) -> str:
    return _shell_quote_value(str(path))


def _command(repo: Path, suffix: str) -> str:
    return f"git -C {_shell_quote(repo)} {suffix}"


def _action(
    code: str,
    title: str,
    description: str,
    commands: Iterable[str],
    *,
    caution: str | None = None,
    optional_steps: Iterable[dict] = (),
) -> dict:
    return {
        "code": code,
        "title": title,
        "description": description,
        "commands": list(commands),
        "caution": caution,
        "optional_steps": list(optional_steps),
    }


def _payload_score_weight(untracked_bytes: int) -> int:
    """Tier visible untracked bytes deterministically, capped below core risks."""

    if untracked_bytes >= 250_000_000:
        return 16
    if untracked_bytes >= 100_000_000:
        return 12
    if untracked_bytes >= 25_000_000:
        return 8
    if untracked_bytes >= 5_000_000:
        return 4
    if untracked_bytes >= 1_000_000:
        return 2
    return 0


def score_repository(repo: dict) -> tuple[int, list[dict], list[str], dict]:
    """Return an explainable attention score, factors, strengths, and next action."""

    factors: list[dict] = []
    strengths: list[str] = []

    def add(code: str, label: str, detail: str, weight: int, severity: str) -> None:
        factors.append(
            {
                "code": code,
                "label": label,
                "detail": detail,
                "weight": weight,
                "severity": severity,
            }
        )

    status = repo["status"]
    content = repo["content"]
    commit_count = repo["git"]["commit_count"]
    repository_commit_count = repo["git"]["repository_commit_count"]
    changed = status["total"]
    remote_count = repo["git"]["remote_count"]
    remote_evidence_verified = repo["git"].get("remote_evidence_verified", True)
    upstream = repo["git"]["upstream"]
    ahead = repo["git"]["ahead"]
    behind = repo["git"]["behind"]
    local_only_commits = repo["git"]["local_only_commits"]
    local_history_verified = repo["git"]["local_history_verified"]
    upstream_delta_verified = repo["git"]["upstream_delta_verified"]
    stash_count = repo["git"]["stash_count"]
    stash_verified = repo["git"]["stash_verified"]
    operation = repo["git"].get("operation")
    operation_verified = repo["git"].get("operation_verified", True)
    evidence_incomplete = bool(repo.get("evidence_incomplete"))
    age_days = repo["git"]["last_commit_age_days"]
    work_exists = content["file_count"] > 0 or changed > 0

    if status["conflicted"]:
        add(
            "conflicts",
            "Merge conflict",
            f"{status['conflicted']} path(s) are in a conflicted state.",
            28,
            "critical",
        )
    if not local_history_verified:
        add(
            "history_unverified",
            "Local history check failed",
            "Git could not prove which local commits are absent from remote-tracking refs.",
            40,
            "high",
        )
    if upstream and not upstream_delta_verified:
        add(
            "upstream_unverified",
            "Upstream comparison failed",
            "Git could not verify the current branch's ahead/behind relationship.",
            30,
            "high",
        )
    if not stash_verified:
        add(
            "stash_unverified",
            "Stash inventory check failed",
            "Git could not verify whether local-only stashed work exists.",
            40,
            "high",
        )
    if not remote_evidence_verified:
        add(
            "remote_unverified",
            "Remote configuration check failed",
            "Git could not safely verify which named remotes have a configured URL.",
            40,
            "high",
        )
    if not operation_verified:
        add(
            "operation_unverified",
            "Git operation state check failed",
            "The repository's merge, rebase, or sequencer state could not be verified.",
            30,
            "high",
        )
    elif operation:
        add(
            "operation_in_progress",
            f"{operation.title()} in progress",
            f"Git metadata shows an active {operation} operation that should be resolved first.",
            18,
            "high",
        )
    if commit_count == 0 and work_exists:
        evidence_detail = (
            f"Git reports {changed} uncheckpointed path(s) before the first commit."
            if changed
            else f"{content['file_count']} worktree file(s) exist before the first commit."
        )
        add(
            "unborn",
            "No recovery checkpoint",
            evidence_detail,
            48,
            "critical",
        )
    elif repository_commit_count > 0:
        strengths.append(
            f"{repository_commit_count} local commit{'s' if repository_commit_count != 1 else ''}"
        )

    if remote_evidence_verified and remote_count == 0 and (work_exists or repository_commit_count > 0):
        add(
            "no_remote",
            "No backup remote configured",
            "The repository has no configured destination for another Git copy.",
            22,
            "high",
        )
    elif remote_evidence_verified and remote_count:
        strengths.append("Remote configured")
    if remote_count and commit_count > 0 and not upstream:
        add(
            "no_upstream",
            "Branch not published",
            "A remote exists, but the current branch has no tracked upstream copy.",
            16,
            "high",
        )
    elif upstream:
        strengths.append("Upstream branch tracked")

    if status["untracked"] and commit_count > 0:
        weight = min(16, 4 + int(math.log2(status["untracked"] + 1) * 3))
        add(
            "untracked",
            "Untracked work",
            f"{status['untracked']} file(s) are outside Git history.",
            weight,
            "high" if weight >= 10 else "medium",
        )
    if status["staged"] or status["unstaged"]:
        modified = status["staged"] + status["unstaged"]
        add(
            "dirty",
            "Uncheckpointed edits",
            f"{modified} staged or modified path state(s) need review.",
            min(13, 4 + modified),
            "medium",
        )
    elif changed == 0 and repository_commit_count > 0:
        strengths.append("Clean working tree")

    if ahead > 0 and behind > 0:
        add(
            "diverged",
            "Branch histories diverged",
            f"The current branch is {ahead} commit(s) ahead and {behind} commit(s) behind its upstream.",
            14,
            "high",
        )
    if local_only_commits > 0 and remote_count > 0:
        add(
            "ahead",
            "Local-only history",
            f"{local_only_commits} commit(s) across local refs are absent from remote-tracking refs.",
            min(18, 8 + local_only_commits * 2),
            "high",
        )
    if repo["git"]["detached"]:
        add(
            "detached",
            "Detached HEAD",
            "The checked-out commit is not anchored to a local branch name.",
            12,
            "medium",
        )
    if stash_count > 0:
        add(
            "stash",
            "Hidden stashed work",
            f"{stash_count} stash entr{'y' if stash_count == 1 else 'ies'} may be easy to forget.",
            min(10, 4 + stash_count),
            "medium",
        )
    payload_weight = _payload_score_weight(repo["untracked_bytes"])
    if payload_weight:
        payload_mb = repo["untracked_bytes"] / 1_000_000
        add(
            "large_untracked",
            "Visible untracked payload",
            f"{payload_mb:.1f} MB of visible untracked files are not checkpointed.",
            payload_weight,
            "high" if payload_weight >= 12 else "medium",
        )
    if age_days is not None:
        if age_days >= 180:
            add("stale", "Long pause", f"Last commit was {age_days} days ago.", 12, "medium")
        elif age_days >= 60:
            add("stale", "Momentum cooling", f"Last commit was {age_days} days ago.", 7, "low")
        elif age_days >= 30:
            add("stale", "Recent pause", f"Last commit was {age_days} days ago.", 4, "low")
        else:
            strengths.append("Recent commit activity")

    if content["file_count"] > 0 and not content["has_readme"]:
        add("no_readme", "No project map", "A README was not found in the scanned worktree.", 4, "low")
    else:
        if content["has_readme"]:
            strengths.append("README present")
    if content["has_tests"]:
        strengths.append("Tests detected")
    if content["has_ci"]:
        strengths.append("Automation detected")
    if status["truncated"] or content["truncated"]:
        add("bounded_scan", "Bounded scan", "A safety limit truncated part of this inspection.", 2, "low")
    if evidence_incomplete:
        add(
            "evidence_incomplete",
            "Filesystem evidence incomplete",
            "At least one file, directory, or payload size could not be inspected safely.",
            10,
            "medium",
        )

    score = min(100, sum(factor["weight"] for factor in factors))
    repo_path = Path(repo["path"])
    branch = repo["git"]["branch"] or "main"
    branch_argument = _shell_quote_value(branch)
    remote_argument = _shell_quote_value(repo["git"]["remote_name"] or "origin")
    stash_argument = _shell_quote_value("stash@{0}")
    upstream_ahead_argument = _shell_quote_value("@{upstream}..HEAD")
    upstream_range_argument = _shell_quote_value("@{upstream}...HEAD")
    remote_url_placeholder = _shell_quote_value("<YOUR_REMOTE_URL>")
    branch_placeholder = _shell_quote_value("<NEW_BRANCH_NAME>")
    optional_remote_steps: list[dict] = []
    if remote_evidence_verified and remote_count == 0 and branch not in {"detached HEAD", "unborn"}:
        optional_remote_steps.append(
            _action(
                "attach_remote",
                "Attach and publish a backup destination",
                "After the checkpoint is verified, configure a destination and publish this branch.",
                [
                    _command(repo_path, f"remote add origin {remote_url_placeholder}"),
                    _command(repo_path, f"push -u -- origin {branch_argument}"),
                ],
                caution="Replace the quoted URL placeholder, verify destination visibility, and review history before pushing.",
            )
        )

    if (
        not local_history_verified
        or (upstream and not upstream_delta_verified)
        or not stash_verified
        or not remote_evidence_verified
        or not operation_verified
    ):
        action = _action(
            "verify_git_integrity",
            "Inspect repository integrity",
            "The safety calculation failed closed because one or more refs could not be verified.",
            [
                _command(repo_path, "status --short --branch"),
                _command(repo_path, "fsck --full"),
                _command(repo_path, "show-ref"),
            ],
            caution="Do not delete or rewrite a broken ref until you have identified the intended commit and made a separate copy.",
        )
    elif operation:
        action = _action(
            "review_git_operation",
            f"Finish the active {operation} safely",
            "Review the current operation and its staged and unstaged state before continuing, aborting, or publishing anything.",
            [
                _command(repo_path, "status --short --branch"),
                _command(repo_path, "diff --stat"),
                _command(repo_path, "diff --cached --stat"),
            ],
            caution=f"Use Git's {operation} continue or abort flow only after reviewing the full status; Project Pulse will not run it.",
        )
    elif status["conflicted"]:
        action = _action(
            "resolve_conflicts",
            "Resolve the conflict before anything else",
            "Inspect the conflicted paths, resolve them deliberately, then create a checkpoint.",
            [_command(repo_path, "status --short")],
            caution="Do not stage everything until each conflict marker has been reviewed.",
        )
    elif commit_count == 0 and work_exists:
        action = _action(
            "initial_checkpoint",
            "Create the first recovery checkpoint",
            "Review what will be captured, then turn the current worktree into recoverable history.",
            [
                _command(repo_path, "status --short"),
                _command(repo_path, "add -A"),
                _command(repo_path, 'commit -m "chore: create initial project checkpoint"'),
            ],
            caution="Review the status output for secrets, generated files, and large assets before running add or commit.",
            optional_steps=optional_remote_steps,
        )
    elif repo["git"]["detached"]:
        action = _action(
            "anchor_detached_head",
            "Anchor this commit to a branch",
            "Name the detached work before attaching or publishing its backup path.",
            [
                _command(repo_path, "status --short --branch"),
                _command(repo_path, "log -1 --oneline --decorate"),
                _command(repo_path, f"switch -c {branch_placeholder}"),
            ],
            caution="Choose a new branch name deliberately and review the current commit before creating it.",
        )
    elif changed > 0:
        action = _action(
            "checkpoint_changes",
            "Review and checkpoint the working set",
            "Turn the current coherent slice into a named, recoverable commit before continuing with backup actions.",
            [
                _command(repo_path, "status --short"),
                _command(repo_path, "diff --stat"),
                _command(repo_path, "diff --cached --stat"),
                _command(repo_path, "add -A"),
                _command(repo_path, 'commit -m "chore: checkpoint current progress"'),
            ],
            caution="Review both status and diff output before staging all changes.",
            optional_steps=optional_remote_steps,
        )
    elif stash_count > 0:
        action = _action(
            "review_stashes",
            "Review and anchor stashed work",
            "Inspect each local stash and decide which work should be restored to a named branch or separate checkpoint.",
            [
                _command(repo_path, "stash list --date=local"),
                _command(repo_path, f"stash show --stat {stash_argument}"),
            ],
            caution="A stash is local-only. Inspect it before dropping, clearing, or rewriting any stash entry.",
        )
    elif repository_commit_count > 0 and remote_count == 0:
        attach_commands = [
            _command(repo_path, "status --short --branch"),
            _command(repo_path, "log --branches --tags --oneline --decorate -5"),
            _command(repo_path, f"remote add origin {remote_url_placeholder}"),
        ]
        if commit_count > 0:
            attach_commands.append(_command(repo_path, f"push -u -- origin {branch_argument}"))
        action = _action(
            "attach_remote",
            "Attach a backup destination",
            "The local history exists, but it has no configured destination outside this machine.",
            attach_commands,
            caution="Review the existing history for sensitive data, then verify the new remote's visibility before pushing.",
        )
    elif commit_count > 0 and remote_count > 0 and not upstream:
        action = _action(
            "publish_branch",
            "Publish the current branch",
            "A remote is configured, but this branch has no verified upstream copy yet.",
            [
                _command(repo_path, "status --short --branch"),
                _command(repo_path, f"push -u -- {remote_argument} {branch_argument}"),
            ],
            caution="Confirm the remote name and repository visibility before the first push.",
        )
    elif ahead > 0 and behind > 0:
        action = _action(
            "reconcile_divergence",
            "Reconcile the diverged branch",
            "Review both sides of the branch before choosing a merge or rebase strategy.",
            [
                _command(repo_path, "status --short --branch"),
                _command(
                    repo_path,
                    f"log --left-right --graph --oneline {upstream_range_argument}",
                ),
                _command(repo_path, f"diff --stat {upstream_range_argument}"),
            ],
            caution="Do not push until the upstream and local histories have been reconciled and verified.",
        )
    elif ahead > 0:
        action = _action(
            "push_local_commits",
            "Back up local-only commits",
            "Push the commits that currently exist only on this machine.",
            [
                _command(repo_path, "status --short --branch"),
                _command(repo_path, f"log {upstream_ahead_argument} --oneline"),
                _command(repo_path, "push"),
            ],
            caution="Review the local-only commits and confirm the destination remote before pushing.",
        )
    elif local_only_commits > 0 and remote_count > 0:
        action = _action(
            "review_local_refs",
            "Back up local-only branches or tags",
            "Some local history is absent from every remote-tracking ref, even though the current branch is not ahead.",
            [_command(repo_path, "log --branches --tags --not --remotes --oneline --decorate")],
            caution="Review each listed ref and push only the branches or tags that belong on the destination remote.",
        )
    elif not content["has_readme"] and content["file_count"]:
        action = _action(
            "write_readme",
            "Write the project map",
            "Capture the purpose, start command, current milestone, and next verified step in a README.",
            [],
        )
    elif age_days is not None and age_days >= 30:
        action = _action(
            "restart_momentum",
            "Define one restart-sized milestone",
            "Choose a result that fits one session, write its acceptance check, and checkpoint it when verified.",
            [_command(repo_path, "log -5 --oneline --decorate")],
        )
    else:
        action = _action(
            "maintain",
            "Keep the safety loop intact",
            "This repository is in good local shape. Continue with a small verified milestone.",
            [_command(repo_path, "status --short --branch")],
        )
    return score, factors, strengths[:6], action


def _attention_level(score: int, conflicted: int = 0) -> str:
    if conflicted or score >= 70:
        return "rescue"
    if score >= 40:
        return "high"
    if score >= 15:
        return "watch"
    return "steady"


def scan_repository(repo: Path) -> dict:
    """Inspect one repository and return JSON-serializable evidence."""

    started = time.perf_counter()
    repo = repo.resolve()
    status_result, output_truncated = run_git_status(repo)
    if status_result.returncode != 0 and not output_truncated:
        message = status_result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(message or f"{repo} is not a readable Git repository.")
    status = parse_porcelain(status_result.stdout)
    status.truncated = status.truncated or output_truncated
    content = inspect_content(repo)

    operation = None
    operation_verified = False
    operation_warnings: list[str] = []
    git_dir_result = run_git(repo, ["rev-parse", "--git-dir"])
    if git_dir_result.returncode == 0 and git_dir_result.stdout:
        try:
            git_dir_text = git_dir_result.stdout.decode("utf-8", errors="strict").strip().splitlines()[0]
            git_dir = Path(git_dir_text)
            if not git_dir.is_absolute():
                git_dir = repo / git_dir
            git_dir = git_dir.resolve(strict=True)
            operation, operation_verified, operation_warnings = _detect_git_operation(git_dir)
        except (UnicodeDecodeError, OSError, IndexError) as exc:
            operation_warnings.append(f"Git operation state could not be resolved: {exc}")
    else:
        operation_warnings.append("Git did not return a resolvable metadata directory.")

    branch_result = run_git(repo, ["symbolic-ref", "--short", "-q", "HEAD"])
    symbolic_branch = _first_line(branch_result)
    count_result = run_git(repo, ["rev-list", "--count", "HEAD"])
    count_text = _text(count_result)
    head_history_verified = count_result.returncode == 0 and count_text.isdigit()
    commit_count = int(count_text) if head_history_verified else 0
    detached = not symbolic_branch and commit_count > 0
    branch = symbolic_branch or ("detached HEAD" if detached else "unborn")
    branch_count_result = run_git(repo, ["for-each-ref", "--format=%(refname)", "refs/heads/"])
    branch_count = len([line for line in _text(branch_count_result).splitlines() if line.strip()])
    remote = _parse_remote(repo)
    remote_count = remote["count"]
    remote_name = remote["preferred"]

    revision_selectors = (["HEAD"] if head_history_verified else []) + ["--branches", "--tags"]
    repository_count_result = run_git(repo, ["rev-list", "--count", *revision_selectors])
    repository_count_text = _text(repository_count_result)
    repository_commit_count = (
        int(repository_count_text)
        if repository_count_result.returncode == 0 and repository_count_text.isdigit()
        else 0
    )
    local_only_commits = 0
    local_only_result = run_git(
        repo,
        ["rev-list", "--count", *revision_selectors, "--not", "--remotes"],
    )
    local_only_text = _text(local_only_result)
    local_history_verified = (
        branch_count_result.returncode == 0
        and repository_count_result.returncode == 0
        and repository_count_text.isdigit()
        and local_only_result.returncode == 0
        and local_only_text.isdigit()
    )
    if local_history_verified:
        local_only_commits = int(local_only_text)

    upstream_result = run_git(repo, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"])
    upstream = _first_line(upstream_result) if upstream_result.returncode == 0 else None
    ahead = behind = 0
    upstream_delta_verified = False
    if upstream:
        delta_result = run_git(repo, ["rev-list", "--left-right", "--count", f"HEAD...{upstream}"])
        if delta_result.returncode == 0:
            values = _text(delta_result).replace("\t", " ").split()
            if len(values) >= 2 and values[0].isdigit() and values[1].isdigit():
                ahead, behind = int(values[0]), int(values[1])
                upstream_delta_verified = True

    log_result = run_git(repo, ["log", "-1", "--format=%ct%x00%s", *revision_selectors])
    last_commit_at = last_commit_message = None
    last_commit_age_days = None
    if log_result.returncode == 0 and log_result.stdout:
        parts = log_result.stdout.rstrip(b"\n").split(b"\0", 1)
        timestamp = _parse_int(parts[0].decode("ascii", errors="ignore"))
        if timestamp:
            commit_time = datetime.fromtimestamp(timestamp, tz=timezone.utc)
            last_commit_at = commit_time.isoformat().replace("+00:00", "Z")
            last_commit_age_days = max(0, int((datetime.now(timezone.utc) - commit_time).total_seconds() // 86400))
        if len(parts) > 1:
            last_commit_message = parts[1].decode("utf-8", errors="replace")

    stash_result = run_git(repo, ["stash", "list", "--format=%gd"])
    stash_verified = stash_result.returncode == 0
    stash_count = (
        len([line for line in _text(stash_result).splitlines() if line.strip()])
        if stash_verified
        else 0
    )
    untracked_bytes, large_untracked, untracked_incomplete, untracked_warnings = _large_untracked(
        repo,
        status,
    )
    evidence_warnings = [*content.warnings, *untracked_warnings, *operation_warnings]
    evidence_incomplete = bool(content.evidence_incomplete or untracked_incomplete)
    status_payload = asdict(status)
    for path_evidence in status_payload["paths"]:
        path_evidence.pop("_filesystem_path", None)

    result = {
        "id": _repository_id(repo),
        "name": repo.name,
        "path": str(repo),
        "relative_path": repo.name,
        "status": status_payload,
        "content": asdict(content),
        "untracked_bytes": untracked_bytes,
        "large_untracked": large_untracked,
        "git": {
            "branch": branch,
            "detached": detached,
            "branch_count": branch_count,
            "commit_count": commit_count,
            "repository_commit_count": repository_commit_count,
            "local_only_commits": local_only_commits,
            "local_history_verified": local_history_verified,
            "remote_count": remote_count,
            "remote_name": remote_name,
            "remote_names": remote["names"],
            "configured_remote_names": remote["configured_names"],
            "remote_evidence_verified": remote["verified"],
            "upstream": upstream,
            "upstream_delta_verified": upstream_delta_verified,
            "ahead": ahead,
            "behind": behind,
            "stash_count": stash_count,
            "stash_verified": stash_verified,
            "operation": operation,
            "operation_verified": operation_verified,
            "last_commit_at": last_commit_at,
            "last_commit_message": last_commit_message,
            "last_commit_age_days": last_commit_age_days,
        },
        "platform": platform.system(),
        "evidence_incomplete": evidence_incomplete,
        "evidence_warnings": evidence_warnings[:_MAX_EVIDENCE_WARNINGS],
    }
    score, factors, strengths, next_action = score_repository(result)
    result.update(
        {
            "attention_score": score,
            "resilience_score": max(0, 100 - score),
            "attention_level": _attention_level(score, status.conflicted),
            "factors": factors,
            "strengths": strengths,
            "next_action": next_action,
            "scan_ms": round((time.perf_counter() - started) * 1000),
        }
    )
    return result


def scan_workspace(
    root: Path,
    *,
    max_depth: int = 3,
    max_repos: int = 80,
    workers: int = 6,
) -> dict:
    """Discover and inspect a bounded local workspace."""

    started = time.perf_counter()
    root = root.expanduser().resolve()
    effective_depth = max(0, min(max_depth, 8))
    effective_repos = max(1, min(max_repos, 500))
    repositories, discovery_truncated, discovery_warnings = _discover_repositories(
        root,
        max_depth=effective_depth,
        max_repos=effective_repos,
    )
    discovery_incomplete = bool(discovery_warnings)
    results: list[dict] = []
    errors: list[dict] = []
    worker_count = max(1, min(workers, 12, len(repositories) or 1))

    with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="pulse-scan") as executor:
        future_to_repo = {executor.submit(scan_repository, repo): repo for repo in repositories}
        for future in as_completed(future_to_repo):
            repo = future_to_repo[future]
            try:
                result = future.result()
                result["relative_path"] = repo.relative_to(root).as_posix()
                results.append(result)
            except Exception as exc:  # bounded per-repository degradation
                errors.append({"path": str(repo), "message": str(exc)})

    results.sort(
        key=lambda item: (
            -item["attention_score"],
            item["name"].casefold(),
            item["relative_path"].casefold(),
            item["relative_path"],
        )
    )
    errors.sort(key=lambda item: (item["path"].casefold(), item["path"]))
    analyzed_total = len(results)
    failed_total = len(errors)
    unscanned_projects = 1 if discovery_truncated else 0
    total = len(repositories) + unscanned_projects
    protected = sum(
        1
        for item in results
        if item["git"]["commit_count"] > 0
        and item["git"]["remote_count"] > 0
        and item["git"]["remote_evidence_verified"]
        and item["git"]["upstream"]
        and item["git"]["local_history_verified"]
        and item["git"]["upstream_delta_verified"]
        and item["status"]["total"] == 0
        and item["git"]["ahead"] == 0
        and item["git"]["local_only_commits"] == 0
        and item["git"]["stash_verified"]
        and item["git"]["stash_count"] == 0
        and item["git"]["operation_verified"]
        and not item["git"]["operation"]
        and not item.get("evidence_incomplete", False)
    )
    attention_projects = sum(1 for item in results if item["factors"])
    evidence_warnings = [
        {"path": item["path"], "message": message}
        for item in results
        for message in item.get("evidence_warnings", [])
    ]
    coverage_incomplete = discovery_truncated or discovery_incomplete
    summary = {
        "total_projects": total,
        "analyzed_projects": analyzed_total,
        "failed_projects": failed_total,
        "unscanned_projects": unscanned_projects,
        "discovery_warnings": len(discovery_warnings),
        "rescue_projects": sum(1 for item in results if item["attention_level"] == "rescue"),
        "watch_projects": sum(1 for item in results if item["attention_level"] in {"high", "watch"}),
        "attention_projects": attention_projects,
        "zero_commit_projects": sum(
            1 for item in results if item["git"]["commit_count"] == 0
        ),
        "unborn_projects": sum(
            1
            for item in results
            if item["git"]["commit_count"] == 0
            and (item["content"]["file_count"] > 0 or item["status"]["total"] > 0)
        ),
        "dirty_projects": sum(1 for item in results if item["status"]["total"] > 0),
        "remote_projects": sum(
            1
            for item in results
            if item["git"]["remote_evidence_verified"]
            and item["git"]["remote_count"] > 0
        ),
        "remote_evidence_unverified_projects": sum(
            1 for item in results if not item["git"]["remote_evidence_verified"]
        ),
        "protected_projects": protected,
        "backup_coverage": 0 if coverage_incomplete else (round((protected / total) * 100) if total else 0),
        "visible_untracked_bytes": sum(item["untracked_bytes"] for item in results),
        "visible_changes": sum(item["status"]["total"] for item in results),
        "local_only_commits": sum(item["git"]["local_only_commits"] for item in results),
        "evidence_warnings": len(evidence_warnings),
    }
    if discovery_truncated:
        headline = "Project limit reached; reviewed results are partial."
    elif discovery_incomplete:
        headline = "Some workspace locations could not be inspected; reviewed results are partial."
    elif not total:
        headline = "No Git projects found in this scan boundary."
    elif failed_total:
        headline = (
            "1 project could not be verified; reviewed results are partial."
            if failed_total == 1
            else f"{failed_total} projects could not be verified; reviewed results are partial."
        )
    elif summary["unborn_projects"]:
        count = summary["unborn_projects"]
        headline = (
            "1 project needs a first recovery checkpoint."
            if count == 1
            else f"{count} projects need a first recovery checkpoint."
        )
    elif summary["rescue_projects"]:
        count = summary["rescue_projects"]
        headline = "1 project needs rescue attention." if count == 1 else f"{count} projects need rescue attention."
    elif summary["dirty_projects"]:
        count = summary["dirty_projects"]
        headline = f"{count} project{'s have' if count != 1 else ' has'} work to checkpoint."
    elif summary["watch_projects"]:
        count = summary["watch_projects"]
        headline = (
            "1 project needs backup or recovery review."
            if count == 1
            else f"{count} projects need backup or recovery review."
        )
    elif protected == total and attention_projects == 0:
        headline = "Your scanned projects have a clean local safety loop."
    elif protected == total:
        count = attention_projects
        headline = (
            "Backup coverage is verified, but 1 project has a follow-up signal."
            if count == 1
            else f"Backup coverage is verified, but {count} projects have follow-up signals."
        )
    else:
        count = total - protected
        headline = (
            "1 project still needs backup verification."
            if count == 1
            else f"{count} projects still need backup verification."
        )

    return {
        "version": 1,
        "root": str(root),
        "scanned_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "duration_ms": round((time.perf_counter() - started) * 1000),
        "max_depth": effective_depth,
        "max_repos": effective_repos,
        "discovery_truncated": discovery_truncated,
        "discovery_incomplete": discovery_incomplete,
        "total_projects_is_lower_bound": coverage_incomplete,
        "headline": headline,
        "summary": summary,
        "repositories": results,
        "errors": errors,
        "discovery_warnings": discovery_warnings,
        "evidence_warnings": evidence_warnings,
    }
