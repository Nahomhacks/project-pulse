# Project Pulse contributor guide

## Purpose

Project Pulse is a dependency-free, local-only dashboard that inspects Git repositories without changing them. Preserve that trust boundary: scans may read repositories and run read-only local Git commands, but they must never stage, commit, push, fetch, or modify a scanned project.

## Commands

- Run the dashboard: `python -m project_pulse serve --root .. --open`
- Print a terminal scan: `python -m project_pulse scan --root ..`
- Export Markdown: `python -m project_pulse scan --root .. --format markdown`
- Run all tests: `python -m unittest discover -s tests -v`
- Check browser code syntax: `node --check project_pulse/web/assets/app.js`

## Conventions

- Keep production code on the Python standard library and browser platform APIs.
- Invoke Git with argument arrays and `shell=False`; set `GIT_OPTIONAL_LOCKS=0` and `GIT_TERMINAL_PROMPT=0`.
- Treat paths, branch names, commit messages, and filenames as untrusted display data.
- Add deterministic tests for scoring changes and API behavior.
- Keep the server bound to loopback by default and retain the restrictive response headers.
