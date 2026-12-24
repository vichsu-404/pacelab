---
name: pacelab-coach-and-learn
description: >-
  Compile de-identified bi-weekly Markdown reports for external AI coaches,
  validate and apply guarded plan diffs with two-step SHA-256 confirmation on
  red flags, roll over to the next training cycle, and update evidence_kb.yaml.
  Use for bi-weekly reviews, AI plan adjustments, or sports-science Q&A.
---

# PaceLab Coach and Evidence Loop

Keep AI coaching suggestions strictly bounded by deterministic safety rules.

## Steps

1. Export the bi-weekly Markdown report (default `--no-notes` PII-safe mode):
   `uv run --directory <repo_root> pacelab --data-dir <data_dir> coach export --output <report.md>`
2. When the user pastes back an external AI coach reply, save it verbatim to a temporary file and run validation without modifying `cycles/current.json`:
   `uv run --directory <repo_root> pacelab --data-dir <data_dir> coach apply --file <reply.md> --json`
3. Inspect the validation response:
   - If `status == "error"`, explain the exact formatting issue and provide the re-prompt hint.
   - If any op is `red_flag` (for example `> L30 + 2.0 km` or removing a deload week), show the safe clamped alternative (`--safe-clamp`) and require explicit user confirmation before passing `--confirm-sha256 <sha>`.
4. For end-of-cycle rollover, run `pacelab coach next-cycle` so `cycles/current.json` archives cleanly without modifying `logs/`.
5. When updating `knowledge/evidence_kb.yaml`, keep evidence tiers and citations explicit and verify YAML parses cleanly with `pytest`.
