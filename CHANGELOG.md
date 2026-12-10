# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Versions
below 1.0 may change the CLI in a minor release; every such change is marked **Breaking**.

`v0.5.0` is the first tagged release; the entries below reconstruct the work that led to
it.

## [Unreleased]

## [0.7.0] - 2026-12-11

### Changed

- **Breaking:** the CLI no longer prompts for a Modrinth token interactively. A write that
  would need one now fails with an error naming `MODRINTH_TOKEN` and
  `--modrinth-token-file` instead of quietly taking over stdin. The prompt turned "what
  credentials does this command need" into a runtime surprise, and it blocked pipes and CI.
  `PlatformAdapter.ensure_write()` lost its now-unused `interactive` parameter; the
  confirmation prompt before writing is unchanged.

## [0.6.0] - 2026-12-11

### Added

- `--modrinth-token-file PATH` and `--curseforge-token-file PATH`: read the token from a
  file, which is the missing option for secrets mounted as files (Docker/K8s) and for
  keeping the token out of the environment. The explicit flag wins over
  `MODRINTH_TOKEN` / `CURSE_TOKEN`.
  - The file is read as UTF-8; a BOM and a trailing newline are tolerated.
  - An unreadable or empty file is a usage error (exit 2) before any request is made,
    rather than a silently skipped platform.

### Fixed

- `ApiError` no longer renders as `HTTP 404: ` when the response body is empty.

## [0.5.0] - 2026-12-11

### Changed

- **Breaking:** `--sources` is now `--source`, matching the rest of the CLI, where every
  option is singular even when it takes a comma separated list. The old spelling is
  rejected, so a stale command cannot silently do the wrong thing.

## [0.4.0] - 2026-12-11

### Added

- `--json`: one JSON document on stdout for apply, `--dry-run` and `--undo`; all
  human-readable output (including the confirmation prompt) moves to stderr. The document
  reports `mode`, `dry_run`, `ok`, `exit_code`, the operation log path, targets/sources,
  truncation, warnings, and per-platform status/account/targets/counts with one entry per
  release (`from`, `to`, `result`, `verified`, `error`, and a machine-readable `reason` for
  skips). It is pure ASCII, so a legacy console encoding cannot corrupt it.

## [0.3.0] - 2026-12-11

### Added

- `--limit N` caps a run at the first N releases and reports how many were left alone.
  Truncation happens before the log is written, so `--undo` never sees entries that were
  not executed.
- The CurseForge account line is now a short SHA-256 fingerprint of the token, so the
  audit log can tell which token a run used without storing it.

### Changed

- **Breaking:** tokens are read from `MODRINTH_TOKEN` / `CURSE_TOKEN` only. The
  `--modrinth-token` and `--curseforge-token` flags are gone: a token on the command line
  leaks into shell history, the process list and CI logs.
- Platform-specific configuration no longer leaks into the shared layer: each adapter
  declares its own flags, validates them (`UsageError` → exit code 2) and reads them from
  the parsed arguments. `Query` is just `(targets, sources)`; `--dry-run` previews come
  from `adapter.request_summary()` instead of a platform check inside the CLI.

### Fixed

- A release whose write fails with an unexpected error (a changed API shape, a `KeyError`)
  no longer aborts the whole batch: it is recorded as a failure, the remaining releases are
  still processed, and the run exits 1. Same for platform initialisation and `--undo`.

### Removed

- Dead code: `describe_environment`, `Project.role`, `Project.status`, `Release.url`,
  `Release.extra`.

## [0.2.0] - 2026-12-11

### Added

- `--undo LOG` (and `--force`): restore the version tags an earlier apply run wrote, read
  from its JSONL operation log. Only releases the run actually attempted are restored, so a
  cancelled run is a no-op.
  - Skipped by default when a release no longer looks like it did right after the original
    write, because replaying the recorded list would discard that change; `--force`
    overrides.
  - Undo verification requires the read-back to equal the recorded list exactly, not merely
    to contain it.
- Each `candidate` log event now records a `revert` payload, so restores are exact rather
  than a name lookup.

### Changed

- Adapters expose two primitives, `write_versions` / `read_versions`; `apply`, verification
  and `--undo` are built on them, so a platform that can write and read back gets rollback
  for free.

### Fixed

- Operation logs are read as `utf-8-sig`, so a BOM added by an editor does not break undo.

## [0.1.0] - 2026-12-11

### Added

- First installable release: `src/` layout, `pyproject.toml`, a `version-backfill` console
  script, `--version`, an MIT license, a GitHub Actions matrix (Python 3.9–3.14 on Linux and
  Windows) and 93 `unittest` cases covering i18n, argument parsing, the HTTP retry policy,
  the audit log, the registry and both adapters.
- Read-back verification requires every planned tag to be present, not just the new ones:
  `game_versions` / `gameVersions` are whole-list replacements, so the previous check would
  have passed a write that silently dropped a release's other version tags.

### Changed

- **Breaking:** `--target` and `--source` are required; the author-specific `26.1.2` /
  `26.1,26.1.1` defaults are gone.

### Fixed

- stdio is configured before argparse writes anything, so `--help` / `--version` no longer
  crash with `UnicodeEncodeError` when stdout is redirected to a non-UTF-8 handle.
