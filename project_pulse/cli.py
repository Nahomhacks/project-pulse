"""Command-line entry point for Project Pulse."""

from __future__ import annotations

import argparse
import json
import sys
import webbrowser
from pathlib import Path

from . import __version__
from .reports import build_json_report, build_markdown_report, render_terminal_summary
from .scanner import GitUnavailableError, scan_workspace
from .server import make_server


def _default_root() -> Path:
    # Running from the Project Pulse repository should discover its sibling
    # workspace projects. From elsewhere, scanning the current directory is the
    # least surprising and narrowest default.
    cwd = Path.cwd().resolve()
    if (cwd / "project_pulse" / "web").is_dir():
        return cwd.parent
    return cwd


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="project-pulse",
        description="Inspect local Git projects without modifying them.",
    )
    parser.add_argument("--version", action="version", version=f"Project Pulse {__version__}")
    subparsers = parser.add_subparsers(dest="command")

    serve = subparsers.add_parser("serve", help="Run the private local dashboard (default).")
    serve.add_argument("--root", type=Path, default=_default_root(), help="Workspace directory to scan.")
    serve.add_argument("--host", default="127.0.0.1", help="Loopback bind only: 127.0.0.1, ::1, or localhost.")
    serve.add_argument("--port", type=int, default=8765, help="Local dashboard port.")
    serve.add_argument("--max-depth", type=int, default=3, help="Maximum discovery depth (0-8).")
    serve.add_argument("--max-repos", type=int, default=80, help="Maximum repositories to inspect.")
    serve.add_argument("--open", action="store_true", help="Open the dashboard in the default browser.")
    serve.add_argument("--verbose", action="store_true", help="Print HTTP request logs.")

    scan = subparsers.add_parser("scan", help="Run one scan and print or export the result.")
    scan.add_argument("--root", type=Path, default=_default_root(), help="Workspace directory to scan.")
    scan.add_argument("--max-depth", type=int, default=3, help="Maximum discovery depth (0-8).")
    scan.add_argument("--max-repos", type=int, default=80, help="Maximum repositories to inspect.")
    scan.add_argument(
        "--format",
        choices=("table", "json", "markdown"),
        default="table",
        help="Output format.",
    )
    scan.add_argument("--output", type=Path, help="Write output to a file instead of stdout.")
    scan.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 when any repository or discovery result is incomplete.",
    )
    return parser


def _scan_exit_code(scan: dict, *, strict: bool) -> int:
    """Map scan completeness to stable command-line exit semantics."""

    summary = scan.get("summary", {})
    errors = scan.get("errors", [])
    analyzed = int(summary.get("analyzed_projects", len(scan.get("repositories", []))) or 0)
    failed = int(summary.get("failed_projects", len(errors)) or 0)
    if analyzed == 0 and (failed > 0 or errors):
        return 2
    partial = bool(
        scan.get("discovery_truncated")
        or scan.get("discovery_incomplete")
        or scan.get("total_projects_is_lower_bound")
        or summary.get("unscanned_projects", 0)
        or failed > 0
        or errors
    )
    return 1 if strict and partial else 0


def _run_scan(args: argparse.Namespace) -> int:
    scan = scan_workspace(args.root, max_depth=args.max_depth, max_repos=args.max_repos)
    if args.format == "json":
        output = build_json_report(scan)
    elif args.format == "markdown":
        output = build_markdown_report(scan)
    else:
        output = render_terminal_summary(scan) + "\n"
    if args.output:
        args.output.expanduser().resolve().write_text(output, encoding="utf-8")
        print(f"Wrote {args.format} report to {args.output.expanduser().resolve()}")
    else:
        try:
            sys.stdout.write(output)
        except UnicodeEncodeError:
            sys.stdout.buffer.write(output.encode("utf-8", errors="replace"))
    exit_code = _scan_exit_code(scan, strict=args.strict)
    if exit_code == 2:
        print("Project Pulse error: no discovered repository could be analyzed.", file=sys.stderr)
    elif exit_code == 1:
        print("Project Pulse strict scan: the result is partial.", file=sys.stderr)
    return exit_code


def _run_server(args: argparse.Namespace) -> int:
    server = make_server(
        args.root,
        host=args.host,
        port=args.port,
        max_depth=args.max_depth,
        max_repos=args.max_repos,
        verbose=args.verbose,
    )
    address, port = server.server_address[:2]
    url_host = f"[{address}]" if ":" in address else address
    url = f"http://{url_host}:{port}/"
    print("Project Pulse is running in read-only mode.")
    print(f"Scan root: {server.service.root}")
    print(f"Dashboard: {url}")
    print("Press Ctrl+C to stop.")
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        print("\nStopping Project Pulse.")
    finally:
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        args = parser.parse_args(["serve"] if argv is None else ["serve", *argv])
    try:
        return _run_scan(args) if args.command == "scan" else _run_server(args)
    except (ValueError, GitUnavailableError, RuntimeError, OSError) as exc:
        print(f"Project Pulse error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
