"""Garmin Personal API client, credential audit, safe FIT ZIP extraction, and Open-Meteo client."""

from __future__ import annotations

import hashlib
import io
import os
import re
import stat
import time
import zipfile
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

from pacelab.engine import check_benchmark_geofence, compute_heat_slowdown_pct, normalize_spm
from pacelab.store import (
    BenchmarkRoute,
    SecretRedactor,
    SecurityError,
    WeatherSummary,
)

_SAFE_FIT_MEMBER_RE = re.compile(r"^[A-Za-z0-9._/-]+\.fit$", re.IGNORECASE)
_SYMLINK_MODE = 0o120000
_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"


class CredentialAudit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    env_key_present: bool
    env_key_masked: str | None = None
    config_dir_exists: bool
    issues: list[str] = Field(default_factory=list)


class ExtractedFitActivity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matched_route_id: str | None = None
    gps_valid_ratio: float = 0.0
    stream_rows: list[list[float | int | None]] = Field(default_factory=list)
    stripped_fields_count: int = 0


def audit_garmin_credentials(
    config_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> CredentialAudit:
    """Audit Garmin Personal API key presence and ~/.config/garmin permissions without leaking secrets."""
    cfg_dir = config_dir if config_dir is not None else (Path.home() / ".config" / "garmin")
    environ = env if env is not None else os.environ
    issues: list[str] = []

    raw_key = environ.get("GARMIN_PERSONAL_API_KEY", "")
    key_present = bool(raw_key)
    key_masked = SecretRedactor.mask(raw_key) if key_present else None
    if not key_present:
        issues.append("Missing GARMIN_PERSONAL_API_KEY environment variable.")

    dir_exists = cfg_dir.exists() or cfg_dir.is_symlink()
    if dir_exists:
        if cfg_dir.is_symlink():
            issues.append(f"Config directory must not be a symlink: {cfg_dir}")
        else:
            mode = stat.S_IMODE(cfg_dir.stat().st_mode)
            if mode & 0o077:
                issues.append(f"Config directory permissions too open ({oct(mode)}); require 0700.")
            for child in cfg_dir.iterdir():
                if child.is_symlink():
                    issues.append(f"Config entry must not be a symlink: {child.name}")
                elif child.is_file():
                    fmode = stat.S_IMODE(child.stat().st_mode)
                    if fmode & 0o077:
                        issues.append(
                            f"Config file permissions too open ({child.name}: {oct(fmode)}); require 0600."
                        )

    return CredentialAudit(
        ok=(len(issues) == 0),
        env_key_present=key_present,
        env_key_masked=key_masked,
        config_dir_exists=dir_exists,
        issues=issues,
    )


def safe_extract_fit_from_zip(
    zip_source: bytes | Path | io.BytesIO,
    max_bytes: int = 20 * 1024 * 1024,
    max_ratio: float = 50.0,
) -> bytes:
    """Safely extract one .fit member from a ZIP archive without extractall()."""
    if isinstance(zip_source, bytes):
        src: Any = io.BytesIO(zip_source)
    elif isinstance(zip_source, Path):
        if zip_source.is_symlink():
            raise SecurityError(f"ZIP path must not be a symlink: {zip_source}")
        src = zip_source
    else:
        src = zip_source

    with zipfile.ZipFile(src, mode="r") as zf:
        fit_infos: list[zipfile.ZipInfo] = []
        for info in zf.infolist():
            name = info.filename
            if info.is_dir():
                continue
            if (info.external_attr >> 16) & 0o170000 == _SYMLINK_MODE:
                raise SecurityError(f"ZIP symlink member forbidden: {name}")
            if name.startswith("/") or name.startswith("\\") or ".." in name.split("/"):
                raise SecurityError(f"Unsafe ZIP member path: {name}")
            if "\\" in name or not _SAFE_FIT_MEMBER_RE.match(name):
                raise SecurityError(f"Disallowed ZIP member filename: {name}")
            fit_infos.append(info)

        if len(fit_infos) != 1:
            raise SecurityError(f"Expected exactly 1 .fit file in ZIP, found {len(fit_infos)}")

        target = fit_infos[0]
        if target.file_size > max_bytes:
            raise SecurityError(f"ZIP member exceeds {max_bytes} bytes limit: {target.file_size}")
        comp_size = max(1, target.compress_size)
        if (target.file_size / comp_size) > max_ratio:
            raise SecurityError(f"ZIP compression ratio exceeds {max_ratio}:1 limit")

        chunks: list[bytes] = []
        total = 0
        with zf.open(target, mode="r") as member:
            while True:
                buf = member.read(65536)
                if not buf:
                    break
                total += len(buf)
                if total > max_bytes:
                    raise SecurityError("Actual uncompressed FIT size exceeded safety cap")
                chunks.append(buf)
        return b"".join(chunks)


def strip_fit_pii_and_build_stream(
    records: list[dict[str, Any]],
    routes: list[BenchmarkRoute],
    elevation_gain_m: float = 0.0,
) -> ExtractedFitActivity:
    """Evaluate benchmark geofence in-memory, strip GPS/PII fields, and emit compact stream rows.

    Row schema: [elapsed_sec, dt_sec, hr, speed_mps, spm_float, distance_m, paused,
                 gct_ms, vert_osc_mm, vert_ratio_pct, step_len_mm]
    """
    gps_points: list[tuple[float, float]] = []
    raw_cadences: list[float] = []
    stripped_count = 0
    _pii_keys = {
        "position_lat",
        "position_long",
        "device_serial",
        "serial_number",
        "device_info",
        "user_id",
        "athlete_name",
    }

    for rec in records:
        lat = rec.get("position_lat")
        lon = rec.get("position_long")
        if lat is not None and lon is not None:
            # Handle Garmin semicircles if magnitude exceeds degrees
            lat_f = float(lat) * (180.0 / (2**31)) if abs(float(lat)) > 90.0 else float(lat)
            lon_f = float(lon) * (180.0 / (2**31)) if abs(float(lon)) > 180.0 else float(lon)
            gps_points.append((lat_f, lon_f))
        for k in _pii_keys:
            if k in rec:
                stripped_count += 1
        cad = rec.get("cadence")
        if cad is not None:
            raw_cadences.append(float(cad) + float(rec.get("fractional_cadence") or 0.0))

    matched_route_id, gps_valid_ratio = check_benchmark_geofence(gps_points, elevation_gain_m, routes)
    median_raw = sorted(raw_cadences)[len(raw_cadences) // 2] if raw_cadences else None

    rows: list[list[float | int | None]] = []
    for rec in records:
        cad = rec.get("cadence")
        spm: float | None = None
        if cad is not None:
            spm = round(
                normalize_spm(
                    float(cad),
                    float(rec.get("fractional_cadence") or 0.0),
                    median_raw=median_raw,
                ),
                1,
            )
        rows.append(
            [
                rec.get("elapsed_sec"),
                rec.get("dt_sec", 1.0),
                rec.get("hr"),
                rec.get("speed_mps"),
                spm,
                rec.get("distance_m"),
                1 if rec.get("paused") else 0,
                rec.get("gct_ms"),
                rec.get("vert_osc_mm"),
                rec.get("vert_ratio_pct"),
                rec.get("step_len_mm"),
            ]
        )

    return ExtractedFitActivity(
        matched_route_id=matched_route_id,
        gps_valid_ratio=gps_valid_ratio,
        stream_rows=rows,
        stripped_fields_count=stripped_count,
    )


def build_dedup_fingerprint(source: str, start_iso: str, duration_min: float, track: str) -> str:
    """Create stable deduplication fingerprint avoiding raw provider IDs in reports."""
    raw = f"{source}|{start_iso}|{round(duration_min, 1)}|{track}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def round_coord_for_privacy(val: float, step: float = 0.05) -> float:
    """Round non-benchmark coordinates to 0.05 degrees (~5.5 km) before external weather lookup."""
    return round(round(val / step) * step, 4)


def chunk_health_windows(start_date: date, end_date: date, max_span_days: int = 27) -> list[tuple[date, date]]:
    """Split health backfill into <=27-day inclusive chunks matching Garmin's 28-day API window."""
    if end_date < start_date:
        return []
    chunks: list[tuple[date, date]] = []
    cur = start_date
    while cur <= end_date:
        chunk_end = min(end_date, cur + timedelta(days=max_span_days))
        chunks.append((cur, chunk_end))
        cur = chunk_end + timedelta(days=1)
    return chunks


def grams_to_kg(weight_grams: float) -> float:
    """Convert Garmin scale weight in grams to kilograms."""
    return round(float(weight_grams) / 1000.0, 2)


class OpenMeteoClient:
    """Dual-endpoint Open-Meteo client: archive first, forecast fallback (provisional)."""

    def __init__(self, http_client: httpx.Client | None = None) -> None:
        self._client = http_client

    def _get_json(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        if self._client is not None:
            resp = self._client.get(url, params=params, timeout=15.0)
            resp.raise_for_status()
            return resp.json()
        with httpx.Client(timeout=15.0) as client:
            resp = client.get(url, params=params)
            resp.raise_for_status()
            return resp.json()

    @staticmethod
    def _weighted_summary(
        hourly: dict[str, list[Any]],
        start_dt: datetime,
        end_dt: datetime,
        provisional: bool,
    ) -> WeatherSummary | None:
        times = hourly.get("time") or []
        temps = hourly.get("temperature_2m") or []
        dews = hourly.get("dew_point_2m") or []
        rhs = hourly.get("relative_humidity_2m") or []
        winds = hourly.get("wind_speed_10m") or []
        rads = hourly.get("shortwave_radiation") or []
        if not times:
            return None

        weights: list[float] = []
        w_t: list[float] = []
        w_td: list[float] = []
        w_rh: list[float] = []
        w_wind: list[float] = []
        w_rad: list[float] = []

        for idx, t_str in enumerate(times):
            try:
                slot_start = datetime.fromisoformat(t_str)
            except ValueError:
                continue
            slot_end = slot_start + timedelta(hours=1)
            ov_start = max(slot_start, start_dt.replace(tzinfo=None))
            ov_end = min(slot_end, end_dt.replace(tzinfo=None))
            overlap = (ov_end - ov_start).total_seconds()
            if overlap <= 0:
                continue
            tv = temps[idx] if idx < len(temps) else None
            dv = dews[idx] if idx < len(dews) else None
            if tv is None or dv is None:
                continue
            weights.append(overlap)
            w_t.append(float(tv) * overlap)
            w_td.append(float(dv) * overlap)
            if idx < len(rhs) and rhs[idx] is not None:
                w_rh.append(float(rhs[idx]) * overlap)
            if idx < len(winds) and winds[idx] is not None:
                w_wind.append(float(winds[idx]) * overlap)
            if idx < len(rads) and rads[idx] is not None:
                w_rad.append(float(rads[idx]) * overlap)

        total_w = sum(weights)
        if total_w <= 0:
            return None
        temp_c = round(sum(w_t) / total_w, 1)
        dew_c = round(sum(w_td) / total_w, 1)
        rh_pct = round(sum(w_rh) / total_w, 1) if w_rh else None
        wind_kmh = round(sum(w_wind) / total_w, 1) if w_wind else None
        rad = round(sum(w_rad) / total_w, 1) if w_rad else None
        h_idx, _, heat_risk = compute_heat_slowdown_pct(temp_c, dew_c)
        return WeatherSummary(
            temp_c=temp_c,
            dewpoint_c=dew_c,
            rh_pct=rh_pct,
            wind_kmh=wind_kmh,
            shortwave_radiation=rad,
            heat_index_f=h_idx,
            heat_risk=heat_risk,
            high_wind=bool(wind_kmh is not None and wind_kmh >= 20.0),
            provisional=provisional,
        )

    def fetch_weather(
        self,
        lat: float,
        lon: float,
        start_dt: datetime,
        end_dt: datetime,
        is_benchmark: bool = False,
        timezone: str = "Asia/Taipei",
    ) -> WeatherSummary | None:
        """Fetch time-weighted weather; round non-benchmark coordinates for privacy."""
        q_lat = round(lat, 4) if is_benchmark else round_coord_for_privacy(lat)
        q_lon = round(lon, 4) if is_benchmark else round_coord_for_privacy(lon)
        params = {
            "latitude": q_lat,
            "longitude": q_lon,
            "start_date": start_dt.date().isoformat(),
            "end_date": end_dt.date().isoformat(),
            "hourly": "temperature_2m,dew_point_2m,relative_humidity_2m,wind_speed_10m,shortwave_radiation",
            "timezone": timezone,
        }
        arch_data = self._get_json(_ARCHIVE_URL, params)
        summary = self._weighted_summary(arch_data.get("hourly") or {}, start_dt, end_dt, provisional=False)
        if summary is not None:
            return summary

        fc_data = self._get_json(_FORECAST_URL, params)
        return self._weighted_summary(fc_data.get("hourly") or {}, start_dt, end_dt, provisional=True)


class GarminPersonalClient:
    """Thin wrapper around garmin-connect-personal-api-python with 401 refresh and backoff."""

    def __init__(
        self,
        api_client: Any | None = None,
        refresh_token_fn: Callable[[], None] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._api = api_client
        self._refresh_fn = refresh_token_fn
        self._sleep = sleep_fn

    def _ensure_api(self) -> Any:
        if self._api is not None:
            return self._api
        try:
            import garmin_connect_personal_api as gc  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "Optional dependency missing. Install with `uv sync --extra garmin`."
            ) from exc
        api_key = os.environ.get("GARMIN_PERSONAL_API_KEY", "")
        if not api_key:
            raise SecurityError("GARMIN_PERSONAL_API_KEY is not set.")
        self._api = gc.Client(api_key=api_key)
        return self._api

    def call_with_retry(self, fn: Callable[[Any], Any], max_retries: int = 3) -> Any:
        """Execute API callable retrying HTTP 401 once and applying backoff on 429/5xx."""
        api = self._ensure_api()
        refreshed = False
        for attempt in range(max_retries + 1):
            try:
                return fn(api)
            except Exception as exc:  # noqa: BLE001
                status = getattr(getattr(exc, "response", None), "status_code", None) or getattr(
                    exc, "status_code", None
                )
                if status == 401 and not refreshed and self._refresh_fn is not None:
                    refreshed = True
                    self._refresh_fn()
                    continue
                if status in (429, 500, 502, 503, 504) and attempt < max_retries:
                    self._sleep(min(8.0, float(2**attempt)))
                    continue
                raise

    def fetch_recent_activities(self, limit: int = 50) -> list[dict[str, Any]]:
        return self.call_with_retry(lambda api: api.get_activities(limit=limit))

    def fetch_health_range(self, start_date: date, end_date: date) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for cs, ce in chunk_health_windows(start_date, end_date, max_span_days=27):
            batch = self.call_with_retry(lambda api, s=cs, e=ce: api.get_health_summary(s, e))
            if isinstance(batch, list):
                results.extend(batch)
            elif isinstance(batch, dict):
                results.append(batch)
        return results
