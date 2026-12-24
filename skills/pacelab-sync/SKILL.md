---
name: pacelab-sync
description: >-
  Audit Garmin Personal API credentials and file permissions without leaking
  secrets, and synchronize recent Garmin activities, health metrics, and
  Open-Meteo weather into the runner's private PaceLab data repo. Use when the
  user asks to sync Garmin or check API credentials.
---

# PaceLab Sync & Credential Audit

Audit credentials and run data synchronization safely through the PaceLab CLI.

## Steps

1. Always audit credentials first without printing secrets:
   `../../scripts/pacelab sync --audit-only --json`
2. Confirm `~/.config/garmin/` uses `0700` on the directory and `0600` on files, with no symlinks. Report tokens strictly as `[REDACTED len=N]`.
3. When live Garmin dependencies (`garmin` extra) and Personal API credentials are configured, run:
   `../../scripts/pacelab sync --json`
4. Summarize synced activities (omitting wrist-estimated treadmill distance/pace), health metric updates, and any provisional Open-Meteo weather entries.
