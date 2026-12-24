# PaceLab

Personal running training control plane, dual-track analytics engine, and Antigravity plugin.

## Architecture

- **Public Repo (`pacelab`)**: deterministic Python engine (`bTRIMP`, `L30` spike lock, `EF` / `Pa:Hr` durability, `CTL/ATL/TSB`, flexible `symptom_watch` recovery gate), CLI, single-file HTML dashboard template, knowledge base (`knowledge/evidence_kb.yaml`), starter presets, and Antigravity plugin bundle (`.agents/plugins/pacelab/`).
- **Private Data Repo (BYOK `my-run-data`)**: athlete config, active/archived cycles, append-only JSONL logs with **tombstone Undo/Delete**, de-identified per-second stream archives, and bi-weekly reports.

## Key Capabilities

1. **Dual-Track Data Integrity**: indoor treadmill distance/pace from watch estimates are rejected at the Pydantic schema boundary (`extra="forbid"`). Outdoor GPS runs are tracked separately, and fixed park routes feed `EF` & `Pa:Hr`.
2. **Undo / Delete Everywhere**: accidental leg-strength taps, manual runs, or check-ins append an auditable tombstone (`op: "delete"`) to `logs/*.jsonl` via `pacelab log delete <id>` or `pacelab log undo`.
3. **Flexible Recovery Model (`symptom_watch`)**:
   - `taipei-hm-office-worker` preset: strict injury watch (`mode: "injury_watch"`, `site: "plantar"`, yellow `>=2`, red `>=4`, 72h sticky, 7-day `<=1` cooldown).
   - `general-runner` preset: general recovery model (`mode: "general"`, yellow soreness `>=4`, red `>=6` or sharp localized pain, backed by personal 60-day RHR & HRV baselines).
4. **Bi-Weekly AI Coach Loop**: compiles PII-masked Markdown (`--no-notes` default), enforces a single JSON patch block, blocks red-line distance spikes (`> L30 + 2.0 km`), and requires `--confirm-sha256` or `--safe-clamp`.

## Quickstart

```bash
uv sync --extra dev

# Optional live Garmin Personal API dependencies
# uv sync --extra garmin

# Initialize a local private data repository
uv run pacelab init --preset taipei-hm-office-worker --data-dir ./my-run-data
# Or for runners without plantar fasciitis history:
uv run pacelab init --preset general-runner --data-dir ./my-run-data

# Daily workflow
uv run pacelab --data-dir ./my-run-data log checkin --symptom-score 0 --weight 72.3 --rhr 52 --hrv 58
uv run pacelab --data-dir ./my-run-data log run --track treadmill --duration-min 45 --avg-hr 139 --talk-test full_sentence
uv run pacelab --data-dir ./my-run-data log run --track strength --duration-min 10
uv run pacelab --data-dir ./my-run-data log undo
uv run pacelab --data-dir ./my-run-data status --json

# Render standalone HTML UI
uv run pacelab --data-dir ./my-run-data ui --output ./dashboard.html
uv run pacelab ui --demo --output ./demo.html

# Bi-weekly AI coach report
uv run pacelab --data-dir ./my-run-data coach export --output ./biweekly.md

# Tests & lint
uv run pytest -v
uv run ruff check src tests
```

## Security Controls

- Zero local web servers; UI is a stateless single-file HTML snapshot with strict CSP and escaped JSON hydration.
- Secret redaction filters tokens into `[REDACTED len=N]`.
- Safe ZIP FIT extraction (`extractall` banned, filename regex, ratio `<=50:1`, `<=20 MB` cap).
- Atomic file writes (`tempfile` + `fsync` + `os.replace`) and `safe_resolve_under` path traversal checks.
