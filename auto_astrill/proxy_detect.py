from __future__ import annotations

import re
import subprocess
import time

from .models import ProxyMode, RuntimeSnapshot


def parse_scutil_proxy(output: str) -> tuple[bool, str | None, int | None, bool, int | None]:
    """Parse `scutil --proxy` output."""
    kv: dict[str, str] = {}
    for line in output.splitlines():
        m = re.match(r"^\s*([A-Za-z0-9_]+)\s*:\s*(.+?)\s*$", line)
        if m:
            kv[m.group(1)] = m.group(2)

    http_en = kv.get("HTTPEnable") == "1" or kv.get("HTTPSEnable") == "1"
    endpoints = {(kv.get(s + "Proxy"), kv.get(s + "Port")) for s in ("HTTP", "HTTPS") if kv.get(s + "Enable") == "1"}
    host, port_raw = next(iter(endpoints)) if len(endpoints) == 1 else (None, None)
    port = int(port_raw) if port_raw and port_raw.isdigit() else None

    socks_en = kv.get("SOCKSEnable") == "1"
    socks_port_raw = kv.get("SOCKSPort")
    socks_port = int(socks_port_raw) if socks_port_raw and socks_port_raw.isdigit() else None
    return http_en, host, port, socks_en, socks_port


def parse_astrill_processes(pgrep_output: str) -> dict[str, object]:
    """Parse `pgrep -fl /Astrill.app/Contents/MacOS/` output."""
    astrill_pids: list[int] = []
    openweb_ports: list[int] = []
    openvpn_running = False
    wireguard_running = False
    openweb_running = False

    for line in pgrep_output.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if not parts or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        cmd = parts[1] if len(parts) > 1 else ""

        if cmd.endswith("/astrill") or " astrill " in f" {cmd} ":
            astrill_pids.append(pid)
        if "/openweb" in cmd or " openweb " in f" {cmd} ":
            openweb_running = True
            m = re.search(r"--proxy-port\s+(\d+)", cmd)
            if m:
                openweb_ports.append(int(m.group(1)))
        if "/asovpnc" in cmd or " asovpnc " in f" {cmd} ":
            openvpn_running = True
        if "/aswgvpnc" in cmd or " aswgvpnc " in f" {cmd} ":
            wireguard_running = True

    return {
        "astrill_pids": sorted(set(astrill_pids)),
        "openweb_running": openweb_running,
        "openweb_ports": sorted(set(openweb_ports)),
        "openvpn_running": openvpn_running,
        "wireguard_running": wireguard_running,
    }


def build_runtime_snapshot(
    scutil_output: str,
    pgrep_output: str,
    now: float | None = None,
) -> RuntimeSnapshot:
    ts = time.time() if now is None else now
    http_en, host, port, socks_en, socks_port = parse_scutil_proxy(scutil_output)
    procs = parse_astrill_processes(pgrep_output)

    astrill_pids: list[int] = procs["astrill_pids"]  # type: ignore[assignment]
    openweb_running: bool = bool(procs["openweb_running"])
    openweb_ports: list[int] = procs["openweb_ports"]  # type: ignore[assignment]
    openvpn_running: bool = bool(procs["openvpn_running"])
    wireguard_running: bool = bool(procs["wireguard_running"])

    notes: list[str] = []
    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    port_drift = False
    path_ambiguous = False

    effective_host: str | None = None
    effective_port: int | None = None

    if openweb_running:
        if len(openweb_ports) > 1:
            path_ambiguous = True
            notes.append(f"Multiple openweb ports detected ({openweb_ports}); pausing unattended switching")
        elif len(openweb_ports) == 1:
            effective_host = "127.0.0.1"
            effective_port = openweb_ports[0]
            if http_en and is_loopback and port is not None and port != effective_port:
                port_drift = True
                path_ambiguous = True
                notes.append(
                    f"System proxy port ({port}) conflicts with active openweb port ({effective_port}); "
                    "pausing unattended switching until aligned"
                )
            elif http_en and not is_loopback:
                path_ambiguous = True
                notes.append(f"System proxy points to non-loopback host ({host}); path ambiguous")
            elif not http_en or port is None or not 1 <= port <= 65535:
                path_ambiguous = True
                notes.append("Cannot verify the active system proxy port")
        else:
            path_ambiguous = True
            notes.append("OpenWeb is running without a detectable proxy port")
        path_ambiguous |= openvpn_running or wireguard_running
        mode = ProxyMode.OPENWEB
    elif openvpn_running or wireguard_running:
        mode = ProxyMode.TUN
        notes.append(
            "Global tunnel active (" + ("WireGuard" if wireguard_running else "OpenVPN/StealthVPN") + ")"
        )
    elif astrill_pids:
        mode = ProxyMode.DISCONNECTED
        notes.append("Astrill app is running, but no active tunnel/openweb process detected")
    else:
        mode = ProxyMode.NOT_RUNNING
        notes.append("Astrill app is not running")

    return RuntimeSnapshot(
        astrill_running=bool(astrill_pids) or openweb_running or openvpn_running or wireguard_running,
        astrill_pids=astrill_pids,
        openweb_running=openweb_running,
        openweb_ports=openweb_ports,
        openvpn_running=openvpn_running,
        wireguard_running=wireguard_running,
        system_proxy_enabled=http_en or socks_en,
        system_proxy_host=host,
        system_proxy_port=port or socks_port,
        port_drift_detected=port_drift,
        path_ambiguous=path_ambiguous,
        effective_proxy_host=effective_host,
        effective_proxy_port=effective_port,
        mode=mode,
        notes=notes,
        timestamp=ts,
    )


def detect_runtime() -> RuntimeSnapshot:
    scutil_res = subprocess.run(
        ["scutil", "--proxy"],
        capture_output=True,
        text=True,
        timeout=4,
        check=False,
    )
    pgrep_res = subprocess.run(
        ["pgrep", "-fl", "/Astrill.app/Contents/MacOS/"],
        capture_output=True,
        text=True,
        timeout=4,
        check=False,
    )
    return build_runtime_snapshot(
        scutil_output=scutil_res.stdout if scutil_res.returncode == 0 else "",
        pgrep_output=pgrep_res.stdout if pgrep_res.returncode == 0 else "",
    )
