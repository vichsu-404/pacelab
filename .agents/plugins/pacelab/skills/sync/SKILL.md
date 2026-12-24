---
name: pacelab-sync
description: >-
  Audit Garmin Personal API credentials and sync recent running activities,
  health metrics, and Open-Meteo weather into the runner's private PaceLab data
  repository. Use when the user asks to sync Garmin data, check API token
  permissions, or backfill history.
---

# PaceLab Sync

Run credential audits and deterministic data synchronization through the PaceLab CLI.

## Steps

1. Audit credentials first without exposing secrets:
   `uv run --directory <repo_root> pacelab --data-dir <data_dir> sync --audit-only --json`
2. Verify directory permissions (`0700` on `~/.config/garmin/`) and file permissions (`0600`). Confirm no symlink is used and report tokens only as `[REDACTED len=N]`.
3. If `garmin` optional dependencies are installed and credentials are valid, execute:
   `uv run --directory <repo_root> pacelab --data-dir <data_dir> sync --json`
4. Summarize synced runs (omitting treadmill distance and pace), health updates, and any provisional Open-Meteo weather flags.
5. Refresh the dashboard snapshot when requested:
   `uv run --directory <repo_root> pacelab --data-dir <data_dir> ui --output <artifact_path>`
