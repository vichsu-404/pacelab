"""Tests for strict Pydantic storage, dual-track invariants, path safety, and tombstone undo/delete."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from pacelab.store import (
    ActivityUpsert,
    DailyUpsert,
    SecretRedactor,
    SecurityError,
    append_activity_event,
    append_daily_event,
    delete_record,
    init_data_repo,
    load_activities,
    load_config,
    load_cycle,
    load_daily_events,
    load_stream_gz,
    materialize_daily_by_date,
    safe_resolve_under,
    sanitize_untrusted_text,
    save_stream_gz,
    undo_last_record,
    validate_safe_id,
)

TZ = ZoneInfo("Asia/Taipei")


def test_init_both_presets_valid(tmp_path: Path) -> None:
    hm = tmp_path / "hm"
    gen = tmp_path / "gen"
    init_data_repo(hm, preset_name="taipei-hm-office-worker", git_init=False)
    init_data_repo(gen, preset_name="general-runner", git_init=False)

    hm_cfg = load_config(hm)
    hm_cyc = load_cycle(hm)
    assert hm_cfg.symptom_watch.mode == "injury_watch"
    assert hm_cfg.symptom_watch.site == "plantar"
    assert hm_cfg.symptom_watch.yellow_threshold == 2
    assert hm_cfg.symptom_watch.red_threshold == 4
    assert len(hm_cyc.weeks) == 52
    assert hm_cyc.weeks[49].is_race_week is True

    gen_cfg = load_config(gen)
    gen_cyc = load_cycle(gen)
    assert gen_cfg.symptom_watch.mode == "general"
    assert gen_cfg.symptom_watch.yellow_threshold == 4
    assert gen_cfg.symptom_watch.red_threshold == 6
    assert gen_cfg.weight_goal is None
    assert len(gen_cyc.weeks) == 16


def test_treadmill_forbids_distance_and_pace() -> None:
    ts = datetime(2027, 4, 8, 20, 0, tzinfo=TZ)
    with pytest.raises(ValidationError):
        ActivityUpsert(
            activity_id="tm-bad-1",
            date=date(2027, 4, 8),
            recorded_at=ts,
            track="treadmill",
            title="室內跑",
            duration_min=45,
            distance_km=6.8,
        )
    with pytest.raises(ValidationError):
        ActivityUpsert(
            activity_id="tm-bad-2",
            date=date(2027, 4, 8),
            recorded_at=ts,
            track="treadmill",
            title="室內跑",
            duration_min=45,
            avg_pace_sec_per_km=390.0,
        )
    ok = ActivityUpsert(
        activity_id="tm-ok",
        date=date(2027, 4, 8),
        recorded_at=ts,
        track="treadmill",
        title="室內跑",
        duration_min=45,
        suppressed_watch_distance_km=6.82,
        suppressed_watch_pace_sec_per_km=388.0,
        avg_hr=141,
    )
    assert ok.distance_km is None
    assert ok.suppressed_watch_distance_km == 6.82


def test_extra_fields_forbidden() -> None:
    with pytest.raises(ValidationError):
        DailyUpsert.model_validate(
            {
                "entry_id": "chk-x",
                "date": "2027-04-08",
                "recorded_at": "2027-04-08T07:00:00+08:00",
                "unknown_field": 123,
            }
        )


def test_undo_and_delete_tombstones_preserve_morning_checkin(tmp_path: Path) -> None:
    init_data_repo(tmp_path, git_init=False)
    t1 = datetime(2027, 4, 8, 7, 0, tzinfo=TZ)
    t2 = datetime(2027, 4, 8, 21, 0, tzinfo=TZ)
    t3 = datetime(2027, 4, 8, 21, 5, tzinfo=TZ)

    append_daily_event(
        tmp_path,
        DailyUpsert(
            entry_id="chk-morning",
            date=date(2027, 4, 8),
            recorded_at=t1,
            symptom_score=0,
            symptom_site="plantar",
            fasting_weight_kg=72.3,
            weight_source="manual",
        ),
    )
    append_daily_event(
        tmp_path,
        DailyUpsert(
            entry_id="str-oops",
            date=date(2027, 4, 8),
            recorded_at=t2,
            standalone_leg_strength=True,
            leg_strength_min=10,
        ),
    )
    append_activity_event(
        tmp_path,
        ActivityUpsert(
            activity_id="act-str-oops",
            date=date(2027, 4, 8),
            recorded_at=t3,
            track="strength",
            title="護腿肌力",
            duration_min=10,
        ),
    )

    assert materialize_daily_by_date(tmp_path)[date(2027, 4, 8)].standalone_strength_count == 1
    assert len(load_activities(tmp_path)) == 1

    # Undo removes most recent record (act-str-oops)
    u1 = undo_last_record(tmp_path)
    assert u1["target_id"] == "act-str-oops"
    assert load_activities(tmp_path) == []

    # Delete removes accidental standalone daily strength while keeping morning check-in intact!
    d2 = delete_record(tmp_path, "str-oops")
    assert d2["log_kind"] == "daily"
    day = materialize_daily_by_date(tmp_path)[date(2027, 4, 8)]
    assert day.symptom_score == 0
    assert day.fasting_weight_kg == 72.3
    assert day.standalone_leg_strength is False
    assert day.standalone_strength_count == 0
    assert [e.entry_id for e in load_daily_events(tmp_path)] == ["chk-morning"]


def test_security_helpers_and_stream_gz(tmp_path: Path) -> None:
    with pytest.raises(SecurityError):
        validate_safe_id("../escape")
    with pytest.raises(SecurityError):
        safe_resolve_under(tmp_path, "../../etc/passwd")

    assert "<script>" not in sanitize_untrusted_text("<script>alert(1)</script>ok")
    red = SecretRedactor(extra_literals=["super-secret-value-123"])
    masked = red.redact("Bearer abcdef1234567890 key=super-secret-value-123")
    assert "abcdef1234567890" not in masked
    assert "super-secret-value-123" not in masked
    assert "[REDACTED len=" in masked

    rows = [[0, 1.0, 140, 2.7, 174.0, 0.0, 0, 240, 82, 8.1, 950]]
    save_stream_gz(tmp_path, "act-001", rows)
    assert load_stream_gz(tmp_path, "act-001") == rows
