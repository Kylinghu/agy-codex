# Changelog

## Unreleased

- Isolate the installer platform predicate and test CODEX_HOME so offline tests do not depend on the host OS or existing Codex configuration.
- Capture CLI JSON output in the inbox alias test; validate it as JSON.
- Run the existing offline matrix on pushes and pull requests targeting main, while retaining manual dispatch.
- Align README and generic Skill guidance with the current runtime.

## 0.3.1 — 2026-11-29

- Add tiered default timeouts, soft wrap-up, bounded grace and automatic App Server reconciliation.
- Add `--handoff-from` for fresh-Thread cross-model/provider continuation.
- Expose cached quota warnings and model catalog `cli_args`.
- Isolate Windows workspace-write TEMP/TMP outside the worktree.

## 0.3.0 — 2026-11-28

- Introduce the shared lightweight runtime for Git and non-Git workspaces, native Thread continuation and optional Strict Workflow.
- Add independent read-only Reviewer, isolate completed Worker reports, and reduce Strict preflight and snapshot overhead.
- Add TTL model catalog caching and the inbox `--message` alias.
- Add Windows Job Object lifecycle handling and installer in-place fallback for locked plugin directories.

## 0.2.0 — 2026-11-24

- Add native Codex App Server backend, model/provider routing and discovery, alongside exec compatibility.
- Add live queue, steer, interrupt and durable Inbox delivery evidence.
- Add active-turn usage attribution and native Thread reconciliation.

## 0.1.1 — 2026-11-21

### Fixed

- Match task scope from the repository root, with `**` spanning zero or more
  directories and ordinary wildcards staying within one path component.
- Include explicitly named ignored files in task baselines and review snapshots,
  so their changes invalidate stale evidence. Keep ignored dependency and build
  directories outside the default snapshot.
- Restore recorded user decisions and environment resolutions when a reviewer is
  recreated after later revisions, including older saved review packets.
- Include the project's `LICENSE` in Python-installer copies.

### Validation and documentation

- Run the offline test suite in GitHub Actions on Ubuntu and Windows with
  Python 3.10 and 3.12.
- Add regression coverage for task scope, ignored-file evidence, reviewer
  recovery, and installed license contents.
- Keep test fixtures portable across Windows temporary-path aliases and
  non-UTF-8 process encodings.
- Clarify the Python interpreter used by Antigravity workflows and place relevant
  final integration checks in plans that change coupled behavior.

## 0.1.0 — 2026-11-21

- Initial public release of the Antigravity plugin, serial Codex controller,
  persistent task and plan state, read-only review loop, and offline test suite.
