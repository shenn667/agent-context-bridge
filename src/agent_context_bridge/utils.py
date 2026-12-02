"""Utility helpers for file I/O, token estimation, and formatting."""

import os
import re
import tempfile
from pathlib import Path
from typing import Union

SECURE_FILE_MODE = 0o600
SECURE_DIR_MODE = 0o700
SECURE_UMASK = 0o077


def ensure_secure_umask() -> int:
    """Set process umask to 0077 and return previous umask."""
    return os.umask(SECURE_UMASK)


def secure_mkdir(path: Union[str, Path], mode: int = SECURE_DIR_MODE) -> Path:
    """Create directory (and parents) with restrictive permissions."""
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p, mode)
    except OSError:
        pass
    return p


def estimate_tokens(text: str) -> int:
    """Fast, deterministic heuristic token count (~4 chars per token)."""
    if not text:
        return 0
    return max(1, len(text) // 4)


def sanitize_agent_name(name: str) -> str:
    """Normalize agent name to lowercase alphanumeric with hyphens."""
    cleaned = re.sub(r"[^a-zA-Z0-9_\-]", "-", name.strip().lower())
    return re.sub(r"-+", "-", cleaned).strip("-") or "agent"


def redact(text, mask: str = "***") -> str:
    """Redact secrets/PII from text (delegates to audit patterns).

    Kept here for a stable import path; uses the same patterns as
    agent_context_bridge.audit.AUDIT_PATTERNS.
    """
    try:
        from agent_context_bridge.audit import redact as _redact
        return _redact(text, mask=mask)
    except Exception:
        if text is None:
            return ""
        return text if isinstance(text, str) else str(text)


def atomic_write(target_path: Union[str, Path], content: str, encoding: str = "utf-8") -> None:
    """Safely write content to target file atomically using a temporary file."""
    path = Path(target_path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, SECURE_DIR_MODE)
    except OSError:
        pass
    temp_dir = path.parent

    fd, temp_name = tempfile.mkstemp(dir=temp_dir, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding=encoding) as tf:
            tf.write(content)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(temp_name, path)
        try:
            os.chmod(path, SECURE_FILE_MODE)
        except OSError:
            pass
    finally:
        try:
            if os.path.exists(temp_name):
                os.remove(temp_name)
        except OSError:
            pass
