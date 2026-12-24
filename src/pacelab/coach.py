"""Bi-weekly AI coach compiler, strict single-JSON patch validator, cycle rollover, and KB loader."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from pacelab.engine import compute_l30_status, evaluate_today_decision
from pacelab.store import (
    TrainingCycle,
    WeekPlan,
    atomic_write_json,
    find_repo_root,
    load_activities,
    load_config,
    load_cycle,
    local_today,
    materialize_daily_by_date,
    safe_resolve_under,
    sanitize_untrusted_text,
    save_cycle,
    validate_safe_id,
)

_PHONE_RE = re.compile(r"(?:\+?886[-\s]?9\d{2}|09\d{2})[-\s]?\d{3}[-\s]?\d{3}|\b0\d{1,2}[-\s]\d{6,8}\b")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_TW_ADDR_RE = re.compile(r"[^\s，,。；;]{1,6}(?:市|縣)[^\s，,。；;]{1,6}(?:區|鄉|鎮|市)[^\s，,。；;]{1,20}(?:路|街|段|巷|弄|號)[^\s，,。；;]*")
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_JSON_FENCE_RE = re.compile(r"```json\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)

ALLOWED_PATCH_FIELDS = {"outdoor_target_km", "weekday_easy_min", "is_deload", "strength_target"}


class PatchParseError(Exception):
    """Raised when an AI coach reply does not contain exactly one valid JSON patch block."""


class PatchOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    week_id: str
    field: str
    from_val: Any = Field(default=None, alias="from")
    to: Any
    note: str = ""


class PlanPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rationale: str = ""
    ops: list[PatchOp] = Field(min_length=1)


class EvaluatedOp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int
    week_id: str
    field: str
    from_val: Any = None
    to_val: Any
    status: Literal["ok", "yellow", "red_flag", "blocked"]
    reason: str
    safe_value: Any = None
    note: str = ""


class PatchValidation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    can_apply_directly: bool
    has_red_flags: bool
    has_blocked: bool
    confirm_sha256: str
    rationale: str
    evaluated_ops: list[EvaluatedOp]


def mask_notes_pii(text: str) -> str:
    """Mask phone numbers, emails, URLs, Taiwan addresses, HTML tags, and external images."""
    out = _MD_IMAGE_RE.sub("[已移除圖片]", text)
    out = sanitize_untrusted_text(out, max_len=2000)
    out = _EMAIL_RE.sub("[已隱藏信箱]", out)
    out = _URL_RE.sub("[已隱藏連結]", out)
    out = _PHONE_RE.sub("[已隱藏電話]", out)
    out = _TW_ADDR_RE.sub("[已隱藏地址]", out)
    return out


def compile_biweekly_report(
    data_dir: Path,
    as_of: date | None = None,
    include_notes: bool = False,
    user_note: str = "",
) -> str:
    """Compile PII-safe bi-weekly Markdown report with dual-track tables and AI JSON contract."""
    cfg = load_config(data_dir)
    cyc = load_cycle(data_dir)
    daily = materialize_daily_by_date(data_dir)
    acts = load_activities(data_dir)
    today = as_of or local_today(cfg.timezone)
    dec = evaluate_today_decision(cfg, cyc, daily, acts, today)

    start_14 = today - timedelta(days=13)
    win_acts = [a for a in acts if start_14 <= a.date <= today]
    indoor = [a for a in win_acts if a.track == "treadmill"]
    outdoor = [a for a in win_acts if a.track in ("outdoor_benchmark", "outdoor_other")]

    lines = [
        f"# PaceLab 雙週訓練摘要（{start_14.isoformat()} ~ {today.isoformat()}）",
        "",
        "請以繁體中文回覆跑者，並根據下列客觀數據提供下兩週保守調整建議。",
        "",
        "## 1. 重點提醒",
        f"- [觀察指標] {cfg.symptom_watch.label}（模式：`{cfg.symptom_watch.mode}`）：目前燈號 `{dec.symptom_gate.severity}`",
        f"- [單次長跑上限] 近 30 天最長（L30）：{dec.l30.l30_km:.1f} km（+10% 提醒 {dec.l30.yellow_threshold_km:.1f} km / 硬上限 {dec.l30.red_threshold_km:.1f} km）",
        f"- [體能與恢復] CTL {dec.load.ctl:.1f} / ATL {dec.load.atl:.1f} / TSB {dec.load.tsb:.1f} · 狀態 `{dec.recovery.recovery_status}`",
    ]
    if dec.recovery.weight_weekly_loss_pct is not None:
        lines.append(f"- [體重趨勢] 近週變化：-{dec.recovery.weight_weekly_loss_pct:.2f}% / 週")
    if dec.active_flags:
        lines.append(f"- [觸發標籤] {', '.join(dec.active_flags)}")

    lines += [
        "",
        "## 2. 平日室內跑步機（省略誤差大的距離與配速，只計時間與心率）",
        "| 日期 | 時長 | 平均心率 | 心肺負荷 | 講話測試 | 護腿 10m |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    if indoor:
        for a in indoor:
            hr_txt = f"{round(a.avg_hr)} bpm" if a.avg_hr else "—"
            ld_txt = f"{round(a.load.btrimp_eq)}" if a.load else "—"
            leg_txt = "已做" if a.leg_strength_10m else "未記"
            lines.append(f"| {a.date.isoformat()} | {a.duration_min:.0f} 分 | {hr_txt} | {ld_txt} | {a.talk_test_band or '—'} | {leg_txt} |")
    else:
        lines.append("| （本雙週無室內紀錄） | — | — | — | — | — |")

    lines += [
        "",
        "## 3. 週末戶外跑步（固定平路 GPS 指標）",
        "| 日期 | 距離 | 均速 | 平均心率 | EF | 心率漂移 | 濕熱風險 |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    if outdoor:
        for a in outdoor:
            dist_txt = f"{a.distance_km:.1f} km" if a.distance_km is not None else "手動補登"
            if a.avg_pace_sec_per_km is not None:
                mm = int(a.avg_pace_sec_per_km // 60)
                ss = int(round(a.avg_pace_sec_per_km % 60))
                pace_txt = f"{mm}:{ss:02d}/K"
            else:
                pace_txt = "—"
            hr_txt = f"{round(a.avg_hr)} bpm" if a.avg_hr else "—"
            ef_txt = f"{a.durability.raw_ef:.3f}" if a.durability else "—"
            pa_txt = f"{a.durability.pa_hr_pct:.1f}%" if a.durability else "—"
            heat_txt = "偏高" if (a.weather and a.weather.heat_risk) else "正常"
            lines.append(f"| {a.date.isoformat()} | {dist_txt} | {pace_txt} | {hr_txt} | {ef_txt} | {pa_txt} | {heat_txt} |")
    else:
        lines.append("| （本雙週無戶外紀錄） | — | — | — | — | — | — |")

    lines += [
        "",
        "## 4. 維持率與隱私",
        f"- 習慣維持率：{dec.weekly_budget.habit_streak_pct:.0f}% | 完整課表達標率：{dec.weekly_budget.raw_full_adherence_pct:.0f}% | 本週護腿：{dec.weekly_budget.completed_strength} / {dec.weekly_budget.target_strength}",
        "- 隱私保護：已省略活動 ID、精確起跑時間與 GPS 軌跡。",
    ]
    if include_notes and user_note.strip():
        lines += ["", "## 5. 補充筆記（已遮罩個資）", mask_notes_pii(user_note)]

    lines += [
        "",
        "## 回覆格式要求（請只輸出一段 json 區塊）",
        "```json",
        '{ "rationale": "一句話原因", "ops": [ { "week_id": "YYYY-WXX", "field": "outdoor_target_km", "from": 10.0, "to": 11.0, "note": "說明" } ] }',
        "```",
    ]
    return "\n".join(lines) + "\n"


def extract_single_json_patch(ai_reply: str) -> PlanPatch:
    """Strictly extract and validate exactly one ```json``` fenced patch block."""
    blocks = _JSON_FENCE_RE.findall(ai_reply or "")
    if len(blocks) == 0:
        raise PatchParseError("找不到 ```json``` 建議區塊。請請 AI 只補上一段 JSON 格式建議。")
    if len(blocks) >= 2:
        raise PatchParseError(f"偵測到 {len(blocks)} 段 JSON 區塊（系統為求安全一次只接收 1 段）。")
    try:
        parsed = json.loads(blocks[0])
    except json.JSONDecodeError as exc:
        raise PatchParseError(f"JSON 格式有誤：{exc.msg}") from exc
    try:
        return PlanPatch.model_validate(parsed)
    except ValidationError as exc:
        raise PatchParseError(f"JSON 欄位不符合規格：{exc.errors()[0].get('msg', 'invalid')}") from exc


def validate_plan_patch(
    patch: PlanPatch,
    cycle: TrainingCycle,
    l30_km: float,
    as_of: date,
) -> PatchValidation:
    """Check patch ops against whitelist, future-week lock, and L30/deload safety guardrails."""
    wk_map = {w.week_id: w for w in cycle.weeks}
    evaluated: list[EvaluatedOp] = []
    has_red = False
    has_blocked = False
    red_cap_km = round(l30_km + 2.0, 1)
    yellow_cap_km = round(l30_km * 1.10, 1)

    for idx, op in enumerate(patch.ops):
        if op.field not in ALLOWED_PATCH_FIELDS:
            has_blocked = True
            evaluated.append(
                EvaluatedOp(
                    index=idx,
                    week_id=op.week_id,
                    field=op.field,
                    from_val=op.from_val,
                    to_val=op.to,
                    status="blocked",
                    reason=f"不允許由 AI 修改欄位 `{op.field}`（僅開放未來課表欄位）。",
                    note=op.note,
                )
            )
            continue
        wk = wk_map.get(op.week_id)
        if wk is None:
            has_blocked = True
            evaluated.append(
                EvaluatedOp(
                    index=idx,
                    week_id=op.week_id,
                    field=op.field,
                    from_val=op.from_val,
                    to_val=op.to,
                    status="blocked",
                    reason=f"找不到週次 `{op.week_id}`。",
                    note=op.note,
                )
            )
            continue
        if wk.end_date < as_of:
            has_blocked = True
            evaluated.append(
                EvaluatedOp(
                    index=idx,
                    week_id=op.week_id,
                    field=op.field,
                    from_val=op.from_val,
                    to_val=op.to,
                    status="blocked",
                    reason="過去週次已鎖定，不可回頭修改。",
                    note=op.note,
                )
            )
            continue

        if op.field == "outdoor_target_km":
            cur_val = wk.outdoor_target_km
            try:
                to_km = float(op.to)
            except (TypeError, ValueError):
                has_blocked = True
                evaluated.append(
                    EvaluatedOp(
                        index=idx, week_id=op.week_id, field=op.field, from_val=cur_val,
                        to_val=op.to, status="blocked", reason="距離必須為數字。", note=op.note,
                    )
                )
                continue
            if to_km < 0.0 or to_km > 50.0:
                has_blocked = True
                status: Literal["ok", "yellow", "red_flag", "blocked"] = "blocked"
                reason = "距離超出合理範圍 (0–50 km)。"
                safe_val: Any = cur_val
            elif to_km > red_cap_km + 1e-6:
                has_red = True
                status = "red_flag"
                reason = f"超過單次安全硬上限 {red_cap_km:.1f} km（L30 {l30_km:.1f} + 2.0 km）。"
                safe_val = red_cap_km
            elif to_km > yellow_cap_km + 1e-6:
                status = "yellow"
                reason = f"超過 +10% 提醒線（{yellow_cap_km:.1f} km），建議守量觀察。"
                safe_val = yellow_cap_km
            else:
                status = "ok"
                reason = "在單次長跑安全上限內。"
                safe_val = to_km
            evaluated.append(
                EvaluatedOp(
                    index=idx, week_id=op.week_id, field=op.field, from_val=cur_val,
                    to_val=to_km, status=status, reason=reason, safe_value=safe_val, note=op.note,
                )
            )
        elif op.field == "weekday_easy_min":
            cur_min = wk.weekday_easy_min
            try:
                to_min = int(op.to)
            except (TypeError, ValueError):
                has_blocked = True
                evaluated.append(
                    EvaluatedOp(
                        index=idx, week_id=op.week_id, field=op.field, from_val=cur_min,
                        to_val=op.to, status="blocked", reason="分鐘數必須為整數。", note=op.note,
                    )
                )
                continue
            if to_min < 15 or to_min > 150:
                has_blocked = True
                status, reason, safe_val = "blocked", "分鐘數超出 15–150 範圍。", cur_min
            elif to_min > 90:
                has_red = True
                status, reason, safe_val = "red_flag", "平日輕鬆跑單次超過 90 分鐘上限。", 90
            else:
                status, reason, safe_val = "ok", "在平日輕鬆跑合理範圍內。", to_min
            evaluated.append(
                EvaluatedOp(
                    index=idx, week_id=op.week_id, field=op.field, from_val=cur_min,
                    to_val=to_min, status=status, reason=reason, safe_value=safe_val, note=op.note,
                )
            )
        elif op.field == "strength_target":
            cur_s = wk.strength_target
            try:
                to_s = int(op.to)
            except (TypeError, ValueError):
                has_blocked = True
                evaluated.append(
                    EvaluatedOp(
                        index=idx, week_id=op.week_id, field=op.field, from_val=cur_s,
                        to_val=op.to, status="blocked", reason="肌力次數必須為整數。", note=op.note,
                    )
                )
                continue
            if to_s < 0 or to_s > 5:
                has_blocked = True
                status, reason, safe_val = "blocked", "肌力次數超出 0–5 範圍。", cur_s
            else:
                status, reason, safe_val = "ok", "在合理護腿肌力頻率內。", to_s
            evaluated.append(
                EvaluatedOp(
                    index=idx, week_id=op.week_id, field=op.field, from_val=cur_s,
                    to_val=to_s, status=status, reason=reason, safe_value=safe_val, note=op.note,
                )
            )
        else:  # is_deload
            cur_d = wk.week_type == "deload"
            to_d = bool(op.to)
            if cur_d and not to_d:
                has_red = True
                status, reason, safe_val = "red_flag", "不建議取消既定第 4 週減量週。", True
            else:
                status, reason, safe_val = "ok", "符合週期化減量原則。", to_d
            evaluated.append(
                EvaluatedOp(
                    index=idx, week_id=op.week_id, field=op.field, from_val=cur_d,
                    to_val=to_d, status=status, reason=reason, safe_value=safe_val, note=op.note,
                )
            )

    canonical = json.dumps(
        [e.model_dump(mode="json") for e in evaluated], sort_keys=True, ensure_ascii=False
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return PatchValidation(
        can_apply_directly=(not has_red and not has_blocked),
        has_red_flags=has_red,
        has_blocked=has_blocked,
        confirm_sha256=digest,
        rationale=patch.rationale,
        evaluated_ops=evaluated,
    )


def apply_plan_patch(
    data_dir: Path,
    validation: PatchValidation,
    confirm_sha256: str | None = None,
    safe_clamp: bool = False,
) -> TrainingCycle:
    """Apply validated coach ops atomically, enforcing two-step SHA confirmation or safe clamp."""
    if validation.has_blocked:
        raise PermissionError("Patch contains blocked operations (config/past week/invalid field).")
    if validation.has_red_flags and not safe_clamp:
        if confirm_sha256 != validation.confirm_sha256:
            raise PermissionError(
                f"Red-flag patch requires --confirm-sha256 {validation.confirm_sha256} or --safe-clamp."
            )

    cycle = load_cycle(data_dir)
    wk_map = {w.week_id: w for w in cycle.weeks}
    for op in validation.evaluated_ops:
        wk = wk_map[op.week_id]
        val = op.safe_value if (safe_clamp and op.status == "red_flag") else op.to_val
        if op.field == "outdoor_target_km":
            wk.outdoor_target_km = float(val)
        elif op.field == "weekday_easy_min":
            wk.weekday_easy_min = int(val)
        elif op.field == "strength_target":
            wk.strength_target = int(val)
        elif op.field == "is_deload":
            wk.week_type = "deload" if bool(val) else "build"

    save_cycle(data_dir, cycle)
    return cycle


def validate_coach_reply_file(
    data_dir: Path,
    reply_text: str,
    as_of: date | None = None,
) -> PatchValidation:
    """Convenience helper combining parse + validation against current repo state."""
    cfg = load_config(data_dir)
    cyc = load_cycle(data_dir)
    acts = load_activities(data_dir)
    today = as_of or local_today(cfg.timezone)
    l30 = compute_l30_status(acts, today, cfg)
    patch = extract_single_json_patch(reply_text)
    return validate_plan_patch(patch, cyc, l30.l30_km, today)


def archive_and_start_next_cycle(
    data_dir: Path,
    next_cycle_id: str,
    goal: str,
    next_race_date: date | None = None,
    num_weeks: int = 16,
    start_date: date | None = None,
) -> dict[str, Any]:
    """Archive current cycle to cycles/archive/ and initialize next cycle without touching logs/."""
    validate_safe_id(next_cycle_id)
    cfg = load_config(data_dir)
    cur = load_cycle(data_dir)
    archive_path = safe_resolve_under(Path(data_dir), f"cycles/archive/{cur.cycle_id}.json")
    atomic_write_json(archive_path, cur)

    s_date = start_date or (cur.weeks[-1].end_date + timedelta(days=1))
    base_l30 = compute_l30_status(load_activities(data_dir), local_today(cfg.timezone), cfg).l30_km
    weeks: list[WeekPlan] = []
    for i in range(1, num_weeks + 1):
        ws = s_date + timedelta(days=(i - 1) * 7)
        we = ws + timedelta(days=6)
        is_deload = i % 4 == 0
        is_race = next_race_date is not None and ws <= next_race_date <= we
        wtype: Literal["build", "deload", "race"] = "race" if is_race else ("deload" if is_deload else "build")
        target_km = round((base_l30 * 0.75 if is_deload else min(21.1, base_l30 + (i - 1) * 0.5)) * 2) / 2
        weeks.append(
            WeekPlan(
                week_id=f"{ws.year}-W{i:02d}",
                start_date=ws,
                end_date=we,
                week_type=wtype,
                phase_label="減量恢復週 (-25%)" if is_deload else ("比賽週" if is_race else "新週期有氧進階"),
                weekday_easy_min=35 if is_deload else 45,
                indoor_runs_target=2 if is_race else 3,
                outdoor_runs_target=1,
                outdoor_target_km=max(5.0, target_km),
                strength_target=1 if is_race else 2,
                is_race_week=is_race,
            )
        )

    new_cycle = TrainingCycle(
        cycle_id=next_cycle_id,
        goal=sanitize_untrusted_text(goal, max_len=200),
        race_date=next_race_date,
        no_makeup_runs=True,
        weeks=weeks,
    )
    save_cycle(data_dir, new_cycle)
    return {"archived": str(archive_path), "next_cycle_id": next_cycle_id, "weeks": len(weeks)}


def load_evidence_kb(kb_path: Path | None = None) -> dict[str, Any]:
    """Load knowledge/evidence_kb.yaml."""
    path = kb_path if kb_path is not None else (find_repo_root() / "knowledge" / "evidence_kb.yaml")
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def select_triggered_lessons(
    kb: dict[str, Any],
    active_flags: list[str],
    seen_ids: set[str] | tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """Return unseen micro-lessons matching any active flag."""
    flag_set = set(active_flags)
    seen = set(seen_ids)
    matched: list[dict[str, Any]] = []
    for lesson in kb.get("micro_lessons") or []:
        if lesson.get("id") in seen:
            continue
        triggers = set(lesson.get("triggers") or [])
        if triggers & flag_set:
            matched.append(lesson)
    return matched
