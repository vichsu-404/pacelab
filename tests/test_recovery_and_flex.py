"""Tests for dual-mode symptom_watch (injury_watch vs general), recovery/LEA, and weekly budget flex."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from pacelab.engine import (
    compute_volume_summary,
    evaluate_recovery_and_lea,
    evaluate_symptom_gate,
    evaluate_today_decision,
)
from pacelab.store import (
    ActivityUpsert,
    AthleteConfig,
    DailyUpsert,
    ResolvedDailyDay,
    SymptomWatchConfig,
    append_activity_event,
    append_daily_event,
    init_data_repo,
    load_activities,
    load_config,
    load_cycle,
    materialize_daily_by_date,
)

TZ = ZoneInfo("Asia/Taipei")


def _day(d: date, **kw) -> ResolvedDailyDay:
    return ResolvedDailyDay(date=d, **kw)


def test_plantar_injury_watch_sticky_and_7day_cooldown() -> None:
    watch = SymptomWatchConfig(
        mode="injury_watch",
        site="plantar",
        label="晨起第一步足底緊痛",
        yellow_threshold=2,
        red_threshold=4,
        cooldown_days=7,
        cooldown_max_score=1,
        sticky_hours=72,
    )
    d0 = date(2027, 4, 1)
    # Yellow at d0; missing check-in on d0+2 inherits via 72h sticky
    daily = {d0: _day(d0, symptom_score=2)}
    g_sticky = evaluate_symptom_gate(daily, [], d0 + timedelta(days=2), watch)
    assert g_sticky.severity == "yellow"
    assert g_sticky.sticky_inherited is True
    assert g_sticky.hide_floor_workout is True

    # Red at d0; 5 clear days <=1 still locked (2 remaining)
    daily_r = {d0: _day(d0, symptom_score=4)}
    for k in range(1, 6):
        daily_r[d0 + timedelta(days=k)] = _day(d0 + timedelta(days=k), symptom_score=1)
    g_lock = evaluate_symptom_gate(daily_r, [], d0 + timedelta(days=5), watch)
    assert g_lock.severity == "red" and g_lock.cooldown_remaining_days == 2

    # 7 consecutive clear days unlocks!
    for k in (6, 7):
        daily_r[d0 + timedelta(days=k)] = _day(d0 + timedelta(days=k), symptom_score=0)
    g_ok = evaluate_symptom_gate(daily_r, [], d0 + timedelta(days=7), watch)
    assert g_ok.severity == "green"


def test_general_runner_recovery_uses_rhr_hrv_and_relaxed_soreness() -> None:
    watch = SymptomWatchConfig(
        mode="general",
        site="general",
        label="晨起下肢痠痛／疲勞",
        yellow_threshold=4,
        red_threshold=6,
        cooldown_days=2,
        cooldown_max_score=2,
        sticky_hours=48,
    )
    cfg = AthleteConfig(hr_max=190, easy_hr_upper=148, symptom_watch=watch)
    as_of = date(2027, 4, 10)

    # Soreness = 2 is normal DOMS for general runner -> stays GREEN
    daily = {as_of: _day(as_of, symptom_score=2)}
    g_ok = evaluate_symptom_gate(daily, [], as_of, watch)
    assert g_ok.severity == "green"

    # Soreness = 4 -> YELLOW downgrade
    daily_y = {as_of: _day(as_of, symptom_score=4)}
    assert evaluate_symptom_gate(daily_y, [], as_of, watch).severity == "yellow"

    # Sharp localized pain overrides score -> immediate RED stop
    daily_sharp = {as_of: _day(as_of, symptom_score=1, sharp_localized_pain=True)}
    assert evaluate_symptom_gate(daily_sharp, [], as_of, watch).severity == "red"

    # Build 60-day baseline (HRV ~60, RHR ~52), recent 7d suppressed (HRV 48, RHR 57)
    base_daily: dict[date, ResolvedDailyDay] = {}
    for offset in range(10, 40):
        dd = as_of - timedelta(days=offset)
        base_daily[dd] = _day(dd, hrv_ms=60.0 + (offset % 3 - 1), rhr_bpm=52)
    for offset in range(0, 5):
        dd = as_of - timedelta(days=offset)
        base_daily[dd] = _day(dd, symptom_score=1, hrv_ms=48.0, rhr_bpm=57)
    rec = evaluate_recovery_and_lea(base_daily, as_of, cfg)
    assert rec.hrv_low is True and rec.rhr_elevated is True
    assert "RECOVERY_YELLOW" in rec.flags
    assert rec.recovery_status == "fatigued"


def test_lea_yellow_and_weekly_no_makeup_rebalance(tmp_path: Path) -> None:
    init_data_repo(tmp_path, preset_name="taipei-hm-office-worker", git_init=False)
    cfg = load_config(tmp_path)
    cyc = load_cycle(tmp_path)
    as_of = date(2027, 4, 9)  # Friday of W14

    # 3 weeks rapid weight drop (~1.5% / wk) + plantar 2
    for offset, wt in [(16, 76.0), (9, 74.8), (2, 73.6)]:
        d = as_of - timedelta(days=offset)
        append_daily_event(
            tmp_path,
            DailyUpsert(
                entry_id=f"wt-{offset}", date=d, recorded_at=datetime.combine(d, datetime.min.time(), tzinfo=TZ),
                fasting_weight_kg=wt, weight_source="manual",
            ),
        )
    append_daily_event(
        tmp_path,
        DailyUpsert(
            entry_id="chk-now", date=as_of, recorded_at=datetime(2027, 4, 9, 7, 0, tzinfo=TZ),
            symptom_score=2, fasting_weight_kg=73.4, rhr_bpm=56,
        ),
    )
    dec = evaluate_today_decision(cfg, cyc, materialize_daily_by_date(tmp_path), load_activities(tmp_path), as_of)
    assert "LEA_RISK_YELLOW" in dec.active_flags
    assert "WEEK_REBALANCE" in dec.active_flags
    assert dec.weekly_budget.outdoor_cap_km <= dec.l30.l30_km
    assert "fri" in dec.weekly_budget.slide_blocked_days

    # Rolling windows are fixed 7d / 30d / 90d
    append_activity_event(
        tmp_path,
        ActivityUpsert(
            activity_id="tm-w14", date=as_of - timedelta(days=1),
            recorded_at=datetime(2027, 4, 8, 20, 0, tzinfo=TZ),
            track="treadmill", title="跑", duration_min=45,
        ),
    )
    vol = compute_volume_summary(load_activities(tmp_path), materialize_daily_by_date(tmp_path), as_of)
    assert [vol[k].label for k in ("week", "month", "quarter")] == ["近 7 天", "近 30 天", "近 90 天"]
    assert vol["week"].minutes == 45 and vol["week"].outdoor_km == 0.0
