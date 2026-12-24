---
name: pacelab-coach
description: >-
  Compile de-identified bi-weekly Markdown reports for external AI coaches,
  validate and apply guarded single-JSON plan patches with two-step SHA-256
  confirmation on red flags, archive completed cycles, and update
  evidence_kb.yaml. Use for bi-weekly reviews or plan adjustments.
---

# PaceLab Coach & Evidence Loop

Keep external AI coaching suggestions bounded by deterministic safety rules.

## Steps

1. Export the bi-weekly Markdown summary (default `--no-notes` PII-safe mode):
   `../../scripts/pacelab coach export --output <report.md>`
2. Save any pasted external AI coach reply verbatim to a temporary file and validate without mutating `cycles/current.json`:
   `../../scripts/pacelab coach apply --file <reply.md> --json`
3. Review the validation output:
   - On parse errors, explain the exact formatting issue (exactly one ```json``` block required).
   - On `red_flag` ops (e.g., `> L30 + 2.0 km`, `> 90 min`, or removing a deload week), show the safe clamped value (`--safe-clamp`) and require explicit confirmation before passing `--confirm-sha256 <sha>`.
4. For end-of-cycle rollover, run `../../scripts/pacelab coach next-cycle --cycle-id <id> --goal <goal>` so `cycles/current.json` archives cleanly without touching `logs/`.
5. When updating `../../knowledge/evidence_kb.yaml`, preserve evidence tiers and citations and verify YAML parses cleanly.
