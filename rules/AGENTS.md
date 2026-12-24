# PaceLab Plugin Rules

These rules are always active when PaceLab is enabled.

1. **Dual-Track Data Integrity**
   - Never cite, sum, or persist indoor treadmill `distance_km` or `avg_pace_sec_per_km` from wrist estimates. Indoor runs track duration, average HR, `btrimp_eq`, and talk-test RPE only.
   - Count outdoor GPS distance separately; only fixed flat benchmark routes count toward aerobic efficiency (`EF`) and durability (`Pa:Hr`).

2. **No LLM Arithmetic**
   - Never mentally calculate `bTRIMP`, `L30` spike caps, `CTL/ATL/TSB`, HRV/RHR baselines, `EF`, `Pa:Hr`, or symptom cooldown streaks.
   - Always invoke `./scripts/pacelab ... --json` relative to the plugin root and report its deterministic JSON output.

3. **Security & Secrets**
   - Never print, echo, log, or copy `GARMIN_PERSONAL_API_KEY`, OAuth tokens, or raw `~/.config/garmin/` file contents.
   - Report credential presence only via masked output (`[REDACTED len=N]`) from `./scripts/pacelab sync --audit-only --json`.
   - Never interpolate raw JSON inside shell `echo` commands; write a temporary file and pass `--file <path>`.

4. **Strict Store & Recovery Rules**
   - Always mutate data through `./scripts/pacelab` (Pydantic `extra="forbid"`, atomic writes, append-only tombstones). Never edit `logs/*.jsonl` directly.
   - For accidental leg-strength, run, or check-in entries, use `./scripts/pacelab log delete <id>` or `./scripts/pacelab log undo`.
   - `symptom_watch` supports both `injury_watch` (e.g., plantar fasciitis) and `general` (RHR + HRV + lower-limb soreness) modes. Never trigger injury red alerts from traditional `ACWR`.
