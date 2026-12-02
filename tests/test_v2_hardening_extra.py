"""Extra hardening checks: redact(), atomic write perms, status json machine, search rejected_patches schema."""
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

from agent_context_bridge.audit import redact as audit_redact
from agent_context_bridge.utils import redact as utils_redact, atomic_write

SRC_DIR = Path(__file__).parent.parent / "src"


def _run(args, cwd: Path):
    cmd = [sys.executable, "-m", "agent_context_bridge.cli", "--dir", str(cwd), *args]
    return subprocess.run(cmd, capture_output=True, text=True, env={"PYTHONPATH": str(SRC_DIR)}, timeout=60)


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def test_redact_masks_common_secrets():
    secret = "sk-test_ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    text = f"token={secret} user=dev-fake@example.com"
    out = audit_redact(text)
    assert secret not in out
    assert "dev-fake@example.com" not in out
    assert "***" in out
    assert utils_redact(text) == out
    assert audit_redact(None) == ""


def test_atomic_write_is_0600_and_no_tmp_leftovers(tmp_path: Path):
    target = tmp_path / "sub" / "file.json"
    atomic_write(target, '{"ok":true}\n')
    assert target.read_text() == '{"ok":true}\n'
    assert _mode(target) == 0o600
    assert _mode(target.parent) == 0o700
    leftovers = list(target.parent.glob('.*file.json.*.tmp'))
    assert leftovers == []


def test_status_json_top_level_is_single_line(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    assert _run(["init"], ws).returncode == 0
    res = _run(["--status", "--json"], ws)
    assert res.returncode == 0, res.stderr
    lines = [l for l in res.stdout.splitlines() if l.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["command"] == "status"
    assert payload["initialized"] is True


def test_search_json_includes_rejected_patches_schema(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    assert _run(["init"], ws).returncode == 0
    rec = _run(["record", "--agent", "dev", "--topic", "T", "--summary", "alpha beta"], ws)
    assert rec.returncode == 0, rec.stderr
    add = _run(["rejected-patches", "add", "--attempt", "1", "--diff-hash", "h1", "--reason", "r", "--regressed", "false", "--at", "2026-01-01T00:00:00Z", "--json"], ws)
    assert add.returncode == 0, add.stderr
    res = _run(["search", "alpha", "--json"], ws)
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert "rejected_patches" in payload
    rp = payload["rejected_patches"][0]
    assert set(["attempt", "diff_hash", "reason", "regressed", "at"]).issubset(rp.keys())
    assert rp["attempt"] == 1
    assert rp["regressed"] is False


def test_cli_redacts_secret_in_stderr_warning(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    assert _run(["init"], ws).returncode == 0
    secret = "sk-test_ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    res = _run(["record", "--agent", "dev", "--topic", "T", "--summary", f"leak {secret}"], ws)
    assert res.returncode == 0, res.stderr
    assert secret not in res.stderr
    assert "***" in res.stderr or "warning" in res.stderr.lower()
