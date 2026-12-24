---
name: pacelab-dashboard
description: >-
  Initialize a private PaceLab data repository (taipei-hm-office-worker or
  general-runner preset), compute today's deterministic status, and render the
  standalone single-file HTML running dashboard. Use when the user asks to set
  up PaceLab, inspect their current training status, or open the interactive UI.
---

# PaceLab Dashboard & Setup

Initialize the runner's private data directory and render the single-file interactive HTML dashboard.

## Steps

1. If the runner has not initialized their private data repo yet, ask which preset fits them (`taipei-hm-office-worker` for 52-week Taipei Half Marathon with plantar watch, or `general-runner` for RHR/HRV + general lower-limb soreness), then run:
   `../../scripts/pacelab init --preset <preset> --json`
2. Check current deterministic status (`active_flags`, `symptom_gate`, `l30`, `recovery`, `load`, `weekly_budget`, and `7d/30d/90d` volume windows):
   `../../scripts/pacelab status --json`
3. Render the dashboard HTML artifact:
   - Live data: `../../scripts/pacelab ui --output <artifact_path> --json`
   - Demo preview: `../../scripts/pacelab ui --demo --output <artifact_path> --json`
4. Share the generated standalone `.html` artifact path with the user and briefly summarize today's decision and active flags.
