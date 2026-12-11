# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Versions
below 1.0 may change the CLI in a minor release; every such change is marked **Breaking**.

`v0.5.0` is the first tagged release; the entries below reconstruct the work that led to
it.

## [Unreleased]

## [0.9.0] - 2026-12-11

### Added

- `--set-version-type release|beta|alpha`: change a release's **type** instead of adding
  version tags. Only upgrades are accepted (`alpha < beta < release`), `--target` is
  rejected, and `--source` stays mandatory as the scope. `--version-types` names the
  channel(s) to upgrade from.
- Selection is "the newest publish per (project, game version, loader)" and never falls
  back: when the newest one already has the target type, that stream is skipped and older
  betas are left alone. Loaders come from a fixed vocabulary (`forge`, `fabric`,
  `neoforge`, `quilt`, `rift`, `liteloader`, exact match, so `forge` and `neoforge` never
  merge); a release with no recognizable loader forms its own stream. Ties are broken by
  release ID, so the same data always picks the same release.
- The game version tags are provably untouched: Modrinth gets a partial `PATCH` whose body
  is only `version_type`; CurseForge gets its `gameVersions` ID list echoed back verbatim
  (environment and loader entries included, never re-derived). Before writing, the release
  is read again and skipped if a newer publish appeared (`no_longer_latest`) or its tags
  changed (`changed_since_scan`); after writing, verification requires the new type **and**
  an unchanged tag set (equality, not "contains").
- The scan is reported per (game version × loader) with the number of publishes seen,
  candidates and skip reasons, both on screen and in `--json` (`platforms[].scan`,
  `releases[].latest_for`).
- `--undo` restores a promotion by replaying the recorded type, with the same
  changed-since-write safety net as tag restores.

### Changed

- `--json` gained `operation`, `channel`, `releases[].field` and `releases[].latest_for`;
  `from` / `to` now describe the field that changed (`["beta"]` → `["release"]` for a
  promotion). Tag runs keep the previous shape.
- The adapter interface gained an optional release-type half (`supports_channels`,
  `channel_candidates`, `write_channel`, `read_release`). A platform without it is named
  in a warning instead of being silently skipped.

## [0.8.0] - 2026-12-11

### Added

- `--project` and `--exclude-project`: scan only the projects you name (ID, slug or title,
  case-insensitive; prefix with `modrinth:` / `curseforge:` to pin a platform, which an ID
  needs). The filters compose with `--types`, and the number of projects kept is printed,
  written to the operation log and echoed in `--json` as `filters`.
  - A value that matches no project is a usage error (exit 2) before any candidate is
    scanned, instead of a silent no-op; the same applies to `--exclude-project`, where a
    typo would otherwise leave a project in the run.
  - When a platform's project list cannot be loaded the filter cannot be verified there,
    so that is a warning rather than a guessed error.
- `--min-downloads N`: only scan projects whose platform total (`downloads` /
  `totalDownloads`) is at least N.
- `--updated-since WHEN` / `--updated-until WHEN`: only scan projects by **project last
  activity** (Modrinth `updated`, CurseForge `lastUpdated`), as an inclusive range.
  `WHEN` accepts `7d` / `2w` / `3mo` / `1y`, a date such as `2026-06-30` (an upper bound
  covers the whole day), or an ISO timestamp. Relative values are resolved before the run
  and the absolute window is logged, so a run stays reproducible.
  - A platform that cannot supply the requested metric is a usage error (exit 2) instead
    of silently scanning zero projects.
- `--version-types release,beta,alpha`: only patch releases of the given channel
  (Modrinth `version_type`, CurseForge `releaseType`).

### Changed

- **Breaking:** `--types` now accepts only the shared vocabulary — `mod`, `modpack`,
  `resourcepack`, `shader`, `datapack` — or `all`, and is case-insensitive. A value used to
  pass through to the platform unchanged, so a platform class slug such as `mc-mods` was
  accepted; an unknown value is now a usage error (exit 2) instead of silently selecting
  no projects.
- `--undo` rejects `--project` / `--exclude-project` / `--min-downloads` / `--updated-*` /
  `--version-types` (exit 2), the same way it already rejects `--target` / `--source`: a
  restore replays what the log recorded.
- The `--json` document's `filters` object now also reports `min_downloads`,
  `updated_since` / `updated_until` (resolved to absolute UTC instants) and
  `version_types`.
- The adapter interface: `Project` carries `downloads` and `updated` (filled by both built
  in adapters), and `Query` carries `version_types`, so the shared layer can filter by
  metrics and channel without knowing platform fields.
- The `--json` document gained a `filters` key (the project filter as given; `null` for
  `--undo`, which never selects projects).

### Fixed

- `--types datapack` now maps to CurseForge's `data-packs` class. It previously matched
  nothing there, because the vocabulary is Modrinth's and the platform slug differs.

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
