# PaceLab

Personal running training control plane, dual-track analytics engine, and interactive **Antigravity MCP App Plugin (Extension)**.

## Install in Antigravity App

Install directly from GitHub:

```bash
agy plugin install https://github.com/vichsu-404/pacelab
```

Or validate and install from a local clone:

```bash
agy plugin validate --strict ./pacelab
agy plugin install ./pacelab
agy plugin list
```

Once installed in **Antigravity App** (requires [`uv`](https://docs.astral.sh/uv/)), **PaceLab** appears directly under **Plugins** in the left sidebar (`global` full-page view) and can also open beside any conversation (`aux_pane` side panel). All check-ins, leg-strength taps, undo/deletes, preset switches, and route preferences persist directly to `${PLUGIN_DATA}/my-run-data` via the bundled `pacelab` MCP server (`mcp_config.json`).

### Included Slash Commands & Agent

| Slash Command / Agent | Purpose |
| :--- | :--- |
| `/pacelab-dashboard` | Initialize data repo (`taipei-hm-office-worker` or `general-runner`), check status, render standalone HTML UI |
| `/pacelab-checkin` | Log daily check-ins, `@pacelab-sync` payloads, runs, leg strength, overtime flex, and `undo` / `delete` |
| `/pacelab-coach` | Export PII-masked bi-weekly Markdown, validate single-JSON plan patches (`--confirm-sha256` / `--safe-clamp`), roll over cycles |
| `/pacelab-sync` | Audit Garmin Personal API credentials (`0700`/`0600`, masked output) and sync Garmin + Open-Meteo |
| `/pacelab-form` | Phase 4 Pixel Camera 60/120 fps treadmill form-check logging workflow |
| `pacelab-coach` (`agy --agent pacelab-coach`) | Dedicated bundled running-coach agent loading all 5 skills |

> Installed plugins live in a read-only directory (`~/.gemini/config/plugins/pacelab`). The bundled [`scripts/pacelab`](./scripts/pacelab) runner uses `--frozen --no-editable` and places its Python venv under `~/.cache/pacelab/venv` (override with `PACELAB_VENV`) and runner data under `${PLUGIN_DATA:-~/.local/share/pacelab}/my-run-data` (override with `PACELAB_DATA_DIR` or `--data-dir`).

## Key Capabilities

1. **Dual-Track Data Integrity**: indoor treadmill distance/pace from wrist estimates are rejected at the Pydantic schema boundary (`extra="forbid"`). Outdoor GPS runs are tracked separately, and fixed park routes feed `EF` & `Pa:Hr`.
2. **Undo / Delete Everywhere**: accidental leg-strength taps, manual runs, or check-ins append an auditable tombstone (`op: "delete"`) to `logs/*.jsonl` via `./scripts/pacelab log delete <id>` or `./scripts/pacelab log undo`.
3. **Flexible Recovery Model (`symptom_watch`)**:
   - `taipei-hm-office-worker` preset: strict injury watch (`mode: "injury_watch"`, `site: "plantar"`, yellow `>=2`, red `>=4`, 72h sticky, 7-day `<=1` cooldown).
   - `general-runner` preset: general recovery model (`mode: "general"`, yellow soreness `>=4`, red `>=6` or sharp localized pain, backed by personal 60-day RHR & HRV baselines).
4. **Bi-Weekly AI Coach Loop**: compiles PII-masked Markdown (`--no-notes` default), enforces a single JSON patch block, blocks red-line distance spikes (`> L30 + 2.0 km`), and requires `--confirm-sha256` or `--safe-clamp`.

## Direct CLI & Development

```bash
uv sync --extra dev

# Optional live Garmin Personal API dependencies
# uv sync --extra garmin

# Initialize a local private data repository
./scripts/pacelab init --preset taipei-hm-office-worker --data-dir ./my-run-data
# Or for runners without plantar fasciitis history:
./scripts/pacelab init --preset general-runner --data-dir ./my-run-data

# Daily workflow
./scripts/pacelab --data-dir ./my-run-data log checkin --symptom-score 0 --weight 72.3 --rhr 52 --hrv 58
./scripts/pacelab --data-dir ./my-run-data log run --track treadmill --duration-min 45 --avg-hr 139 --talk-test full_sentence
./scripts/pacelab --data-dir ./my-run-data log run --track strength --duration-min 10
./scripts/pacelab --data-dir ./my-run-data log undo
./scripts/pacelab --data-dir ./my-run-data status --json

# Render standalone HTML UI
./scripts/pacelab --data-dir ./my-run-data ui --output ./dashboard.html
./scripts/pacelab ui --demo --output ./demo.html

# Bi-weekly AI coach report
./scripts/pacelab --data-dir ./my-run-data coach export --output ./biweekly.md

# Tests & lint
uv run pytest -v
uv run ruff check src tests
```

## Security Controls

- Zero local web servers; UI is a stateless single-file HTML snapshot with strict CSP and escaped JSON hydration.
- Secret redaction filters tokens into `[REDACTED len=N]`.
- Safe ZIP FIT extraction (`extractall` banned, filename regex, ratio `<=50:1`, `<=20 MB` cap).
- Atomic file writes (`tempfile` + `fsync` + `os.replace`) and `safe_resolve_under` path traversal checks.
