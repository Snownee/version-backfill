# version-backfill

[![CI](https://github.com/Snownee/version-backfill/actions/workflows/ci.yml/badge.svg)](https://github.com/Snownee/version-backfill/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.9%2B-blue)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

`version-backfill` is a small, dependency-free Python CLI for keeping Minecraft game
version tags in sync across mod-hosting platforms. It finds the releases that are still
missing the target version, shows exactly what would change, applies the change after
confirmation, and reads it back to verify — every platform is a small adapter
(Modrinth and CurseForge are built in).

It also changes **release types** (`beta` → `release`) for the newest publish of each
game version, per loader, without touching the game version tags at all — see
[Changing the release type](#changing-the-release-type-beta--release).

It only touches **metadata on releases that already exist**: version tags, and optionally
the release type. Nothing is re-uploaded, no files are modified, and no other project
metadata is sent.

> ⚠️ This tool writes to live project metadata. Always run `--dry-run` first, and read the
> [Verification](#verification) and [Caveats](#caveats) sections before using `--yes`.

## Requirements

- Python **3.9+**
- No third-party packages (standard library only)

## Installation

```powershell
# From a checkout, without installing (recommended for trying it out)
python run.py --help

# Install into the current environment, providing the `version-backfill` command
python -m pip install .

# Isolated install
pipx install .
```

After installation both entry points work from any directory:

```powershell
version-backfill --help
python -m version_backfill --help
```

For development, use an editable install so `src/` changes take effect immediately:

```powershell
python -m pip install -e .
```

## Quick start

`--target` (the version to add) and `--source` (the version — or comma separated versions —
that count as "already supported") are mandatory: what "up to date" means is
project-specific, so the tool does not guess.

```powershell
# 1. Preview: fingerprint every request, send nothing
version-backfill --target 1.21.4 --source 1.21.3 --dry-run

# 2. Apply after an interactive confirmation
version-backfill --target 1.21.4 --source 1.21.3

# 3. Cautious first run: only the first few releases
version-backfill --target 1.21.4 --source 1.21.3 --limit 2 --dry-run

# 4. Only one platform
version-backfill --platform modrinth --target 1.21.4 --source 1.21.3

# 5. Add several versions at once (comma separated or repeated flag)
version-backfill --target 1.21.4,1.21.5 --source 1.21.3 --dry-run

# 6. Non-interactive (a token must already be configured)
version-backfill --target 1.21.4 --source 1.21.3 --yes

# 7. Changed your mind? Restore what an earlier run wrote (see "Undoing a run")
version-backfill --undo logs/version_backfill/20261211-041714-68548.jsonl --dry-run

# 8. Upgrade the release type of the newest beta per game version and loader
version-backfill --source 1.19.2 --version-types beta --set-version-type release --dry-run

# 9. Same, but only for betas that have been out for at least two months
version-backfill --source 1.19.2 --version-types beta --set-version-type release --min-age 2mo --dry-run
```

A platform whose credentials are missing is skipped with a warning; the run fails only if
no platform is left. The default project type is `mod`; use `--types all` for every type.

## Options

| Option | Description |
|---|---|
| `--version` | Print the version and exit |
| `--platform all\|modrinth\|curseforge` | Platform to process (default `all`) |
| `--target` | **Required unless `--undo`.** Version to add; repeatable or comma separated |
| `--source` | **Required unless `--undo`.** Versions treated as already supported, comma separated |
| `--limit N` | Only process the first N releases (default: no limit) |
| `--json` | Print one JSON document on stdout (progress moves to stderr) |
| `--undo LOG` | Restore the tags recorded in `LOG` instead of backfilling |
| `--force` | With `--undo`: restore even if the release changed since the original write |
| `--types` | Project type: `mod`, `modpack`, `resourcepack`, `shader`, `datapack` (default `mod`); `all` means every type |
| `--project` | Only handle these projects: ID, slug or title; prefix `modrinth:` / `curseforge:` to pin a platform |
| `--exclude-project` | Leave these projects alone (same syntax as `--project`) |
| `--min-downloads N` | Only handle projects with at least N downloads (the platform's project total) |
| `--updated-since WHEN` | Only handle projects active at or after WHEN: `7d` / `2w` / `3mo` / `1y`, `2026-06-30`, or an ISO timestamp |
| `--updated-until WHEN` | Only handle projects active at or before WHEN (same formats); combine with `--updated-since` for a range |
| `--version-types` | Only handle releases of these channels: `release` / `beta` / `alpha` (default: all); with `--set-version-type` it names the channel(s) to upgrade **from** |
| `--set-version-type TYPE` | Change the release type instead of adding version tags: upgrade the newest publish of every (game version, loader) to `release` / `beta` / `alpha`, leaving the game version tags untouched; `--target` is not allowed and `--source` is required |
| `--min-age WHEN` | With `--set-version-type`: only upgrade the newest publish once it is at least this old — `2mo` / `3w` / `1y`, or a date such as `2026-10-11` (published on or before that day) |
| `--dry-run` | Only print the requests that would be sent |
| `--yes` | Skip the interactive confirmation |
| `--log` / `--no-log` | Whether to write the operation log (on by default) |
| `--log-file` | Log path; defaults to `logs/version_backfill/<time>-<pid>.jsonl` |
| `--lang auto\|en\|zh` | Message language (default `auto`: system locale, English fallback) |
| `--modrinth-user` / `--modrinth-statuses` / `--modrinth-token-file` | Modrinth only |
| `--curseforge-role` / `--curseforge-statuses` / `--curseforge-token-file` | CurseForge only |
| `--curseforge-cookie-file` / `--curseforge-user-agent` | CurseForge only: reuse a browser session that passed Cloudflare (`CURSE_COOKIE` / `CURSE_USER_AGENT` are the environment fallbacks) |
| `--curseforge-browser` | CurseForge only: open a Chromium-based browser window, let you pass Cloudflare there, and use that session (takes precedence over cookie files) |
| `--curseforge-environment auto\|preserve\|client\|server\|both` | CurseForge environment policy; with `--set-version-type`, `client` / `server` / `both` are the only values that add an environment to a file that has none |

### Selecting projects

Three kinds of filter decide what is scanned: `--types` (the shared kind vocabulary, so
the same value means the same thing on every platform), the project filters (names,
downloads, activity window), and `--version-types` (the release channel). None of them
widens what is written: a release is still only touched when it already carries a
`--source` version and lacks a `--target` one.

`--project` keeps only the projects you name, `--exclude-project` drops the ones you name.
Both accept an ID, a slug or a title, matched case-insensitively. A bare value is matched
on every platform; the platform prefix pins it, which is what an ID needs
(`--project modrinth:AbC12345`), while a slug usually works bare because the same project
tends to use the same slug on both platforms. Repeat the option or separate values with
commas.

Two project metrics narrow the scan further, and both platforms supply them:

- `--min-downloads N` — the platform's project total (`downloads` on Modrinth,
  `totalDownloads` on CurseForge).
- `--updated-since WHEN` / `--updated-until WHEN` — **project last activity**: Modrinth's
  `updated` and CurseForge's `lastUpdated`, the last time the project entry itself
  changed. That is close to, but not the same as, "the last time a file was published":
  CurseForge also exposes `dateLastReleasedFile`, while Modrinth has no project-level
  equivalent, so the shared option deliberately means "activity", not "release".
  - Both bounds are inclusive and together form a range; a bare date used as an upper
    bound covers that whole day. Times are compared in UTC.
  - `WHEN` accepts `7d` / `2w` / `3mo` / `1y` (counting back from now), a date like
    `2026-06-30`, or an ISO timestamp. Relative values are resolved before the run and the
    absolute window is what gets logged, so a run stays reproducible.

`--version-types` filters releases rather than projects: only releases of the given
channel (`release`, `beta`, `alpha`) are considered — Modrinth's `version_type`,
CurseForge's `releaseType` (1/2/3). With `--set-version-type` the same flag instead names
the channel(s) to upgrade **from**. `--min-age` belongs to the same release-level group and
narrows promotion further (see
[Changing the release type](#changing-the-release-type-beta--release)). Both compose with
the project filters above.

A name that matches no project anywhere is a usage error (exit 2) rather than a silent
no-op, because "nothing needed changing" is the most expensive way for a tool that writes
live metadata to be wrong. The same applies to a metric a platform cannot supply: the run
fails instead of quietly filtering that platform down to zero. When a platform's project
list could not be loaded, the filter cannot be verified there and the run warns instead of
guessing. The number of projects kept is printed, written to the operation log and echoed
in `--json` (`filters`).

## Changing the release type (beta → release)

A second operation reclassifies releases that were published as `beta` once they have
proven themselves: it upgrades the **release type** (`version_type` / `releaseType`) and
leaves the game version tags exactly as they are.

```powershell
# Preview: the newest beta for 1.19.2, per project and loader
version-backfill --source 1.19.2 --version-types beta --set-version-type release --dry-run

# After confirming the list
version-backfill --source 1.19.2 --version-types beta --set-version-type release

# One project, and only the first few releases
version-backfill --project create --source 1.19.2 --version-types beta `
  --set-version-type release --limit 3

# Only after the newest beta has been out for two months
version-backfill --source 1.19.2 --version-types beta `
  --set-version-type release --min-age 2mo
```

`--target` is rejected in this mode (there is nothing to add), and `--undo` refuses the
flag. Only upgrades are allowed — `alpha < beta < release` — so a slip of the keyboard
cannot turn a batch of releases back into betas.

**What gets picked.** For every project, every `--source` game version and every loader
(the vocabulary is `forge`, `fabric`, `neoforge`, `quilt`, `rift`, `liteloader`; exact,
case-insensitive match, so `forge` and `neoforge` never merge, and a release with no
recognizable loader — a datapack, say — forms its own stream), only the **newest
publish** is considered. If that one is already the target type, the stream is skipped:
an older beta is never resurrected. One publish can be the newest for several
versions/loaders and is still written once; `--json` reports it as `latest_for`.

`--min-age WHEN` adds a waiting period: the newest publish is only upgraded once it is at
least that old. It takes the same `WHEN` forms as `--updated-*` — `2mo` / `3w` / `1y`
counting back from the run, or a date such as `2026-10-11` (published on or before that
day) — and is resolved to an absolute cut-off before the run, so the log and `--json`
(`filters.min_age`) record what was really applied. A stream whose newest publish is newer
than the cut-off is skipped as a whole (`published_too_recent`), never downgraded to an
older beta that happens to be old enough: a fresh beta means the stream is still active.
`--min-age` is promotion-only; in a tag backfill it exits 2 instead of being silently
ignored.

Nothing is dropped silently. The scan prints one line per (game version × loader) with
how many publishes it saw, how many became candidates, and why the rest were left alone
(`already release`, `newest is another type`, `newest is newer than <date>`,
`no publish date`).

**What is guaranteed.** The game version tag list is never modified:

- Modrinth is a partial `PATCH`: the body contains `version_type` and nothing else.
- CurseForge's `update-file` replaces the whole object, so the tag IDs read at scan time
  are sent back verbatim — including environment and loader entries. The adapter never
  re-derives them, because that is the only place a tag could silently change.
- The one exception is a file that has **no** environment tag at all: CurseForge now
  refuses any `update-file` without one. Such a file fails with an explanation by default;
  `--curseforge-environment client|server|both` is the explicit opt-in that adds that tag
  (the scan listing and the operation log name it as `adds environment: …`). That write
  does change the tag set, and CurseForge will not let a later `--undo` remove the
  environment again.
- Right before writing, the release is read again. If a newer publish appeared, or the
  tags changed since the scan, the write is skipped (`no_longer_latest` /
  `changed_since_scan`): CurseForge would otherwise overwrite a fresh edit with a stale
  snapshot.
- After writing, verification requires the new type **and** the planned tag set —
  equality, not "contains". A dropped tag fails the run and the exit code is non-zero.

`--undo` replays the recorded previous type, so a promotion is as reversible as a tag
backfill, and the same safety net applies: a release whose type or tags were changed
afterwards is skipped unless `--force` is given.

## Credentials

| Platform | Environment variable | Scope needed |
|---|---|---|
| Modrinth | `MODRINTH_TOKEN` | `USER_READ` to list projects, `VERSION_WRITE` to patch versions |
| CurseForge | `CURSE_TOKEN` | Author backend token (project listing + `update-file`) |

If the Modrinth token lacks `USER_READ`, pass `--modrinth-user <username>` so the tool
knows whose projects to scan.

A token is never accepted as a command-line *value* — that would put it in shell history,
the process list and CI logs. There are two supported sources:

```powershell
# 1. Environment variable (the usual choice, and what CI secrets give you)
$env:MODRINTH_TOKEN = "..."

# 2. A file, for secrets mounted as files (Docker/K8s) or to keep the token out of the
#    environment entirely. The explicit flag wins over the environment variable.
version-backfill --modrinth-token-file C:\secrets\modrinth.txt ...
```

The file is read as UTF-8 (a BOM and a trailing newline are tolerated), and an unreadable
or empty file is a usage error (exit code 2) rather than a silently skipped platform.
The tool never logs a token; CurseForge's account line records a short irreversible
fingerprint instead (so you can tell which token a run used). It also never *asks* for a
token interactively: a missing token is an error, not a prompt.

### CurseForge behind Cloudflare

CurseForge's website upload API (`minecraft.curseforge.com/api/...`) is sometimes
answered with a Cloudflare "Just a moment..." challenge instead of the JSON response. This
is intermittent and is not a token problem: the author backend can be reachable while the
site API is challenged. The HTTP layer retries challenge responses with exponential
backoff and jitter (including `update-file`, because a challenge means the write was not
processed); plain 403s and 5xx write responses are still never retried.

If the challenge persists, reuse a browser session that has passed it:

1. Open `https://minecraft.curseforge.com/api/game/versions` in a browser and let the
   Cloudflare check finish.
2. In the browser's developer tools, copy the request's `Cookie` header (for example
   `cf_clearance=...; __cf_bm=...`) into a file, and note the request's `User-Agent`.
3. Run with both, so the clearance cookie matches the browser that earned it:

```powershell
version-backfill --platform curseforge --target 26.4.1 --source 26.4 `
  --curseforge-cookie-file C:\secrets\curseforge-cookie.txt `
  --curseforge-user-agent "Mozilla/5.0 (...)"
```

`--curseforge-cookie-file` wins over `CURSE_COOKIE`, and `--curseforge-user-agent` wins
over `CURSE_USER_AGENT`. The cookie is never logged; it expires on Cloudflare's schedule,
so repeat the browser step when it stops working.

Or let the tool open the window itself:

```powershell
version-backfill --platform curseforge --target 26.4.1 --source 26.4 --curseforge-browser
```

It starts an installed Chrome, Edge, Brave or Chromium with a **throwaway profile**
(never the normal browser profile), waits while you pass the check in the visible
window, reads the cookies and User-Agent over the local DevTools connection, then closes
the window and deletes the profile. It waits up to `CURSEFORGE_BROWSER_TIMEOUT` seconds
(default 180); set `CURSEFORGE_BROWSER` if the browser is not found automatically. The
session is kept in memory only and is never logged.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Everything planned was applied and verified; or nothing needed changing; or the run was cancelled (dry-run included) |
| `1` | A runtime failure: no usable platform, no target version on any platform, or at least one write/verification failure |
| `2` | Usage error (bad or missing arguments, unreadable log) |

`--undo` follows the same table: releases skipped by the safety net are reported but do
not make the run fail, while a write or verification that fails does.

## Verification

`game_versions` (Modrinth) and `gameVersions` (CurseForge) are **whole-list replacement**
fields. A naive check — "is the target version there now?" — would happily pass a write
that dropped the release's other version tags. So verification reads the release back and
requires **every planned tag to be present**, where "planned" is the union of the tags that
were already there and the tags being added. A read-back that is missing anything is
reported as `verification_failed` and makes the run exit non-zero.

If a platform's index lags, a write can succeed while the read-back still lags; the tool
retries for a few seconds and then reports it rather than pretending it worked.

## Undoing a run

Every apply run records, for each release, the exact tag list it is about to replace. So a
run can be rolled back from its own log:

```powershell
# Look at what would be restored
version-backfill --undo logs/version_backfill/<time>-<pid>.jsonl --dry-run

# Restore after confirmation
version-backfill --undo logs/version_backfill/<time>-<pid>.jsonl

# One platform only
version-backfill --undo <log> --platform modrinth
```

What it does, and does not do:

- Only releases that the run **actually attempted to write** are restored. Candidates that
  were merely planned — a run you cancelled, or one that failed before writing — are
  ignored, because nothing on the platform changed.
- Restoring means sending back the tag list recorded *before* the original write. Nothing
  is re-uploaded and no files are touched. Verification requires the read-back to equal
  that recorded list exactly, not merely to contain it.
- **Safety net:** if a release no longer looks like it did immediately after the original
  write — a tag was added or removed by someone else in the meantime — it is skipped with
  a warning. Restoring it anyway would silently throw that change away, so that needs
  `--force`.
- Logs written by versions that predate this feature have no recorded restore payload.
  Modrinth is still restored exactly; CurseForge falls back to looking the version IDs up
  by name, preferring the type used at write time.
- `--project` / `--exclude-project` are rejected with `--undo`: a restore replays exactly
  what the log recorded, so a project filter there could only be a silent no-op.
- `--undo` writes its own operation log, so a rollback is auditable too.

## Machine-readable output

`--json` turns the run into a single JSON document on **stdout**. Everything a human would
read — progress lines, warnings, the confirmation prompt — moves to stderr, so `| jq` (or a
CI step) always receives one valid document and nothing else:

```powershell
version-backfill --target 1.21.4 --source 1.21.3 --dry-run --json | jq .totals
version-backfill --undo <log> --json --yes | jq '.platforms[].releases[] | select(.result != "success")'
```

The document describes both `apply` and `--undo` runs:

```json
{
  "version": "0.9.0",
  "mode": "apply",
  "operation": "game_versions",
  "channel": null,
  "dry_run": false,
  "ok": false,
  "exit_code": 1,
  "log": "C:\\...\\logs\\version_backfill\\20261211-041714-68548.jsonl",
  "source": null,
  "targets": ["1.21.4"],
  "sources": ["1.21.3"],
  "filters": {
    "project": ["demo"],
    "exclude_project": [],
    "min_downloads": null,
    "updated_since": null,
    "updated_until": null,
    "version_types": [],
    "min_age": null
  },
  "truncated": null,
  "warnings": ["Modrinth: MODRINTH_TOKEN is required, or name the account with --modrinth-user"],
  "totals": {"releases": 2, "success": 1, "failed": 1, "skipped": 0, "planned": 0, "pending": 0},
  "platforms": [
    {
      "key": "modrinth",
      "title": "Modrinth",
      "account": "someone (AbCdEf12)",
      "status": "ready",
      "targets": {"available": ["1.21.4"], "missing": []},
      "counts": {"success": 1, "failed": 1, "skipped": 0, "planned": 0, "pending": 0},
      "releases": [
        {
          "project_id": "proj-1",
          "project": "Demo",
          "release_id": "v1",
          "release": "1.0",
          "url": "https://modrinth.com/mod/demo/version/1.0",
          "field": "game_versions",
          "from": ["1.21.3"],
          "to": ["1.21.3", "1.21.4"],
          "latest_for": [],
          "published": null,
          "note": null,
          "result": "success",
          "verified": true,
          "error": null,
          "reason": null
        }
      ]
    }
  ]
}
```

Reading it:

- `exit_code` is the process exit code and `ok` is `exit_code == 0`, so a script does not
  have to re-derive success from the body.
- `operation` says which field the run changes: `game_versions` (backfill) or
  `version_type` (release-type upgrade); `channel` is the target type in the latter case
  and `null` otherwise.
- `releases[].field` matches `operation`, and `from` / `to` describe **that field** — for a
  channel change they are one-element lists such as `["beta"]` → `["release"]`.
- `releases[].latest_for` lists the `(game version, loader)` pairs a promotion was the
  newest publish for (empty for tag runs).
- `releases[].published` is that publish's timestamp (UTC ISO), i.e. what `--min-age`
  judged; `null` for tag runs and for entries without a publish date.
- `releases[].note` carries anything the human listing said that a script may care about —
  today that is `adds environment: Client+Server` when a promotion also adds the
  environment tag CurseForge requires; `null` otherwise.
- `platforms[].scan` (promotion only) reports the scan per game version and loader:
  `published`, `candidates`, and one key per skip reason.
- `releases[].result` is one of `planned` (dry-run), `success`, `submitted` (written but the
  read-back was unavailable), `verification_failed`, `error`, or `skipped` — with a
  machine-readable `reason` (`truncated`, `changed_since_write`, `no_adapter`,
  `no_restore_payload`, `read_failed`).
- `from` is the tag list recorded before this run's write, `to` what it writes.
- `filters` echoes every selection filter: the project names as given, `min_downloads`,
  the release `version_types`, and the resolved absolute `updated_since` / `updated_until`
  / `min_age` (UTC, so a `7d` or `2mo` in the command line becomes a fixed instant). Unset
  keys are `null` or an empty list. `--undo` never selects projects, so there the whole
  object is `null`.
- The document is pure ASCII (`\uXXXX` escapes for non-English text), so a console or pipe
  with a legacy encoding cannot corrupt it — a real risk on Windows.
- Usage errors that argparse catches before the run starts (missing `--target`, ...) still
  print to stderr and exit 2 without a document, so validate them separately.

## Operation log

Enabled by default; every run writes one JSON Lines file:

- Default path: `logs/version_backfill/<time>-<pid>.jsonl` (relative to the current directory).
- `--log-file <path>` overrides it, `--no-log` disables it.
- Records `session_start` (mode, platforms, target/source versions), `targets_resolved` /
  `target_missing`, `platform_scan`, `candidate` (current tags, planned tags, payload and
  the `revert` payload that `--undo` replays), `apply_start` / `apply_result`, and
  `session_end`.
- Dry-runs are logged too: `mode` is `dry-run` and no apply events appear.
- No token is ever logged; payloads contain only version IDs and file IDs. The account
  name/id **is** logged, so treat the log as private data.
- If the log cannot be opened or written, a warning goes to stderr and logging stops
  without affecting the main flow.

Example:

```json
{"time":"2026-12-11T02:35:00+08:00","event":"apply_result","platform":"curseforge","release_id":"7886513","result":"success","verified":true}
```

## Design

```
src/version_backfill/
  __main__.py            python -m version_backfill
  cli.py                 Shared flow: parse args, collect, display, confirm, write, summarize
  http.py                JSON / multipart requests, rate-limit retries
  i18n.py                Message catalog (English/Simplified Chinese) and language detection
  models.py              Project / Release / Candidate / Query / ChannelState
  report.py              Structured run result (the --json document)
  promotion.py           Release-type rules: newest publish per (version, loader)
  selection.py           Project selection (names, downloads, activity window)
  util.py                Small shared parsers (comma lists, project types, dedupe)
  undo.py                Reading an operation log back into restore entries
  _version.py            Single source of the version number
  platforms/
    base.py              PlatformAdapter interface
    registry.py          Platform registry
    modrinth.py          Modrinth adapter
    curseforge.py        CurseForge adapter
tests/                   unittest suite (standard library only)
run.py                   Run from a checkout without installing
```

An adapter implements:

- `write_versions(project_id, release_id, payload)`: send one tag write
- `read_versions(project_id, release_id, hint_ids)`: read the current tags back
- `request_summary(candidate)`: one-line description of that write, for `--dry-run`
- `prepare()`: validate credentials and return an account description
- `projects()`: list the projects of the account
- `candidates(project, query)`: find the releases that need tags
- optionally `add_arguments(parser)` / `validate_args(args)` for its own flags, and
  `known_versions()` to pre-check which tags the platform knows

Release-type support is a second, optional set of primitives (`supports_channels = True`):
`channel_candidates()` (selection itself lives in `promotion.py`, adapters only map rows),
`write_channel(project_id, release_id, channel, tag_ids)`, `read_release()` and
`channel_request_summary()`. `apply`, verification, the pre-write recheck and `--undo` are
built on top of them, so the whole flow is inherited the same way tag backfill is.

Shared code knows nothing about platform-specific flags: each adapter declares them,
validates them (raising `UsageError`, which the CLI turns into exit code 2) and reads them
from the parsed arguments itself. `Query` only carries what every platform understands —
the target and source versions, and the target channel in promotion mode. `apply`,
verification and `--undo` are built on the two
write/read primitives, so a platform that can write and read back gets rollback for free.

**Platforms run in parallel.** Each platform does its own `prepare()`, project listing,
candidate scan, writes and `--undo` restores in its own thread, so a run waits for the
slower platform rather than for both in turn. While the scan and the write run, each
platform gets one progress line naming the item being worked on
(`[CurseForge] 23/28 · Jade 🔍 · 3 candidate(s)`, `[CurseForge] writing 2/4 · Jade 🔍 /
[Fabric 26.1.X] 26.1.11`), redrawn in place under a lock so the two threads cannot
overwrite each other; per-release result blocks are printed through the same board, so they
scroll above it instead of breaking the redraw. The line is only drawn on a real terminal,
so pipes, CI and `--json` (where it goes to stderr like the rest of the human output) stay
free of escape codes. The phases are barriers — list every platform, validate the
selection, scan, confirm, write — which is what keeps "a typo fails before anything is
scanned" and "one confirmation covers the whole run" true. The platform order in the
listing, in `--json` and in the summary is unchanged, and a single `--platform` run stays
on one thread.

## Caveats

- If a target version does not exist on a platform's version catalog, it is reported and
  skipped (dry-run will not put it into the payload either) and does not count as a
  failure. The command exits non-zero only when **no** platform knows any target version.
- CurseForge's author backend API is internal and undocumented; if it changes, the adapter
  reports a clear error instead of guessing. Treat CurseForge support as best-effort.
- CurseForge's `gameVersions` is replace-whole-list and an environment (Client/Server) is
  mandatory since 2026-07-15; the adapter adds them automatically (`auto` infers them from
  the Modrinth project and falls back to both).
- The CurseForge backend filters `gameVersions` with "any match", so the adapter asks for
  the union of the source version IDs and then excludes non-matching releases locally.
- Promotion is scoped by **publish time**: a version whose `date_published` was backdated
  (Modrinth lets authors set it) can stop being "the newest". `scheduled` versions and
  drafts are not counted as published, so they never win the race.
- Verification compares against the tag list the API returned *before* writing. If that
  list were ever truncated by the backend, a post-write check could not detect it.

## Development

```powershell
python -m pip install -e .
python -m unittest discover -s tests -t . -v
```

The suite uses only `unittest` and `unittest.mock` — no network, no fixtures to install.
CI runs it on Python 3.9–3.14, on Linux and Windows.

### Releasing

A release is a tag. Pushing one makes the
[release workflow](.github/workflows/release.yml) run the tests, build the sdist and wheel,
and publish a GitHub release:

```powershell
git tag -a v0.12.0 -m "v0.12.0: parallel platforms, live progress"
git push origin v0.12.0
```

- The notes are the matching `## [x.y.z]` section of [CHANGELOG.md](CHANGELOG.md), prefixed
  with the `pipx install` line for that tag; edit the release on GitHub if you want a
  hand-written intro (as v0.5.0 and v0.7.0 have).
- A tag containing a hyphen (`v0.13.0-rc1`) is published as a pre-release.
- Re-running the workflow by hand (`workflow_dispatch` with the tag as input) updates the
  existing release and re-uploads the assets instead of creating a second one.
- Keep `_version.py` and the changelog in step with the tag: that number is what the built
  package and `--version` report.

Newer than this file is the [changelog](CHANGELOG.md): it records what changed in each
version, including the **breaking** CLI changes between them.

Bug reports and pull requests are welcome at
[github.com/Snownee/version-backfill](https://github.com/Snownee/version-backfill/issues).
Please run the test suite (and keep it green) before opening a PR.

## License

MIT — see [LICENSE](LICENSE).
