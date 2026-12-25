"""Validate root Antigravity plugin manifest, skills, agent, logo, and read-only execution."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

PLUGIN_ROOT = Path(__file__).resolve().parents[1]

ALLOWED_MANIFEST_KEYS = {
    "$schema",
    "name",
    "displayName",
    "description",
    "version",
    "disabled",
    "logo",
    "suggestedPrompts",
    "skills",
    "author",
    "homepage",
    "repository",
    "license",
    "keywords",
    "extensions",
}


def _parse_frontmatter(md_path: Path) -> tuple[dict, str]:
    text = md_path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{md_path} must start with YAML frontmatter"
    _, rest = text.split("---\n", 1)
    fm_text, body = rest.split("\n---\n", 1)
    return yaml.safe_load(fm_text), body


def _make_writable_tree(root: Path) -> None:
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dp = Path(dirpath)
        os.chmod(dp, 0o700)
        for d in dirnames:
            os.chmod(dp / d, 0o700)
        for f in filenames:
            os.chmod(dp / f, 0o600)


def _make_readonly_tree(root: Path, exec_files: set[Path]) -> None:
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        dp = Path(dirpath)
        for f in filenames:
            fp = dp / f
            os.chmod(fp, 0o555 if fp in exec_files else 0o444)
        for d in dirnames:
            os.chmod(dp / d, 0o555)
    os.chmod(root, 0o555)


def test_plugin_manifest_schema_strict() -> None:
    manifest_path = PLUGIN_ROOT / "plugin.json"
    assert manifest_path.is_file()
    assert not (PLUGIN_ROOT / ".agents").exists(), "Legacy nested .agents dir should be removed"

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    extra = set(manifest.keys()) - ALLOWED_MANIFEST_KEYS
    assert not extra, f"Disallowed plugin.json keys: {extra}"
    assert manifest["$schema"] == "https://antigravity.google/schemas/v1/plugin.json"
    assert re.match(r"^[a-z0-9]+(-[a-z0-9]+)*$", manifest["name"])

    display = manifest["displayName"]
    for forbidden in ("Plugin", "MCP", "Antigravity", "Gemini", "Claude", "Cursor"):
        assert forbidden not in display

    assert 1 <= len(manifest["suggestedPrompts"]) <= 3
    assert all(isinstance(p, str) and p.strip() for p in manifest["suggestedPrompts"])
    assert manifest["author"]["url"].startswith("https://")
    assert manifest["homepage"].startswith("https://")
    assert manifest["repository"].startswith("https://")

    assert (PLUGIN_ROOT / "README.md").is_file()
    assert (PLUGIN_ROOT / "LICENSE").is_file()

    logo_path = PLUGIN_ROOT / manifest["logo"]
    assert logo_path.is_file()
    svg_root = ET.fromstring(logo_path.read_text(encoding="utf-8"))
    assert svg_root.attrib.get("viewBox") == "0 0 128 128"


def test_skills_rules_and_agent_frontmatter() -> None:
    skills_dir = PLUGIN_ROOT / "skills"
    skill_dirs = sorted(p for p in skills_dir.iterdir() if p.is_dir())
    expected = {
        "pacelab-checkin",
        "pacelab-coach",
        "pacelab-dashboard",
        "pacelab-form",
        "pacelab-sync",
    }
    assert {d.name for d in skill_dirs} == expected

    for sd in skill_dirs:
        skill_md = sd / "SKILL.md"
        assert skill_md.is_file()
        fm, body = _parse_frontmatter(skill_md)
        assert fm["name"] == sd.name
        assert 1 <= len(fm["name"]) <= 64
        assert 1 <= len(fm["description"]) <= 1024
        assert "scripts/pacelab" in body

    rules_file = PLUGIN_ROOT / "rules" / "AGENTS.md"
    assert rules_file.is_file()
    assert rules_file.stat().st_size < 24_000

    agent_md = PLUGIN_ROOT / "agents" / "pacelab-coach.md"
    assert agent_md.is_file()
    afm, _ = _parse_frontmatter(agent_md)
    assert afm["name"] == "pacelab-coach"
    assert afm["mainAgent"] is True
    for s_rel in afm["skills"]:
        assert (PLUGIN_ROOT / s_rel / "SKILL.md").is_file()

    runner = PLUGIN_ROOT / "scripts" / "pacelab"
    assert runner.is_file()
    assert stat.S_IMODE(runner.stat().st_mode) & stat.S_IXUSR
    syntax = subprocess.run(["bash", "-n", str(runner)], capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr


def test_readonly_plugin_install_executes_cleanly(tmp_path: Path) -> None:
    ro_plugin = tmp_path / "ro_plugin"
    ro_plugin.mkdir()
    copy_items = [
        "plugin.json",
        "pyproject.toml",
        "uv.lock",
        "README.md",
        "LICENSE",
        "assets",
        "rules",
        "skills",
        "agents",
        "scripts",
        "knowledge",
        "presets",
        "src",
    ]
    for item in copy_items:
        src = PLUGIN_ROOT / item
        dst = ro_plugin / item
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        else:
            shutil.copy2(src, dst)

    before_entries = sorted(str(p.relative_to(ro_plugin)) for p in ro_plugin.rglob("*"))
    runner = ro_plugin / "scripts" / "pacelab"
    _make_readonly_tree(ro_plugin, exec_files={runner})

    plugin_data = tmp_path / "plugin_data"
    venv_dir = tmp_path / "venv"
    out_html = tmp_path / "out.html"
    env = os.environ.copy()
    env["PLUGIN_DATA"] = str(plugin_data)
    env["PACELAB_VENV"] = str(venv_dir)
    env.pop("PACELAB_DATA_DIR", None)

    try:
        def _run(*args: str) -> dict:
            res = subprocess.run(
                [str(runner), *args],
                cwd=str(tmp_path),
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert res.returncode == 0, f"FAILED {args}\nSTDOUT={res.stdout}\nSTDERR={res.stderr}"
            return json.loads(res.stdout)

        init_res = _run("init", "--preset", "general-runner", "--no-git")
        assert init_res["ok"] is True
        assert init_res["preset"] == "general-runner"

        chk_res = _run("log", "checkin", "--symptom-score", "1", "--rhr", "53", "--hrv", "60")
        assert chk_res["ok"] is True

        st_res = _run("status", "--json")
        assert st_res["ok"] is True
        assert st_res["decision"]["symptom_gate"]["mode"] == "general"

        ui_res = _run("ui", "--output", str(out_html))
        assert ui_res["ok"] is True
        html = out_html.read_text(encoding="utf-8")
        assert "PaceLab" in html
        assert "晨起下肢痠痛／疲勞" in html

        after_entries = sorted(str(p.relative_to(ro_plugin)) for p in ro_plugin.rglob("*"))
        assert after_entries == before_entries, "Plugin wrote files into read-only install directory!"
    finally:
        _make_writable_tree(ro_plugin)
