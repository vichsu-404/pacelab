---
name: pacelab-form
description: >-
  Analyze 10-second 60/120 fps side or rear treadmill running clips captured on
  Pixel Camera and log de-identified running-form metrics to
  logs/form_checks.jsonl (Phase 4 workflow). Use when the user uploads a
  running form video clip.
---

# PaceLab Form Video Check (Phase 4)

Inspect short treadmill video clips for objective stride mechanics trends alongside watch `GCT` and cadence drift.

## Steps

1. Verify clip requirements: 60/120 fps preferred, ~10s steady-state running, side view (overstriding, trunk lean, vertical bounce) or rear view (hip drop, foot progression).
2. Extract only de-identified numeric metrics (`overstriding_deg`, `trunk_lean_deg`, `vertical_bounce_mm`, `cadence_spm`) and optional annotated snapshot path. Do not commit raw video binaries into the Git data repo.
3. Validate and append via `FormCheckRecord` (`extra="forbid"`) inside `logs/form_checks.jsonl` using `../../scripts/pacelab` data directory conventions.
4. Frame cues conservatively as single-session observations paired with multi-week `GCT` / cadence trends, never as medical diagnoses.
