"""Strict Pydantic storage layer, security helpers, and append-only JSONL tombstones."""

from __future__ import annotations

import gzip
import json
import os
import re
import subprocess
import tempfile
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

ID_PATTERN = re.compile(r"^[a-zA-Z0-9._-]{1,80}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_BEARER_RE = re.compile(r"(Bearer\s+)([A-Za-z0-9._~+/=-]{8,})", re.IGNORECASE)
_TOKEN_ASSIGN_RE = re.compile(
    r"((?:api[_-]?key|token|secret|password|authorization)\s*[:=]\s*['\"]?)([^\s'\",;}]{8,})",
    re.IGNORECASE,
)
_KNOWN_SECRET_RE = re.compile(
    r"\b(ghp_[A-Za-z0-9]{16,}|gho_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9_-]{16,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{6,})\b"
)


class SecurityError(Exception):
    """Raised when a path, ID, ZIP, or secret control check fails."""


class StorageError(Exception):
    """Raised when repository files or JSONL records are invalid or missing."""


def local_now(tz_name: str = "Asia/Taipei") -> datetime:
    """Return timezone-aware current datetime in the configured IANA timezone."""
    return datetime.now(ZoneInfo(tz_name))


def local_today(tz_name: str = "Asia/Taipei") -> date:
    """Return current calendar date in the configured IANA timezone."""
    return local_now(tz_name).date()


def validate_safe_id(val: str) -> str:
    """Validate identifier against strict safe-character whitelist."""
    if not isinstance(val, str) or not ID_PATTERN.match(val):
        raise SecurityError(f"Invalid identifier: {val!r}")
    if ".." in val:
        raise SecurityError(f"Path sequence forbidden in identifier: {val!r}")
    return val


def sanitize_untrusted_text(text: str, max_len: int = 1000) -> str:
    """Strip control characters, HTML tags, and excessive whitespace from untrusted text."""
    cleaned = _CONTROL_CHARS_RE.sub("", str(text))
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) > max_len:
        return cleaned[:max_len]
    return cleaned


class SecretRedactor:
    """Redact credentials, tokens, and secret literals from logs and CLI output."""

    def __init__(self, extra_literals: list[str] | None = None) -> None:
        literals: list[str] = []
        env_key = os.environ.get("GARMIN_PERSONAL_API_KEY", "")
        if len(env_key) >= 6:
            literals.append(env_key)
        if extra_literals:
            for item in extra_literals:
                if item and len(item) >= 6:
                    literals.append(item)
        self._literals = sorted(set(literals), key=len, reverse=True)

    @staticmethod
    def mask(secret: str) -> str:
        return f"[REDACTED len={len(secret)}]"

    def redact(self, text: str) -> str:
        out = str(text)
        for lit in self._literals:
            if lit in out:
                out = out.replace(lit, self.mask(lit))
        out = _BEARER_RE.sub(lambda m: m.group(1) + self.mask(m.group(2)), out)
        out = _KNOWN_SECRET_RE.sub(lambda m: self.mask(m.group(1)), out)
        out = _TOKEN_ASSIGN_RE.sub(lambda m: m.group(1) + self.mask(m.group(2)), out)
        return out


def safe_resolve_under(base_dir: Path, rel_path: str | Path) -> Path:
    """Resolve a path relative to base_dir and reject any symlink or traversal escape."""
    base_resolved = base_dir.resolve()
    rel = Path(rel_path)
    if rel.is_absolute():
        raise SecurityError(f"Absolute path not allowed under {base_resolved}: {rel}")
    candidate = (base_resolved / rel).resolve()
    try:
        candidate.relative_to(base_resolved)
    except ValueError as exc:
        raise SecurityError(f"Path escapes base directory: {rel_path}") from exc
    return candidate


def atomic_write_text(path: Path, content: str) -> None:
    """Write text atomically using tempfile, fsync, and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, obj: BaseModel | dict[str, Any]) -> None:
    """Serialize a dict or Pydantic model as UTF-8 JSON and write atomically."""
    payload = obj.model_dump(mode="json") if isinstance(obj, BaseModel) else obj
    text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    atomic_write_text(path, text)


def _append_jsonl_line(path: Path, model: BaseModel) -> None:
    """Append one compact JSONL line with fsync durability."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(model.model_dump(mode="json"), ensure_ascii=False, allow_nan=False) + "\n"
    with path.open("a", encoding="utf-8") as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())


def _gen_id(prefix: str, ts: datetime) -> str:
    return f"{prefix}-{ts.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"


# ===== Strict Data Models (extra="forbid") =====


class StrictModel(BaseModel):
    """Base schema rejecting unknown keys on every PaceLab file."""

    model_config = ConfigDict(extra="forbid")


class SymptomWatchConfig(StrictModel):
    """Configurable recovery/injury symptom monitor for both injury-prone and general runners."""

    mode: Literal["injury_watch", "general"] = "general"
    site: Literal["plantar", "achilles", "knee", "shin", "general"] = "general"
    label: str = "晨起下肢痠痛／疲勞"
    yellow_threshold: int = Field(default=4, ge=1, le=10)
    red_threshold: int = Field(default=6, ge=2, le=10)
    cooldown_days: int = Field(default=2, ge=1, le=30)
    cooldown_max_score: int = Field(default=2, ge=0, le=5)
    sticky_hours: int = Field(default=48, ge=0, le=168)

    @model_validator(mode="after")
    def _check_thresholds(self) -> SymptomWatchConfig:
        if self.red_threshold <= self.yellow_threshold:
            raise ValueError("red_threshold must be greater than yellow_threshold")
        return self


class BenchmarkRoute(StrictModel):
    """Public park/riverfront benchmark route definition (never home coordinates)."""

    id: str
    short: str
    label: str
    center_lat: float = Field(ge=-90.0, le=90.0)
    center_lon: float = Field(ge=-180.0, le=180.0)
    bbox: tuple[float, float, float, float]  # (min_lat, min_lon, max_lat, max_lon)
    max_elevation_gain_m: float = Field(default=50.0, gt=0.0)

    @field_validator("id")
    @classmethod
    def _safe_route_id(cls, v: str) -> str:
        return validate_safe_id(v)

    @field_validator("bbox")
    @classmethod
    def _valid_bbox(cls, v: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
        min_lat, min_lon, max_lat, max_lon = v
        if min_lat >= max_lat or min_lon >= max_lon:
            raise ValueError("bbox must be (min_lat, min_lon, max_lat, max_lon)")
        return v


class WeightGoal(StrictModel):
    """Optional fat-loss/weight band target."""

    start_kg: float = Field(gt=25.0, lt=250.0)
    target_min_kg: float = Field(gt=25.0, lt=250.0)
    target_max_kg: float = Field(gt=25.0, lt=250.0)
    end_week: str
    h2_band_kg: float = Field(default=1.0, gt=0.0, le=5.0)

    @model_validator(mode="after")
    def _check_band(self) -> WeightGoal:
        if self.target_min_kg > self.target_max_kg:
            raise ValueError("target_min_kg must be <= target_max_kg")
        return self


class AthleteConfig(StrictModel):
    """Athlete parameters and guardrails stored in config.json (locked against AI patches)."""

    schema_version: Literal[1] = 1
    hr_max: int = Field(ge=120, le=230)
    easy_hr_upper: int = Field(ge=90, le=200)
    sex_trimp_k: float = Field(default=1.92, gt=1.0, lt=2.5)
    timezone: str = "Asia/Taipei"
    preset: str = "taipei-hm-office-worker"
    initial_l30_seed_km: float = Field(default=8.0, ge=0.0, le=60.0)
    initial_hr_rest_seed: int = Field(default=55, ge=30, le=100)
    symptom_watch: SymptomWatchConfig = Field(default_factory=SymptomWatchConfig)
    benchmark_routes: list[BenchmarkRoute] = Field(default_factory=list)
    weight_goal: WeightGoal | None = None

    @field_validator("timezone")
    @classmethod
    def _valid_tz(cls, v: str) -> str:
        ZoneInfo(v)
        return v

    @model_validator(mode="after")
    def _hr_bounds(self) -> AthleteConfig:
        if self.easy_hr_upper >= self.hr_max:
            raise ValueError("easy_hr_upper must be below hr_max")
        return self


class WeekPlan(StrictModel):
    """One training week budget."""

    week_id: str
    start_date: date
    end_date: date
    week_type: Literal["calibration", "build", "deload", "taper", "race", "recovery"] = "build"
    phase_label: str = "有氧基礎期"
    weekday_easy_min: int = Field(default=45, ge=15, le=150)
    indoor_runs_target: int = Field(default=3, ge=0, le=7)
    outdoor_runs_target: int = Field(default=1, ge=0, le=4)
    outdoor_target_km: float = Field(default=10.0, ge=0.0, le=50.0)
    strength_target: int = Field(default=2, ge=0, le=7)
    preferred_days: list[str] = Field(default_factory=lambda: ["tue", "wed", "thu", "sat"])
    is_race_week: bool = False

    @field_validator("week_id")
    @classmethod
    def _safe_week(cls, v: str) -> str:
        return validate_safe_id(v)


class TrainingCycle(StrictModel):
    """Active or archived training cycle stored in cycles/current.json."""

    schema_version: Literal[1] = 1
    cycle_id: str
    goal: str
    race_date: date | None = None
    no_makeup_runs: bool = True
    weeks: list[WeekPlan] = Field(min_length=1)

    @field_validator("cycle_id")
    @classmethod
    def _safe_cycle(cls, v: str) -> str:
        return validate_safe_id(v)


PauseReason = Literal["illness", "injury_stop", "plantar_stop", "travel"]
PlanOverride = Literal["full", "floor_20m", "slide", "rebalance"]
TalkTestBand = Literal["full_sentence", "short_phrases", "labored"]
PainTrend = Literal["none", "stable", "worsening_mid_run", "post_run_flare"]
TrackType = Literal["treadmill", "outdoor_benchmark", "outdoor_other", "strength"]


class DailyUpsert(StrictModel):
    """Append-only daily check-in, health metric, or standalone leg-strength event."""

    schema_version: Literal[1] = 1
    op: Literal["upsert"] = "upsert"
    entry_id: str
    date: date
    recorded_at: datetime
    symptom_score: int | None = Field(default=None, ge=0, le=10)
    symptom_site: Literal["plantar", "achilles", "knee", "shin", "general"] | None = None
    sharp_localized_pain: bool = False
    fasting_weight_kg: float | None = Field(default=None, gt=25.0, lt=250.0)
    weight_source: Literal["manual", "garmin_scale"] | None = None
    rhr_bpm: int | None = Field(default=None, ge=30, le=120)
    hrv_ms: float | None = Field(default=None, ge=10.0, le=250.0)
    standalone_leg_strength: bool | None = None
    leg_strength_min: int | None = Field(default=None, ge=1, le=120)
    pause_reason: PauseReason | None = None
    plan_override: PlanOverride | None = None
    note: str | None = None

    @field_validator("entry_id")
    @classmethod
    def _safe_entry(cls, v: str) -> str:
        return validate_safe_id(v)

    @field_validator("note")
    @classmethod
    def _clean_note(cls, v: str | None) -> str | None:
        return sanitize_untrusted_text(v, max_len=500) if v is not None else None


class DailyDelete(StrictModel):
    """Tombstone record deleting a previously appended DailyUpsert event."""

    schema_version: Literal[1] = 1
    op: Literal["delete"] = "delete"
    target_id: str
    recorded_at: datetime
    reason: str = "user_delete"

    @field_validator("target_id")
    @classmethod
    def _safe_target(cls, v: str) -> str:
        return validate_safe_id(v)

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, v: str) -> str:
        return sanitize_untrusted_text(v, max_len=160)


DailyEvent = Annotated[DailyUpsert | DailyDelete, Field(discriminator="op")]
_DAILY_EVENT_ADAPTER = TypeAdapter(DailyEvent)


class ResolvedDailyDay(StrictModel):
    """Materialized daily state after merging active events and replaying tombstones."""

    date: date
    symptom_score: int | None = None
    symptom_site: str | None = None
    sharp_localized_pain: bool = False
    fasting_weight_kg: float | None = None
    weight_source: str | None = None
    rhr_bpm: int | None = None
    hrv_ms: float | None = None
    standalone_leg_strength: bool = False
    standalone_strength_count: int = 0
    leg_strength_min_total: int = 0
    pause_reason: PauseReason | None = None
    plan_override: PlanOverride | None = None
    note: str | None = None
    event_ids: list[str] = Field(default_factory=list)
    last_recorded_at: datetime | None = None


class LoadSummary(StrictModel):
    """Cross-track cardiorespiratory load summary."""

    raw_load: float = Field(ge=0.0)
    btrimp_eq: float = Field(ge=0.0)
    load_method: Literal["btrimp", "edwards", "srpe"] = "srpe"


class WeatherSummary(StrictModel):
    """Coordinate-free weather summary for outdoor runs."""

    temp_c: float
    dewpoint_c: float
    rh_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    wind_kmh: float | None = Field(default=None, ge=0.0)
    shortwave_radiation: float | None = Field(default=None, ge=0.0)
    heat_index_f: float | None = None
    heat_risk: bool = False
    high_wind: bool = False
    provisional: bool = False


class DurabilitySummary(StrictModel):
    """Aerobic efficiency and late-run decoupling metrics for benchmark outdoor runs."""

    raw_ef: float = Field(gt=0.0)
    heat_adjusted_ef: float | None = Field(default=None, gt=0.0)
    pa_hr_pct: float
    durability_tier: Literal["solid", "developing", "drift"]
    steady_duration_sec: int = Field(ge=0)
    speed_cv: float | None = None
    gct_drift_ms: float | None = None
    cadence_drift_spm: float | None = None


class ActivityUpsert(StrictModel):
    """Dual-track activity record stored in logs/activities.jsonl."""

    schema_version: Literal[1] = 1
    op: Literal["upsert"] = "upsert"
    activity_id: str
    dedup_fingerprint: str | None = None
    source: Literal["garmin", "manual_no_watch", "strength_log"] = "manual_no_watch"
    date: date
    recorded_at: datetime
    track: TrackType
    title: str
    duration_min: float = Field(gt=0.0, le=600.0)
    distance_km: float | None = Field(default=None, ge=0.0, le=250.0)
    avg_pace_sec_per_km: float | None = Field(default=None, gt=100.0, lt=1800.0)
    suppressed_watch_distance_km: float | None = Field(default=None, ge=0.0, le=250.0)
    suppressed_watch_pace_sec_per_km: float | None = Field(default=None, gt=100.0, lt=1800.0)
    avg_hr: float | None = Field(default=None, ge=35.0, le=240.0)
    gps_valid_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    route_id: str | None = None
    elevation_gain_m: float | None = Field(default=None, ge=0.0)
    is_floor_20m: bool = False
    is_race_day: bool = False
    talk_test_band: TalkTestBand | None = None
    leg_strength_10m: bool | None = None
    pain_trend: PainTrend | None = None
    hr_user_verdict: Literal["valid", "cadence_lock_confirmed"] | None = None
    load: LoadSummary | None = None
    weather: WeatherSummary | None = None
    durability: DurabilitySummary | None = None
    note: str | None = None

    @field_validator("activity_id")
    @classmethod
    def _safe_act_id(cls, v: str) -> str:
        return validate_safe_id(v)

    @field_validator("title", "note")
    @classmethod
    def _clean_text(cls, v: str | None) -> str | None:
        return sanitize_untrusted_text(v, max_len=500) if v is not None else None

    @model_validator(mode="after")
    def _enforce_dual_track(self) -> ActivityUpsert:
        if self.track == "treadmill":
            if self.distance_km is not None or self.avg_pace_sec_per_km is not None:
                raise ValueError(
                    "Dual-track violation: treadmill records must not store distance_km or avg_pace_sec_per_km."
                )
        if self.track == "strength" and self.distance_km is not None:
            raise ValueError("Strength records must not store distance_km.")
        return self


class ActivityDelete(StrictModel):
    """Tombstone record deleting a previously logged ActivityUpsert."""

    schema_version: Literal[1] = 1
    op: Literal["delete"] = "delete"
    target_id: str
    recorded_at: datetime
    reason: str = "user_delete"

    @field_validator("target_id")
    @classmethod
    def _safe_target(cls, v: str) -> str:
        return validate_safe_id(v)

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, v: str) -> str:
        return sanitize_untrusted_text(v, max_len=160)


ActivityEvent = Annotated[ActivityUpsert | ActivityDelete, Field(discriminator="op")]
_ACTIVITY_EVENT_ADAPTER = TypeAdapter(ActivityEvent)


class FormCheckRecord(StrictModel):
    """Phase 4 Pixel Camera treadmill form-check record."""

    schema_version: Literal[1] = 1
    check_id: str
    date: date
    view: Literal["side", "rear"]
    fps: int = Field(ge=24, le=240)
    overstriding_deg: float | None = None
    trunk_lean_deg: float | None = None
    vertical_bounce_mm: float | None = None
    cadence_spm: float | None = None
    annotated_image_path: str | None = None
    notes: str | None = None

    @field_validator("check_id")
    @classmethod
    def _safe_check_id(cls, v: str) -> str:
        return validate_safe_id(v)

    @field_validator("notes")
    @classmethod
    def _clean_notes(cls, v: str | None) -> str | None:
        return sanitize_untrusted_text(v, max_len=500) if v is not None else None


# ===== Repository Discovery & Preset Init =====


def find_repo_root() -> Path:
    """Locate the PaceLab package repo root containing presets/ and knowledge/."""
    for env_name in ("PACELAB_ROOT", "PLUGIN_ROOT"):
        env_root = os.environ.get(env_name)
        if env_root:
            candidate = Path(env_root).resolve()
            if (candidate / "presets").is_dir() and (candidate / "knowledge").is_dir():
                return candidate
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "presets").is_dir() and (parent / "knowledge").is_dir():
            return parent
    return Path.cwd()


def load_preset(preset_name: str) -> dict[str, Any]:
    """Load and validate a built-in starter preset JSON by name."""
    validate_safe_id(preset_name)
    root = find_repo_root()
    preset_path = safe_resolve_under(root / "presets", f"{preset_name}.json")
    if not preset_path.is_file():
        raise StorageError(f"Unknown preset: {preset_name}")
    raw = json.loads(preset_path.read_text(encoding="utf-8"))
    AthleteConfig.model_validate(raw["config"])
    TrainingCycle.model_validate(raw["cycle"])
    return raw


def init_data_repo(data_dir: Path, preset_name: str = "taipei-hm-office-worker", git_init: bool = True) -> dict[str, Any]:
    """Initialize a private BYOK PaceLab data repository from a validated preset."""
    preset = load_preset(preset_name)
    data_dir = Path(data_dir)
    for sub in ("cycles/archive", "logs/streams", "reports"):
        (data_dir / sub).mkdir(parents=True, exist_ok=True)

    cfg = AthleteConfig.model_validate(preset["config"])
    cyc = TrainingCycle.model_validate(preset["cycle"])
    atomic_write_json(data_dir / "config.json", cfg)
    atomic_write_json(data_dir / "cycles/current.json", cyc)
    for log_file in ("logs/daily.jsonl", "logs/activities.jsonl", "logs/form_checks.jsonl"):
        p = data_dir / log_file
        if not p.exists():
            p.write_text("", encoding="utf-8")

    gitignore = data_dir / ".gitignore"
    if not gitignore.exists():
        atomic_write_text(gitignore, "*.fit.gz\n.env\n*.tmp\n")

    if git_init and not (data_dir / ".git").exists():
        subprocess.run(
            ["git", "init", "-b", "main"],
            cwd=str(data_dir),
            check=True,
            capture_output=True,
            text=True,
        )
    return {"data_dir": str(data_dir.resolve()), "preset": preset_name, "cycle_id": cyc.cycle_id}


def load_config(data_dir: Path) -> AthleteConfig:
    """Load and validate config.json."""
    path = safe_resolve_under(Path(data_dir), "config.json")
    if not path.is_file():
        raise StorageError(f"Missing config.json in {data_dir}. Run `pacelab init` first.")
    return AthleteConfig.model_validate_json(path.read_text(encoding="utf-8"))


def load_cycle(data_dir: Path) -> TrainingCycle:
    """Load and validate cycles/current.json."""
    path = safe_resolve_under(Path(data_dir), "cycles/current.json")
    if not path.is_file():
        raise StorageError(f"Missing cycles/current.json in {data_dir}.")
    return TrainingCycle.model_validate_json(path.read_text(encoding="utf-8"))


def save_cycle(data_dir: Path, cycle: TrainingCycle) -> None:
    """Atomically save a validated TrainingCycle to cycles/current.json."""
    validated = TrainingCycle.model_validate(cycle.model_dump(mode="python"))
    path = safe_resolve_under(Path(data_dir), "cycles/current.json")
    atomic_write_json(path, validated)


# ===== Append-Only JSONL Logs with Tombstone Replay =====


def _read_jsonl_raw(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s:
            continue
        rows.append(json.loads(s))
    return rows


def append_daily_event(data_dir: Path, event: DailyUpsert | DailyDelete) -> DailyUpsert | DailyDelete:
    """Validate and append a daily event or tombstone to logs/daily.jsonl."""
    validated = _DAILY_EVENT_ADAPTER.validate_python(event.model_dump(mode="python"))
    path = safe_resolve_under(Path(data_dir), "logs/daily.jsonl")
    _append_jsonl_line(path, validated)
    return validated


def load_daily_events(data_dir: Path) -> list[DailyUpsert]:
    """Load active DailyUpsert events after replaying append-only tombstones."""
    path = safe_resolve_under(Path(data_dir), "logs/daily.jsonl")
    active: dict[str, DailyUpsert] = {}
    for raw in _read_jsonl_raw(path):
        ev = _DAILY_EVENT_ADAPTER.validate_python(raw)
        if isinstance(ev, DailyUpsert):
            active[ev.entry_id] = ev
        else:
            active.pop(ev.target_id, None)
    return sorted(active.values(), key=lambda x: (x.date, x.recorded_at, x.entry_id))


def materialize_daily_by_date(data_dir: Path) -> dict[date, ResolvedDailyDay]:
    """Merge active daily events chronologically per date; tombstoned events disappear cleanly."""
    events = load_daily_events(data_dir)
    by_date: dict[date, ResolvedDailyDay] = {}
    for ev in events:
        cur = by_date.get(ev.date)
        if cur is None:
            cur = ResolvedDailyDay(date=ev.date)
            by_date[ev.date] = cur
        cur.event_ids.append(ev.entry_id)
        cur.last_recorded_at = ev.recorded_at
        if ev.symptom_score is not None:
            cur.symptom_score = ev.symptom_score
            cur.symptom_site = ev.symptom_site or cur.symptom_site
            cur.sharp_localized_pain = ev.sharp_localized_pain
        elif ev.sharp_localized_pain:
            cur.sharp_localized_pain = True
        if ev.fasting_weight_kg is not None:
            cur.fasting_weight_kg = ev.fasting_weight_kg
            cur.weight_source = ev.weight_source or "manual"
        if ev.rhr_bpm is not None:
            cur.rhr_bpm = ev.rhr_bpm
        if ev.hrv_ms is not None:
            cur.hrv_ms = ev.hrv_ms
        if ev.standalone_leg_strength:
            cur.standalone_leg_strength = True
            cur.standalone_strength_count += 1
            cur.leg_strength_min_total += ev.leg_strength_min or 10
        if ev.pause_reason is not None:
            cur.pause_reason = ev.pause_reason
        if ev.plan_override is not None:
            cur.plan_override = ev.plan_override
        if ev.note is not None:
            cur.note = ev.note
    return by_date


def append_activity_event(
    data_dir: Path, event: ActivityUpsert | ActivityDelete
) -> ActivityUpsert | ActivityDelete:
    """Validate and append an activity record or tombstone to logs/activities.jsonl."""
    validated = _ACTIVITY_EVENT_ADAPTER.validate_python(event.model_dump(mode="python"))
    path = safe_resolve_under(Path(data_dir), "logs/activities.jsonl")
    _append_jsonl_line(path, validated)
    return validated


def load_activities(data_dir: Path) -> list[ActivityUpsert]:
    """Load active ActivityUpsert records after tombstone replay and fingerprint dedup."""
    path = safe_resolve_under(Path(data_dir), "logs/activities.jsonl")
    active: dict[str, ActivityUpsert] = {}
    fp_to_id: dict[str, str] = {}
    for raw in _read_jsonl_raw(path):
        ev = _ACTIVITY_EVENT_ADAPTER.validate_python(raw)
        if isinstance(ev, ActivityUpsert):
            if ev.dedup_fingerprint and ev.dedup_fingerprint in fp_to_id:
                prev_id = fp_to_id[ev.dedup_fingerprint]
                active.pop(prev_id, None)
            active[ev.activity_id] = ev
            if ev.dedup_fingerprint:
                fp_to_id[ev.dedup_fingerprint] = ev.activity_id
        else:
            removed = active.pop(ev.target_id, None)
            if removed and removed.dedup_fingerprint:
                if fp_to_id.get(removed.dedup_fingerprint) == ev.target_id:
                    fp_to_id.pop(removed.dedup_fingerprint, None)
    return sorted(active.values(), key=lambda x: (x.date, x.recorded_at, x.activity_id))


def delete_record(
    data_dir: Path,
    target_id: str,
    reason: str = "user_delete",
    tz_name: str = "Asia/Taipei",
) -> dict[str, Any]:
    """Append a tombstone deleting target_id from either daily.jsonl or activities.jsonl."""
    validate_safe_id(target_id)
    ts = local_now(tz_name)
    for act in load_activities(data_dir):
        if act.activity_id == target_id:
            append_activity_event(
                data_dir,
                ActivityDelete(target_id=target_id, recorded_at=ts, reason=reason),
            )
            return {
                "deleted": True,
                "log_kind": "activity",
                "target_id": target_id,
                "title": act.title,
                "date": act.date.isoformat(),
            }
    for ev in load_daily_events(data_dir):
        if ev.entry_id == target_id:
            append_daily_event(
                data_dir,
                DailyDelete(target_id=target_id, recorded_at=ts, reason=reason),
            )
            return {
                "deleted": True,
                "log_kind": "daily",
                "target_id": target_id,
                "date": ev.date.isoformat(),
            }
    raise KeyError(f"Active record not found: {target_id}")


def undo_last_record(data_dir: Path, tz_name: str = "Asia/Taipei") -> dict[str, Any]:
    """Tombstone the single most recently recorded active daily or activity entry."""
    candidates: list[tuple[datetime, str, str, str]] = []
    for act in load_activities(data_dir):
        candidates.append((act.recorded_at, "activity", act.activity_id, act.title))
    for ev in load_daily_events(data_dir):
        label = "護腿肌力" if ev.standalone_leg_strength else "晨起簽到"
        candidates.append((ev.recorded_at, "daily", ev.entry_id, label))
    if not candidates:
        raise KeyError("No active records available to undo.")
    candidates.sort(key=lambda c: (c[0], c[2]))
    _, _, target_id, _ = candidates[-1]
    return delete_record(data_dir, target_id, reason="user_undo", tz_name=tz_name)


def append_form_check(data_dir: Path, record: FormCheckRecord) -> FormCheckRecord:
    """Validate and append a Phase 4 form-check record to logs/form_checks.jsonl."""
    validated = FormCheckRecord.model_validate(record.model_dump(mode="python"))
    path = safe_resolve_under(Path(data_dir), "logs/form_checks.jsonl")
    _append_jsonl_line(path, validated)
    return validated


def load_form_checks(data_dir: Path) -> list[FormCheckRecord]:
    """Load validated form-check records."""
    path = safe_resolve_under(Path(data_dir), "logs/form_checks.jsonl")
    return [FormCheckRecord.model_validate(r) for r in _read_jsonl_raw(path)]


def save_stream_gz(data_dir: Path, activity_id: str, rows: list[list[float | int | None]]) -> Path:
    """Save de-identified per-second stream array under logs/streams/<id>.json.gz."""
    validate_safe_id(activity_id)
    path = safe_resolve_under(Path(data_dir), f"logs/streams/{activity_id}.json.gz")
    path.parent.mkdir(parents=True, exist_ok=True)
    raw_bytes = json.dumps(rows, separators=(",", ":"), allow_nan=False).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{activity_id}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            with gzip.GzipFile(fileobj=f, mode="wb") as gz:
                gz.write(raw_bytes)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


def load_stream_gz(data_dir: Path, activity_id: str) -> list[list[float | int | None]]:
    """Load de-identified per-second stream array."""
    validate_safe_id(activity_id)
    path = safe_resolve_under(Path(data_dir), f"logs/streams/{activity_id}.json.gz")
    if not path.is_file():
        raise StorageError(f"Stream not found for activity: {activity_id}")
    with gzip.open(path, "rb") as gz:
        return json.loads(gz.read().decode("utf-8"))


def make_entry_id(prefix: str, ts: datetime) -> str:
    """Public helper to mint safe unique record identifiers."""
    return _gen_id(prefix, ts)


def git_commit_data(data_dir: Path, message: str) -> bool:
    """Commit data repository changes without shell interpolation. Returns True if committed."""
    data_dir = Path(data_dir)
    if not (data_dir / ".git").exists():
        return False
    subprocess.run(["git", "add", "-A"], cwd=str(data_dir), check=True, capture_output=True)
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(data_dir),
        check=True,
        capture_output=True,
        text=True,
    )
    if not status.stdout.strip():
        return False
    subprocess.run(
        ["git", "commit", "-m", sanitize_untrusted_text(message, max_len=160)],
        cwd=str(data_dir),
        check=True,
        capture_output=True,
        text=True,
    )
    return True
