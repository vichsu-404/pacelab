"""Tests for real garmin_personal_api integration, incremental sync, and dual-track mapping."""

from __future__ import annotations

import io
import os
import zipfile
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import garmin_personal_api as gpa
import pytest

from pacelab.garmin import (
    GarminPersonalClient,
    audit_garmin_credentials,
    map_garmin_activity_to_upsert,
    sync_garmin_to_store,
)
from pacelab.store import AthleteConfig, init_data_repo, load_activities


def test_credential_audit_accepts_key_file_without_env_var(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "garmin"
    cfg_dir.mkdir(mode=0o700)
    os.chmod(cfg_dir, 0o700)
    key_file = cfg_dir / "connect-personal-api-key"
    key_file.write_text("GCDC_fake_test_key_for_unit_test\n", encoding="utf-8")
    os.chmod(key_file, 0o600)

    audit = audit_garmin_credentials(config_dir=cfg_dir, env={})
    assert audit.ok is True
    assert audit.env_key_present is False
    assert audit.key_file_present is True
    assert "GCDC_fake_test_key_for_unit_test" not in audit.model_dump_json()


def test_client_uses_real_garmin_personal_api_and_auto_refreshes_on_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class FakeAuthenticator:
        def __init__(self, **_kwargs: Any) -> None:
            self.refresh_count = 0

        def obtain_token(self, api_key: str, *, force_refresh: bool = False) -> gpa.BearerToken:
            assert api_key == "GCDC_test_key"
            if force_refresh:
                self.refresh_count += 1
                calls.append("refresh")
                return gpa.BearerToken(access_token="jwt-fresh", expires_at=9_999_999_999.0)
            calls.append("obtain")
            return gpa.BearerToken(access_token="jwt-initial", expires_at=9_999_999_999.0)

        def close(self) -> None:
            calls.append("auth-close")

    class FakeApiClient:
        def __init__(self, bearer_token: str, **_kwargs: Any) -> None:
            self.token = bearer_token
            self.attempts = 0

        def update_bearer_token(self, bearer_token: str) -> None:
            self.token = bearer_token
            calls.append(f"update:{bearer_token}")

        def search_activities(self, **_kwargs: Any) -> list[dict[str, Any]]:
            self.attempts += 1
            if self.attempts == 1:
                raise gpa.HttpError(
                    status_code=401,
                    method="GET",
                    url="https://personal.connectapi.garmin.com/activitylist-service/activities/search/activities",
                    response_text="Unauthorized",
                )
            assert self.token == "jwt-fresh"
            return [{"activityId": 1001, "activityName": "Morning Run"}]

        def close(self) -> None:
            calls.append("api-close")

    monkeypatch.setattr(gpa, "PersonalApiAuthenticator", FakeAuthenticator)
    monkeypatch.setattr(gpa, "GarminPersonalApiClient", FakeApiClient)

    with GarminPersonalClient(api_key="GCDC_test_key", sleep_fn=lambda _s: None) as client:
        acts = client.fetch_recent_activities(limit=5)

    assert len(acts) == 1
    assert acts[0]["activityId"] == 1001
    assert calls == ["obtain", "refresh", "update:jwt-fresh", "api-close", "auth-close"]


def test_fetch_activities_since_stops_at_known_id() -> None:
    pages_requested: list[tuple[int, int]] = []

    class FakeApi:
        def search_activities(
            self,
            *,
            start: int = 0,
            limit: int = 20,
            start_date: Any = None,
            end_date: Any = None,
            activity_type: str | None = None,
        ) -> list[dict[str, Any]]:
            pages_requested.append((start, limit))
            all_items = [
                {"activityId": 105},
                {"activityId": 104},
                {"activityId": 103},
                {"activityId": 102},
                {"activityId": 101},
            ]
            return all_items[start : start + limit]

    client = GarminPersonalClient(api_client=FakeApi(), sleep_fn=lambda _s: None)
    new_items = client.fetch_activities_since(known_activity_ids={"103"}, page_size=2, max_pages=5)

    assert [item["activityId"] for item in new_items] == [105, 104]
    assert pages_requested == [(0, 2), (2, 2)]


def test_download_activity_fit_and_health_wrappers() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("12345_ACTIVITY.fit", b"FITBYTES")
    zip_payload = buf.getvalue()

    class FakeApi:
        def download_activity(self, activity_id: int | str) -> bytes:
            assert str(activity_id) == "12345"
            return zip_payload

        def get_daily_summaries(self, start_date: date, end_date: date) -> list[dict[str, Any]]:
            return [{"calendarDate": start_date.isoformat(), "end": end_date.isoformat()}]

        def get_daily_sleep_summaries(self, start_date: date, end_date: date) -> list[dict[str, Any]]:
            return [{"sleepStart": start_date.isoformat()}]

        def get_daily_hrv_summaries(self, start_date: date, end_date: date) -> list[dict[str, Any]]:
            return [{"hrvStart": start_date.isoformat()}]

        def get_weight_measurements(self, start_date: date, end_date: date) -> list[dict[str, Any]]:
            return [{"weightStart": start_date.isoformat()}]

    client = GarminPersonalClient(api_client=FakeApi(), sleep_fn=lambda _s: None)
    assert client.download_activity_fit(12345) == b"FITBYTES"

    s, e = date(2026, 11, 1), date(2026, 12, 15)
    assert len(client.fetch_health_range(s, e)) == 2
    assert len(client.fetch_sleep_range(s, e)) == 2
    assert len(client.fetch_hrv_range(s, e)) == 2
    assert len(client.fetch_weight_range(s, e)) == 2


def test_map_garmin_activity_enforces_dual_track() -> None:
    cfg = AthleteConfig(hr_max=190, easy_hr_upper=150)
    now = datetime(2026, 12, 25, 12, 0, tzinfo=ZoneInfo("Asia/Taipei"))

    treadmill = map_garmin_activity_to_upsert(
        {
            "activityId": 2001,
            "activityName": "Lunch Treadmill",
            "activityType": {"typeKey": "treadmill_running"},
            "startTimeLocal": "2026-12-25 12:15:00",
            "duration": 1800.0,
            "distance": 5120.0,
            "averageHR": 142.0,
        },
        cfg=cfg,
        now=now,
    )
    assert treadmill is not None
    assert treadmill.activity_id == "garmin-2001"
    assert treadmill.track == "treadmill"
    assert treadmill.distance_km is None
    assert treadmill.avg_pace_sec_per_km is None
    assert treadmill.suppressed_watch_distance_km == 5.12
    assert treadmill.suppressed_watch_pace_sec_per_km is not None
    assert treadmill.load is not None and treadmill.load.load_method == "btrimp"

    outdoor = map_garmin_activity_to_upsert(
        {
            "activityId": 2002,
            "activityName": "Riverside Easy",
            "activityType": {"typeKey": "running"},
            "startTimeLocal": "2026-12-24 07:00:00",
            "duration": 3600.0,
            "distance": 10000.0,
            "averageHR": 146.0,
            "elevationGain": 24.5,
        },
        cfg=cfg,
        now=now,
    )
    assert outdoor is not None
    assert outdoor.track == "outdoor_other"
    assert outdoor.distance_km == 10.0
    assert outdoor.avg_pace_sec_per_km == 360.0
    assert outdoor.suppressed_watch_distance_km is None

    cycling = map_garmin_activity_to_upsert(
        {
            "activityId": 2003,
            "activityName": "Commute Bike",
            "activityType": {"typeKey": "cycling"},
            "startTimeLocal": "2026-12-24 08:30:00",
            "duration": 1200.0,
            "distance": 6000.0,
        },
        cfg=cfg,
        now=now,
    )
    assert cycling is None


def test_sync_garmin_to_store_incremental_and_dry_run(tmp_path: Path) -> None:
    data_dir = tmp_path / "run-data"
    init_data_repo(data_dir, preset_name="general-runner", git_init=False)

    feed: list[dict[str, Any]] = [
        {
            "activityId": 3002,
            "activityName": "Easy Treadmill",
            "activityType": {"typeKey": "treadmill_running"},
            "startTimeLocal": "2026-12-25 07:00:00",
            "duration": 1800.0,
            "distance": 4900.0,
            "averageHR": 140.0,
        },
        {
            "activityId": 3001,
            "activityName": "Morning 8K",
            "activityType": {"typeKey": "running"},
            "startTimeLocal": "2026-12-24 06:30:00",
            "duration": 2880.0,
            "distance": 8000.0,
            "averageHR": 148.0,
        },
    ]

    class FakeApi:
        def search_activities(self, *, start: int = 0, limit: int = 20, **_kwargs: Any) -> list[dict[str, Any]]:
            return feed[start : start + limit]

    client = GarminPersonalClient(api_client=FakeApi(), sleep_fn=lambda _s: None)

    dry = sync_garmin_to_store(data_dir, client, limit=10, dry_run=True)
    assert dry["imported_count"] == 2
    assert dry["dry_run"] is True
    assert load_activities(data_dir) == []

    first = sync_garmin_to_store(data_dir, client, limit=10)
    assert first["imported_count"] == 2
    assert first["imported_ids"] == ["garmin-3001", "garmin-3002"]
    assert len(load_activities(data_dir)) == 2

    # Second run stops immediately at known ID 3002
    second = sync_garmin_to_store(data_dir, client, limit=10)
    assert second["fetched_count"] == 0
    assert second["imported_count"] == 0

    # New run appears on Garmin -> only the new run is imported
    feed.insert(
        0,
        {
            "activityId": 3003,
            "activityName": "Tempo 5K",
            "activityType": {"typeKey": "running"},
            "startTimeLocal": "2026-12-26 07:00:00",
            "duration": 1500.0,
            "distance": 5000.0,
            "averageHR": 165.0,
        },
    )
    third = sync_garmin_to_store(data_dir, client, limit=10)
    assert third["fetched_count"] == 1
    assert third["imported_count"] == 1
    assert third["imported_ids"] == ["garmin-3003"]
    assert len(load_activities(data_dir)) == 3
