# Project Pulse

Project Pulse is a private, local-first rescue and momentum cockpit for Git workspaces. It discovers nearby repositories, reads their local Git evidence, and ranks the smallest actions that make unfinished work recoverable.

It was built for a very specific failure mode: valuable projects that already contain substantial work but still have no first commit, no remote, or a growing untracked working set. A normal repository dashboard tends to reward activity. Project Pulse instead asks a more practical question:

> If this machine failed today, which work would be hardest to recover—and what is the safest next move?

## What it does

- Discovers Git repositories inside a bounded local directory.
- Detects projects with files but no first commit.
- Counts staged, modified, untracked, and conflicted paths.
- Finds local-only commits, upstream divergence, stashes, missing remotes, and stale momentum.
- Fails coverage closed when a directory cannot be inspected or repository evidence is incomplete.
- Inventories documentation, tests, automation, manifests, languages, and large untracked files.
- Assigns a transparent 0–100 attention score with every contributing factor shown.
- Produces one review-first next move and copyable commands for each project.
- Exports the dashboard's currently visible queue as JSON, with its filter scope recorded in the file; CLI report mode can export the full scan as Markdown or JSON.
- Neutralizes control characters and Markdown structure in untrusted repository names, paths, and messages.
- Runs entirely on the Python standard library and browser platform APIs.

Project Pulse never stages, commits, fetches, pushes, or edits a repository during inspection. It only runs local, non-interactive Git inspection commands. The CLI writes a file only when you explicitly provide `--output`; that destination may be inside a scan root if you choose it.

## Start it

Python 3.10+ and Git are the only requirements.

On Windows:

```powershell
py -3.11 -m project_pulse serve --root .. --open
```

On macOS or Linux:

```bash
python3 -m project_pulse serve --root .. --open
```

Then open [http://127.0.0.1:8765](http://127.0.0.1:8765) if the browser does not open automatically.

The scan root is fixed for the lifetime of the process. When Project Pulse is started from this repository, the default is this repository's parent directory; when it is started elsewhere, the default is the current working directory. The browser cannot change or widen that boundary. Pass an explicit narrower path when needed:

```powershell
py -3.11 -m project_pulse serve --root "C:\path\to\projects"
```

No package installation or account is required.

Discovery is breadth-first and bounded by `--max-depth` and `--max-repos`. It stops at the first Git repository boundary. A repository nested inside an already-discovered repository is therefore not listed separately; start another scan at that nested location if it should be treated as its own workspace. Linked worktrees whose `.git` marker is a file are valid repository roots.

## Use the cockpit

The first viewport shows four workspace-level signals:

1. **Need rescue** — projects with zero commits and therefore no first Git checkpoint.
2. **Open work** — repositories with a visible working-tree change.
3. **With remote** — projects with successfully verified local configuration for at least one remote.
4. **Exposed payload** — the visible byte size of untracked files found within the evidence limit.

When discovery or repository inspection is incomplete, a visible **Scan warnings** disclosure lists each affected path and explains why coverage remains conservative. A failed remote-config check is displayed and exported as **unverified**, never as a fabricated “no remote”; the Remote filter includes only verified configured destinations.

The rescue queue starts in attention-score order. Search and the All / Rescue / Open work / Remote tabs compose, and the sort control can then order the visible result by attention, changed paths, or project name. Rescue means no current recovery checkpoint; Remote means at least one locally configured remote destination. Select a project to inspect:

- the exact factors contributing to its score;
- branch, commit, remote, and working-set evidence;
- detected project strengths such as a README, tests, and automation;
- its visible changed paths; and
- a review-first command sequence.

The action router prioritizes exposed working-tree changes before remote setup, surfaces stashes as local-only work, and requires reconciliation before suggesting a push for diverged branches. When the immediate checkpoint step is complete but the project still has no remote, the detail panel exposes a separate optional backup-destination step. Placeholder values must be replaced before running a remote-changing command. Scanner-authored cautions remain attached to both primary and optional command plans in the UI and visible-set JSON export.

Commands are deliberately never executed by the dashboard. Copying a command is a user-controlled action. Sequences that stage work begin with status/diff inspection plus a caution to review secrets, generated files, and large assets. Remote-changing sequences begin with status or commit inspection plus a destination-visibility caution.

On Windows, generated commands target **PowerShell**. They intentionally do not target plain `cmd.exe`, whose quote rules are incompatible with the single-quoted paths used by the rescue plan. On macOS and Linux, commands use POSIX-shell quoting. Always review a command, replace every `<PLACEHOLDER>`, and use the shell named here before running it.

Theme, list density, sort choice, and the active filter tab persist in browser local storage for this local origin. Search text intentionally resets on reload.

Keyboard conveniences:

- `/` focuses project search.
- `Escape` clears an active search or closes the export menu.
- Every project, filter, export, theme, copy, and rescan control is keyboard reachable.

## Attention score

The score measures **recoverability attention**, not code quality. High is urgent; low is steady. It is intentionally explainable rather than predictive.

| Evidence | Typical weight | Why it matters |
| --- | ---: | --- |
| Files exist before the first commit | +48 | There is no recoverable Git checkpoint. |
| No configured remote | +22 | History exists only on this device. |
| Remote exists but branch is unpublished | +16 | A destination is configured, but no tracked copy is verified. |
| Merge conflicts | +28 | The working set is in an unresolved state. |
| Local-only commits | +10 to +18 | Checkpoints exist but are not backed up upstream. |
| Untracked work after initial history | +7 to +16 | Files remain outside Git history. |
| Staged or modified work | +5 to +13 | The current slice has not been checkpointed. |
| Large visible untracked payload | +2 to +16 (+8 at 25 MB) | Loss impact and accidental staging risk rise through deterministic size tiers. |
| Stashes, stale momentum, or missing README | +4 to +12 | Work can become hidden or expensive to restart. |
| Local-ref or upstream verification failure | +30 to +40 | Coverage cannot be trusted until Git integrity is inspected. |

The total is capped at 100. Each repository card exposes the factor label, evidence statement, and exact point contribution. Signals such as tests, automation, documentation, clean state, recent commits, and configured remotes are shown separately as strengths; they do not hide active recovery risks.

**Local cover** is the percentage of all discovered projects for which Project Pulse can verify the complete local safety loop below. A project counts as covered only when it has:

- at least one commit on the checked-out history;
- successfully inspected remote configuration and at least one named remote with a local URL or push URL;
- a tracked upstream branch whose ahead/behind relationship was verified;
- no visible working-tree changes and no active merge, rebase, cherry-pick, or revert operation;
- a successfully verified stash inventory with no stashed work;
- no current-branch commit ahead of its upstream; and
- no commit in any scanned local branch or tag that is absent from local remote-tracking refs.

Project Pulse reads this evidence from local Git state only. It does not call a remote service, so it cannot prove that the destination still exists, received the remote-tracking commit, or is accessible from another device. A discovered repository that cannot be analyzed stays in the coverage denominator. Incomplete discovery or reaching the repository cap forces workspace coverage to zero until the boundary can be scanned completely.

## Terminal and report modes

Print a compact rescue queue without starting the dashboard:

```powershell
py -3.11 -m project_pulse scan --root ..
```

Generate portable reports:

```powershell
py -3.11 -m project_pulse scan --root .. --format markdown --output pulse-report.md
py -3.11 -m project_pulse scan --root .. --format json --output pulse-snapshot.json
```

CLI reports contain the complete scan result. The dashboard's Export control is intentionally different: it produces one JSON file containing only the projects visible after the current search, filter, and sort, and records that scope in the file.

For automation, add `--strict` when any partial result should fail the command:

```powershell
py -3.11 -m project_pulse scan --root .. --strict
```

Scan exit codes are stable:

- `0` — output was produced; partial results are allowed unless `--strict` was requested.
- `1` — strict mode detected an unreadable repository, incomplete directory discovery, or a repository-cap boundary.
- `2` — scanning failed systemically, or discovered repositories existed but none could be analyzed.

Useful scan boundaries:

```powershell
py -3.11 -m project_pulse scan --root .. --max-depth 2 --max-repos 40
```

Depth is capped at 8 and repository count at 500. If the repository limit is reached, Project Pulse detects a sentinel beyond the cap, marks the result partial, and does not award full coverage. It stops traversing when it reaches a repository boundary, so dependency repositories and nested Git data do not flood the queue.

## Local API

The dashboard server exposes a deliberately small, read-only API:

| Route | Purpose |
| --- | --- |
| `GET /api/health` | Server version, fixed scan root, and read-only state. |
| `GET /api/scan` | Current workspace evidence. |
| `GET /api/scan?refresh=1` | Force a fresh scan. |
| `GET /api/report.md` | Download the complete cached scan as a Markdown action report. |
| `GET /api/report.json` | Download the complete cached scan as a JSON evidence snapshot. |

All other API routes return `404`; mutating HTTP methods return `405`.

The server is loopback-only. `--host` accepts `127.0.0.1`, `::1`, or `localhost`; `localhost` is canonicalized to the literal IPv4 loopback address without hostname or DNS resolution. Wildcard, LAN, and arbitrary hostname binds are rejected before a socket is opened. Request validation also requires the effective `Host` port and any supplied `Origin` scheme/port to match the active local HTTP listener.

## Privacy and safety model

- The server binds to `127.0.0.1` by default and rejects unrecognized `Host` and cross-origin reads.
- The scan root is fixed when the process starts and cannot be changed through the browser.
- Git runs with `GIT_OPTIONAL_LOCKS=0`, `GIT_TERMINAL_PROMPT=0`, and `GIT_NO_LAZY_FETCH=1` so a partial clone cannot contact a promisor remote during inspection.
- Inherited `GIT_*` variables are removed before every inspection command so tracing, alternate indexes, object directories, and worktree redirects cannot change the target or write scan artifacts.
- Repository-configured file-system monitors, hooks, and automatic maintenance are disabled per inspection process.
- Status inspection neutralizes configured clean/process filters and ignores nested submodule worktrees, preventing a submodule-owned filter from executing during a parent scan. Scan a submodule separately when its working set needs its own evidence.
- Git is invoked with argument arrays and `shell=False`; repository paths never become shell code.
- A runtime allowlist admits only the exact read forms used by the scanner: porcelain status, symbolic-ref and rev-parse metadata reads, local ref/revision/log inspection, configured remote-name evidence, and stash listing. Mutating and networked Git subcommands are rejected before process launch.
- The browser receives restrictive content security, frame, referrer, and permissions headers.
- Paths, filenames, branch names, and commit messages are escaped before HTML rendering.
- Browser storage contains only theme, list density, sort, and active-filter preferences. Repository evidence and search text are not persisted.
- Content inspection is bounded at 25,000 files per repository, changed-path evidence at 5,000 entries, and raw status output at 8 MB.
- Symlinks are not followed during discovery or content inventory.
- Content inventory stops at nested Git boundaries so a child repository cannot inflate its parent's file or quality signals.
- Inaccessible repository markers stop traversal at that candidate, emit a warning, and keep discovery/coverage explicitly incomplete.

Project Pulse applies a process-scoped `safe.directory` value for the exact repository being read. This supports containers and Windows sandboxes whose runtime identity differs from the file owner without changing the user’s global Git configuration.

## Architecture

```text
project_pulse/
  scanner.py       repository discovery, Git evidence, scoring, next actions
  reports.py       Markdown, JSON, and terminal renderers
  server.py        loopback HTTP API and static asset server
  cli.py           serve and one-shot scan commands
project_pulse/web/
  index.html       semantic dashboard structure
  assets/
    styles.css     responsive light/dark visual system
    app.js         state, filtering, drill-down, clipboard, and exports
tests/
  test_scanner.py  Git-state and scoring integration tests
  test_scanner_acceptance.py  allowlist, filter, operation, remote, payload, and shell safety
  test_frontend_contract.py  executable browser-state contract wrapper
  frontend_contract.mjs  dependency-free VM checks against the real app.js
  test_reports.py  deterministic report tests
  test_server.py   HTTP, security-header, and traversal tests
  test_cli.py      exit-code, strict-mode, output, and version tests
  test_release_acceptance.py  locality, fresh-rescan, concurrency, and empty-root tests
```

There are no production dependencies and no build step.

## Verify it

On Windows:

```powershell
py -3.11 -W error -m unittest discover -s tests -v
node --check project_pulse\web\assets\app.js
```

On macOS or Linux:

```bash
python3 -W error -m unittest discover -s tests -v
node --check project_pulse/web/assets/app.js
```

The integration tests create temporary repositories and exercise unborn and orphan branches, clean, staged, modified, untracked, stashed and corrupt-stash, detached, unpublished, local-only, diverged, broken-ref, hostile Git environments and filters, dirty submodules, inaccessible Git markers, byte-for-byte read-only behavior, discovery failure, scan caps, invalid repositories, report injection, CLI exits, loopback locality, same-origin effective ports, forced-rescan freshness, concurrent rescans, empty roots, HTTP, and path traversal before removing them.

## Known boundaries

- Project Pulse inspects local state only; it does not fetch, contact GitHub, or verify remote availability.
- Repository discovery stops at the first repository boundary. Scan a nested workspace separately if it should appear independently.
- File and changed-path evidence is bounded for predictable performance. The UI flags truncated scans.
- A Git worktree represented by a `.git` file is supported, but linked worktree metadata still belongs to Git itself.
- A forced browser Rescan performs a fresh bounded scan rather than an mtime-incremental scan. Large workspaces should narrow `--root`, `--max-depth`, or `--max-repos` deliberately.
- Git and filesystem evidence is only as trustworthy as the local operating-system account and Git installation running the scanner. Project Pulse hardens repository-controlled config and fails closed on evidence errors, but it is not a sandbox against a compromised OS, Git executable, or global/system configuration.
- Windows command plans support PowerShell, not plain `cmd.exe`. Remote and branch placeholders are deliberately incomplete until the user replaces them.
- Automated tests cover scanner, reports, API, locality, executable frontend filter/export state, and browser-code syntax. Final visual behavior, clipboard permission prompts, and assistive-technology announcements still require a real-browser check on the target machine.

## License

MIT — see [LICENSE](LICENSE).

