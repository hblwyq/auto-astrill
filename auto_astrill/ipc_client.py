from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

from .config import resolve_runtime_dir


def default_socket_path(runtime_dir: str | Path | None = None) -> Path:
    base = Path(runtime_dir).expanduser() if runtime_dir else resolve_runtime_dir()
    return base / "control.sock"


def call_service(
    action: str,
    params: dict[str, Any] | None = None,
    socket_path: str | Path | None = None,
    timeout_sec: float = 90.0,
) -> dict[str, Any]:
    """Call the local AutoAstrill.app Unix domain socket IPC server (mode 0600).

    Allows ANY terminal or script to invoke switch/recover/scan/status without
    granting macOS Accessibility permission to each terminal separately!
    """
    sock_file = Path(socket_path).expanduser() if socket_path else default_socket_path()
    if not sock_file.exists():
        raise FileNotFoundError(
            f"AutoAstrill 后台服务未运行（未找到 {sock_file}）。请先启动 AutoAstrill.app（或运行 `./bin/auto-astrill start`）。"
        )

    payload = json.dumps({"action": action, "params": params or {}}, ensure_ascii=False) + "\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout_sec)
        s.connect(str(sock_file))
        s.sendall(payload.encode("utf-8"))
        chunks: list[bytes] = []
        while True:
            buf = s.recv(65536)
            if not buf:
                break
            chunks.append(buf)
            if b"\n" in buf:
                break

    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not raw:
        raise RuntimeError("AutoAstrill 服务返回空响应")
    resp = json.loads(raw)
    if not isinstance(resp, dict):
        raise RuntimeError(f"AutoAstrill 服务响应格式异常: {resp!r}")
    return resp


def is_service_running(socket_path: str | Path | None = None) -> bool:
    try:
        resp = call_service("ping", {}, socket_path=socket_path, timeout_sec=1.5)
        return bool(resp.get("ok"))
    except Exception:
        return False
