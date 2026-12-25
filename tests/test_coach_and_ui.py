"""Tests for bi-weekly coach compiler, single-JSON patch validation, cycle rollover, and UI escaping."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from pacelab.coach import (
    PatchParseError,
    apply_plan_patch,
    archive_and_start_next_cycle,
    compile_biweekly_report,
    extract_single_json_patch,
    load_evidence_kb,
    mask_notes_pii,
    select_triggered_lessons,
    validate_plan_patch,
)
from pacelab.store import ActivityUpsert, append_activity_event, init_data_repo, load_cycle
from pacelab.ui import (
    build_demo_ui_payload,
    build_live_ui_payload,
    render_dashboard_html,
    serialize_hydrated_state,
)

TZ = ZoneInfo("Asia/Taipei")


def test_pii_masking_and_biweekly_report(tmp_path: Path) -> None:
    note = "<b>約診</b> 台北市中山區明水路100號 0912-345-678 runner@example.com https://evil.test ![](https://x/y.png)"
    masked = mask_notes_pii(note)
    assert "0912-345-678" not in masked
    assert "runner@example.com" not in masked
    assert "明水路" not in masked
    assert "<b>" not in masked
    assert "evil.test" not in masked

    init_data_repo(tmp_path, git_init=False)
    append_activity_event(
        tmp_path,
        ActivityUpsert(
            activity_id="tm-sec", date=date(2027, 4, 6),
            recorded_at=datetime(2027, 4, 6, 20, 0, tzinfo=TZ),
            track="treadmill", title="室內", duration_min=44,
            suppressed_watch_distance_km=6.51, avg_hr=138,
        ),
    )
    md = compile_biweekly_report(tmp_path, as_of=date(2027, 4, 8), include_notes=True, user_note=note)
    assert "6.51" not in md  # treadmill distance omitted
    assert "0912-345-678" not in md
    assert "PaceLab" in md and "```json" in md


def test_single_json_patch_validator_and_two_step_sha(tmp_path: Path) -> None:
    with pytest.raises(PatchParseError):
        extract_single_json_patch("沒有 JSON 區塊")
    with pytest.raises(PatchParseError):
        extract_single_json_patch('```json\n{"ops":[{"week_id":"2027-W15","field":"outdoor_target_km","to":11}]}\n```\n```json\n{"ops":[]}\n```')

    init_data_repo(tmp_path, git_init=False)
    cyc = load_cycle(tmp_path)

    # Red-flag spike (+6 km over L30=10.0)
    spike_reply = '```json\n{"rationale":"加量","ops":[{"week_id":"2027-W15","field":"outdoor_target_km","from":12.0,"to":16.0}]}\n```'
    patch = extract_single_json_patch(spike_reply)
    val = validate_plan_patch(patch, cyc, l30_km=10.0, as_of=date(2027, 4, 8))
    assert val.has_red_flags is True and val.can_apply_directly is False
    assert val.evaluated_ops[0].safe_value == 12.0

    with pytest.raises(PermissionError):
        apply_plan_patch(tmp_path, val)

    # Safe clamp succeeds
    apply_plan_patch(tmp_path, val, safe_clamp=True)
    w15 = next(w for w in load_cycle(tmp_path).weeks if w.week_id == "2027-W15")
    assert w15.outdoor_target_km == 12.0

    # Blocked config key & past week
    bad_patch = extract_single_json_patch(
        '```json\n{"ops":[{"week_id":"2027-W01","field":"outdoor_target_km","to":10},{"week_id":"2027-W15","field":"hr_max","to":200}]}\n```'
    )
    bad_val = validate_plan_patch(bad_patch, cyc, l30_km=10.0, as_of=date(2027, 4, 8))
    assert bad_val.has_blocked is True


def test_cycle_rollover_and_kb_lessons(tmp_path: Path) -> None:
    init_data_repo(tmp_path, git_init=False)
    res = archive_and_start_next_cycle(tmp_path, next_cycle_id="2028-spring-10k", goal="Spring 10K PB", num_weeks=12)
    assert Path(res["archived"]).is_file()
    assert load_cycle(tmp_path).cycle_id == "2028-spring-10k"
    assert len(load_cycle(tmp_path).weeks) == 12

    kb = load_evidence_kb()
    lessons = select_triggered_lessons(kb, ["L30_YELLOW", "RECOVERY_YELLOW"])
    ids = {x["id"] for x in lessons}
    assert "frandsen" in ids and "recovery_baseline" in ids


def test_ui_xss_escaping_and_csp(tmp_path: Path) -> None:
    esc = serialize_hydrated_state({"evil": "</script><script>alert(1)</script>&\u2028"})
    assert "<" not in esc and ">" not in esc and "\u2028" not in esc

    demo_html = render_dashboard_html(build_demo_ui_payload())
    assert "Content-Security-Policy" in demo_html
    assert "PaceLab" in demo_html
    assert "__PACELAB_HYDRATED_STATE__" not in demo_html
    m = re.search(r'<script id="hydrated-state" type="application/json">(.*?)</script>', demo_html, re.S)
    assert m and "<" not in m.group(1)
    assert json.loads(m.group(1))["brand"] == "PaceLab"

    init_data_repo(tmp_path, preset_name="general-runner", git_init=False)
    live_payload = build_live_ui_payload(tmp_path, as_of=date(2027, 2, 1))
    live_html = render_dashboard_html(live_payload)
    m2 = re.search(r'<script id="hydrated-state" type="application/json">(.*?)</script>', live_html, re.S)
    assert m2 and json.loads(m2.group(1))["symptom_watch"]["mode"] == "general"
    assert live_payload["coach_bullets"]
    assert "optimal" not in live_payload["coach_bullets"][0]["text"]
    assert "moderate" not in live_payload["coach_bullets"][0]["text"]
    assert "fatigued" not in live_payload["coach_bullets"][0]["text"]
    assert live_payload["coach_plain_preview"] and len(live_payload["coach_plain_preview"]) == 6
    assert len(live_payload["week_strip"]) == 7
    assert sum(1 for d in live_payload["week_strip"] if d["is_today"]) == 1

    # Seed one pre-cycle activity so weekly_volume_8w switches to live bars with distinct labels
    append_activity_event(
        tmp_path,
        ActivityUpsert(
            activity_id="pre-cyc-1", date=date(2026, 12, 20),
            recorded_at=datetime(2026, 12, 20, 8, 0, tzinfo=TZ),
            track="treadmill", title="熱身跑", duration_min=30, avg_hr=135,
        ),
    )
    pre_payload = build_live_ui_payload(tmp_path, as_of=date(2026, 12, 25))
    assert len({b["w"] for b in pre_payload["weekly_volume_8w"]}) == len(pre_payload["weekly_volume_8w"])
    assert pre_payload["live_metric_series"] is not None
    assert len(pre_payload["ef_series"]) >= 2
