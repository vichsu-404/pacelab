"""End-to-end 14-week synthetic runner simulation covering both injury_watch and general presets."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from pacelab.engine import evaluate_today_decision
from pacelab.store import (
    ActivityUpsert,
    DailyUpsert,
    LoadSummary,
    append_activity_event,
    append_daily_event,
    delete_record,
    init_data_repo,
    load_activities,
    load_config,
    load_cycle,
    materialize_daily_by_date,
)

TZ = ZoneInfo("Asia/Taipei")


def test_14_week_synthetic_taipei_runner(tmp_path: Path) -> None:
    init_data_repo(tmp_path, preset_name="taipei-hm-office-worker", git_init=False)
    cfg = load_config(tmp_path)
    cyc = load_cycle(tmp_path)
    start = date(2027, 1, 4)

    for w in range(14):
        ws = start + timedelta(days=w * 7)
        # Morning check-ins all week; W13 Wed plantar score = 2
        for d_off in range(7):
            d = ws + timedelta(days=d_off)
            score = 2 if (w == 12 and d_off == 2) else (1 if d_off == 5 else 0)
            append_daily_event(
                tmp_path,
                DailyUpsert(
                    entry_id=f"c-{w}-{d_off}",
                    date=d,
                    recorded_at=datetime.combine(d, datetime.min.time(), tzinfo=TZ) + timedelta(hours=7),
                    symptom_score=score,
                    symptom_site="plantar",
                    fasting_weight_kg=round(75.0 - (w * 0.2), 1),
                    rhr_bpm=max(50, 56 - w // 3),
                    hrv_ms=56.0 + (w % 4),
                ),
            )
        # 2 treadmill runs + 1 outdoor run
        for d_off in (1, 3):
            d = ws + timedelta(days=d_off)
            dur = 20.0 if (w == 10 and d_off == 3) else 45.0
            append_activity_event(
                tmp_path,
                ActivityUpsert(
                    activity_id=f"tm-{w}-{d_off}", date=d,
                    recorded_at=datetime.combine(d, datetime.min.time(), tzinfo=TZ) + timedelta(hours=20),
                    track="treadmill", title="室內跑步機", duration_min=dur,
                    is_floor_20m=(dur == 20.0), avg_hr=139.0,
                    load=LoadSummary(raw_load=dur * 1.4, btrimp_eq=dur * 1.4, load_method="btrimp"),
                ),
            )
        sat = ws + timedelta(days=5)
        km = 7.5 + min(4.0, w * 0.3)
        if w % 4 == 3:
            km = round(km * 0.75, 1)
        append_activity_event(
            tmp_path,
            ActivityUpsert(
                activity_id=f"out-{w}", date=sat,
                recorded_at=datetime.combine(sat, datetime.min.time(), tzinfo=TZ) + timedelta(hours=7),
                track="outdoor_benchmark", title="大佳河濱長跑", duration_min=km * 6.3,
                distance_km=km, gps_valid_ratio=0.95, avg_hr=146.0,
                load=LoadSummary(raw_load=km * 11.0, btrimp_eq=km * 11.0, load_method="btrimp"),
            ),
        )

    # Simulate accidental extra leg strength session and delete it
    oops_day = start + timedelta(days=13 * 7)
    append_activity_event(
        tmp_path,
        ActivityUpsert(
            activity_id="str-oops", date=oops_day,
            recorded_at=datetime.combine(oops_day, datetime.min.time(), tzinfo=TZ) + timedelta(hours=21),
            track="strength", title="護腿肌力", duration_min=10.0,
        ),
    )
    delete_record(tmp_path, "str-oops")

    # Check W13 Wednesday triggers PLANTAR_YELLOW
    dec_w13 = evaluate_today_decision(cfg, cyc, materialize_daily_by_date(tmp_path), load_activities(tmp_path), start + timedelta(days=12 * 7 + 2))
    assert "PLANTAR_YELLOW" in dec_w13.active_flags
    assert dec_w13.floor_workout_allowed is False

    # Check W14 Saturday is healthy and CTL built cleanly
    dec_w14 = evaluate_today_decision(cfg, cyc, materialize_daily_by_date(tmp_path), load_activities(tmp_path), start + timedelta(days=13 * 7 + 5))
    assert dec_w14.load.ctl > 15.0
    assert dec_w14.volume_summary["quarter"].outdoor_km > 80.0
    assert all(a.activity_id != "str-oops" for a in load_activities(tmp_path))
