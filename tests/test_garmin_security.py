"""Tests for Garmin credential audit, safe ZIP extraction, PII stripping, and Open-Meteo fallback."""

from __future__ import annotations

import io
import os
import zipfile
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from pacelab.garmin import (
    GarminPersonalClient,
    OpenMeteoClient,
    audit_garmin_credentials,
    chunk_health_windows,
    grams_to_kg,
    round_coord_for_privacy,
    safe_extract_fit_from_zip,
    strip_fit_pii_and_build_stream,
)
from pacelab.store import BenchmarkRoute, SecurityError


def test_credential_audit_redacts_and_checks_perms(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "garmin"
    cfg_dir.mkdir()
    os.chmod(cfg_dir, 0o755)
    tok = cfg_dir / "tokens.json"
    tok.write_text("{}", encoding="utf-8")
    os.chmod(tok, 0o644)

    bad = audit_garmin_credentials(config_dir=cfg_dir, env={"GARMIN_PERSONAL_API_KEY": "my-real-secret-token-xyz"})
    assert bad.ok is False
    assert "my-real-secret-token-xyz" not in bad.model_dump_json()
    assert bad.env_key_masked == "[REDACTED len=24]"
    assert any("0700" in i for i in bad.issues)
    assert any("0600" in i for i in bad.issues)

    os.chmod(cfg_dir, 0o700)
    os.chmod(tok, 0o600)
    good = audit_garmin_credentials(config_dir=cfg_dir, env={"GARMIN_PERSONAL_API_KEY": "my-real-secret-token-xyz"})
    assert good.ok is True


def test_safe_extract_fit_blocks_traversal_and_bombs() -> None:
    # Valid single FIT
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("run_001.fit", b"FITDATA" * 10)
    assert safe_extract_fit_from_zip(buf.getvalue()) == b"FITDATA" * 10

    # Traversal attempt
    bad_buf = io.BytesIO()
    with zipfile.ZipFile(bad_buf, "w") as zf:
        zf.writestr("../evil.fit", b"x")
    with pytest.raises(SecurityError):
        safe_extract_fit_from_zip(bad_buf.getvalue())

    # Compression ratio bomb (>50:1)
    bomb_buf = io.BytesIO()
    with zipfile.ZipFile(bomb_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bomb.fit", b"0" * 500_000)
    with pytest.raises(SecurityError):
        safe_extract_fit_from_zip(bomb_buf.getvalue(), max_ratio=50.0)


def test_strip_fit_pii_and_health_helpers() -> None:
    route = BenchmarkRoute(
        id="dajia", short="大佳", label="大佳", center_lat=25.0725, center_lon=121.5390,
        bbox=(25.066, 121.520, 25.080, 121.560),
    )
    recs = [
        {
            "elapsed_sec": 0, "dt_sec": 1.0, "hr": 140, "speed_mps": 2.65,
            "cadence": 87, "fractional_cadence": 0.5, "distance_m": 0.0,
            "position_lat": 25.0725, "position_long": 121.5390, "device_serial": "SN999",
            "gct_ms": 240, "vert_osc_mm": 82, "vert_ratio_pct": 8.0, "step_len_mm": 910,
        }
    ]
    out = strip_fit_pii_and_build_stream(recs, [route], elevation_gain_m=12.0)
    assert out.matched_route_id == "dajia"
    assert out.gps_valid_ratio == 1.0
    assert out.stripped_fields_count == 3
    row = out.stream_rows[0]
    assert row[4] == 175.0
    assert "SN999" not in str(row)
    assert 25.0725 not in row

    assert grams_to_kg(72340) == 72.34
    assert round_coord_for_privacy(25.0723) == 25.05
    chunks = chunk_health_windows(datetime(2027, 1, 1).date(), datetime(2027, 3, 2).date())
    assert all((e - s).days <= 27 for s, e in chunks)


def test_open_meteo_archive_fallback_to_forecast() -> None:
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.host)
        if "archive" in req.url.host:
            return httpx.Response(200, json={"hourly": {"time": ["2027-04-08T06:00"], "temperature_2m": [None], "dew_point_2m": [None]}})
        return httpx.Response(
            200,
            json={
                "hourly": {
                    "time": ["2027-04-08T06:00", "2027-04-08T07:00"],
                    "temperature_2m": [28.0, 30.0],
                    "dew_point_2m": [22.0, 23.0],
                    "relative_humidity_2m": [75.0, 72.0],
                    "wind_speed_10m": [12.0, 14.0],
                    "shortwave_radiation": [180.0, 250.0],
                }
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as hc:
        client = OpenMeteoClient(http_client=hc)
        res = client.fetch_weather(
            25.0725, 121.5390,
            datetime(2027, 4, 8, 6, 0), datetime(2027, 4, 8, 7, 30),
            is_benchmark=False,
        )
    assert res is not None and res.provisional is True
    assert len(calls) == 2 and "archive" in calls[0] and "api.open-meteo.com" in calls[1]


def test_garmin_retry_on_401_and_429() -> None:
    class FakeResp:
        def __init__(self, code: int) -> None:
            self.status_code = code

    class FakeErr(Exception):
        def __init__(self, code: int) -> None:
            self.response = FakeResp(code)

    state = {"calls": 0, "refreshed": 0}

    def flaky(_api):
        state["calls"] += 1
        if state["calls"] == 1:
            raise FakeErr(401)
        if state["calls"] == 2:
            raise FakeErr(429)
        return [{"ok": True}]

    gc = GarminPersonalClient(
        api_client=object(),
        refresh_token_fn=lambda: state.__setitem__("refreshed", state["refreshed"] + 1),
        sleep_fn=lambda _s: None,
    )
    assert gc.call_with_retry(flaky) == [{"ok": True}]
    assert state["refreshed"] == 1 and state["calls"] == 3
