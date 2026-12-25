"""PaceLab command-line interface (all output filtered through SecretRedactor)."""

from __future__ import annotations

import json
import os
import sys
from datetime import date
from pathlib import Path
from typing import Any

import click

from pacelab.coach import (
    PatchParseError,
    apply_plan_patch,
    archive_and_start_next_cycle,
    compile_biweekly_report,
    validate_coach_reply_file,
)
from pacelab.engine import (
    estimate_btrimp_from_avg_hr,
    estimate_btrimp_from_talk_test,
    evaluate_today_decision,
)
from pacelab.garmin import (
    GarminPersonalClient,
    audit_garmin_credentials,
    build_dedup_fingerprint,
    sync_garmin_to_store,
)
from pacelab.store import (
    ActivityUpsert,
    DailyUpsert,
    LoadSummary,
    SecretRedactor,
    append_activity_event,
    append_daily_event,
    delete_record,
    init_data_repo,
    load_activities,
    load_config,
    load_cycle,
    local_now,
    local_today,
    make_entry_id,
    materialize_daily_by_date,
    undo_last_record,
)
from pacelab.ui import build_demo_ui_payload, build_live_ui_payload, write_dashboard_html


def _emit(payload: Any, as_json: bool = True) -> None:
    redactor = SecretRedactor()
    if as_json:
        text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    else:
        text = str(payload)
    click.echo(redactor.redact(text))


def _fail(msg: str, as_json: bool = True, code: int = 1) -> None:
    redactor = SecretRedactor()
    clean = redactor.redact(msg)
    if as_json:
        click.echo(json.dumps({"ok": False, "error": clean}, ensure_ascii=False), err=True)
    else:
        click.echo(clean, err=True)
    sys.exit(code)


@click.group(name="pacelab")
@click.option(
    "--data-dir",
    type=click.Path(path_type=Path),
    default=lambda: Path(os.environ.get("PACELAB_DATA_DIR", "my-run-data")),
    show_default="my-run-data",
    help="Path to the runner's private PaceLab data repository.",
)
@click.pass_context
def main(ctx: click.Context, data_dir: Path) -> None:
    """PaceLab — personal running control plane & dual-track analytics CLI."""
    ctx.ensure_object(dict)
    ctx.obj["data_dir"] = data_dir


@main.command("init")
@click.option(
    "--preset",
    type=click.Choice(["taipei-hm-office-worker", "general-runner"]),
    default="taipei-hm-office-worker",
    show_default=True,
)
@click.option("--no-git", is_flag=True, help="Skip git init in the data directory.")
@click.option("--json", "as_json", is_flag=True, default=True)
@click.pass_context
def cmd_init(ctx: click.Context, preset: str, no_git: bool, as_json: bool) -> None:
    """Initialize a private PaceLab data repository from a starter preset."""
    try:
        res = init_data_repo(ctx.obj["data_dir"], preset_name=preset, git_init=not no_git)
        _emit({"ok": True, **res}, as_json=as_json)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc), as_json=as_json)


@main.command("sync")
@click.option("--audit-only", is_flag=True, help="Only audit credentials & file permissions.")
@click.option("--limit", type=click.IntRange(1, 200), default=20, show_default=True, help="Max new activities to pull.")
@click.option("--since", "since_str", type=str, default=None, help="Optional YYYY-MM-DD start date filter.")
@click.option("--dry-run", is_flag=True, default=False, help="Fetch and map without writing to logs.")
@click.option("--json", "as_json", is_flag=True, default=True)
@click.pass_context
def cmd_sync(
    ctx: click.Context,
    audit_only: bool,
    limit: int,
    since_str: str | None,
    dry_run: bool,
    as_json: bool,
) -> None:
    """Audit Garmin credentials or incrementally sync recent activities."""
    audit = audit_garmin_credentials()
    if audit_only:
        _emit({"ok": audit.ok, "audit": audit.model_dump(mode="json")}, as_json=as_json)
        return
    if not audit.ok:
        _fail("Credential audit failed: " + "; ".join(audit.issues), as_json=as_json)
    try:
        since_date = date.fromisoformat(since_str) if since_str else None
        with GarminPersonalClient() as client:
            summary = sync_garmin_to_store(
                ctx.obj["data_dir"],
                client,
                limit=limit,
                since_date=since_date,
                dry_run=dry_run,
            )
        _emit(
            {
                "ok": True,
                "audit": audit.model_dump(mode="json"),
                "sync": summary,
            },
            as_json=as_json,
        )
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc), as_json=as_json)


@main.group("log")
def grp_log() -> None:
    """Log check-ins, runs, leg strength, undo, and delete tombstones."""


@grp_log.command("checkin")
@click.option("--date", "entry_date", type=str, default=None, help="YYYY-MM-DD (defaults to local today).")
@click.option("--symptom-score", "--plantar", "symptom_score", type=click.IntRange(0, 10), default=None)
@click.option("--sharp-pain", is_flag=True, help="Flag sharp localized pain (triggers immediate red stop).")
@click.option("--weight", "fasting_weight_kg", type=float, default=None)
@click.option("--rhr", "rhr_bpm", type=int, default=None)
@click.option("--hrv", "hrv_ms", type=float, default=None)
@click.option("--leg-strength", is_flag=True, help="Record standalone 10m leg strength.")
@click.option("--leg-min", type=int, default=10)
@click.option("--pause-reason", type=click.Choice(["illness", "injury_stop", "plantar_stop", "travel"]), default=None)
@click.option("--note", type=str, default=None)
@click.option("--file", "json_file", type=click.Path(exists=True, path_type=Path), default=None, help="Load JSON payload from file.")
@click.option("--json", "as_json", is_flag=True, default=True)
@click.pass_context
def cmd_log_checkin(
    ctx: click.Context,
    entry_date: str | None,
    symptom_score: int | None,
    sharp_pain: bool,
    fasting_weight_kg: float | None,
    rhr_bpm: int | None,
    hrv_ms: float | None,
    leg_strength: bool,
    leg_min: int,
    pause_reason: str | None,
    note: str | None,
    json_file: Path | None,
    as_json: bool,
) -> None:
    """Append a daily check-in, health metric, or standalone leg-strength event."""
    data_dir: Path = ctx.obj["data_dir"]
    try:
        cfg = load_config(data_dir)
        now = local_now(cfg.timezone)
        if json_file is not None:
            raw = json.loads(json_file.read_text(encoding="utf-8"))
            raw.setdefault("entry_id", make_entry_id("chk", now))
            raw.setdefault("date", now.date().isoformat())
            raw.setdefault("recorded_at", now.isoformat())
            ev = DailyUpsert.model_validate(raw)
        else:
            ev = DailyUpsert(
                entry_id=make_entry_id("str" if leg_strength and symptom_score is None else "chk", now),
                date=date.fromisoformat(entry_date) if entry_date else now.date(),
                recorded_at=now,
                symptom_score=symptom_score,
                symptom_site=cfg.symptom_watch.site if symptom_score is not None else None,
                sharp_localized_pain=sharp_pain,
                fasting_weight_kg=fasting_weight_kg,
                weight_source="manual" if fasting_weight_kg is not None else None,
                rhr_bpm=rhr_bpm,
                hrv_ms=hrv_ms,
                standalone_leg_strength=True if leg_strength else None,
                leg_strength_min=leg_min if leg_strength else None,
                pause_reason=pause_reason,  # type: ignore[arg-type]
                note=note,
            )
        saved = append_daily_event(data_dir, ev)
        _emit({"ok": True, "record": saved.model_dump(mode="json")}, as_json=as_json)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc), as_json=as_json)


@grp_log.command("run")
@click.option("--date", "entry_date", type=str, default=None)
@click.option("--track", type=click.Choice(["treadmill", "outdoor_benchmark", "outdoor_other", "strength"]), required=False)
@click.option("--title", type=str, default=None)
@click.option("--duration-min", type=float, default=None)
@click.option("--distance-km", type=float, default=None, help="Outdoor only; forbidden for treadmill.")
@click.option("--avg-hr", type=float, default=None)
@click.option("--talk-test", type=click.Choice(["full_sentence", "short_phrases", "labored"]), default=None)
@click.option("--leg-strength", is_flag=True)
@click.option("--floor-20m", is_flag=True)
@click.option("--pain-trend", type=click.Choice(["none", "stable", "worsening_mid_run", "post_run_flare"]), default=None)
@click.option("--note", type=str, default=None)
@click.option("--file", "json_file", type=click.Path(exists=True, path_type=Path), default=None)
@click.option("--json", "as_json", is_flag=True, default=True)
@click.pass_context
def cmd_log_run(
    ctx: click.Context,
    entry_date: str | None,
    track: str | None,
    title: str | None,
    duration_min: float | None,
    distance_km: float | None,
    avg_hr: float | None,
    talk_test: str | None,
    leg_strength: bool,
    floor_20m: bool,
    pain_trend: str | None,
    note: str | None,
    json_file: Path | None,
    as_json: bool,
) -> None:
    """Append a dual-track run or standalone strength session."""
    data_dir: Path = ctx.obj["data_dir"]
    try:
        cfg = load_config(data_dir)
        now = local_now(cfg.timezone)
        if json_file is not None:
            raw = json.loads(json_file.read_text(encoding="utf-8"))
            raw.setdefault("activity_id", make_entry_id("act", now))
            raw.setdefault("date", now.date().isoformat())
            raw.setdefault("recorded_at", now.isoformat())
            act = ActivityUpsert.model_validate(raw)
        else:
            if not track or duration_min is None:
                raise click.UsageError("Provide --track and --duration-min (or --file).")
            d = date.fromisoformat(entry_date) if entry_date else now.date()
            default_titles = {
                "treadmill": "室內跑步機輕鬆跑",
                "outdoor_benchmark": "河濱基準長跑",
                "outdoor_other": "其他外跑（手動補登）",
                "strength": "護腿肌力與小腿離心",
            }
            load: LoadSummary | None = None
            if track != "strength":
                if avg_hr is not None:
                    eq = estimate_btrimp_from_avg_hr(
                        duration_min, avg_hr, cfg.initial_hr_rest_seed, cfg.hr_max, cfg.sex_trimp_k
                    )
                    load = LoadSummary(raw_load=eq, btrimp_eq=eq, load_method="btrimp")
                else:
                    eq = estimate_btrimp_from_talk_test(duration_min, talk_test)
                    load = LoadSummary(raw_load=duration_min * 3.0, btrimp_eq=eq, load_method="srpe")
            pace_sec = (
                round((duration_min * 60.0) / distance_km, 1)
                if (track in ("outdoor_benchmark", "outdoor_other") and distance_km and distance_km > 0)
                else None
            )
            act = ActivityUpsert(
                activity_id=make_entry_id("str" if track == "strength" else "act", now),
                dedup_fingerprint=build_dedup_fingerprint("manual_no_watch", now.isoformat(), duration_min, track),
                source="strength_log" if track == "strength" else "manual_no_watch",
                date=d,
                recorded_at=now,
                track=track,  # type: ignore[arg-type]
                title=title or default_titles[track],
                duration_min=duration_min,
                distance_km=distance_km,
                avg_pace_sec_per_km=pace_sec,
                avg_hr=avg_hr,
                is_floor_20m=floor_20m,
                talk_test_band=talk_test,  # type: ignore[arg-type]
                leg_strength_10m=True if leg_strength else None,
                pain_trend=pain_trend,  # type: ignore[arg-type]
                load=load,
                note=note,
            )
        saved = append_activity_event(data_dir, act)
        _emit({"ok": True, "record": saved.model_dump(mode="json")}, as_json=as_json)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc), as_json=as_json)


@grp_log.command("delete")
@click.argument("record_id", type=str)
@click.option("--reason", type=str, default="user_delete")
@click.option("--json", "as_json", is_flag=True, default=True)
@click.pass_context
def cmd_log_delete(ctx: click.Context, record_id: str, reason: str, as_json: bool) -> None:
    """Append a tombstone deleting a check-in, strength session, or run by ID."""
    data_dir: Path = ctx.obj["data_dir"]
    try:
        cfg = load_config(data_dir)
        res = delete_record(data_dir, record_id, reason=reason, tz_name=cfg.timezone)
        _emit({"ok": True, **res}, as_json=as_json)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc), as_json=as_json)


@grp_log.command("undo")
@click.option("--json", "as_json", is_flag=True, default=True)
@click.pass_context
def cmd_log_undo(ctx: click.Context, as_json: bool) -> None:
    """Undo the single most recently recorded active entry via tombstone."""
    data_dir: Path = ctx.obj["data_dir"]
    try:
        cfg = load_config(data_dir)
        res = undo_last_record(data_dir, tz_name=cfg.timezone)
        _emit({"ok": True, **res}, as_json=as_json)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc), as_json=as_json)


@main.command("status")
@click.option("--as-of", type=str, default=None, help="YYYY-MM-DD evaluation date.")
@click.option("--json", "as_json", is_flag=True, default=True)
@click.pass_context
def cmd_status(ctx: click.Context, as_of: str | None, as_json: bool) -> None:
    """Evaluate today's decision, active flags, L30 cap, recovery status, and rolling volume."""
    data_dir: Path = ctx.obj["data_dir"]
    try:
        cfg = load_config(data_dir)
        cyc = load_cycle(data_dir)
        daily = materialize_daily_by_date(data_dir)
        acts = load_activities(data_dir)
        today = date.fromisoformat(as_of) if as_of else local_today(cfg.timezone)
        dec = evaluate_today_decision(cfg, cyc, daily, acts, today)
        _emit({"ok": True, "decision": dec.model_dump(mode="json")}, as_json=as_json)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc), as_json=as_json)


@main.group("coach")
def grp_coach() -> None:
    """Bi-weekly AI coach report export, guarded plan diff apply, and cycle rollover."""


@grp_coach.command("export")
@click.option("--as-of", type=str, default=None)
@click.option("--include-notes", is_flag=True, default=False)
@click.option("--note", type=str, default="")
@click.option("--output", type=click.Path(path_type=Path), default=None)
@click.pass_context
def cmd_coach_export(
    ctx: click.Context,
    as_of: str | None,
    include_notes: bool,
    note: str,
    output: Path | None,
) -> None:
    """Compile PII-masked bi-weekly Markdown report."""
    data_dir: Path = ctx.obj["data_dir"]
    try:
        cfg = load_config(data_dir)
        today = date.fromisoformat(as_of) if as_of else local_today(cfg.timezone)
        md = compile_biweekly_report(data_dir, as_of=today, include_notes=include_notes, user_note=note)
        if output is not None:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(md, encoding="utf-8")
            _emit({"ok": True, "output": str(output.resolve()), "bytes": len(md)}, as_json=True)
        else:
            _emit(md, as_json=False)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc), as_json=True)


@grp_coach.command("apply")
@click.option("--file", "reply_file", type=click.Path(exists=True, path_type=Path), required=True)
@click.option("--as-of", type=str, default=None)
@click.option("--confirm-sha256", type=str, default=None)
@click.option("--safe-clamp", is_flag=True, default=False)
@click.option("--apply", "do_apply", is_flag=True, default=False, help="Write validated ops to cycles/current.json.")
@click.option("--json", "as_json", is_flag=True, default=True)
@click.pass_context
def cmd_coach_apply(
    ctx: click.Context,
    reply_file: Path,
    as_of: str | None,
    confirm_sha256: str | None,
    safe_clamp: bool,
    do_apply: bool,
    as_json: bool,
) -> None:
    """Validate (and optionally apply) a single-JSON AI coach plan patch."""
    data_dir: Path = ctx.obj["data_dir"]
    try:
        cfg = load_config(data_dir)
        today = date.fromisoformat(as_of) if as_of else local_today(cfg.timezone)
        val = validate_coach_reply_file(data_dir, reply_file.read_text(encoding="utf-8"), as_of=today)
        applied = False
        if do_apply or confirm_sha256 or safe_clamp:
            apply_plan_patch(data_dir, val, confirm_sha256=confirm_sha256, safe_clamp=safe_clamp)
            applied = True
        _emit({"ok": True, "applied": applied, "validation": val.model_dump(mode="json")}, as_json=as_json)
    except (PatchParseError, PermissionError, Exception) as exc:  # noqa: BLE001
        _fail(str(exc), as_json=as_json)


@grp_coach.command("next-cycle")
@click.option("--cycle-id", required=True, type=str)
@click.option("--goal", required=True, type=str)
@click.option("--race-date", type=str, default=None)
@click.option("--weeks", type=int, default=16)
@click.option("--json", "as_json", is_flag=True, default=True)
@click.pass_context
def cmd_coach_next_cycle(
    ctx: click.Context,
    cycle_id: str,
    goal: str,
    race_date: str | None,
    weeks: int,
    as_json: bool,
) -> None:
    """Archive current cycle and start the next cycle without modifying logs."""
    try:
        res = archive_and_start_next_cycle(
            ctx.obj["data_dir"],
            next_cycle_id=cycle_id,
            goal=goal,
            next_race_date=date.fromisoformat(race_date) if race_date else None,
            num_weeks=weeks,
        )
        _emit({"ok": True, **res}, as_json=as_json)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc), as_json=as_json)


@main.command("ui")
@click.option("--demo", is_flag=True, help="Render the 8-scenario demo snapshot.")
@click.option("--output", type=click.Path(path_type=Path), required=True)
@click.option("--as-of", type=str, default=None)
@click.option("--json", "as_json", is_flag=True, default=True)
@click.pass_context
def cmd_ui(ctx: click.Context, demo: bool, output: Path, as_of: str | None, as_json: bool) -> None:
    """Render a stateless single-file PaceLab HTML dashboard."""
    try:
        if demo:
            payload = build_demo_ui_payload()
        else:
            d = date.fromisoformat(as_of) if as_of else None
            payload = build_live_ui_payload(ctx.obj["data_dir"], as_of=d)
        out = write_dashboard_html(output, payload)
        _emit({"ok": True, "output": str(out.resolve()), "demo": demo, "bytes": out.stat().st_size}, as_json=as_json)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc), as_json=as_json)


if __name__ == "__main__":
    main()
