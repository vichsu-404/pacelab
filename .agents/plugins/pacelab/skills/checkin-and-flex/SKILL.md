---
name: pacelab-checkin-and-flex
description: >-
  Log morning symptom check-ins, fasting weight, RHR/HRV, manual runs,
  leg-strength sessions, overtime schedule flex decisions, and undo or delete
  accidental records using PaceLab append-only tombstones. Use when the user
  pastes a @pacelab-sync string or reports daily training logs.
---

# PaceLab Check-in, Flex, and Undo

Persist daily records through the CLI with strict Pydantic validation. Never interpolate raw JSON inside shell `echo`; write a temp file and pass `--file`.

## Steps

1. Parse the user's message or `@pacelab-sync` payload into one of:
   - Morning check-in (`symptom_score`, `sharp_pain`, `weight`, `rhr`, `hrv`, `pause_reason`, `leg_strength`)
   - Activity log (`treadmill`, `outdoor_benchmark`, `outdoor_other`, `strength`) — never pass `--distance-km` for `treadmill`
   - Delete or undo request (`record_id` or last record)
2. Execute the matching CLI command:
   - Check-in: `uv run --directory <repo_root> pacelab --data-dir <data_dir> log checkin --file <tmp.json> --json`
   - Run / strength: `uv run --directory <repo_root> pacelab --data-dir <data_dir> log run --file <tmp.json> --json`
   - Delete specific record: `uv run --directory <repo_root> pacelab --data-dir <data_dir> log delete <record_id> --json`
   - Undo most recent record: `uv run --directory <repo_root> pacelab --data-dir <data_dir> log undo --json`
3. Run `status` to recompute today's deterministic plan and active flags:
   `uv run --directory <repo_root> pacelab --data-dir <data_dir> status --json`
4. Report the updated decision (Plan A/B/C/D or rest protection), weekly budget, and active flags in plain Traditional Chinese.
