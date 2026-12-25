"""Zero-dependency MCP Apps stdio JSON-RPC 2.0 server for PaceLab."""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

from pacelab import __version__
from pacelab.coach import (
    apply_plan_patch,
    compile_biweekly_report,
    extract_single_json_patch,
    validate_plan_patch,
)
from pacelab.engine import (
    estimate_btrimp_from_avg_hr,
    estimate_btrimp_from_talk_test,
    evaluate_today_decision,
)
from pacelab.garmin import build_dedup_fingerprint
from pacelab.store import (
    ActivityUpsert,
    DailyUpsert,
    LoadSummary,
    SecretRedactor,
    append_activity_event,
    append_daily_event,
    atomic_write_json,
    delete_record,
    find_repo_root,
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
from pacelab.ui import build_live_ui_payload, render_dashboard_html

APP_URI = "ui://pacelab/dashboard.html"
APP_MIME_TYPE = "text/html;profile=mcp-app"


def ensure_data_repo(data_dir: Path, default_preset: str = "general-runner") -> Path:
    """Auto-initialize a PaceLab data repository on first launch if missing."""
    data_dir = Path(data_dir)
    if not (data_dir / "config.json").is_file():
        init_data_repo(data_dir, preset_name=default_preset, git_init=False)
    return data_dir


def _switch_preset_config(data_dir: Path, preset_name: str) -> dict[str, Any]:
    """Update active recovery watch / weight goal config from a built-in preset without wiping logs."""
    preset_path = find_repo_root() / "presets" / f"{preset_name}.json"
    if not preset_path.is_file():
        raise ValueError(f"Unknown preset: {preset_name}")
    preset_raw = json.loads(preset_path.read_text(encoding="utf-8"))
    cfg = load_config(data_dir).model_dump(mode="json")
    p_cfg = preset_raw["config"]
    cfg["preset"] = preset_name
    cfg["symptom_watch"] = p_cfg["symptom_watch"]
    cfg["weight_goal"] = p_cfg.get("weight_goal")
    atomic_write_json(data_dir / "config.json", cfg)
    return cfg


def _update_preferred_route(data_dir: Path, route_id: str) -> None:
    """Move the selected park gate route to index 0 in config.json."""
    cfg_path = data_dir / "config.json"
    cfg = load_config(data_dir).model_dump(mode="json")
    routes = cfg.get("benchmark_routes") or []
    known = {
        "dajia": {
            "id": "dajia",
            "short": "大佳河濱",
            "label": "大佳河濱公園水門（平坦好配速）",
            "center_lat": 25.0725,
            "center_lon": 121.539,
            "bbox": [25.066, 121.52, 25.08, 121.56],
            "max_elevation_gain_m": 50.0,
        },
        "meiti": {
            "id": "meiti",
            "short": "美堤河濱",
            "label": "美堤河濱公園基十六（近內湖）",
            "center_lat": 25.0748,
            "center_lon": 121.5612,
            "bbox": [25.069, 121.552, 25.081, 121.572],
            "max_elevation_gain_m": 50.0,
        },
        "yanping": {
            "id": "yanping",
            "short": "延平河濱",
            "label": "延平河濱公園大稻埕（近西區）",
            "center_lat": 25.057,
            "center_lon": 121.508,
            "bbox": [25.048, 121.502, 25.066, 121.514],
            "max_elevation_gain_m": 50.0,
        },
        "jingmei": {
            "id": "jingmei",
            "short": "景美河濱",
            "label": "景美河濱道南橋（近文山）",
            "center_lat": 24.988,
            "center_lon": 121.561,
            "bbox": [24.981, 121.548, 24.996, 121.575],
            "max_elevation_gain_m": 50.0,
        },
    }
    matched = [r for r in routes if r.get("id") == route_id]
    rest = [r for r in routes if r.get("id") != route_id]
    if matched:
        cfg["benchmark_routes"] = [matched[0], *rest]
    elif route_id in known:
        cfg["benchmark_routes"] = [known[route_id], *rest]
    else:
        return
    atomic_write_json(cfg_path, cfg)


def _tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "open_pacelab",
            "title": "Open PaceLab",
            "description": (
                "Open the interactive PaceLab running training dashboard in the side panel or full-page view. "
                "Shows morning recovery check-in, dual-track treadmill/outdoor logs, rolling trends, and bi-weekly AI coach compiler."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "tab": {
                        "type": "string",
                        "enum": ["today", "log", "progress", "coach"],
                        "description": "Optional initial tab to focus.",
                    },
                    "preset": {
                        "type": "string",
                        "enum": ["general-runner", "taipei-hm-office-worker"],
                        "description": "Optional preset used only if initializing a new PaceLab data directory.",
                    },
                },
            },
            "_meta": {
                "ui": {"resourceUri": APP_URI},
                "com.google.antigravity/ui": {
                    "entrypoints": [
                        {"type": "aux_pane", "title": "PaceLab"},
                        {"type": "global", "title": "PaceLab"},
                    ]
                },
            },
        },
        {
            "name": "pacelab_sync",
            "title": "PaceLab Data Action",
            "description": (
                "Read or mutate PaceLab runner data (check-ins, runs, leg strength, undo/delete tombstones, "
                "preset/route preferences, bi-weekly coach report export, and safe-clamped plan patches) and return fresh dashboard state."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["action"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "get_state",
                            "switch_preset",
                            "checkin",
                            "log_strength",
                            "log_run",
                            "delete_entry",
                            "undo_last",
                            "update_route",
                            "export_coach",
                            "apply_coach_patch",
                        ],
                    },
                    "payload": {
                        "type": "object",
                        "description": "Action-specific arguments.",
                    },
                },
            },
            "_meta": {"ui": {"visibility": ["app", "model"]}},
        },
    ]


class PaceLabMcpServer:
    """Stateless JSON-RPC 2.0 handler for the PaceLab MCP App."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.redactor = SecretRedactor()

    def _call_open_pacelab(self, args: dict[str, Any]) -> dict[str, Any]:
        preset = args.get("preset") or "general-runner"
        ensure_data_repo(self.data_dir, default_preset=preset)
        state = build_live_ui_payload(self.data_dir)
        tab = args.get("tab") or "today"
        sym = state["symptom_watch"]
        vol = state["volume_summary"]["week"]
        summary = (
            f"Opened PaceLab ({state['cycle_subtitle']}, {state['week_id']}). "
            f"近 7 天 {vol['runs']} 跑 / {vol['minutes']} 分鐘 / 戶外 {vol['outdoor_km']} km；"
            f"恢復監控：{sym['label']}（黃 ≥{sym['yellow_threshold']} / 紅 ≥{sym['red_threshold']}）。"
        )
        return {
            "content": [{"type": "text", "text": summary}],
            "structuredContent": {"ok": True, "tab": tab, "state": state},
        }

    def _call_pacelab_sync(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "")
        p = args.get("payload") or {}
        if not isinstance(p, dict):
            raise ValueError("payload must be a JSON object")

        ensure_data_repo(self.data_dir)
        cfg = load_config(self.data_dir)
        today = local_today(cfg.timezone)
        now = local_now(cfg.timezone)
        message = "已更新 PaceLab 狀態"

        if action == "get_state":
            message = "已載入最新資料"
        elif action == "switch_preset":
            preset_name = str(p.get("preset") or "")
            _switch_preset_config(self.data_dir, preset_name)
            message = f"已切換為 {'一般跑者' if preset_name == 'general-runner' else '台北馬／足底觀察'} 模式"
        elif action == "checkin":
            entry_date = date.fromisoformat(str(p["date"])) if p.get("date") else today
            sym_score = p.get("symptom_score")
            if sym_score is None and p.get("plantar_score") is not None:
                sym_score = p.get("plantar_score")
            ev = DailyUpsert(
                entry_id=str(p.get("entry_id") or make_entry_id("chk", now)),
                date=entry_date,
                recorded_at=now,
                symptom_score=int(sym_score) if sym_score is not None else None,
                symptom_site=cfg.symptom_watch.site,
                sharp_localized_pain=bool(p.get("sharp_localized_pain", False)),
                fasting_weight_kg=float(p["fasting_weight_kg"]) if p.get("fasting_weight_kg") is not None else None,
                weight_source="manual" if p.get("fasting_weight_kg") is not None else None,
                rhr_bpm=int(p["rhr_bpm"]) if p.get("rhr_bpm") is not None else None,
                hrv_ms=float(p["hrv_ms"]) if p.get("hrv_ms") is not None else None,
                pause_reason=p.get("pause_reason"),
                plan_override=p.get("plan_override") or p.get("plan_mode"),
                note=p.get("note"),
            )
            append_daily_event(self.data_dir, ev)
            message = "已儲存晨起簽到與恢復狀態"
        elif action == "log_strength":
            entry_date = date.fromisoformat(str(p["date"])) if p.get("date") else today
            dur = float(p.get("duration_min") or 10.0)
            title = str(p.get("title") or "10 分鐘護腿肌力")
            act_id = str(p.get("entry_id") or make_entry_id("str", now))
            ev = ActivityUpsert(
                activity_id=act_id,
                dedup_fingerprint=build_dedup_fingerprint("strength_log", now.isoformat(), dur, "strength"),
                source="strength_log",
                date=entry_date,
                recorded_at=now,
                track="strength",
                title=title,
                duration_min=dur,
                note=p.get("note"),
            )
            append_activity_event(self.data_dir, ev)
            message = f"已儲存 {int(round(dur))} 分鐘{title}"
        elif action == "log_run":
            entry_date = date.fromisoformat(str(p["date"])) if p.get("date") else today
            track = str(p.get("track") or "treadmill")
            if track not in ("treadmill", "outdoor_benchmark", "outdoor_other"):
                raise ValueError(f"Unsupported track: {track}")
            dur = float(p.get("duration_min") or 30.0)
            dist = float(p["distance_km"]) if (track != "treadmill" and p.get("distance_km") is not None) else None
            avg_hr = float(p["avg_hr"]) if p.get("avg_hr") is not None else None
            talk_test = p.get("talk_test_band")
            if avg_hr is not None:
                btrimp = estimate_btrimp_from_avg_hr(dur, avg_hr, cfg.initial_hr_rest_seed, cfg.hr_max, cfg.sex_trimp_k)
                load = LoadSummary(raw_load=btrimp, btrimp_eq=btrimp, load_method="btrimp")
            else:
                btrimp = estimate_btrimp_from_talk_test(dur, talk_test)
                load = LoadSummary(raw_load=btrimp, btrimp_eq=btrimp, load_method="talk_test_fallback")
            pace_sec = round((dur * 60.0) / dist, 1) if (dist and dist > 0) else None
            default_title = "室內跑步機輕鬆跑" if track == "treadmill" else "戶外河濱跑"
            act_id = str(p.get("entry_id") or make_entry_id("act", now))
            src_str = str(p.get("source") or "manual_no_watch")
            ev = ActivityUpsert(
                activity_id=act_id,
                dedup_fingerprint=build_dedup_fingerprint(src_str, now.isoformat(), dur, track),
                source=src_str,
                date=entry_date,
                recorded_at=now,
                track=track,  # type: ignore[arg-type]
                title=str(p.get("title") or default_title),
                duration_min=dur,
                distance_km=dist,
                avg_pace_sec_per_km=pace_sec,
                avg_hr=avg_hr,
                is_floor_20m=bool(p.get("is_floor_20m", False)),
                talk_test_band=talk_test,
                leg_strength_10m=p.get("leg_strength_10m"),
                pain_trend=p.get("pain_trend"),
                hr_user_verdict=p.get("hr_user_verdict"),
                load=load,
                note=p.get("note"),
            )
            append_activity_event(self.data_dir, ev)
            message = f"已儲存 {ev.title}（{int(round(dur))} 分鐘）"
        elif action == "delete_entry":
            target_id = str(p.get("target_id") or "").strip()
            if not target_id:
                raise ValueError("target_id is required")
            delete_record(self.data_dir, target_id, reason=str(p.get("reason") or "mcp_app_delete"))
            message = "已刪除紀錄"
        elif action == "undo_last":
            res = undo_last_record(self.data_dir)
            message = f"已撤銷最近一筆紀錄（{res['target_id']}）"
        elif action == "update_route":
            route_id = str(p.get("route_id") or "").strip()
            if route_id:
                _update_preferred_route(self.data_dir, route_id)
            message = "已更新固定河濱路線"
        elif action == "export_coach":
            md = compile_biweekly_report(
                self.data_dir,
                as_of=today,
                include_notes=bool(p.get("include_notes", False)),
                user_note=p.get("user_note"),
            )
            state = build_live_ui_payload(self.data_dir)
            return {
                "content": [{"type": "text", "text": md}],
                "structuredContent": {"ok": True, "markdown": md, "state": state, "message": "已編譯最新雙週摘要"},
            }
        elif action == "apply_coach_patch":
            reply_text = str(p.get("reply_text") or "")
            safe_clamp = bool(p.get("safe_clamp", False))
            cyc = load_cycle(self.data_dir)
            daily = materialize_daily_by_date(self.data_dir)
            acts = load_activities(self.data_dir)
            dec = evaluate_today_decision(cfg, cyc, daily, acts, today)
            patch = extract_single_json_patch(reply_text)
            val = validate_plan_patch(patch, cyc, l30_km=dec.l30.l30_km, as_of=today)
            apply_plan_patch(self.data_dir, val, safe_clamp=safe_clamp)
            message = "已套用 AI 教練課表微調" + ("（已夾回安全上限）" if safe_clamp else "")
        else:
            raise ValueError(f"Unknown action: {action}")

        fresh_state = build_live_ui_payload(self.data_dir)
        return {
            "content": [{"type": "text", "text": message}],
            "structuredContent": {"ok": True, "message": message, "state": fresh_state},
        }

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Process a single JSON-RPC 2.0 request or notification."""
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications have no id and expect no reply
        if msg_id is None:
            return None

        try:
            if method == "initialize":
                proto = params.get("protocolVersion") or "2025-06-18"
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "protocolVersion": proto,
                        "capabilities": {
                            "tools": {"listChanged": False},
                            "resources": {"subscribe": False, "listChanged": False},
                        },
                        "serverInfo": {"name": "pacelab", "version": __version__},
                    },
                }

            if method == "ping":
                return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": _tool_definitions()}}

            if method == "resources/list":
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "resources": [
                            {
                                "uri": APP_URI,
                                "name": "PaceLab Dashboard",
                                "description": "Interactive PaceLab running training control plane UI.",
                                "mimeType": APP_MIME_TYPE,
                                "_meta": {"ui": {"prefersBorder": False}},
                            }
                        ]
                    },
                }

            if method == "resources/read":
                uri = params.get("uri")
                if uri != APP_URI:
                    return {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "error": {"code": -32602, "message": f"Unknown resource URI: {uri}"},
                    }
                ensure_data_repo(self.data_dir)
                html = render_dashboard_html(build_live_ui_payload(self.data_dir))
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "contents": [
                            {
                                "uri": APP_URI,
                                "mimeType": APP_MIME_TYPE,
                                "text": html,
                                "_meta": {"ui": {"prefersBorder": False}},
                            }
                        ]
                    },
                }

            if method == "tools/call":
                name = params.get("name")
                arguments = params.get("arguments") or {}
                try:
                    if name == "open_pacelab":
                        res = self._call_open_pacelab(arguments)
                    elif name == "pacelab_sync":
                        res = self._call_pacelab_sync(arguments)
                    else:
                        return {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                        }
                    return {"jsonrpc": "2.0", "id": msg_id, "result": res}
                except Exception as exc:  # noqa: BLE001
                    err_text = self.redactor.redact(str(exc))
                    return {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {
                            "isError": True,
                            "content": [{"type": "text", "text": err_text}],
                            "structuredContent": {"ok": False, "error": err_text},
                        },
                    }

            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32603, "message": self.redactor.redact(str(exc))},
            }


def run_mcp_stdio_server(data_dir: Path) -> None:
    """Run newline-delimited JSON-RPC 2.0 MCP server on stdin/stdout."""
    server = PaceLabMcpServer(data_dir=data_dir)
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        reply = server.handle_message(msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()
