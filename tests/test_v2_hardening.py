"""V2 hardening: atomic 0600/umask 0077, state dir 0700 TTL 14d, rejected_patches injection, --status --json, MCP prune invariant."""
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

from agent_context_bridge.core import (
    MemoryStore,
    ContextRecord,
    append_rejected_patch,
    load_rejected_patches,
    get_state_dir,
    gc_state_dir,
    DEFAULT_STATE_TTL_DAYS,
    REJECTED_PATCHES_FILE,
)
from agent_context_bridge.utils import atomic_write, ensure_secure_umask, SECURE_UMASK

SRC_DIR = Path(__file__).parent.parent / "src"


def _run(args, cwd: Path, stdin_text=None):
    cmd = [sys.executable, "-m", "agent_context_bridge.cli", "--dir", str(cwd), *args]
    return subprocess.run(cmd, capture_output=True, text=True, input=stdin_text, env={"PYTHONPATH": str(SRC_DIR)}, timeout=60)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_umask_0077_and_atomic_write_0600(tmp_path: Path):
    target = tmp_path / "state.txt"
    old = os.umask(0o022)
    try:
        ensure_secure_umask()
        assert (os.umask(SECURE_UMASK) & 0o777) == SECURE_UMASK
        os.umask(SECURE_UMASK)
        atomic_write(target, "hello\n")
    finally:
        os.umask(old)
    assert target.read_text() == "hello\n"
    assert _mode(target) == 0o600
    # no temp leftovers
    leftovers = list(tmp_path.glob(".state.txt.*.tmp"))
    assert leftovers == []


def test_bridge_dir_0700_files_0600_under_umask(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    old = os.umask(0o022)
    try:
        res = _run(["init"], ws)
        assert res.returncode == 0, res.stderr
        store = MemoryStore(ws)
        store.add_record(ContextRecord(agent="dev", topic="T", summary="S."))
        append_rejected_patch(store, {
            "attempt": 1, "diff_hash": "abc123", "reason": "test fail", "regressed": False, "at": "2026-01-01T00:00:00Z"
        })
    finally:
        os.umask(old)
    bridge = ws / ".agent_bridge"
    assert _mode(bridge) == 0o700
    for name in ["records.jsonl", "SHARED_CONTEXT.md", REJECTED_PATCHES_FILE]:
        assert _mode(bridge / name) == 0o600, name


def test_state_dir_0700_and_ttl_gc(tmp_path: Path, monkeypatch):
    # isolate HOME so default fallback uses tmp; clear overrides
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("ACB_STATE_DIR", raising=False)
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    # reload-independent: call functions directly
    state_dir = get_state_dir()
    assert state_dir == fake_home / ".local" / "state" / "agent-context-bridge"
    assert _mode(state_dir) == 0o700

    # XDG_STATE_HOME branch
    xdg_base = tmp_path / "xdg-state"
    monkeypatch.setenv("XDG_STATE_HOME", str(xdg_base))
    assert get_state_dir() == xdg_base / "agent-context-bridge"
    assert _mode(xdg_base / "agent-context-bridge") == 0o700

    # ACB_STATE_DIR override wins over XDG + HOME
    custom = tmp_path / "custom-acb-state"
    monkeypatch.setenv("ACB_STATE_DIR", str(custom))
    assert get_state_dir() == custom
    assert _mode(custom) == 0o700
    monkeypatch.delenv("ACB_STATE_DIR", raising=False)
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)

    old_file = state_dir / "old.json"
    new_file = state_dir / "new.json"
    atomic_write(old_file, "{}\n")
    atomic_write(new_file, "{}\n")
    assert _mode(old_file) == 0o600
    assert _mode(new_file) == 0o600

    now = time.time()
    old_ts = now - (DEFAULT_STATE_TTL_DAYS * 86400 + 60)
    os.utime(old_file, (old_ts, old_ts))
    os.utime(new_file, (now, now))

    res = gc_state_dir(max_age_days=DEFAULT_STATE_TTL_DAYS, now=now)
    assert res["removed"] >= 1
    assert not old_file.exists()
    assert new_file.exists()


def test_rejected_patches_storage_and_search_injection(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    init = _run(["init"], ws)
    assert init.returncode == 0, init.stderr
    store = MemoryStore(ws)
    store.add_record(ContextRecord(agent="dev", topic="DB", summary="Adopted WAL mode."))

    rp = {
        "attempt": 2,
        "diff_hash": "deadbeef",
        "reason": "broke migration",
        "regressed": True,
        "at": "2026-12-02T00:00:00Z",
    }
    added = _run(["rejected-patches", "add", "--attempt", "2", "--diff-hash", "deadbeef", "--reason", "broke migration", "--regressed", "1", "--at", "2026-12-02T00:00:00Z", "--json"], ws)
    assert added.returncode == 0, added.stderr
    add_payload = json.loads(added.stdout)
    assert add_payload["rejected_patch"]["diff_hash"] == "deadbeef"
    assert add_payload["rejected_patch"]["regressed"] is True

    listed = _run(["rejected-patches", "list", "--json"], ws)
    assert listed.returncode == 0, listed.stderr
    list_payload = json.loads(listed.stdout)
    assert list_payload["count"] == 1
    assert list_payload["rejected_patches"][0]["reason"] == "broke migration"

    res = _run(["search", "wal", "--json"], ws)
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["count"] >= 1
    assert "rejected_patches" in payload
    assert len(payload["rejected_patches"]) == 1
    rp0 = payload["rejected_patches"][0]
    assert set(["attempt", "diff_hash", "reason", "regressed", "at"]).issubset(rp0.keys())
    assert rp0["attempt"] == 2
    assert rp0["diff_hash"] == "deadbeef"
    assert rp0["reason"] == "broke migration"
    assert rp0["regressed"] is True
    assert rp0["at"] == "2026-12-02T00:00:00Z"

    # human output also contains rejected patch section
    res_h = _run(["search", "wal"], ws)
    assert res_h.returncode == 0, res_h.stderr
    assert "Rejected patches" in res_h.stdout
    assert "deadbeef" in res_h.stdout


def test_top_level_status_json_machine_polling(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _run(["init"], ws)
    res = _run(["--status", "--json"], ws)
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["command"] == "status"
    assert payload["initialized"] is True
    assert "records" in payload
    # clean single-line JSON for polling
    assert res.stdout.strip().startswith("{")
    assert len(res.stdout.strip().splitlines()) == 1


def test_mcp_prune_absent_and_read_only(tmp_path: Path):
    # MCP module must not expose prune; tool defs only search/status
    from agent_context_bridge.mcp import _tool_defs, handle_message
    names = {t["name"] for t in _tool_defs()}
    assert names == {"acb_search", "acb_status"}
    assert "acb_prune" not in names

    # calling acb_prune via tools/call must be Method not found
    store = MemoryStore(tmp_path)
    store.initialize()
    before = (tmp_path / ".agent_bridge" / "records.jsonl").read_text()
    resp = handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "acb_prune", "arguments": {"keep_last": 0, "dry_run": False}}
    }, default_dir=tmp_path)
    assert resp["error"]["code"] == -32601
    after = (tmp_path / ".agent_bridge" / "records.jsonl").read_text()
    assert before == after
