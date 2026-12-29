from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any


# Persist only structured diagnostics. Messages can embed favorite names,
# proxy addresses, request URLs, local paths or arbitrary subprocess output.
EVENT_FIELDS = {
    "timestamp", "event_type", "action", "mode", "local_control", "path_ambiguous",
    "all_targets_ok", "all_targets_timed_out", "round_incomplete", "elapsed_ms",
    "ok", "http_code", "http_connect_code", "curl_exit_code", "error_kind", "total_ms",
    "recovery_ms", "exit_changed", "credited", "control_succeeded", "dual_verify_ok",
    "user_aborted", "dry_run", "incident_id", "attempted", "exit_ip_changed",
    "both_verify_timed_out", "inconsistent_verify",
}
EVENT_GROUPS = {"runtime", "probe_round", "round", "targets", "decision", "switch_results", "verify_round"}


def sanitize_event(payload: dict[str, Any]) -> dict[str, Any]:
    result = {}
    for key, value in payload.items():
        if key in EVENT_FIELDS and isinstance(value, (str, int, float, bool)):
            result[key] = value
        elif key in EVENT_GROUPS and isinstance(value, dict):
            result[key] = sanitize_event(value)
        elif key in EVENT_GROUPS and isinstance(value, list):
            result[key] = [sanitize_event(item) for item in value if isinstance(item, dict)]
    return result


def notify_macos(title: str, subtitle: str, message: str, sound: str = "") -> bool:
    """Send a best-effort native macOS notification using osascript."""
    script = "on run argv\n display notification (item 3 of argv) with title (item 1 of argv) subtitle (item 2 of argv)"
    if sound:
        script += " sound name (item 4 of argv)"
    script += "\nend run"
    try:
        res = subprocess.run(
            ["/usr/bin/osascript", "-e", script, title, subtitle, message[:180], sound],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


def append_history(path: str | Path, event: dict[str, Any]) -> None:
    """Append a sanitized JSONL event record to local disk (auto-rotates > 2MB)."""
    p = Path(path)
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if p.exists() and p.stat().st_size > 2 * 1024 * 1024:
            day = time.strftime("%Y-%m-%d", time.localtime())
            p.rename(p.with_name(f"{p.stem}-{day}{p.suffix}"))
    except OSError:
        pass
    safe = sanitize_event(event)
    fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        os.fchmod(fd, 0o600)
        f.write(json.dumps(safe, ensure_ascii=False) + "\n")


def read_history(path: str | Path, limit: int = 50) -> list[dict[str, Any]]:
    p = Path(path)
    if not p.exists():
        return []
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    out: list[dict[str, Any]] = []
    for line in lines[-limit:]:
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out
