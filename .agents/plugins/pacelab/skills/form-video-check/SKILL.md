---
name: pacelab-form-video-check
description: >-
  Phase 4 placeholder skill for analyzing 10-second 60/120 fps side or rear
  treadmill running clips captured on Pixel Camera and logging stride metrics
  into logs/form_checks.jsonl. Use when the user uploads a running form clip.
---

# PaceLab Form Video Check (Phase 4)

Analyze a short treadmill clip for objective running mechanics trends.

## Steps

1. Confirm clip properties: 60/120 fps preferred, ~10 seconds steady-state running, side view (overstriding, trunk lean, vertical oscillation) or rear view (hip drop, foot progression).
2. Extract only de-identified numeric metrics (overstriding score/deg, trunk lean deg, vertical bounce mm, cadence spm) and annotated snapshot path. Do not commit raw video binaries to the Git data repo.
3. Validate and append the structured record to `logs/form_checks.jsonl` via Pydantic `FormCheckRecord` (`extra="forbid"`).
4. Frame findings as cautious single-session cues paired with `GCT` / cadence drift trends from `Progress`, never as medical diagnoses.
