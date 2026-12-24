"""Deterministic sports-science engine, signal filters, and decision state machine."""

from __future__ import annotations

import math
import statistics
from datetime import date, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from pacelab.store import (
    ActivityUpsert,
    AthleteConfig,
    BenchmarkRoute,
    ResolvedDailyDay,
    SymptomWatchConfig,
    TrainingCycle,
    WeekPlan,
)

# Hadley (2013) heat-index (T_F + Td_F) -> approximate slowdown % table (Tier 3-4, ±3%)
_HEAT_TABLE: list[tuple[float, float]] = [
    (100.0, 0.0),
    (110.0, 0.5),
    (120.0, 1.0),
    (130.0, 2.0),
    (140.0, 3.0),
    (150.0, 4.5),
    (160.0, 6.0),
    (170.0, 8.0),
    (180.0, 10.0),
]


class CadenceLockResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hr_quality: Literal["clean", "interpolated", "cadence_lock_suspect"]
    flagged_sec: float = 0.0
    active_sec: float = 0.0
    flagged_ratio: float = 0.0
    needs_hr_review: bool = False
    reasons: list[str] = Field(default_factory=list)
    corrected_hr: list[float | None] = Field(default_factory=list)


class SteadyStateResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    samples: list[dict[str, Any]]
    steady_duration_sec: int
    speed_cv: float | None
    steady_valid: bool
    high_wind: bool


class L30Status(BaseModel):
    model_config = ConfigDict(extra="forbid")

    l30_km: float
    yellow_threshold_km: float
    red_threshold_km: float
    epoch_start_date: date
    reset_applied: bool = False
    reset_reason: str | None = None
    gap_days: int | None = None
    candidate_severity: Literal["ok", "yellow", "red"] = "ok"
    candidate_delta_pct: float | None = None
    flag: str | None = None


class DurabilityOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    raw_ef: float
    heat_adjusted_ef: float | None
    heat_index_f: float | None
    heat_slowdown_pct: float
    heat_risk: bool
    pa_hr_pct: float
    durability_tier: Literal["solid", "developing", "drift"]
    gct_drift_ms: float | None
    cadence_drift_spm: float | None


class CalibrationFactors(BaseModel):
    model_config = ConfigDict(extra="forbid")

    edwards_factor: float = 0.70
    srpe_factor: float = 0.45
    edwards_pairs: int = 0
    srpe_pairs: int = 0
    cold_start_edwards: bool = True
    cold_start_srpe: bool = True


class LoadMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ctl: float
    atl: float
    tsb: float
    acwr_ref: float | None = None  # Informational only; never drives red alerts


class SymptomGateResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["injury_watch", "general"]
    site: str
    severity: Literal["green", "yellow", "red"]
    effective_score: int | None
    sticky_inherited: bool = False
    sticky_source_date: date | None = None
    cooldown_remaining_days: int = 0
    trigger_reason: str | None = None
    hide_floor_workout: bool = False
    freeze_progression: bool = False
    flags: list[str] = Field(default_factory=list)


class RecoveryLeaResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hrv_baseline_mean: float | None = None
    hrv_recent_7d: float | None = None
    hrv_swc: float | None = None
    hrv_low: bool = False
    rhr_baseline_mean: float | None = None
    rhr_recent_7d: float | None = None
    rhr_elevated: bool = False
    weight_weekly_loss_pct: float | None = None
    lea_risk_yellow: bool = False
    recovery_status: Literal["optimal", "moderate", "fatigued"] = "optimal"
    flags: list[str] = Field(default_factory=list)


class VolumeBucket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    days: int
    minutes: int
    outdoor_km: float
    runs: int
    strength_sessions: int


class WeeklyBudgetStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    week_id: str
    week_type: str
    phase_label: str
    target_runs: int
    completed_runs: int
    full_runs: int
    floor_runs: int
    missed_runs: int
    target_strength: int
    completed_strength: int
    outdoor_done_km: float
    outdoor_target_km: float
    outdoor_cap_km: float
    rebalance_active: bool
    slide_blocked_days: list[str] = Field(default_factory=list)
    habit_streak_pct: float
    raw_full_adherence_pct: float
    medical_protected: bool = False


class TodayDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    as_of: date
    max_severity: Literal["green", "yellow", "red"]
    recommended_plan: Literal["A", "B", "C", "D", "rest_protect"]
    floor_workout_allowed: bool
    headline: str
    guidance: str
    active_flags: list[str] = Field(default_factory=list)
    symptom_gate: SymptomGateResult
    l30: L30Status
    recovery: RecoveryLeaResult
    load: LoadMetrics
    weekly_budget: WeeklyBudgetStatus
    volume_summary: dict[str, VolumeBucket]


# ===== 1. Cadence Normalization & Cadence-Lock Filter =====


def normalize_spm(cadence: float, fractional: float = 0.0, median_raw: float | None = None) -> float:
    """Normalize raw FIT cadence to steps-per-minute; skip x2 if already full-cycle spm (>120)."""
    raw = float(cadence) + float(fractional)
    ref = float(median_raw) if median_raw is not None else raw
    return raw if ref > 120.0 else raw * 2.0


def _pearson_corr(xs: list[float], ys: list[float]) -> float:
    if len(xs) < 2 or len(xs) != len(ys):
        return 0.0
    mx = statistics.fmean(xs)
    my = statistics.fmean(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    dx = sum((x - mx) ** 2 for x in xs)
    dy = sum((y - my) ** 2 for y in ys)
    if dx <= 1e-9 or dy <= 1e-9:
        return 0.0
    return num / math.sqrt(dx * dy)


def detect_cadence_lock(
    samples: list[dict[str, Any]],
    easy_hr_upper: int,
    talk_test_band: str | None = None,
) -> CadenceLockResult:
    """Flag wrist HR cadence-lock segments (>=60s, |HR-spm|<=3, spm>=140 + secondary trigger)."""
    n = len(samples)
    if n == 0:
        return CadenceLockResult(hr_quality="clean")

    active_sec = 0.0
    in_run: list[int] = []
    candidate_runs: list[list[int]] = []

    def _flush() -> None:
        nonlocal in_run
        if not in_run:
            return
        dur = sum(float(samples[i].get("dt_sec", 1.0)) for i in in_run)
        if dur >= 60.0:
            candidate_runs.append(in_run)
        in_run = []

    for idx, s in enumerate(samples):
        if s.get("paused"):
            _flush()
            continue
        dt = max(0.0, float(s.get("dt_sec", 1.0)))
        active_sec += dt
        hr = s.get("hr")
        spm = s.get("spm")
        if hr is not None and spm is not None and float(spm) >= 140.0 and abs(float(hr) - float(spm)) <= 3.0:
            in_run.append(idx)
        else:
            _flush()
    _flush()

    flagged_indices: set[int] = set()
    reasons: list[str] = []

    for run in candidate_runs:
        triggered = False
        # Trigger A: sharp HR jump into lock (>1.5 bpm/s)
        first = run[0]
        if first > 0 and samples[first - 1].get("hr") is not None and not samples[first - 1].get("paused"):
            dt_step = max(0.5, float(samples[first].get("dt_sec", 1.0)))
            slope = (float(samples[first]["hr"]) - float(samples[first - 1]["hr"])) / dt_step
            if slope > 1.5:
                triggered = True
                if "entry_slope" not in reasons:
                    reasons.append("entry_slope")
        elif len(run) >= 2:
            dt_step = max(0.5, float(samples[run[1]].get("dt_sec", 1.0)))
            slope = (float(samples[run[1]]["hr"]) - float(samples[run[0]]["hr"])) / dt_step
            if slope > 1.5:
                triggered = True
                if "entry_slope" not in reasons:
                    reasons.append("entry_slope")

        # Trigger B: corr(delta HR, delta spm) >= 0.85
        if len(run) >= 4:
            d_hr = [float(samples[run[k]]["hr"]) - float(samples[run[k - 1]]["hr"]) for k in range(1, len(run))]
            d_spm = [float(samples[run[k]]["spm"]) - float(samples[run[k - 1]]["spm"]) for k in range(1, len(run))]
            if _pearson_corr(d_hr, d_spm) >= 0.85:
                triggered = True
                if "delta_corr" not in reasons:
                    reasons.append("delta_corr")

        # Trigger C: HR exceeds easy ceiling + 10 while runner reports full_sentence talk test
        mean_hr = statistics.fmean(float(samples[i]["hr"]) for i in run)
        if talk_test_band == "full_sentence" and mean_hr > easy_hr_upper + 10:
            triggered = True
            if "hr_rpe_mismatch" not in reasons:
                reasons.append("hr_rpe_mismatch")

        if triggered:
            flagged_indices.update(run)

    corrected: list[float | None] = [
        float(s["hr"]) if s.get("hr") is not None else None for s in samples
    ]
    if not flagged_indices:
        return CadenceLockResult(
            hr_quality="clean",
            active_sec=active_sec,
            corrected_hr=corrected,
        )

    flagged_sec = sum(float(samples[i].get("dt_sec", 1.0)) for i in flagged_indices)
    ratio = flagged_sec / active_sec if active_sec > 0 else 1.0

    if flagged_sec < 300.0 and ratio < 0.15:
        # Linearly interpolate short flagged spans
        for i in sorted(flagged_indices):
            left = next((j for j in range(i - 1, -1, -1) if j not in flagged_indices and corrected[j] is not None), None)
            right = next((j for j in range(i + 1, n) if j not in flagged_indices and corrected[j] is not None), None)
            if left is not None and right is not None:
                frac = (i - left) / (right - left)
                corrected[i] = round(corrected[left] + (corrected[right] - corrected[left]) * frac, 1)
            elif left is not None:
                corrected[i] = corrected[left]
            elif right is not None:
                corrected[i] = corrected[right]
        return CadenceLockResult(
            hr_quality="interpolated",
            flagged_sec=round(flagged_sec, 1),
            active_sec=round(active_sec, 1),
            flagged_ratio=round(ratio, 4),
            needs_hr_review=False,
            reasons=reasons,
            corrected_hr=corrected,
        )

    return CadenceLockResult(
        hr_quality="cadence_lock_suspect",
        flagged_sec=round(flagged_sec, 1),
        active_sec=round(active_sec, 1),
        flagged_ratio=round(ratio, 4),
        needs_hr_review=True,
        reasons=reasons,
        corrected_hr=corrected,
    )


# ===== 2. Geofence & Steady-State Extraction =====


def check_benchmark_geofence(
    gps_points: list[tuple[float, float]],
    elevation_gain_m: float,
    routes: list[BenchmarkRoute],
) -> tuple[str | None, float]:
    """Return (matched_route_id, valid_ratio) requiring >=80% points inside bbox and flat elevation."""
    if not gps_points or not routes:
        return None, 0.0
    best_id: str | None = None
    best_ratio = 0.0
    for route in routes:
        min_lat, min_lon, max_lat, max_lon = route.bbox
        inside = sum(
            1
            for lat, lon in gps_points
            if min_lat <= lat <= max_lat and min_lon <= lon <= max_lon
        )
        ratio = inside / len(gps_points)
        if ratio > best_ratio:
            best_ratio = ratio
            if ratio >= 0.80 and elevation_gain_m < route.max_elevation_gain_m:
                best_id = route.id
    return best_id, round(best_ratio, 4)


def extract_steady_state(
    samples: list[dict[str, Any]],
    wind_kmh: float | None = None,
) -> SteadyStateResult:
    """Trim initial max(10m, 1.5km) and final 5m, exclude pauses, and validate speed CV < 5%."""
    high_wind = wind_kmh is not None and wind_kmh >= 20.0
    if not samples:
        return SteadyStateResult(
            samples=[], steady_duration_sec=0, speed_cv=None, steady_valid=False, high_wind=high_wind
        )
    max_elapsed = max(float(s.get("elapsed_sec", 0.0)) for s in samples)
    end_cut = max_elapsed - 300.0
    kept = [
        s
        for s in samples
        if not s.get("paused")
        and float(s.get("elapsed_sec", 0.0)) >= 600.0
        and float(s.get("distance_m", 0.0)) >= 1500.0
        and float(s.get("elapsed_sec", 0.0)) <= end_cut
        and (s.get("speed_mps") or 0.0) > 0.5
        and (s.get("hr") or 0.0) > 40.0
    ]
    steady_sec = int(round(sum(float(s.get("dt_sec", 1.0)) for s in kept)))
    speeds = [float(s["speed_mps"]) for s in kept]
    if len(speeds) < 2:
        return SteadyStateResult(
            samples=kept,
            steady_duration_sec=steady_sec,
            speed_cv=None,
            steady_valid=False,
            high_wind=high_wind,
        )
    mean_sp = statistics.fmean(speeds)
    cv = statistics.pstdev(speeds) / mean_sp if mean_sp > 0 else 1.0
    return SteadyStateResult(
        samples=kept,
        steady_duration_sec=steady_sec,
        speed_cv=round(cv, 4),
        steady_valid=cv < 0.05,
        high_wind=high_wind,
    )


# ===== 3. Single-Session Spike Lock (L30, Frandsen 2025) =====


def compute_l30_status(
    activities: list[ActivityUpsert],
    as_of: date,
    config: AthleteConfig,
    candidate_km: float | None = None,
    is_race_day: bool = False,
    l30_epoch_start_date: date | None = None,
) -> L30Status:
    """Compute rolling 30-day longest valid outdoor run with >=14d gap reset and +10%/+2km gates."""
    epoch = l30_epoch_start_date or (as_of - timedelta(days=30))
    window_start = max(as_of - timedelta(days=30), epoch)

    valid_outdoor = [
        a
        for a in activities
        if a.track in ("outdoor_benchmark", "outdoor_other")
        and a.distance_km is not None
        and (a.gps_valid_ratio is None or a.gps_valid_ratio >= 0.80)
        and a.date < as_of
    ]
    prior_distances_30d = [a.distance_km for a in valid_outdoor if a.date >= window_start and a.distance_km is not None]
    last_outdoor_date = max((a.date for a in valid_outdoor), default=None)
    gap_days = (as_of - last_outdoor_date).days if last_outdoor_date is not None else None

    base_l30 = max(prior_distances_30d) if prior_distances_30d else config.initial_l30_seed_km
    reset_applied = False
    reset_reason: str | None = None
    effective_epoch = epoch

    if gap_days is not None and gap_days >= 14:
        # Look back over the athlete's previous outdoor runs if 30d window emptied out
        hist_max = max((a.distance_km for a in valid_outdoor if a.distance_km is not None), default=config.initial_l30_seed_km)
        anchor_km = max(base_l30, hist_max) if not prior_distances_30d else base_l30
        recent_indoor = [
            a
            for a in activities
            if a.track == "treadmill" and (as_of - timedelta(days=14)) <= a.date < as_of
        ]
        reset_applied = True
        effective_epoch = as_of
        if len(recent_indoor) >= 2:
            base_l30 = round(anchor_km * 0.85, 2)
            reset_reason = f"outdoor_gap_{gap_days}d_steady_indoor_0.85x"
        elif gap_days <= 20:
            base_l30 = round(anchor_km * 0.75, 2)
            reset_reason = f"outdoor_gap_{gap_days}d_stop_0.75x"
        elif gap_days <= 30:
            base_l30 = round(anchor_km * 0.65, 2)
            reset_reason = f"outdoor_gap_{gap_days}d_stop_0.65x"
        else:
            base_l30 = round(min(anchor_km * 0.50, 8.0), 2)
            reset_reason = f"outdoor_gap_{gap_days}d_stop_0.50x_cap8k"

    yellow_km = round(base_l30 * 1.10, 2)
    red_km = round(base_l30 + 2.0, 2)
    severity: Literal["ok", "yellow", "red"] = "ok"
    delta_pct: float | None = None
    flag: str | None = None

    if candidate_km is not None:
        delta_pct = round(((candidate_km - base_l30) / base_l30) * 100.0, 1) if base_l30 > 0 else 0.0
        if not is_race_day:
            if candidate_km > red_km + 1e-6:
                severity = "red"
                flag = "L30_RED"
            elif candidate_km > yellow_km + 1e-6:
                severity = "yellow"
                flag = "L30_YELLOW"

    return L30Status(
        l30_km=round(base_l30, 2),
        yellow_threshold_km=yellow_km,
        red_threshold_km=red_km,
        epoch_start_date=effective_epoch,
        reset_applied=reset_applied,
        reset_reason=reset_reason,
        gap_days=gap_days,
        candidate_severity=severity,
        candidate_delta_pct=delta_pct,
        flag=flag,
    )


# ===== 4. Durability & Hadley Heat Adjustment =====


def compute_heat_slowdown_pct(temp_c: float, dewpoint_c: float) -> tuple[float, float, bool]:
    """Return (heat_index_f, slowdown_pct, heat_risk) via Hadley (2013) H = T(F) + Td(F)."""
    t_f = temp_c * 9.0 / 5.0 + 32.0
    td_f = dewpoint_c * 9.0 / 5.0 + 32.0
    h_idx = t_f + td_f
    heat_risk = h_idx >= 175.0 or dewpoint_c >= 26.0

    if h_idx <= _HEAT_TABLE[0][0]:
        pct = 0.0
    elif h_idx >= _HEAT_TABLE[-1][0]:
        pct = min(20.0, _HEAT_TABLE[-1][1] + (h_idx - 180.0) * 0.2)
    else:
        pct = 0.0
        for (h0, p0), (h1, p1) in zip(_HEAT_TABLE, _HEAT_TABLE[1:], strict=False):
            if h0 <= h_idx <= h1:
                pct = p0 + (p1 - p0) * ((h_idx - h0) / (h1 - h0))
                break
    return round(h_idx, 1), round(pct, 2), heat_risk


def compute_durability(
    steady_samples: list[dict[str, Any]],
    temp_c: float | None = None,
    dewpoint_c: float | None = None,
) -> DurabilityOutput:
    """Compute raw EF, Pa:Hr decoupling, optional heat-adjusted EF, and GCT/cadence drift."""
    valid = [
        s
        for s in steady_samples
        if (s.get("speed_mps") or 0.0) > 0.0 and (s.get("hr") or 0.0) > 0.0
    ]
    if len(valid) < 2:
        raise ValueError("Need at least 2 valid steady-state samples to compute durability.")

    mean_sp = statistics.fmean(float(s["speed_mps"]) for s in valid)
    mean_hr = statistics.fmean(float(s["hr"]) for s in valid)
    raw_ef = (mean_sp * 60.0) / mean_hr

    mid = len(valid) // 2
    first_half, second_half = valid[:mid], valid[mid:]
    ef1 = (statistics.fmean(float(s["speed_mps"]) for s in first_half) * 60.0) / statistics.fmean(
        float(s["hr"]) for s in first_half
    )
    ef2 = (statistics.fmean(float(s["speed_mps"]) for s in second_half) * 60.0) / statistics.fmean(
        float(s["hr"]) for s in second_half
    )
    pa_hr_pct = ((ef1 - ef2) / ef1) * 100.0 if ef1 > 0 else 0.0
    if pa_hr_pct < 5.0:
        tier: Literal["solid", "developing", "drift"] = "solid"
    elif pa_hr_pct <= 8.0:
        tier = "developing"
    else:
        tier = "drift"

    h_idx: float | None = None
    slow_pct = 0.0
    heat_risk = False
    adj_ef: float | None = None
    if temp_c is not None and dewpoint_c is not None:
        h_idx, slow_pct, heat_risk = compute_heat_slowdown_pct(temp_c, dewpoint_c)
        adj_ef = raw_ef / max(0.5, 1.0 - slow_pct / 100.0)

    third = max(1, len(valid) // 3)
    gct_first = [float(s["gct_ms"]) for s in valid[:third] if s.get("gct_ms") is not None]
    gct_last = [float(s["gct_ms"]) for s in valid[-third:] if s.get("gct_ms") is not None]
    gct_drift = round(statistics.fmean(gct_last) - statistics.fmean(gct_first), 1) if gct_first and gct_last else None

    spm_first = [float(s["spm"]) for s in valid[:third] if s.get("spm") is not None]
    spm_last = [float(s["spm"]) for s in valid[-third:] if s.get("spm") is not None]
    spm_drift = round(statistics.fmean(spm_last) - statistics.fmean(spm_first), 1) if spm_first and spm_last else None

    return DurabilityOutput(
        raw_ef=round(raw_ef, 3),
        heat_adjusted_ef=round(adj_ef, 3) if adj_ef is not None else None,
        heat_index_f=h_idx,
        heat_slowdown_pct=slow_pct,
        heat_risk=heat_risk,
        pa_hr_pct=round(pa_hr_pct, 2),
        durability_tier=tier,
        gct_drift_ms=gct_drift,
        cadence_drift_spm=spm_drift,
    )


# ===== 5. Cross-Track Load (bTRIMP, Calibration, CTL/ATL/TSB) =====


def compute_btrimp(
    samples: list[dict[str, Any]],
    hr_rest: float,
    hr_max: float,
    sex_trimp_k: float = 1.92,
) -> float:
    """Integrate Banister TRIMP over valid active segments with 0 < dt_sec <= 10s."""
    denom = hr_max - hr_rest
    if denom <= 10.0:
        return 0.0
    c = 0.64 if sex_trimp_k >= 1.8 else 0.86
    total = 0.0
    for s in samples:
        if s.get("paused"):
            continue
        dt = float(s.get("dt_sec", 0.0))
        hr = s.get("hr")
        if dt <= 0.0 or dt > 10.0 or hr is None:
            continue
        hr_r = min(1.0, max(0.0, (float(hr) - hr_rest) / denom))
        total += (dt / 60.0) * hr_r * c * math.exp(sex_trimp_k * hr_r)
    return round(total, 2)


def estimate_btrimp_from_avg_hr(
    duration_min: float,
    avg_hr: float,
    hr_rest: float,
    hr_max: float,
    sex_trimp_k: float = 1.92,
) -> float:
    """Approximate bTRIMP for manual runs providing duration and mean HR."""
    denom = hr_max - hr_rest
    if duration_min <= 0 or denom <= 10.0:
        return 0.0
    c = 0.64 if sex_trimp_k >= 1.8 else 0.86
    hr_r = min(1.0, max(0.0, (avg_hr - hr_rest) / denom))
    return round(duration_min * hr_r * c * math.exp(sex_trimp_k * hr_r), 2)


def estimate_btrimp_from_talk_test(
    duration_min: float,
    talk_test_band: str | None = None,
    srpe_factor: float = 0.45,
) -> float:
    """Fallback sRPE-derived btrimp_eq when HR is absent or cadence-locked."""
    rpe_map = {"full_sentence": 3.0, "short_phrases": 5.5, "labored": 7.5}
    rpe = rpe_map.get(talk_test_band or "full_sentence", 3.0)
    return round(duration_min * rpe * srpe_factor, 2)


def calibrate_load_models(
    activities: list[ActivityUpsert],
    edwards_pairs: list[tuple[float, float]] | None = None,
    srpe_pairs: list[tuple[float, float]] | None = None,
) -> CalibrationFactors:
    """Fit no-intercept OLS factors once >=15 pairs exist; cold-start 0.70 (Edwards) / 0.45 (sRPE)."""

    def _fit(pairs: list[tuple[float, float]], default: float) -> tuple[float, bool]:
        valid = [(x, y) for x, y in pairs if x > 0.0 and y > 0.0]
        if len(valid) < 15:
            return default, True
        denom = sum(x * x for x, _ in valid)
        if denom <= 1e-9:
            return default, True
        return round(sum(x * y for x, y in valid) / denom, 4), False

    e_pairs = list(edwards_pairs or [])
    s_pairs = list(srpe_pairs or [])
    if not e_pairs and not s_pairs:
        for a in activities:
            if a.load and a.load.load_method == "edwards" and a.load.raw_load > 0 and a.load.btrimp_eq > 0:
                e_pairs.append((a.load.raw_load, a.load.btrimp_eq))
            elif a.load and a.load.load_method == "srpe" and a.load.raw_load > 0 and a.load.btrimp_eq > 0:
                s_pairs.append((a.load.raw_load, a.load.btrimp_eq))

    e_fac, e_cold = _fit(e_pairs, 0.70)
    s_fac, s_cold = _fit(s_pairs, 0.45)
    return CalibrationFactors(
        edwards_factor=e_fac,
        srpe_factor=s_fac,
        edwards_pairs=len(e_pairs),
        srpe_pairs=len(s_pairs),
        cold_start_edwards=e_cold,
        cold_start_srpe=s_cold,
    )


def compute_ctl_atl_tsb(activities: list[ActivityUpsert], as_of: date) -> LoadMetrics:
    """Compute EWMA CTL (42d), ATL (7d), TSB (prev day), and informational ACWR ratio."""
    daily_load: dict[date, float] = {}
    for a in activities:
        if a.date <= as_of and a.load is not None:
            daily_load[a.date] = daily_load.get(a.date, 0.0) + a.load.btrimp_eq
    if not daily_load:
        return LoadMetrics(ctl=0.0, atl=0.0, tsb=0.0, acwr_ref=None)

    start_day = min(daily_load.keys())
    alpha_ctl = 1.0 - math.exp(-1.0 / 42.0)
    alpha_atl = 1.0 - math.exp(-1.0 / 7.0)
    ctl = 0.0
    atl = 0.0
    prev_ctl = 0.0
    prev_atl = 0.0

    day = start_day
    while day <= as_of:
        prev_ctl, prev_atl = ctl, atl
        load_today = daily_load.get(day, 0.0)
        ctl = ctl + (load_today - ctl) * alpha_ctl
        atl = atl + (load_today - atl) * alpha_atl
        day += timedelta(days=1)

    tsb = prev_ctl - prev_atl
    acwr = round(atl / ctl, 2) if ctl >= 5.0 else None
    return LoadMetrics(ctl=round(ctl, 1), atl=round(atl, 1), tsb=round(tsb, 1), acwr_ref=acwr)


# ===== 6. Flexible Symptom Gate (injury_watch + general) =====


def evaluate_symptom_gate(
    daily_by_date: dict[date, ResolvedDailyDay],
    activities: list[ActivityUpsert],
    as_of: date,
    watch: SymptomWatchConfig,
) -> SymptomGateResult:
    """Evaluate P0 symptom gate honoring injury_watch (e.g., plantar) or general soreness modes."""
    flags: list[str] = []

    # Step 1: check red-stop trigger history within last 30 days
    red_trigger_date: date | None = None
    red_reason: str | None = None
    lookback_start = as_of - timedelta(days=30)

    for d in sorted(k for k in daily_by_date if lookback_start <= k <= as_of):
        rec = daily_by_date[d]
        if rec.sharp_localized_pain:
            red_trigger_date = d
            red_reason = "sharp_localized_pain"
        elif rec.symptom_score is not None and rec.symptom_score >= watch.red_threshold:
            red_trigger_date = d
            red_reason = f"score_ge_{watch.red_threshold}"
        elif rec.pause_reason in ("plantar_stop", "injury_stop"):
            red_trigger_date = d
            red_reason = rec.pause_reason

    for a in sorted(activities, key=lambda x: x.date):
        if lookback_start <= a.date <= as_of and a.pain_trend in ("worsening_mid_run", "post_run_flare"):
            if red_trigger_date is None or a.date >= red_trigger_date:
                red_trigger_date = a.date
                red_reason = a.pain_trend

    # Step 2: sticky inheritance if today lacks a check-in
    today_rec = daily_by_date.get(as_of)
    eff_score = today_rec.symptom_score if today_rec else None
    sticky_inherited = False
    sticky_source: date | None = None
    if eff_score is None and watch.sticky_hours > 0:
        max_days = max(1, math.ceil(watch.sticky_hours / 24.0))
        for offset in range(1, max_days + 1):
            prev_day = as_of - timedelta(days=offset)
            prev = daily_by_date.get(prev_day)
            if prev is not None and prev.symptom_score is not None:
                eff_score = prev.symptom_score
                sticky_inherited = True
                sticky_source = prev_day
                break

    # Step 3: evaluate cooldown streak after latest red trigger
    if red_trigger_date is not None:
        clear_streak = 0
        cursor = as_of
        while cursor > red_trigger_date:
            rec = daily_by_date.get(cursor)
            if rec is not None and rec.symptom_score is not None and rec.symptom_score <= watch.cooldown_max_score:
                clear_streak += 1
                cursor -= timedelta(days=1)
            else:
                break
        if clear_streak < watch.cooldown_days:
            remaining = watch.cooldown_days - clear_streak
            flag_name = "PLANTAR_RED_STOP" if watch.site == "plantar" else "SYMPTOM_RED_STOP"
            flags.append(flag_name)
            return SymptomGateResult(
                mode=watch.mode,
                site=watch.site,
                severity="red",
                effective_score=eff_score,
                sticky_inherited=sticky_inherited,
                sticky_source_date=sticky_source,
                cooldown_remaining_days=remaining,
                trigger_reason=red_reason,
                hide_floor_workout=True,
                freeze_progression=True,
                flags=flags,
            )

    # Step 4: check yellow downgrade
    if eff_score is not None and eff_score >= watch.yellow_threshold:
        flag_name = "PLANTAR_YELLOW" if watch.site == "plantar" else "SYMPTOM_YELLOW"
        flags.append(flag_name)
        return SymptomGateResult(
            mode=watch.mode,
            site=watch.site,
            severity="yellow",
            effective_score=eff_score,
            sticky_inherited=sticky_inherited,
            sticky_source_date=sticky_source,
            cooldown_remaining_days=0,
            trigger_reason=f"score_ge_{watch.yellow_threshold}",
            hide_floor_workout=True,
            freeze_progression=True,
            flags=flags,
        )

    return SymptomGateResult(
        mode=watch.mode,
        site=watch.site,
        severity="green",
        effective_score=eff_score,
        sticky_inherited=sticky_inherited,
        sticky_source_date=sticky_source,
        cooldown_remaining_days=0,
        hide_floor_workout=False,
        freeze_progression=False,
        flags=flags,
    )


# ===== 7. Recovery Baseline (RHR/HRV) & LEA Screening =====


def evaluate_recovery_and_lea(
    daily_by_date: dict[date, ResolvedDailyDay],
    as_of: date,
    config: AthleteConfig,
) -> RecoveryLeaResult:
    """Evaluate 60-day HRV/RHR personal baselines ([d-67, d-8]) and LEA weight-loss risk."""
    base_start = as_of - timedelta(days=67)
    base_end = as_of - timedelta(days=8)
    recent_start = as_of - timedelta(days=6)

    base_hrv = [
        daily_by_date[d].hrv_ms
        for d in daily_by_date
        if base_start <= d <= base_end and daily_by_date[d].hrv_ms is not None
    ]
    rec_hrv = [
        daily_by_date[d].hrv_ms
        for d in daily_by_date
        if recent_start <= d <= as_of and daily_by_date[d].hrv_ms is not None
    ]
    base_rhr = [
        float(daily_by_date[d].rhr_bpm)
        for d in daily_by_date
        if base_start <= d <= base_end and daily_by_date[d].rhr_bpm is not None
    ]
    rec_rhr = [
        float(daily_by_date[d].rhr_bpm)
        for d in daily_by_date
        if recent_start <= d <= as_of and daily_by_date[d].rhr_bpm is not None
    ]

    flags: list[str] = []
    hrv_base_mean = round(statistics.fmean(base_hrv), 1) if len(base_hrv) >= 3 else None
    hrv_rec_mean = round(statistics.fmean(rec_hrv), 1) if len(rec_hrv) >= 2 else None
    hrv_swc = round(max(1.0, 0.5 * statistics.pstdev(base_hrv)), 1) if len(base_hrv) >= 3 else None
    hrv_low = bool(
        hrv_base_mean is not None
        and hrv_rec_mean is not None
        and hrv_swc is not None
        and hrv_rec_mean < hrv_base_mean - hrv_swc
    )
    if hrv_low:
        flags.append("HRV_LOW")

    rhr_base_mean = (
        round(statistics.fmean(base_rhr), 1)
        if len(base_rhr) >= 3
        else float(config.initial_hr_rest_seed)
    )
    rhr_rec_mean = round(statistics.fmean(rec_rhr), 1) if len(rec_rhr) >= 2 else None
    rhr_swc = max(1.0, 0.5 * statistics.pstdev(base_rhr)) if len(base_rhr) >= 3 else 1.5
    rhr_elevated = bool(
        rhr_rec_mean is not None and rhr_rec_mean >= rhr_base_mean + max(3.0, rhr_swc)
    )
    if rhr_elevated:
        flags.append("RHR_ELEVATED")

    # Weekly fasting weight loss rate across last 3 weeks
    def _week_mean_weight(end_day: date) -> float | None:
        ws = [
            daily_by_date[d].fasting_weight_kg
            for d in daily_by_date
            if (end_day - timedelta(days=6)) <= d <= end_day and daily_by_date[d].fasting_weight_kg is not None
        ]
        return statistics.fmean(ws) if ws else None

    w0 = _week_mean_weight(as_of)
    w1 = _week_mean_weight(as_of - timedelta(days=7))
    w2 = _week_mean_weight(as_of - timedelta(days=14))
    loss_wk1 = ((w1 - w0) / w1) * 100.0 if w0 is not None and w1 is not None and w1 > 0 else None
    loss_wk2 = ((w2 - w1) / w2) * 100.0 if w1 is not None and w2 is not None and w2 > 0 else None

    today_sym = daily_by_date[as_of].symptom_score if as_of in daily_by_date else None
    stress_present = hrv_low or rhr_elevated or (
        today_sym is not None and today_sym >= config.symptom_watch.yellow_threshold
    )
    lea_risk = bool(
        loss_wk1 is not None
        and loss_wk2 is not None
        and loss_wk1 > 0.75
        and loss_wk2 > 0.75
        and stress_present
    )
    if lea_risk:
        flags.append("LEA_RISK_YELLOW")

    if hrv_low and rhr_elevated:
        recovery_status: Literal["optimal", "moderate", "fatigued"] = "fatigued"
        flags.append("RECOVERY_YELLOW")
    elif hrv_low or rhr_elevated:
        recovery_status = "moderate"
        if config.symptom_watch.mode == "general":
            flags.append("RECOVERY_YELLOW")
    else:
        recovery_status = "optimal"

    return RecoveryLeaResult(
        hrv_baseline_mean=hrv_base_mean,
        hrv_recent_7d=hrv_rec_mean,
        hrv_swc=hrv_swc,
        hrv_low=hrv_low,
        rhr_baseline_mean=rhr_base_mean,
        rhr_recent_7d=rhr_rec_mean,
        rhr_elevated=rhr_elevated,
        weight_weekly_loss_pct=round(loss_wk1, 2) if loss_wk1 is not None else None,
        lea_risk_yellow=lea_risk,
        recovery_status=recovery_status,
        flags=flags,
    )


# ===== 8. Weekly Budget, Volume Windows & Today Decision =====


def find_week_plan(cycle: TrainingCycle, as_of: date) -> WeekPlan:
    """Return the active WeekPlan containing as_of, or nearest edge week."""
    for wk in cycle.weeks:
        if wk.start_date <= as_of <= wk.end_date:
            return wk
    if as_of < cycle.weeks[0].start_date:
        return cycle.weeks[0]
    return cycle.weeks[-1]


def compute_volume_summary(
    activities: list[ActivityUpsert],
    daily_by_date: dict[date, ResolvedDailyDay],
    as_of: date,
) -> dict[str, VolumeBucket]:
    """Compute fixed rolling windows: 7d, 30d, and 90d (no hard-coded week checkpoint labels)."""
    buckets: dict[str, VolumeBucket] = {}
    for key, label, days in (("week", "近 7 天", 7), ("month", "近 30 天", 30), ("quarter", "近 90 天", 90)):
        start_d = as_of - timedelta(days=days - 1)
        win_acts = [a for a in activities if start_d <= a.date <= as_of]
        run_acts = [a for a in win_acts if a.track != "strength"]
        minutes = int(round(sum(a.duration_min for a in run_acts)))
        outdoor_km = round(
            sum(
                a.distance_km
                for a in run_acts
                if a.track in ("outdoor_benchmark", "outdoor_other") and a.distance_km is not None
            ),
            1,
        )
        act_strength = sum(
            1 for a in win_acts if a.track == "strength" or a.leg_strength_10m is True
        )
        daily_strength = sum(
            daily_by_date[d].standalone_strength_count
            for d in daily_by_date
            if start_d <= d <= as_of
        )
        buckets[key] = VolumeBucket(
            label=label,
            days=days,
            minutes=minutes,
            outdoor_km=outdoor_km,
            runs=len(run_acts),
            strength_sessions=act_strength + daily_strength,
        )
    return buckets


def evaluate_weekly_budget(
    cycle: TrainingCycle,
    activities: list[ActivityUpsert],
    daily_by_date: dict[date, ResolvedDailyDay],
    as_of: date,
    l30: L30Status,
) -> WeeklyBudgetStatus:
    """Compute weekly run/strength budget, no-makeup rebalance cap, and dual adherence."""
    wk = find_week_plan(cycle, as_of)
    wk_acts = [a for a in activities if wk.start_date <= a.date <= wk.end_date]
    run_acts = [a for a in wk_acts if a.track != "strength"]
    full_runs = sum(
        1
        for a in run_acts
        if not a.is_floor_20m and a.duration_min >= wk.weekday_easy_min * 0.80
    )
    floor_runs = len(run_acts) - full_runs

    act_strength = sum(1 for a in wk_acts if a.track == "strength" or a.leg_strength_10m is True)
    daily_strength = sum(
        daily_by_date[d].standalone_strength_count
        for d in daily_by_date
        if wk.start_date <= d <= wk.end_date
    )
    outdoor_done_km = round(
        sum(
            a.distance_km
            for a in run_acts
            if a.track in ("outdoor_benchmark", "outdoor_other") and a.distance_km is not None
        ),
        1,
    )
    target_runs = wk.indoor_runs_target + wk.outdoor_runs_target
    completed_runs = len(run_acts)
    # Count elapsed planned weekdays missed before as_of
    elapsed_days = max(0, (as_of - wk.start_date).days)
    expected_so_far = min(target_runs, elapsed_days)
    missed_runs = max(0, expected_so_far - completed_runs)

    medical_protected = any(
        daily_by_date[d].pause_reason in ("illness", "injury_stop", "plantar_stop")
        for d in daily_by_date
        if wk.start_date <= d <= wk.end_date
    )
    rebalance_active = missed_runs >= 2 or (
        as_of in daily_by_date and daily_by_date[as_of].plan_override == "rebalance"
    )
    outdoor_cap_km = min(wk.outdoor_target_km, l30.l30_km) if rebalance_active else min(
        wk.outdoor_target_km, l30.red_threshold_km
    )
    # Block Friday slide so runner avoids back-to-back before Saturday outdoor benchmark run
    slide_blocked = ["fri"] if "sat" in wk.preferred_days else []

    raw_full = round((full_runs / target_runs) * 100.0, 1) if target_runs > 0 else 100.0
    habit = 100.0 if medical_protected else round((min(target_runs, completed_runs) / target_runs) * 100.0, 1) if target_runs > 0 else 100.0

    return WeeklyBudgetStatus(
        week_id=wk.week_id,
        week_type=wk.week_type,
        phase_label=wk.phase_label,
        target_runs=target_runs,
        completed_runs=completed_runs,
        full_runs=full_runs,
        floor_runs=floor_runs,
        missed_runs=missed_runs,
        target_strength=wk.strength_target,
        completed_strength=act_strength + daily_strength,
        outdoor_done_km=outdoor_done_km,
        outdoor_target_km=wk.outdoor_target_km,
        outdoor_cap_km=round(outdoor_cap_km, 1),
        rebalance_active=rebalance_active,
        slide_blocked_days=slide_blocked,
        habit_streak_pct=habit,
        raw_full_adherence_pct=raw_full,
        medical_protected=medical_protected,
    )


def evaluate_today_decision(
    config: AthleteConfig,
    cycle: TrainingCycle,
    daily_by_date: dict[date, ResolvedDailyDay],
    activities: list[ActivityUpsert],
    as_of: date,
) -> TodayDecision:
    """Evaluate P0 symptom gate, P1 L30 cap, and P2 recovery/LEA into one actionable decision."""
    symptom = evaluate_symptom_gate(daily_by_date, activities, as_of, config.symptom_watch)
    wk = find_week_plan(cycle, as_of)
    l30 = compute_l30_status(
        activities,
        as_of,
        config,
        candidate_km=wk.outdoor_target_km,
        is_race_day=wk.is_race_week,
    )
    recovery = evaluate_recovery_and_lea(daily_by_date, as_of, config)
    load = compute_ctl_atl_tsb(activities, as_of)
    budget = evaluate_weekly_budget(cycle, activities, daily_by_date, as_of, l30)
    volume_summary = compute_volume_summary(activities, daily_by_date, as_of)

    flags: list[str] = list(symptom.flags)
    if l30.flag:
        flags.append(l30.flag)
    flags.extend(recovery.flags)
    if budget.rebalance_active:
        flags.append("WEEK_REBALANCE")

    # Determine max severity and recommended plan
    if symptom.severity == "red":
        max_sev: Literal["green", "yellow", "red"] = "red"
        rec_plan: Literal["A", "B", "C", "D", "rest_protect"] = "rest_protect"
        floor_ok = False
        headline = f"停跑保護中（還需連續 {symptom.cooldown_remaining_days} 天 ≤ {config.symptom_watch.cooldown_max_score} 分）"
        guidance = "暫停所有跑步課表，優先冰敷／休息與觀察疼痛變化，不影響習慣維持。"
    elif symptom.severity == "yellow":
        max_sev = "yellow"
        rec_plan = "rest_protect"
        floor_ok = False
        headline = f"{config.symptom_watch.label}偏高，今日降階護腳"
        guidance = "暫停今日跑步與 20 分保鏈，改做 15 分鐘無衝擊核心與伸展。"
    elif l30.candidate_severity == "red":
        max_sev = "red"
        rec_plan = "D"
        floor_ok = True
        headline = f"週末目標超過單次安全上限（上限 {l30.red_threshold_km:.1f} km）"
        guidance = f"依近 30 天最長 {l30.l30_km:.1f} km 鎖定上限，避免單次距離暴衝受傷。"
    elif "RECOVERY_YELLOW" in recovery.flags or "LEA_RISK_YELLOW" in recovery.flags:
        max_sev = "yellow"
        rec_plan = "C"
        floor_ok = True
        headline = "恢復指標偏疲勞，建議降為輕鬆短跑或早睡恢復"
        guidance = "靜止心率／HRV 偏離個人近 60 天基準（或減重偏快），今天改跑 20–30 分鐘低心率保鏈即可。"
    elif budget.rebalance_active:
        max_sev = "yellow"
        rec_plan = "D"
        floor_ok = True
        headline = f"本週缺課 ≥ 2 堂，禁止補跑（週末上限 {budget.outdoor_cap_km:.1f} km）"
        guidance = "把這週平安收尾就好，不硬吞欠下的課表，下週一重新開始。"
    elif l30.candidate_severity == "yellow":
        max_sev = "yellow"
        rec_plan = "A"
        floor_ok = True
        headline = f"週末長跑達 +10% 提醒線（L30 {l30.l30_km:.1f} km）"
        guidance = "可照進度執行平日輕鬆跑，週末建議守量鞏固並補齊 2 次護腿肌力。"
    else:
        max_sev = "green"
        rec_plan = "A"
        floor_ok = True
        headline = f"照計畫執行 · 平日 {wk.weekday_easy_min} 分鐘輕鬆跑"
        guidance = "恢復與防傷指標皆正常；若今天加班，可隨時改為 20 分鐘超慢跑保鏈。"

    return TodayDecision(
        as_of=as_of,
        max_severity=max_sev,
        recommended_plan=rec_plan,
        floor_workout_allowed=floor_ok,
        headline=headline,
        guidance=guidance,
        active_flags=flags,
        symptom_gate=symptom,
        l30=l30,
        recovery=recovery,
        load=load,
        weekly_budget=budget,
        volume_summary=volume_summary,
    )
