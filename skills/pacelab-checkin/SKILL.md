---
name: pacelab-checkin
description: >-
  Log morning symptom check-ins, fasting weight, RHR/HRV, manual runs,
  leg-strength sessions, overtime schedule flex decisions, and undo or delete
  accidental records via append-only tombstones. Use when the user pastes a
  @pacelab-sync payload or reports daily running logs.
---

# PaceLab Check-in, Flex & Undo

Record daily events through `../../scripts/pacelab` so strict Pydantic validation (`extra="forbid"`) and append-only tombstones stay intact. Never interpolate raw JSON inside shell `echo`; write a temp file and pass `--file`.

## Steps

1. Classify the user's message or `@pacelab-sync` payload:
   - Check-in (`symptom_score`, `sharp_pain`, `weight`, `rhr`, `hrv`, `pause_reason`, `leg_strength`)
   - Activity (`treadmill`, `outdoor_benchmark`, `outdoor_other`, `strength`) — never pass `--distance-km` for `treadmill`
   - Undo or delete (`op: "delete"`, `target_id`, or "undo last")
2. Execute the matching command:
   - Check-in: `../../scripts/pacelab log checkin --file <tmp.json> --json`
   - Run / strength: `../../scripts/pacelab log run --file <tmp.json> --json`
   - Delete specific record: `../../scripts/pacelab log delete <record_id> --json`
   - Undo most recent record: `../../scripts/pacelab log undo --json`
3. Recompute today's decision immediately:
   `../../scripts/pacelab status --json`
4. Reply concisely in Traditional Chinese with the updated plan (Plan A/B/C/D or rest protection), weekly run/strength budget, and any triggered flags.
