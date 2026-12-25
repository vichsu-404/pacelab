"""Stateless single-file HTML dashboard renderer with strict JSON escaping."""

from __future__ import annotations

import json
from datetime import date, timedelta
from importlib import resources
from pathlib import Path
from typing import Any

from pacelab.coach import compile_biweekly_report, load_evidence_kb
from pacelab.engine import evaluate_today_decision, find_week_plan
from pacelab.store import (
    ActivityUpsert,
    SymptomWatchConfig,
    atomic_write_text,
    load_activities,
    load_config,
    load_cycle,
    local_today,
    materialize_daily_by_date,
)

PLACEHOLDER = "__PACELAB_HYDRATED_STATE__"
_WEEKDAY_ZH = ("一", "二", "三", "四", "五", "六", "日")


def serialize_hydrated_state(payload: dict[str, Any]) -> str:
    """Serialize payload as JSON safely escaped for inline <script type='application/json'>."""
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _fmt_pace(sec_per_km: float | None) -> str | None:
    if not sec_per_km or sec_per_km <= 0:
        return None
    mm = int(sec_per_km // 60)
    ss = int(round(sec_per_km % 60))
    if ss == 60:
        mm += 1
        ss = 0
    return f"{mm}:{ss:02d}"


def _activity_to_ui(a: ActivityUpsert) -> dict[str, Any]:
    track = "outdoor" if a.track in ("outdoor_benchmark", "outdoor_other") else a.track
    talk_map = {
        "full_sentence": "輕鬆整句",
        "short_phrases": "微喘短句",
        "labored": "喘到難講",
    }
    return {
        "id": a.activity_id,
        "date": f"{a.date.month}/{a.date.day}（{_WEEKDAY_ZH[a.date.weekday()]}）",
        "track": track,
        "title": a.title,
        "duration_min": int(round(a.duration_min)),
        "distance_km": a.distance_km if track == "outdoor" else None,
        "suppressed_km": a.suppressed_watch_distance_km if track == "treadmill" else None,
        "suppressed_pace": (_fmt_pace(a.suppressed_watch_pace_sec_per_km) + "/K")
        if (track == "treadmill" and a.suppressed_watch_pace_sec_per_km)
        else None,
        "pace": (_fmt_pace(a.avg_pace_sec_per_km) + "/K")
        if (track == "outdoor" and a.avg_pace_sec_per_km)
        else ("僅計時長" if track == "outdoor" else None),
        "avg_hr": int(round(a.avg_hr)) if a.avg_hr else None,
        "ef": a.durability.raw_ef if a.durability else None,
        "pa_hr": a.durability.pa_hr_pct if a.durability else None,
        "btrimp_eq": round(a.load.btrimp_eq, 1) if a.load else None,
        "talk_test": talk_map.get(a.talk_test_band or "", None),
        "leg_strength": bool(a.leg_strength_10m),
        "note": a.note or "",
    }


def _default_park_gates() -> list[dict[str, str]]:
    return [
        {"id": "dajia", "short": "大佳河濱", "label": "大佳河濱公園水門（平坦好配速）"},
        {"id": "meiti", "short": "美堤河濱", "label": "美堤河濱公園基十六（近內湖）"},
        {"id": "yanping", "short": "延平河濱", "label": "延平河濱公園大稻埕（近西區）"},
        {"id": "jingmei", "short": "景美河濱", "label": "景美河濱道南橋（近文山）"},
    ]


def build_demo_ui_payload(
    kb_path: Path | None = None,
    symptom_watch: SymptomWatchConfig | None = None,
) -> dict[str, Any]:
    """Build the 8-scenario PaceLab demo payload backed by knowledge/evidence_kb.yaml."""
    kb = load_evidence_kb(kb_path)
    watch = (symptom_watch or SymptomWatchConfig(
        mode="injury_watch",
        site="plantar",
        label="晨起第一步足底緊痛",
        yellow_threshold=2,
        red_threshold=4,
        cooldown_days=7,
        cooldown_max_score=1,
        sticky_hours=72,
    )).model_dump(mode="json")

    return {
        "schema_version": 2,
        "brand": "PaceLab",
        "live_mode": False,
        "preset": "taipei-hm-office-worker" if watch["mode"] == "injury_watch" else "general-runner",
        "cycle_id": "2027-taipei-hm",
        "cycle_subtitle": "2027 Taipei HM",
        "as_of_date": "2027-04-08",
        "today_label": "4 月 8 日 週四 · 第 14 週（基礎期）",
        "week_id": "2027-W14",
        "phase_label": "基礎期 · 耐熱與有氧延伸",
        "week_type": "build",
        "race_date": "2027-12-19",
        "synced_ago": "2 小時前",
        "l30_km": 10.0,
        "h1_goal": {"start_kg": 75.0, "target_min_kg": 69.0, "target_max_kg": 71.0, "end_week": "2027-W26"},
        "cycle_progress": {
            "title": "第 14 / 52 週 · 基礎期",
            "sub": "每 4 週減量一次 · 每 2 週教練微調",
            "trail": "距台北馬 36 週",
            "sheet_title": "52 週賽程進度",
            "sheet_sub": "距 12/19 台北馬還有 36 週 · 每 4 週減量 -25%",
            "footnote": "第 50 週（12/19）為台北馬比賽日，第 51–52 週為賽後恢復；「第 14 週」僅為示範快照所在週次，並非特殊檢查點。",
        },
        "live_rhr": None,
        "live_hrv": None,
        "live_symptom_score": None,
        "live_weight_kg": None,
        "live_runs_done_week": None,
        "live_strength_done_week": None,
        "coach_bullets": None,
        "coach_plain_preview": None,
        "biweekly_md": None,
        "week_strip": None,
        "live_metric_series": None,
        "hrv_band": [52, 65],
        "symptom_watch": watch,
        "park_gates": _default_park_gates(),
        "evidence_cards": kb["evidence_cards"],
        "progress_rationale": kb["progress_rationale"],
        "micro_lessons": kb["micro_lessons"][:3],
        "volume_summary": {
            "week": {"label": "近 7 天", "minutes": 162, "outdoor_km": 11.8, "runs": 3, "plan_runs": 4, "strength": 1, "plan_strength": 2},
            "month": {"label": "近 30 天", "minutes": 735, "outdoor_km": 41.3, "runs": 15, "plan_runs": 16, "strength": 7, "plan_strength": 8},
            "quarter": {"label": "近 90 天", "minutes": 2040, "outdoor_km": 121.3, "runs": 47, "plan_runs": 52, "strength": 22, "plan_strength": 26},
        },
        "weekly_volume_8w": [
            {"w": "W07", "minutes": 154, "outdoor_km": 10.0, "runs": 3, "deload": False},
            {"w": "W08", "minutes": 128, "outdoor_km": 7.5, "runs": 4, "deload": True},
            {"w": "W09", "minutes": 182, "outdoor_km": 10.0, "runs": 4, "deload": False},
            {"w": "W10", "minutes": 190, "outdoor_km": 10.0, "runs": 4, "deload": False},
            {"w": "W11", "minutes": 156, "outdoor_km": 10.0, "runs": 4, "deload": False},
            {"w": "W12", "minutes": 134, "outdoor_km": 8.0, "runs": 4, "deload": True},
            {"w": "W13", "minutes": 146, "outdoor_km": 9.5, "runs": 3, "deload": False},
            {"w": "W14", "minutes": 162, "outdoor_km": 11.8, "runs": 3, "deload": False},
        ],
        "activities_seed": [
            {"id": "act-w14-wed", "date": "4/7（三）19:45", "track": "treadmill", "title": "室內跑步機輕鬆跑", "duration_min": 44, "distance_km": None, "suppressed_km": 6.82, "suppressed_pace": "6:28/K", "avg_hr": 141, "btrimp_eq": 66.9, "talk_test": "輕鬆整句", "leg_strength": False, "note": "室內計時 · 略過誤差較大的手錶跑步機距離與配速"},
            {"id": "act-w14-tue", "date": "4/6（二）20:10", "track": "treadmill", "title": "室內跑步機輕鬆跑", "duration_min": 44, "distance_km": None, "suppressed_km": 6.51, "suppressed_pace": "6:45/K", "avg_hr": 138, "btrimp_eq": 61.5, "talk_test": "輕鬆整句", "leg_strength": True, "note": "狀態平穩，已完成跑後 10 分鐘護腿肌力"},
            {"id": "act-w14-mon", "date": "4/5（一）21:00", "track": "strength", "title": "護腿肌力與小腿離心", "duration_min": 10, "distance_km": None, "note": "獨立休息日紀錄 · 提踵／單腳平衡／臀中肌"},
            {"id": "act-w13-sat", "date": "4/3（六）06:30", "track": "outdoor", "title": "大佳河濱長跑", "duration_min": 74, "distance_km": 11.8, "pace": "6:15/K", "avg_hr": 146, "ef": 1.108, "pa_hr": 3.4, "btrimp_eq": 127.3, "talk_test": "輕鬆整句", "leg_strength": True, "note": "32°C · 濕度 82%（高溫悶熱）· 比近 30 天最長距離多 18%"},
            {"id": "act-w13-thu", "date": "4/1（四）21:20", "track": "treadmill", "title": "20 分鐘保鏈慢跑", "duration_min": 20, "distance_km": None, "suppressed_km": 2.95, "suppressed_pace": "6:46/K", "avg_hr": 132, "btrimp_eq": 22.8, "talk_test": "輕鬆整句", "leg_strength": True, "note": "加班日保鏈慢跑 · 維持連續習慣不斷鏈"},
            {"id": "act-w13-tue", "date": "3/30（二）19:50", "track": "treadmill", "title": "室內跑步機輕鬆跑", "duration_min": 45, "distance_km": None, "suppressed_km": 6.72, "suppressed_pace": "6:41/K", "avg_hr": 139, "btrimp_eq": 62.4, "talk_test": "輕鬆整句", "leg_strength": False, "note": "隔日晨起足底 2 分，已啟動 7 天恢復觀察"},
            {"id": "act-w12-sun", "date": "3/28（日）17:30", "track": "strength", "title": "無衝擊核心與足底伸展", "duration_min": 15, "distance_km": None, "note": "足底護腳替代課表 · 筋膜球放鬆與毛巾抓地"},
            {"id": "act-w12-sat", "date": "3/27（六）06:40", "track": "outdoor", "title": "大佳河濱長跑", "duration_min": 61, "distance_km": 9.5, "pace": "6:28/K", "avg_hr": 146, "ef": 1.060, "pa_hr": 5.4, "btrimp_eq": 103.8, "talk_test": "輕鬆整句", "leg_strength": True, "note": "29°C · 濕度 74% · 足底觀察期內守量完成"},
        ],
        "weeks_14": [
            {"id": "2027-W01", "type": "build", "done": 4, "plan": 4, "floor": 0, "strength": 2, "outdoor_km": 7.5},
            {"id": "2027-W02", "type": "build", "done": 4, "plan": 4, "floor": 1, "strength": 2, "outdoor_km": 8.0},
            {"id": "2027-W03", "type": "build", "done": 4, "plan": 4, "floor": 0, "strength": 2, "outdoor_km": 8.5},
            {"id": "2027-W04", "type": "deload", "done": 4, "plan": 4, "floor": 0, "strength": 2, "outdoor_km": 6.5},
            {"id": "2027-W05", "type": "build", "done": 4, "plan": 4, "floor": 1, "strength": 2, "outdoor_km": 9.0},
            {"id": "2027-W06", "type": "build", "done": 4, "plan": 4, "floor": 1, "strength": 1, "outdoor_km": 9.5},
            {"id": "2027-W07", "type": "build", "done": 3, "plan": 4, "floor": 0, "strength": 2, "outdoor_km": 10.0},
            {"id": "2027-W08", "type": "deload", "done": 4, "plan": 4, "floor": 0, "strength": 2, "outdoor_km": 7.5},
            {"id": "2027-W09", "type": "build", "done": 4, "plan": 4, "floor": 1, "strength": 2, "outdoor_km": 10.0},
            {"id": "2027-W10", "type": "build", "done": 4, "plan": 4, "floor": 0, "strength": 2, "outdoor_km": 10.0},
            {"id": "2027-W11", "type": "build", "done": 4, "plan": 4, "floor": 2, "strength": 1, "outdoor_km": 10.0},
            {"id": "2027-W12", "type": "deload", "done": 4, "plan": 4, "floor": 0, "strength": 2, "outdoor_km": 8.0},
            {"id": "2027-W13", "type": "build", "done": 3, "plan": 4, "floor": 1, "strength": 2, "outdoor_km": 9.5, "plantar_note": "3/31 足底 2 分降階護腳"},
            {"id": "2027-W14", "type": "build", "done": 2, "plan": 4, "floor": 0, "strength": 1, "outdoor_km": 11.8, "current": True},
        ],
        "ef_series": [
            {"w": "W01", "km": 7.5, "raw_ef": 1.032, "adj_ef": 1.032, "pa_hr": 7.8, "temp_c": 16, "td_c": 11, "h_f": 112, "humid": False, "weather": "涼爽陰天", "pace": "6:38", "hr": 146},
            {"w": "W02", "km": 8.0, "raw_ef": 1.041, "adj_ef": 1.043, "pa_hr": 7.1, "temp_c": 18, "td_c": 12, "h_f": 118, "humid": False, "weather": "涼爽晴朗", "pace": "6:34", "hr": 146},
            {"w": "W03", "km": 8.5, "raw_ef": 1.050, "adj_ef": 1.055, "pa_hr": 6.6, "temp_c": 19, "td_c": 14, "h_f": 123, "humid": False, "weather": "微涼順風", "pace": "6:31", "hr": 146},
            {"w": "W04", "km": 6.5, "raw_ef": 1.056, "adj_ef": 1.059, "pa_hr": 5.9, "temp_c": 17, "td_c": 12, "h_f": 116, "humid": False, "weather": "減量涼爽", "pace": "6:29", "hr": 146},
            {"w": "W05", "km": 9.0, "raw_ef": 1.062, "adj_ef": 1.068, "pa_hr": 5.5, "temp_c": 20, "td_c": 15, "h_f": 127, "humid": False, "weather": "舒適微風", "pace": "6:27", "hr": 146},
            {"w": "W06", "km": 9.5, "raw_ef": 1.028, "adj_ef": 1.078, "pa_hr": 6.8, "temp_c": 26, "td_c": 21, "h_f": 149, "humid": True, "weather": "春霧濕熱", "pace": "6:40", "hr": 146},
            {"w": "W07", "km": 10.0, "raw_ef": 1.074, "adj_ef": 1.081, "pa_hr": 5.2, "temp_c": 19, "td_c": 13, "h_f": 122, "humid": False, "weather": "涼爽穩定", "pace": "6:23", "hr": 146},
            {"w": "W08", "km": 7.5, "raw_ef": 1.080, "adj_ef": 1.086, "pa_hr": 4.8, "temp_c": 20, "td_c": 14, "h_f": 125, "humid": False, "weather": "減量涼爽", "pace": "6:21", "hr": 146},
            {"w": "W09", "km": 10.0, "raw_ef": 1.045, "adj_ef": 1.095, "pa_hr": 6.4, "temp_c": 28, "td_c": 22, "h_f": 154, "humid": True, "weather": "悶熱無風", "pace": "6:33", "hr": 146},
            {"w": "W10", "km": 10.0, "raw_ef": 1.092, "adj_ef": 1.101, "pa_hr": 4.3, "temp_c": 20, "td_c": 15, "h_f": 127, "humid": False, "weather": "涼爽微風", "pace": "6:17", "hr": 146},
            {"w": "W11", "km": 10.0, "raw_ef": 1.098, "adj_ef": 1.107, "pa_hr": 4.1, "temp_c": 21, "td_c": 15, "h_f": 129, "humid": False, "weather": "舒適穩定", "pace": "6:14", "hr": 146},
            {"w": "W12", "km": 8.0, "raw_ef": 1.103, "adj_ef": 1.110, "pa_hr": 3.9, "temp_c": 19, "td_c": 14, "h_f": 123, "humid": False, "weather": "減量涼爽", "pace": "6:12", "hr": 146},
            {"w": "W13", "km": 9.5, "raw_ef": 1.060, "adj_ef": 1.119, "pa_hr": 5.4, "temp_c": 29, "td_c": 23, "h_f": 158, "humid": True, "weather": "台北悶熱", "pace": "6:28", "hr": 146},
            {"w": "W14", "km": 11.8, "raw_ef": 1.108, "adj_ef": 1.189, "pa_hr": 3.4, "temp_c": 32, "td_c": 25, "h_f": 172, "humid": True, "weather": "高溫濕熱", "pace": "6:15", "hr": 146},
        ],
        "weight_series": [
            {"w": "W01", "avg": 74.9, "daily": [75.1, 74.8, 74.9, 75.0, 74.7]},
            {"w": "W02", "avg": 74.7, "daily": [74.9, 74.6, 74.7, 74.5, 74.8]},
            {"w": "W03", "avg": 74.5, "daily": [74.7, 74.4, 74.5, 74.3, 74.6]},
            {"w": "W04", "avg": 74.3, "daily": [74.5, 74.2, 74.4, 74.1, 74.3]},
            {"w": "W05", "avg": 74.0, "daily": [74.2, 74.0, 73.9, 74.1, 73.8]},
            {"w": "W06", "avg": 73.8, "daily": [74.0, 73.7, 73.9, 73.6, 73.8]},
            {"w": "W07", "avg": 73.6, "daily": [73.9, 73.5, 73.6, 73.4, 73.7]},
            {"w": "W08", "avg": 73.4, "daily": [73.6, 73.3, 73.5, 73.2, 73.4]},
            {"w": "W09", "avg": 73.2, "daily": [73.5, 73.1, 73.2, 73.0, 73.2]},
            {"w": "W10", "avg": 73.0, "daily": [73.2, 72.9, 73.0, 72.8, 73.1]},
            {"w": "W11", "avg": 72.8, "daily": [73.0, 72.7, 72.9, 72.6, 72.8]},
            {"w": "W12", "avg": 72.6, "daily": [72.8, 72.5, 72.7, 72.4, 72.6]},
            {"w": "W13", "avg": 72.4, "daily": [72.6, 72.3, 72.5, 72.2, 72.4]},
            {"w": "W14", "avg": 72.2, "daily": [72.5, 72.1, 72.3, 72.0, 72.2]},
        ],
        "plantar_28d": [0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 1, 1, 0, 0, 0, 1, 2, 1, 1, 0, 0, 0, 0, 0, 0, 0, 1, 0],
        "inbox_treadmill": {
            "id": "19012345678",
            "track": "treadmill",
            "when": "4/8（四）20:15",
            "title": "室內跑步機輕鬆跑",
            "duration_min": 45,
            "avg_hr": 141,
            "btrimp_eq": 68.4,
            "suppressed_distance_km": 6.95,
            "suppressed_pace": "6:28/K",
        },
        "inbox_outdoor": {
            "id": "19012999001",
            "track": "outdoor_benchmark",
            "when": "4/10（六）06:30",
            "route": "大佳河濱固定平路",
            "distance_km": 11.8,
            "pace": "6:15/K",
            "avg_hr": 146,
            "btrimp_eq": 127.3,
            "pa_hr": 3.4,
            "temp_c": 32,
            "rh_pct": 82,
            "h_f": 172,
            "l30_km": 10.0,
        },
    }


def build_live_ui_payload(
    data_dir: Path,
    kb_path: Path | None = None,
    as_of: date | None = None,
) -> dict[str, Any]:
    """Hydrate a dashboard payload directly from a private PaceLab data repository."""
    cfg = load_config(data_dir)
    cyc = load_cycle(data_dir)
    daily = materialize_daily_by_date(data_dir)
    acts = load_activities(data_dir)
    today = as_of or local_today(cfg.timezone)
    dec = evaluate_today_decision(cfg, cyc, daily, acts, today)
    wk = find_week_plan(cyc, today)
    wk_idx = next((i for i, w in enumerate(cyc.weeks) if w.week_id == wk.week_id), 0)

    payload = build_demo_ui_payload(kb_path=kb_path, symptom_watch=cfg.symptom_watch)
    payload["live_mode"] = True
    payload["preset"] = cfg.preset
    payload["cycle_id"] = cyc.cycle_id
    payload["cycle_subtitle"] = (
        f"一般跑者 · {len(cyc.weeks)} 週計畫"
        if cfg.preset == "general-runner"
        else f"{cyc.cycle_id} · {len(cyc.weeks)} 週計畫"
    )
    payload["as_of_date"] = today.isoformat()
    payload["today_label"] = (
        f"{today.month} 月 {today.day} 日 週{_WEEKDAY_ZH[today.weekday()]} · {wk.week_id}（{wk.phase_label}）"
    )
    payload["week_id"] = wk.week_id
    payload["phase_label"] = wk.phase_label
    payload["week_type"] = wk.week_type
    payload["race_date"] = cyc.race_date.isoformat() if cyc.race_date else None
    payload["synced_ago"] = f"{today.isoformat()} 快照"
    payload["l30_km"] = dec.l30.l30_km
    payload["symptom_watch"] = cfg.symptom_watch.model_dump(mode="json")
    payload["park_gates"] = [
        {"id": r.id, "short": r.short, "label": r.label} for r in cfg.benchmark_routes
    ] or _default_park_gates()
    payload["h1_goal"] = cfg.weight_goal.model_dump(mode="json") if cfg.weight_goal else None

    if cyc.race_date:
        days_left = max(0, (cyc.race_date - today).days)
        wks_left = days_left // 7
        trail = f"距比賽日 {wks_left} 週"
        sheet_sub = f"距 {cyc.race_date.isoformat()} 比賽日還有 {wks_left} 週 · 每 4 週減量 -25%"
        footnote = f"第 {wk_idx + 1} / {len(cyc.weeks)} 週為目前進度，每 4 週自動安排減量恢復週。"
    else:
        trail = "持續累積有氧基礎"
        sheet_sub = f"{cyc.goal} · 每 4 週減量 -25%"
        footnote = "無特定目標賽事時，系統採持續累積模式；每 4 週自動安排減量週，可隨時由 AI 教練微調。"

    payload["cycle_progress"] = {
        "title": f"第 {wk_idx + 1} / {len(cyc.weeks)} 週 · {wk.phase_label}",
        "sub": "每 4 週減量一次 · 每 2 週教練微調",
        "trail": trail,
        "sheet_title": f"{len(cyc.weeks)} 週訓練進度",
        "sheet_sub": sheet_sub,
        "footnote": footnote,
    }

    # Latest daily vitals
    sorted_days = sorted(daily.values(), key=lambda d: d.date, reverse=True)
    latest_wt = next((d.fasting_weight_kg for d in sorted_days if d.fasting_weight_kg is not None), None)
    latest_rhr = dec.recovery.rhr_recent_7d or next((float(d.rhr_bpm) for d in sorted_days if d.rhr_bpm is not None), float(cfg.initial_hr_rest_seed))
    latest_hrv = dec.recovery.hrv_recent_7d or next((d.hrv_ms for d in sorted_days if d.hrv_ms is not None), None)
    latest_sym = dec.symptom_gate.effective_score
    if latest_sym is None:
        latest_sym = next((d.symptom_score for d in sorted_days if d.symptom_score is not None), 0)

    payload["live_rhr"] = round(latest_rhr, 1)
    payload["live_hrv"] = round(latest_hrv, 1) if latest_hrv is not None else None
    payload["live_symptom_score"] = latest_sym
    payload["live_weight_kg"] = round(latest_wt, 1) if latest_wt is not None else None
    payload["live_runs_done_week"] = dec.weekly_budget.completed_runs
    payload["live_strength_done_week"] = dec.weekly_budget.completed_strength

    # Coach summary bullets derived from live decision
    rec_tone = "error" if dec.recovery.recovery_status == "fatigued" else ("warning" if dec.recovery.recovery_status == "moderate" else "success")
    rec_status_zh = {"optimal": "良好", "moderate": "普通", "fatigued": "偏疲勞"}.get(
        dec.recovery.recovery_status, dec.recovery.recovery_status
    )
    hrv_part = f" · HRV {round(latest_hrv)} ms" if latest_hrv is not None else ""
    sym_tone = "error" if dec.symptom_gate.severity == "red" else ("warning" if dec.symptom_gate.severity == "yellow" else "primary")
    sym_label = f"{cfg.symptom_watch.label}目前 {latest_sym} 分（門檻：黃 ≥{cfg.symptom_watch.yellow_threshold} / 紅 ≥{cfg.symptom_watch.red_threshold}）"
    payload["coach_bullets"] = [
        {"tone": rec_tone, "text": f"近 7 日靜止心率 {round(latest_rhr)} bpm{hrv_part}（狀態：{rec_status_zh}）"},
        {"tone": "warning" if dec.l30.candidate_severity != "ok" else "success", "text": f"近 30 天最長外跑 {dec.l30.l30_km:.1f} km（硬上限 {dec.l30.red_threshold_km:.1f} km）"},
        {"tone": sym_tone, "text": sym_label},
    ]
    start14 = today - timedelta(days=13)
    latest_outdoor_14 = next(
        (
            a
            for a in sorted(acts, key=lambda x: (x.date, x.recorded_at), reverse=True)
            if start14 <= a.date <= today
            and a.track in ("outdoor_benchmark", "outdoor_other")
            and a.distance_km is not None
        ),
        None,
    )
    if latest_outdoor_14 is not None:
        outdoor_preview = (
            f"{latest_outdoor_14.date.month}/{latest_outdoor_14.date.day} 跑 {latest_outdoor_14.distance_km:.1f} km"
            f"（均速 {_fmt_pace(latest_outdoor_14.avg_pace_sec_per_km) or '—'}/K"
            + (f" · {int(round(latest_outdoor_14.avg_hr))} bpm" if latest_outdoor_14.avg_hr else "")
            + "）"
        )
    else:
        outdoor_preview = "近兩週尚無戶外長跑紀錄"
    wt_preview = f" · 空腹體重 {latest_wt:.1f} kg" if latest_wt is not None else ""
    payload["coach_plain_preview"] = [
        {"k": "期間", "v": f"近兩週（{start14.month}/{start14.day} – {today.month}/{today.day}）"},
        {"k": "恢復與體徵", "v": f"靜止心率 {round(latest_rhr)} bpm{hrv_part} · {cfg.symptom_watch.label} {latest_sym} 分{wt_preview}"},
        {"k": "室內跑", "v": "只送時間與平均心率（不送誤差大的跑步機配速）"},
        {"k": "戶外河濱", "v": outdoor_preview},
        {"k": "隱私保護", "v": "已移除 GPS 軌跡、活動 ID 與住家座標"},
        {"k": "回覆語言", "v": "已要求 AI 以繁體中文回覆，並附上可自動檢查的課表格式"},
    ]
    payload["biweekly_md"] = compile_biweekly_report(data_dir, as_of=today, include_notes=False)

    # Rolling volume summary
    vs = dec.volume_summary
    payload["volume_summary"] = {
        "week": {
            "label": "近 7 天",
            "minutes": vs["week"].minutes,
            "outdoor_km": vs["week"].outdoor_km,
            "runs": vs["week"].runs,
            "plan_runs": wk.indoor_runs_target + wk.outdoor_runs_target,
            "strength": vs["week"].strength_sessions,
            "plan_strength": wk.strength_target,
        },
        "month": {
            "label": "近 30 天",
            "minutes": vs["month"].minutes,
            "outdoor_km": vs["month"].outdoor_km,
            "runs": vs["month"].runs,
            "plan_runs": (wk.indoor_runs_target + wk.outdoor_runs_target) * 4,
            "strength": vs["month"].strength_sessions,
            "plan_strength": wk.strength_target * 4,
        },
        "quarter": {
            "label": "近 90 天",
            "minutes": vs["quarter"].minutes,
            "outdoor_km": vs["quarter"].outdoor_km,
            "runs": vs["quarter"].runs,
            "plan_runs": (wk.indoor_runs_target + wk.outdoor_runs_target) * 13,
            "strength": vs["quarter"].strength_sessions,
            "plan_strength": wk.strength_target * 13,
        },
    }

    # Real activities list (newest first)
    real_acts = [_activity_to_ui(a) for a in sorted(acts, key=lambda x: (x.date, x.recorded_at), reverse=True)]
    if real_acts:
        payload["activities_seed"] = real_acts[:30]

    # Cycle rail weeks populated from real cycle
    rail_slice = cyc.weeks[:14]
    live_weeks: list[dict[str, Any]] = []
    for w_item in rail_slice:
        w_acts = [a for a in acts if w_item.start_date <= a.date <= w_item.end_date]
        w_runs = [a for a in w_acts if a.track != "strength"]
        w_str = sum(1 for a in w_acts if a.track == "strength" or a.leg_strength_10m is True) + sum(
            daily[d].standalone_strength_count for d in daily if w_item.start_date <= d <= w_item.end_date
        )
        w_km = round(
            sum(
                a.distance_km
                for a in w_runs
                if a.track in ("outdoor_benchmark", "outdoor_other") and a.distance_km is not None
            ),
            1,
        )
        live_weeks.append(
            {
                "id": w_item.week_id,
                "type": w_item.week_type,
                "done": len(w_runs),
                "plan": w_item.indoor_runs_target + w_item.outdoor_runs_target,
                "floor": sum(1 for a in w_runs if a.is_floor_20m),
                "strength": w_str,
                "outdoor_km": w_km if w_km > 0 else w_item.outdoor_target_km,
                "current": w_item.week_id == wk.week_id,
            }
        )
    if live_weeks:
        payload["weeks_14"] = live_weeks

    # 8-week volume bars from real logs (avoid snapping pre-cycle weeks to W01)
    bars: list[dict[str, Any]] = []
    for offset in range(7, -1, -1):
        w_end = today - timedelta(days=offset * 7)
        w_start = w_end - timedelta(days=6)
        w_acts = [a for a in acts if w_start <= a.date <= w_end and a.track != "strength"]
        exact_plan = next((w for w in cyc.weeks if w.start_date <= w_end <= w.end_date), None)
        if exact_plan is not None:
            w_short = exact_plan.week_id[-3:]
            w_label = f"第 {int(exact_plan.week_id[-2:])} 週"
            w_deload = exact_plan.week_type == "deload"
        else:
            w_short = f"{w_start.month}/{w_start.day}"
            w_label = f"{w_start.month}/{w_start.day}–{w_end.month}/{w_end.day}"
            w_deload = False
        bars.append(
            {
                "w": w_short,
                "label": w_label,
                "minutes": int(round(sum(a.duration_min for a in w_acts))),
                "outdoor_km": round(
                    sum(
                        a.distance_km
                        for a in w_acts
                        if a.track in ("outdoor_benchmark", "outdoor_other") and a.distance_km is not None
                    ),
                    1,
                ),
                "runs": len(w_acts),
                "deload": w_deload,
            }
        )
    if any(b["minutes"] > 0 for b in bars):
        payload["weekly_volume_8w"] = bars

    # Live 7-day week strip anchored to real today
    day_keys = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    week_strip: list[dict[str, Any]] = []
    for i in range(7):
        d_cur = wk.start_date + timedelta(days=i)
        d_key = day_keys[i]
        if d_cur == today:
            kind, lbl = "today", "今日"
        elif d_cur < today:
            d_acts = [a for a in acts if a.date == d_cur]
            has_out = any(a.track in ("outdoor_benchmark", "outdoor_other") for a in d_acts)
            has_tm = any(a.track == "treadmill" for a in d_acts)
            has_str = any(a.track == "strength" for a in d_acts) or (
                d_cur in daily and daily[d_cur].standalone_strength_count > 0
            )
            if has_out:
                kind, lbl = "done", "河濱"
            elif has_tm:
                kind, lbl = "done", "室內"
            elif has_str:
                kind, lbl = "done", "護腿"
            else:
                kind, lbl = "rest", "休"
        else:
            if i == 5:
                kind, lbl = "outdoor", "河濱"
            elif d_key in wk.preferred_days:
                kind, lbl = "rest", "室內"
            else:
                kind, lbl = "rest", "休"
        week_strip.append(
            {
                "d": _WEEKDAY_ZH[i],
                "s": lbl,
                "kind": kind,
                "is_today": d_cur == today,
                "is_weekend_slot": (i == 5 and d_cur > today),
            }
        )
    payload["week_strip"] = week_strip

    # Live Progress rolling 7-day buckets when real logs exist
    all_dates = [a.date for a in acts] + list(daily.keys())
    if all_dates:
        min_d = min(all_dates)
        buckets: list[tuple[date, date]] = []
        for offset in range(12):
            b_end = today - timedelta(days=offset * 7)
            b_start = b_end - timedelta(days=6)
            if b_end >= min_d or offset < 2:
                buckets.append((b_start, b_end))
        buckets.reverse()

        if len(buckets) >= 2:
            live_ef: list[dict[str, Any]] = []
            live_wt: list[dict[str, Any]] = []
            s_rhr: list[float | None] = []
            s_hrv: list[float | None] = []
            s_sym: list[int] = []
            s_adh: list[int] = []
            s_ctl: list[float] = []
            s_acwr: list[float | None] = []

            for b_start, b_end in buckets:
                exact_p = next((w for w in cyc.weeks if w.start_date <= b_end <= w.end_date), None)
                w_plan = exact_p or find_week_plan(cyc, b_end)
                w_lbl = exact_p.week_id[-3:] if exact_p is not None else f"{b_start.month}/{b_start.day}"

                b_daily = [daily[d] for d in daily if b_start <= d <= b_end]
                b_rhrs = [float(x.rhr_bpm) for x in b_daily if x.rhr_bpm is not None]
                b_hrvs = [float(x.hrv_ms) for x in b_daily if x.hrv_ms is not None]
                b_syms = [int(x.symptom_score) for x in b_daily if x.symptom_score is not None]
                b_wts = [float(x.fasting_weight_kg) for x in sorted(b_daily, key=lambda y: y.date) if x.fasting_weight_kg is not None]

                s_rhr.append(round(sum(b_rhrs) / len(b_rhrs), 1) if b_rhrs else round(latest_rhr, 1))
                s_hrv.append(round(sum(b_hrvs) / len(b_hrvs), 1) if b_hrvs else (round(latest_hrv, 1) if latest_hrv is not None else None))
                s_sym.append(max(b_syms) if b_syms else 0)
                live_wt.append(
                    {
                        "w": w_lbl,
                        "avg": round(sum(b_wts) / len(b_wts), 1) if b_wts else (round(latest_wt, 1) if latest_wt is not None else None),
                        "daily": [round(v, 1) for v in b_wts],
                    }
                )

                b_runs = [a for a in acts if b_start <= a.date <= b_end and a.track != "strength"]
                b_out = sorted(
                    [a for a in b_runs if a.track in ("outdoor_benchmark", "outdoor_other") and a.distance_km is not None],
                    key=lambda x: (x.date, x.recorded_at),
                    reverse=True,
                )
                top_out = b_out[0] if b_out else None
                raw_ef = (
                    round((top_out.distance_km * 1000.0 / top_out.duration_min) / top_out.avg_hr, 3)
                    if (top_out and top_out.duration_min > 0 and top_out.avg_hr and top_out.avg_hr > 0)
                    else None
                )
                temp_c = top_out.weather.temp_c if (top_out and top_out.weather) else None
                pa_hr = top_out.durability.pa_hr_pct if (top_out and top_out.durability) else None
                hr_val = int(round(top_out.avg_hr)) if (top_out and top_out.avg_hr) else None
                pace_val = _fmt_pace(top_out.avg_pace_sec_per_km) if top_out else None
                live_ef.append(
                    {
                        "w": w_lbl,
                        "km": round(top_out.distance_km, 1) if top_out else 0.0,
                        "raw_ef": raw_ef,
                        "adj_ef": raw_ef,
                        "pa_hr": pa_hr,
                        "temp_c": temp_c,
                        "td_c": top_out.weather.dew_point_c if (top_out and top_out.weather) else None,
                        "h_f": top_out.weather.heat_index if (top_out and top_out.weather) else None,
                        "humid": bool(temp_c is not None and temp_c >= 26),
                        "weather": "—",
                        "pace": pace_val,
                        "hr": hr_val,
                    }
                )

                target_runs = max(1, w_plan.indoor_runs_target + w_plan.outdoor_runs_target)
                s_adh.append(int(round(min(100.0, (len(b_runs) / target_runs) * 100.0))))
                b_dec = dec if b_end == today else evaluate_today_decision(cfg, cyc, daily, acts, b_end)
                s_ctl.append(round(b_dec.load.ctl, 1))
                s_acwr.append(round(b_dec.load.acwr_ref, 2) if b_dec.load.acwr_ref is not None else None)

            payload["ef_series"] = live_ef
            if any(w_item["avg"] is not None for w_item in live_wt):
                payload["weight_series"] = live_wt
            hrv_base = dec.recovery.hrv_baseline_mean or 58.0
            hrv_swc = dec.recovery.hrv_swc or 2.0
            hrv_pad = max(4.0, 2.0 * hrv_swc)
            payload["hrv_band"] = [round(max(20.0, hrv_base - hrv_pad)), round(hrv_base + hrv_pad)]
            payload["live_metric_series"] = {
                "rhr": s_rhr,
                "hrv": s_hrv,
                "plantar": s_sym,
                "adherence": s_adh,
                "ctl": s_ctl,
                "acwr": s_acwr,
                "adherence_pct": int(round(sum(s_adh) / len(s_adh))),
                "ctl_latest": int(round(dec.load.ctl)),
                "acwr_latest": round(dec.load.acwr_ref, 2) if dec.load.acwr_ref is not None else None,
                "tsb_latest": int(round(dec.load.tsb)),
            }

    # Seed inbox timestamps cleanly with active route name
    gate_name = payload["park_gates"][0]["short"]
    payload["inbox_outdoor"]["route"] = f"{gate_name}固定平路"
    payload["inbox_outdoor"]["l30_km"] = dec.l30.l30_km

    return payload


def render_dashboard_html(payload: dict[str, Any]) -> str:
    """Inject escaped hydrated JSON state into the packaged single-file HTML template."""
    tpl = resources.files("pacelab.templates").joinpath("dashboard.html").read_text(encoding="utf-8")
    if tpl.count(PLACEHOLDER) != 1:
        raise ValueError(f"Template must contain exactly one {PLACEHOLDER} placeholder.")
    return tpl.replace(PLACEHOLDER, serialize_hydrated_state(payload), 1)


def write_dashboard_html(output_path: Path, payload: dict[str, Any]) -> Path:
    """Render and atomically write a standalone dashboard HTML artifact."""
    html = render_dashboard_html(payload)
    atomic_write_text(Path(output_path), html)
    return Path(output_path)
