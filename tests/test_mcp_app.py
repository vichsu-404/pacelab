"""Tests for PaceLab MCP Apps JSON-RPC 2.0 server, entrypoints, and stdio launcher."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from pacelab.mcp_server import APP_MIME_TYPE, APP_URI, PaceLabMcpServer

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def test_mcp_server_protocol_and_mutations(tmp_path: Path) -> None:
    data_dir = tmp_path / "runner-data"
    srv = PaceLabMcpServer(data_dir=data_dir)

    # 1. initialize
    init_rep = srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    assert init_rep and init_rep["result"]["serverInfo"]["name"] == "pacelab"

    # 2. tools/list advertises aux_pane + global entrypoints
    tools_rep = srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    tools = {t["name"]: t for t in tools_rep["result"]["tools"]}
    assert "open_pacelab" in tools and "pacelab_sync" in tools
    meta = tools["open_pacelab"]["_meta"]
    assert meta["ui"]["resourceUri"] == APP_URI
    ep_types = {e["type"] for e in meta["com.google.antigravity/ui"]["entrypoints"]}
    assert ep_types == {"aux_pane", "global"}

    # 3. resources/read auto-initializes data dir and returns single-file MCP App HTML
    res_rep = srv.handle_message({"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": APP_URI}})
    contents = res_rep["result"]["contents"]
    assert len(contents) == 1
    assert contents[0]["mimeType"] == APP_MIME_TYPE
    assert "MCP_BRIDGE" in contents[0]["text"]
    assert (data_dir / "config.json").is_file()

    # 4. open_pacelab returns plain text + structuredContent.state
    open_rep = srv.handle_message({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "open_pacelab", "arguments": {"tab": "today"}}})
    assert open_rep["result"]["structuredContent"]["ok"] is True
    assert open_rep["result"]["structuredContent"]["state"]["symptom_watch"]["mode"] == "general"

    # 5. pacelab_sync checkin + log_strength + delete_entry + switch_preset
    chk_rep = srv.handle_message({
        "jsonrpc": "2.0",
        "id": 5,
        "method": "tools/call",
        "params": {"name": "pacelab_sync", "arguments": {"action": "checkin", "payload": {"symptom_score": 1, "fasting_weight_kg": 70.5, "rhr_bpm": 54, "hrv_ms": 62}}},
    })
    assert chk_rep["result"]["structuredContent"]["ok"] is True
    assert chk_rep["result"]["structuredContent"]["state"]["live_weight_kg"] == 70.5

    str_rep = srv.handle_message({
        "jsonrpc": "2.0",
        "id": 6,
        "method": "tools/call",
        "params": {"name": "pacelab_sync", "arguments": {"action": "log_strength", "payload": {"entry_id": "str-test-1", "duration_min": 10, "title": "10 分鐘護腿肌力"}}},
    })
    acts = str_rep["result"]["structuredContent"]["state"]["activities_seed"]
    assert any(a["id"] == "str-test-1" for a in acts)

    del_rep = srv.handle_message({
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "pacelab_sync", "arguments": {"action": "delete_entry", "payload": {"target_id": "str-test-1"}}},
    })
    acts_after = del_rep["result"]["structuredContent"]["state"]["activities_seed"]
    assert not any(a["id"] == "str-test-1" for a in acts_after)

    sw_rep = srv.handle_message({
        "jsonrpc": "2.0",
        "id": 8,
        "method": "tools/call",
        "params": {"name": "pacelab_sync", "arguments": {"action": "switch_preset", "payload": {"preset": "taipei-hm-office-worker"}}},
    })
    assert sw_rep["result"]["structuredContent"]["state"]["symptom_watch"]["mode"] == "injury_watch"


def test_mcp_stdio_launcher_end_to_end(tmp_path: Path) -> None:
    mcp_cfg = json.loads((PLUGIN_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
    assert "pacelab" in mcp_cfg["mcpServers"]
    launcher = PLUGIN_ROOT / "scripts" / "pacelab-mcp"
    assert launcher.is_file() and os.access(launcher, os.X_OK)

    env = os.environ.copy()
    env["PACELAB_VENV"] = str(tmp_path / "venv")
    data_dir = tmp_path / "stdio-data"

    requests = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "open_pacelab", "arguments": {}}}),
    ]) + "\n"

    proc = subprocess.run(
        [str(launcher), f"--data_dir={data_dir}"],
        input=requests,
        text=True,
        capture_output=True,
        cwd=str(tmp_path),
        env=env,
        timeout=60,
    )
    assert proc.returncode == 0, f"STDERR={proc.stderr}"
    lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
    assert [r["id"] for r in lines] == [1, 2, 3]
    assert lines[2]["result"]["structuredContent"]["ok"] is True
