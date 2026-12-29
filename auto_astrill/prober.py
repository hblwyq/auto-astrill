from __future__ import annotations

import json
import subprocess
import time
from urllib.parse import urlparse

from .config import ProbeConfig, ProbeTargetConfig
from .models import (
    ErrorKind,
    LocalControlStatus,
    ProxyMode,
    ProbeRound,
    ProbeTargetResult,
    RuntimeSnapshot,
)

CURL_WRITE_OUT = (
    '{"http_connect":"%{http_connect}","http_code":"%{http_code}",'
    '"time_connect":"%{time_connect}","time_appconnect":"%{time_appconnect}",'
    '"time_starttransfer":"%{time_starttransfer}","time_total":"%{time_total}"}'
)

_TIMEOUT_KINDS = {
    ErrorKind.TLS_HANDSHAKE_TIMEOUT,
    ErrorKind.TTFB_TIMEOUT,
    ErrorKind.CONNECT_TIMEOUT,
    ErrorKind.TIMEOUT,
}

_NON_SWITCHABLE_KINDS = {
    ErrorKind.TLS_CERT_ERROR,
    ErrorKind.CAPTIVE_OR_REDIRECT,
    ErrorKind.HTTP_RATE_OR_AUTH,
}


def _to_int(val: object) -> int:
    try:
        return int(str(val).strip())
    except (ValueError, TypeError):
        return 0


def _to_float(val: object) -> float:
    try:
        return float(str(val).strip())
    except (ValueError, TypeError):
        return 0.0


def _safe_host(url: str) -> str:
    try:
        return urlparse(url).hostname or "unknown"
    except Exception:
        return "unknown"


def _extract_trace_ip(body: str) -> str | None:
    for line in body.splitlines():
        if line.startswith("ip="):
            ip = line[3:].strip()
            if ip:
                return ip
    return None


def classify_curl_result(
    returncode: int,
    meta: dict[str, object],
    stderr: str,
    via_proxy: str | None,
    url: str,
    timestamp: float,
    alias: str = "probe",
    expected_code: int = 204,
    expected_contains: str = "",
    response_body: str = "",
) -> ProbeTargetResult:
    """Classify one curl result with strict V2 ordering.

    Order matters:
    1. TLS / certificate errors BEFORE CONNECT-200 timeout checks (fixes curl 60 bug!)
    2. HTTP 401/403/429 auth/rate-limit errors (never auto-rotate)
    3. Strict status & body marker verification (rejects captive portal HTML 200 on 204 targets!)
    4. Proxy connection refused vs TLS handshake timeout vs TTFB timeout vs network error
    """
    http_connect = _to_int(meta.get("http_connect", 0))
    http_code = _to_int(meta.get("http_code", 0))
    connect_ms = _to_float(meta.get("time_connect", 0.0)) * 1000.0
    tls_ms = _to_float(meta.get("time_appconnect", 0.0)) * 1000.0
    ttfb_ms = _to_float(meta.get("time_starttransfer", 0.0)) * 1000.0
    total_ms = _to_float(meta.get("time_total", 0.0)) * 1000.0
    err_line = f"curl exit {returncode}" if returncode else ""
    host = _safe_host(url)

    def _fail(kind: ErrorKind, detail: str = err_line) -> ProbeTargetResult:
        return ProbeTargetResult(
            alias=alias,
            url_host=host,
            ok=False,
            expected_code=expected_code,
            http_connect_code=http_connect,
            http_code=http_code,
            connect_ms=round(connect_ms, 1),
            tls_ms=round(tls_ms, 1),
            ttfb_ms=round(ttfb_ms, 1),
            total_ms=round(total_ms, 1),
            curl_exit_code=returncode,
            error_kind=kind,
            error_detail=detail,
            via_proxy=via_proxy,
            timestamp=timestamp,
        )

    # 1. TLS / Certificate verification failure — MUST be checked before http_connect==200 && http_code==0!
    if returncode in (35, 51, 58, 60, 77):
        return _fail(ErrorKind.TLS_CERT_ERROR, err_line or f"curl TLS/cert exit {returncode}")

    # 2. Auth / rate-limit status codes
    if http_code in (401, 403, 429):
        return _fail(ErrorKind.HTTP_RATE_OR_AUTH, f"HTTP {http_code} (do not rotate VPN)")

    # 3. Redirect / captive portal mis-match
    if http_code in (301, 302, 303, 307, 308):
        return _fail(ErrorKind.CAPTIVE_OR_REDIRECT, f"HTTP {http_code} redirect / captive portal")

    if returncode == 0:
        if http_code != expected_code:
            kind = (
                ErrorKind.CAPTIVE_OR_REDIRECT
                if (expected_code == 204 and http_code == 200)
                else ErrorKind.HTTP_BAD_STATUS
            )
            return _fail(kind, f"Expected HTTP {expected_code}, got {http_code}")
        if expected_contains and expected_contains not in response_body:
            return _fail(
                ErrorKind.CAPTIVE_OR_REDIRECT,
                f"Response body missing expected marker {expected_contains!r} (possible captive portal)",
            )
        return ProbeTargetResult(
            alias=alias,
            url_host=host,
            ok=True,
            expected_code=expected_code,
            http_connect_code=http_connect,
            http_code=http_code,
            connect_ms=round(connect_ms, 1),
            tls_ms=round(tls_ms, 1),
            ttfb_ms=round(ttfb_ms, 1),
            total_ms=round(total_ms, 1),
            curl_exit_code=0,
            error_kind=ErrorKind.NONE,
            error_detail="",
            via_proxy=via_proxy,
            timestamp=timestamp,
        )

    # 4. Proxy socket refused
    if via_proxy and returncode == 7:
        return _fail(ErrorKind.PROXY_REFUSED)

    # 5. Local proxy accepted CONNECT (200), but upstream TLS or response stalled
    if via_proxy and http_connect == 200 and http_code == 0:
        if returncode == 28:
            kind = (
                ErrorKind.TLS_HANDSHAKE_TIMEOUT
                if tls_ms == 0.0
                else ErrorKind.TTFB_TIMEOUT
            )
            return _fail(kind)
        return _fail(ErrorKind.DNS_OR_NETWORK if returncode in (52, 56) else ErrorKind.UNKNOWN)

    # 6. General timeouts & network errors
    if returncode == 28:
        kind = ErrorKind.CONNECT_TIMEOUT if (http_connect == 0 and connect_ms == 0.0) else ErrorKind.TIMEOUT
        return _fail(kind)
    if returncode in (6, 45, 52, 56):
        return _fail(ErrorKind.DNS_OR_NETWORK)
    if http_code >= 400:
        return _fail(ErrorKind.HTTP_BAD_STATUS)

    return _fail(ErrorKind.UNKNOWN)


def probe_single_url(
    url: str,
    timeout_sec: float = 4.0,
    connect_timeout_sec: float = 3.0,
    proxy_url: str | None = None,
    alias: str = "probe",
    expected_code: int = 204,
    expected_contains: str = "",
    capture_body: bool = False,
) -> tuple[ProbeTargetResult, str]:
    """Execute one lightweight curl request with strict proxy isolation.

    Returns (ProbeTargetResult, raw_body). Raw body is kept in memory only and never persisted.
    """
    eff_timeout = max(0.5, timeout_sec)
    eff_connect = min(eff_timeout, max(0.5, connect_timeout_sec))
    cmd = [
        "/usr/bin/curl",
        "-q",
        "-sS", "--proto", "=http,https", "--globoff",
        "--max-time",
        f"{eff_timeout:.2f}",
        "--connect-timeout",
        f"{eff_connect:.2f}",
        "-w",
        "\n" + CURL_WRITE_OUT,
    ]
    if capture_body or expected_contains:
        # Return body before trailing newline+JSON marker
        pass
    else:
        cmd.extend(["-o", "/dev/null"])

    if proxy_url:
        cmd.extend(["--noproxy", "", "-x", proxy_url])
    else:
        cmd.extend(["--noproxy", "*"])
    cmd.extend(["--", url])

    ts = time.time()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=eff_timeout + 2.5,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return (
            ProbeTargetResult(
                alias=alias,
                url_host=_safe_host(url),
                ok=False,
                expected_code=expected_code,
                curl_exit_code=28,
                error_kind=ErrorKind.TIMEOUT,
                error_detail="subprocess hard timeout",
                via_proxy=proxy_url,
                timestamp=ts,
            ),
            "",
        )

    body = ""
    meta: dict[str, object] = {}
    stdout = proc.stdout or ""
    sep = stdout.rfind("\n")
    if sep != -1:
        raw_meta = stdout[sep + 1 :].strip()
        body = stdout[:sep] if (capture_body or expected_contains) else ""
        if raw_meta:
            try:
                parsed = json.loads(raw_meta)
                if isinstance(parsed, dict):
                    meta = parsed
            except json.JSONDecodeError:
                if capture_body:
                    body = stdout
        elif capture_body:
            body = stdout
    elif capture_body:
        body = stdout

    res = classify_curl_result(
        returncode=proc.returncode,
        meta=meta,
        stderr=proc.stderr,
        via_proxy=proxy_url,
        url=url,
        timestamp=ts,
        alias=alias,
        expected_code=expected_code,
        expected_contains=expected_contains,
        response_body=body[:4096],
    )
    return res, body[:4096]


def check_local_control(cfg: ProbeConfig, mode: ProxyMode) -> tuple[LocalControlStatus, str]:
    """Verify local network reachability without guessing.

    Returns (LocalControlStatus, detail).
    - When disabled -> UNKNOWN (pauses unattended switching per V2 design).
    - Checks IPv4 default route + strict Apple captive body check (rejects random 200 portals).
    - Note: bypassing curl proxy still traverses an OS-level TUN VPN when active.
    """
    if not cfg.local_control_enabled:
        return LocalControlStatus.UNKNOWN, "local_control disabled in config"

    try:
        rt = subprocess.run(
            ["route", "-n", "get", "default"],
            capture_output=True,
            text=True,
            timeout=2.5,
            check=False,
        )
        if rt.returncode != 0 or "interface:" not in rt.stdout:
            return LocalControlStatus.OFFLINE_OR_CAPTIVE, "no default IPv4 route"
    except Exception:
        return LocalControlStatus.UNKNOWN, "route check failed"

    if not cfg.direct_check_url:
        return LocalControlStatus.UNKNOWN, "missing direct control URL"

    expected_code = 204 if "generate_204" in cfg.direct_check_url else 200
    res, _body = probe_single_url(
        cfg.direct_check_url,
        timeout_sec=cfg.direct_check_timeout_sec,
        connect_timeout_sec=cfg.direct_check_timeout_sec,
        proxy_url=None,
        alias="local-control",
        expected_code=expected_code,
        expected_contains=cfg.direct_check_expected_contains,
        capture_body=bool(cfg.direct_check_expected_contains),
    )
    if res.ok:
        return LocalControlStatus.OK, f"direct control OK ({res.total_ms:.0f} ms)"
    if res.error_kind == ErrorKind.CAPTIVE_OR_REDIRECT:
        return LocalControlStatus.OFFLINE_OR_CAPTIVE, res.error_detail
    return LocalControlStatus.OFFLINE_OR_CAPTIVE, f"{res.error_kind.value}: {res.error_detail}"


def probe_via_runtime(
    cfg: ProbeConfig,
    runtime: RuntimeSnapshot,
    override_timeout_sec: float | None = None,
) -> ProbeTargetResult:
    """Sequential low-concurrency probe over verified OpenWeb proxy.

    V2 safety rule: NEVER silently fall back to direct internet when mode != OPENWEB
    or when proxy path is ambiguous!
    """
    first_url = cfg.targets[0] if cfg.targets else ""
    first_code = 204 if "generate_204" in first_url else 200

    if runtime.mode != ProxyMode.OPENWEB:
        kind = (
            ErrorKind.PATH_AMBIGUOUS
            if runtime.path_ambiguous
            else ErrorKind.MODE_UNSUPPORTED
        )
        return ProbeTargetResult(
            alias="target-1",
            url_host=_safe_host(first_url),
            ok=False,
            expected_code=first_code,
            error_kind=kind,
            error_detail=f"Refusing direct fallback: runtime mode={runtime.mode.value} ({'; '.join(runtime.notes)})",
            timestamp=time.time(),
        )

    if runtime.path_ambiguous or not runtime.effective_proxy_host or not runtime.effective_proxy_port:
        return ProbeTargetResult(
            alias="target-1",
            url_host=_safe_host(first_url),
            ok=False,
            expected_code=first_code,
            error_kind=ErrorKind.PATH_AMBIGUOUS,
            error_detail="; ".join(runtime.notes) or "OpenWeb proxy port ambiguous or missing",
            timestamp=time.time(),
        )

    proxy_url = f"http://{runtime.effective_proxy_host}:{runtime.effective_proxy_port}"
    timeout = override_timeout_sec if override_timeout_sec is not None else cfg.timeout_sec
    last_res: ProbeTargetResult | None = None
    for spec in cfg.target_specs():
        res, _ = probe_single_url(
            url=spec.url,
            timeout_sec=timeout,
            connect_timeout_sec=cfg.connect_timeout_sec,
            proxy_url=proxy_url,
            alias=spec.alias,
            expected_code=spec.expected_code,
            expected_contains=spec.expected_contains,
        )
        last_res = res
        if res.ok:
            return res
        if res.error_kind in (ErrorKind.PROXY_REFUSED, ErrorKind.TLS_CERT_ERROR, ErrorKind.CAPTIVE_OR_REDIRECT):
            return res

    assert last_res is not None
    return last_res


def run_probe_round(
    cfg: ProbeConfig,
    runtime: RuntimeSnapshot,
    prev_exit_fingerprint: str | None = None,
    timeout_override_sec: float | None = None,
    check_trace: bool = False,
    check_watched_site: bool = False,
    monotonic_fn=time.monotonic,
) -> ProbeRound:
    """Execute a budget-bounded V2 dual-target probe round on a monotonic clock."""
    m0 = monotonic_fn()
    ts0 = time.time()

    if runtime.mode != ProxyMode.OPENWEB or runtime.path_ambiguous or not runtime.effective_proxy_port:
        return ProbeRound(
            mode=runtime.mode,
            proxy_port=runtime.effective_proxy_port,
            path_ambiguous=runtime.path_ambiguous,
            local_control=LocalControlStatus.SKIPPED,
            targets=[],
            all_targets_ok=False,
            all_targets_timed_out=False,
            round_incomplete=False,
            elapsed_ms=(monotonic_fn() - m0) * 1000.0,
            timestamp=ts0,
        )

    local_status, _ = check_local_control(cfg, runtime.mode)
    proxy_url = f"http://{runtime.effective_proxy_host}:{runtime.effective_proxy_port}"
    req_timeout = timeout_override_sec if timeout_override_sec is not None else cfg.timeout_sec
    budget = cfg.round_budget_sec

    targets: list[ProbeTargetResult] = []
    specs: list[ProbeTargetConfig] = cfg.target_specs()
    round_incomplete = False

    for spec in specs:
        elapsed = monotonic_fn() - m0
        if budget - elapsed < 0.5:
            round_incomplete = True
            break
        remaining = min(req_timeout, budget - elapsed)
        res, _ = probe_single_url(
            url=spec.url,
            timeout_sec=remaining,
            connect_timeout_sec=min(remaining, cfg.connect_timeout_sec),
            proxy_url=proxy_url,
            alias=spec.alias,
            expected_code=spec.expected_code,
            expected_contains=spec.expected_contains,
        )
        targets.append(res)

    # Optional in-memory exit IP fingerprint check (NOT an identity proof, diagnostic only)
    exit_fp: str | None = None
    exit_changed = False
    if (check_trace or all(t.ok for t in targets)) and cfg.trace_url and (monotonic_fn() - m0) <= budget - 0.5:
        rem = min(req_timeout, budget - (monotonic_fn() - m0))
        tr, body = probe_single_url(
            cfg.trace_url,
            timeout_sec=rem,
            connect_timeout_sec=min(rem, cfg.connect_timeout_sec),
            proxy_url=proxy_url,
            alias="trace-diag",
            expected_code=200,
            expected_contains="ip=",
            capture_body=True,
        )
        if tr.ok:
            new_fp = _extract_trace_ip(body)
            if new_fp:
                if prev_exit_fingerprint is not None and new_fp != prev_exit_fingerprint:
                    exit_changed = True
                exit_fp = new_fp

    watched_res: ProbeTargetResult | None = None
    if check_watched_site and cfg.watched_site_url and all(t.ok for t in targets):
        elapsed = monotonic_fn() - m0
        if elapsed <= budget - 0.5:
            rem = min(req_timeout, budget - elapsed)
            watched_res, _ = probe_single_url(
                cfg.watched_site_url,
                timeout_sec=rem,
                connect_timeout_sec=min(rem, cfg.connect_timeout_sec),
                proxy_url=proxy_url,
                alias=cfg.watched_site_alias,
                expected_code=200,
            )

    all_ok = len(targets) >= 2 and all(t.ok for t in targets) and not round_incomplete
    all_timed_out = (
        len(targets) >= 2
        and not round_incomplete
        and all(t.error_kind in _TIMEOUT_KINDS for t in targets)
    )

    return ProbeRound(
        mode=runtime.mode,
        proxy_port=runtime.effective_proxy_port,
        path_ambiguous=runtime.path_ambiguous,
        local_control=local_status,
        targets=targets,
        watched_site=watched_res,
        all_targets_ok=all_ok,
        all_targets_timed_out=all_timed_out,
        round_incomplete=round_incomplete,
        elapsed_ms=(monotonic_fn() - m0) * 1000.0,
        exit_fingerprint=exit_fp,
        exit_changed_since_prev=exit_changed,
        timestamp=ts0,
    )
