"""Tests for engine.py signal filters, L30 spike lock, durability/heat, and load math."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from pacelab.engine import (
    calibrate_load_models,
    check_benchmark_geofence,
    compute_btrimp,
    compute_ctl_atl_tsb,
    compute_durability,
    compute_heat_slowdown_pct,
    compute_l30_status,
    detect_cadence_lock,
    extract_steady_state,
    normalize_spm,
)
from pacelab.store import ActivityUpsert, AthleteConfig, BenchmarkRoute, LoadSummary

TZ = ZoneInfo("Asia/Taipei")


def _cfg(**kwargs) -> AthleteConfig:
    base = {
        "hr_max": 188,
        "easy_hr_upper": 146,
        "initial_l30_seed_km": 10.0,
        "initial_hr_rest_seed": 54,
    }
    base.update(kwargs)
    return AthleteConfig(**base)


def test_normalize_spm_skips_double_above_120() -> None:
    assert normalize_spm(87, 0.5) == 175.0
    assert normalize_spm(176, 0.0) == 176.0
    assert normalize_spm(115, 0.0, median_raw=168.0) == 115.0


def test_cadence_lock_interpolates_short_and_flags_long() -> None:
    # 1000s active run; 80s locked (8% < 15%, < 300s) -> interpolate
    short_samples = [{"dt_sec": 1.0, "hr": 140.0, "spm": 172.0} for _ in range(500)]
    short_samples += [{"dt_sec": 1.0, "hr": 172.0, "spm": 172.0} for _ in range(80)]
    short_samples += [{"dt_sec": 1.0, "hr": 142.0, "spm": 172.0} for _ in range(420)]
    res_short = detect_cadence_lock(short_samples, easy_hr_upper=146, talk_test_band="full_sentence")
    assert res_short.hr_quality == "interpolated"
    assert res_short.needs_hr_review is False
    assert 140.0 < res_short.corrected_hr[540] < 142.0

    # Long lock (>= 300s) -> prompt review
    long_samples = [{"dt_sec": 1.0, "hr": 140.0, "spm": 172.0} for _ in range(100)]
    long_samples += [{"dt_sec": 1.0, "hr": 173.0, "spm": 172.0} for _ in range(360)]
    long_samples += [{"dt_sec": 1.0, "hr": 141.0, "spm": 172.0} for _ in range(100)]
    res_long = detect_cadence_lock(long_samples, easy_hr_upper=146, talk_test_band="full_sentence")
    assert res_long.hr_quality == "cadence_lock_suspect"
    assert res_long.needs_hr_review is True


def test_geofence_and_steady_state() -> None:
    route = BenchmarkRoute(
        id="dajia",
        short="大佳",
        label="大佳河濱",
        center_lat=25.0725,
        center_lon=121.5390,
        bbox=(25.066, 121.520, 25.080, 121.560),
        max_elevation_gain_m=50.0,
    )
    pts = [(25.072, 121.538)] * 9 + [(25.090, 121.538)]
    rid, ratio = check_benchmark_geofence(pts, 18.0, [route])
    assert rid == "dajia" and ratio == 0.9

    rid_hill, _ = check_benchmark_geofence(pts, 85.0, [route])
    assert rid_hill is None

    samples = [
        {"elapsed_sec": t, "dt_sec": 10.0, "distance_m": t * 2.7, "speed_mps": 2.7, "hr": 145.0, "paused": False}
        for t in range(0, 1800, 10)
    ]
    st = extract_steady_state(samples, wind_kmh=22.0)
    assert st.steady_valid is True
    assert st.high_wind is True
    assert st.steady_duration_sec > 800


def test_l30_yellow_red_race_exempt_and_gap_reset() -> None:
    cfg = _cfg()
    base = date(2027, 4, 10)
    prev = ActivityUpsert(
        activity_id="out-1",
        date=base - timedelta(days=7),
        recorded_at=datetime(2027, 4, 3, 7, 0, tzinfo=TZ),
        track="outdoor_benchmark",
        title="河濱長跑",
        duration_min=62,
        distance_km=10.0,
        gps_valid_ratio=0.95,
    )
    y = compute_l30_status([prev], base, cfg, candidate_km=11.5)
    assert y.candidate_severity == "yellow" and y.flag == "L30_YELLOW"

    r = compute_l30_status([prev], base, cfg, candidate_km=12.5)
    assert r.candidate_severity == "red" and r.flag == "L30_RED"

    race = compute_l30_status([prev], base, cfg, candidate_km=21.1, is_race_day=True)
    assert race.candidate_severity == "ok"

    # Gap 16 days with NO indoor runs -> 0.75x
    old = prev.model_copy(update={"date": base - timedelta(days=16)})
    reset_stop = compute_l30_status([old], base, cfg)
    assert reset_stop.reset_applied is True and reset_stop.l30_km == 7.5

    # Gap 16 days WITH 2 steady indoor runs -> 0.85x
    tm1 = ActivityUpsert(
        activity_id="tm-1", date=base - timedelta(days=5), recorded_at=datetime(2027, 4, 5, 20, 0, tzinfo=TZ),
        track="treadmill", title="室內", duration_min=45, avg_hr=140,
    )
    tm2 = tm1.model_copy(update={"activity_id": "tm-2", "date": base - timedelta(days=3)})
    reset_tm = compute_l30_status([old, tm1, tm2], base, cfg)
    assert reset_tm.reset_applied is True and reset_tm.l30_km == 8.5


def test_durability_heat_and_btrimp_calibration() -> None:
    h_idx, pct, risk = compute_heat_slowdown_pct(32.0, 26.5)
    assert h_idx > 160 and pct > 6.0 and risk is True

    samples = [
        {"speed_mps": 2.7, "hr": 144.0, "gct_ms": 238.0, "spm": 176.0}
        for _ in range(15)
    ] + [
        {"speed_mps": 2.7, "hr": 148.0, "gct_ms": 244.0, "spm": 174.0}
        for _ in range(15)
    ]
    dur = compute_durability(samples, temp_c=30.0, dewpoint_c=23.0)
    assert dur.pa_hr_pct < 5.0 and dur.durability_tier == "solid"
    assert dur.heat_adjusted_ef is not None and dur.heat_adjusted_ef > dur.raw_ef
    assert dur.gct_drift_ms == 6.0 and dur.cadence_drift_spm == -2.0

    b_samples = [{"dt_sec": 5.0, "hr": 145.0, "paused": False} for _ in range(360)]
    trimp = compute_btrimp(b_samples, hr_rest=54.0, hr_max=188.0, sex_trimp_k=1.92)
    assert 35.0 < trimp < 85.0

    # Cold start calibration
    cold = calibrate_load_models([])
    assert cold.edwards_factor == 0.70 and cold.srpe_factor == 0.45 and cold.cold_start_edwards is True
    # >= 15 pairs fits no-intercept slope
    pairs = [(100.0, 80.0)] * 16
    warm = calibrate_load_models([], edwards_pairs=pairs)
    assert warm.cold_start_edwards is False and abs(warm.edwards_factor - 0.80) < 0.01

    acts = [
        ActivityUpsert(
            activity_id=f"a-{i}", date=date(2027, 4, 1) + timedelta(days=i),
            recorded_at=datetime(2027, 4, 1, 20, 0, tzinfo=TZ),
            track="treadmill", title="跑", duration_min=45,
            load=LoadSummary(raw_load=60.0, btrimp_eq=60.0, load_method="btrimp"),
        )
        for i in range(10)
    ]
    ld = compute_ctl_atl_tsb(acts, date(2027, 4, 10))
    assert ld.atl > ld.ctl > 0 and ld.tsb < 0
