from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class ProxyMode(str, Enum):
    OPENWEB = "openweb"
    TUN = "tun"
    DISCONNECTED = "disconnected"
    NOT_RUNNING = "not_running"
    UNKNOWN = "unknown"


class ErrorKind(str, Enum):
    NONE = "none"
    PROXY_REFUSED = "proxy_refused"
    PATH_AMBIGUOUS = "path_ambiguous"
    MODE_UNSUPPORTED = "mode_unsupported"
    TLS_CERT_ERROR = "tls_cert_error"
    CAPTIVE_OR_REDIRECT = "captive_or_redirect"
    HTTP_RATE_OR_AUTH = "http_rate_or_auth"
    HTTP_BAD_STATUS = "http_bad_status"
    TLS_HANDSHAKE_TIMEOUT = "tls_handshake_timeout"
    TTFB_TIMEOUT = "ttfb_timeout"
    CONNECT_TIMEOUT = "connect_timeout"
    TIMEOUT = "timeout"
    DNS_OR_NETWORK = "dns_or_network"
    UNKNOWN = "unknown"


class LocalControlStatus(str, Enum):
    OK = "ok"
    OFFLINE_OR_CAPTIVE = "offline_or_captive"
    UNKNOWN = "unknown"
    SKIPPED = "skipped"


class ActionType(str, Enum):
    NOOP = "noop"
    PAUSE_LOCAL_OFFLINE = "pause_local_offline"
    PAUSE_PATH_AMBIGUOUS = "pause_path_ambiguous"
    PAUSE_MODE_UNSUPPORTED = "pause_mode_unsupported"
    ALERT_SITE_ONLY = "alert_site_only"
    ALERT_CERT_OR_CAPTIVE = "alert_cert_or_captive"
    ALERT_SLOW = "alert_slow"
    COOLDOWN = "cooldown"
    BUDGET_EXHAUSTED = "budget_exhausted"
    CANDIDATES_EXHAUSTED = "candidates_exhausted"
    SWITCH = "switch"
    SWITCH_VERIFIED = "switch_verified"
    SWITCH_SELF_HEALED = "switch_self_healed"
    SWITCH_INCONSISTENT = "switch_inconsistent"
    SWITCH_CONTROL_ERROR = "switch_control_error"
    SWITCH_USER_ABORTED = "switch_user_aborted"
    DRY_RUN_SWITCH = "dry_run_switch"
    EXHAUSTED = "exhausted"
    NOTIFY_ONLY = "notify_only"


@dataclass
class NodeSpec:
    name: str
    region: str = ""
    priority: int = 50
    enabled: bool = True
    aliases: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "NodeSpec":
        return cls(
            name=str(data["name"]),
            region=str(data.get("region", "")),
            priority=int(data.get("priority", 50)),
            enabled=bool(data.get("enabled", True)),
            aliases=[str(a) for a in data.get("aliases", [])],
        )


@dataclass
class RuntimeSnapshot:
    astrill_running: bool
    astrill_pids: list[int] = field(default_factory=list)
    openweb_running: bool = False
    openweb_ports: list[int] = field(default_factory=list)
    openvpn_running: bool = False
    wireguard_running: bool = False
    system_proxy_enabled: bool = False
    system_proxy_host: str | None = None
    system_proxy_port: int | None = None
    port_drift_detected: bool = False
    path_ambiguous: bool = False
    effective_proxy_host: str | None = None
    effective_proxy_port: int | None = None
    mode: ProxyMode = ProxyMode.UNKNOWN
    notes: list[str] = field(default_factory=list)
    timestamp: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["mode"] = self.mode.value
        return d


@dataclass
class ProbeTargetResult:
    alias: str
    url_host: str
    ok: bool
    expected_code: int = 204
    http_connect_code: int = 0
    http_code: int = 0
    connect_ms: float = 0.0
    tls_ms: float = 0.0
    ttfb_ms: float = 0.0
    total_ms: float = 0.0
    curl_exit_code: int = 0
    error_kind: ErrorKind = ErrorKind.NONE
    error_detail: str = ""
    via_proxy: str | None = None
    timestamp: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["error_kind"] = self.error_kind.value
        return d


@dataclass
class ProbeRound:
    mode: ProxyMode
    proxy_port: int | None
    path_ambiguous: bool
    local_control: LocalControlStatus
    targets: list[ProbeTargetResult] = field(default_factory=list)
    watched_site: ProbeTargetResult | None = None
    all_targets_ok: bool = False
    all_targets_timed_out: bool = False
    round_incomplete: bool = False
    elapsed_ms: float = 0.0
    exit_fingerprint: str | None = None  # in-memory only; never serialized!
    exit_changed_since_prev: bool = False
    timestamp: float = 0.0

    @property
    def primary_rtt_ms(self) -> float | None:
        ok_times = [t.total_ms for t in self.targets if t.ok]
        return round(max(ok_times), 1) if ok_times else None

    def to_dict(self) -> dict[str, Any]:
        # Intentionally omits exit_fingerprint and any response bodies
        return {
            "mode": self.mode.value,
            "proxy_port": self.proxy_port,
            "path_ambiguous": self.path_ambiguous,
            "local_control": self.local_control.value,
            "targets": [t.to_dict() for t in self.targets],
            "watched_site": self.watched_site.to_dict() if self.watched_site else None,
            "all_targets_ok": self.all_targets_ok,
            "all_targets_timed_out": self.all_targets_timed_out,
            "round_incomplete": self.round_incomplete,
            "elapsed_ms": round(self.elapsed_ms, 1),
            "exit_changed_since_prev": self.exit_changed_since_prev,
            "timestamp": self.timestamp,
        }


@dataclass
class SwitchRecoverySample:
    timestamp: float
    incident_id: str
    confirmed_node_changed: bool
    dual_verify_ok: bool
    recovery_ms: float | None
    error_kind: str = ErrorKind.NONE.value

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SwitchRecoverySample":
        return cls(
            timestamp=float(data["timestamp"]),
            incident_id=str(data.get("incident_id", "")),
            confirmed_node_changed=bool(data.get("confirmed_node_changed", False)),
            dual_verify_ok=bool(data.get("dual_verify_ok", False)),
            recovery_ms=float(data["recovery_ms"]) if data.get("recovery_ms") is not None else None,
            error_kind=str(data.get("error_kind", ErrorKind.NONE.value)),
        )


@dataclass
class IncidentState:
    incident_id: str
    started_at: float
    attempts_used: int = 0
    max_attempts: int = 3
    budget_sec: float = 60.0
    tried_nodes: list[str] = field(default_factory=list)
    last_error: str = ""

    def budget_remaining(self, now: float) -> float:
        return max(0.0, self.budget_sec - (now - self.started_at)) if now >= self.started_at else 0.0

    def can_attempt(self, now: float) -> bool:
        return (
            self.attempts_used < self.max_attempts
            and self.budget_remaining(now) > 0.0
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "IncidentState":
        return cls(
            incident_id=str(data["incident_id"]),
            started_at=float(data["started_at"]),
            attempts_used=int(data.get("attempts_used", 0)),
            max_attempts=int(data.get("max_attempts", 3)),
            budget_sec=float(data.get("budget_sec", 60.0)),
            tried_nodes=[str(x) for x in data.get("tried_nodes", [])],
            last_error=str(data.get("last_error", "")),
        )


@dataclass
class NodeHealthState:
    name: str
    favorite_order: int = 9999
    total_probes: int = 0
    success_probes: int = 0
    recent_results: list[bool] = field(default_factory=list)
    consecutive_failures: int = 0
    consecutive_confirmed_switch_failures: int = 0
    incident_count: int = 0
    ewma_rtt_ms: float | None = None
    last_rtt_ms: float | None = None
    last_ok_at: float | None = None
    last_fail_at: float | None = None
    last_switch_at: float | None = None
    blacklisted_until: float = 0.0
    last_error_kind: str = ""
    recovery_samples: list[SwitchRecoverySample] = field(default_factory=list)

    def success_rate(self) -> float:
        sample = self.recent_results[-20:]
        if not sample:
            return 0.5
        return sum(1 for x in sample if x) / len(sample)

    def is_blacklisted(self, now: float) -> bool:
        return self.blacklisted_until > now

    def prune_recovery_samples(self, now: float, window_sec: float = 7 * 86400.0) -> None:
        cutoff = now - window_sec
        self.recovery_samples = [s for s in self.recovery_samples if s.timestamp >= cutoff]

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["recovery_samples"] = [s.to_dict() for s in self.recovery_samples]
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "NodeHealthState":
        return cls(
            name=str(data["name"]),
            favorite_order=int(data.get("favorite_order", 9999)),
            total_probes=int(data.get("total_probes", 0)),
            success_probes=int(data.get("success_probes", 0)),
            recent_results=[bool(x) for x in data.get("recent_results", [])][-30:],
            consecutive_failures=int(data.get("consecutive_failures", 0)),
            consecutive_confirmed_switch_failures=int(
                data.get("consecutive_confirmed_switch_failures", 0)
            ),
            incident_count=int(data.get("incident_count", 0)),
            ewma_rtt_ms=float(data["ewma_rtt_ms"]) if data.get("ewma_rtt_ms") is not None else None,
            last_rtt_ms=float(data["last_rtt_ms"]) if data.get("last_rtt_ms") is not None else None,
            last_ok_at=float(data["last_ok_at"]) if data.get("last_ok_at") is not None else None,
            last_fail_at=float(data["last_fail_at"]) if data.get("last_fail_at") is not None else None,
            last_switch_at=float(data["last_switch_at"]) if data.get("last_switch_at") is not None else None,
            blacklisted_until=float(data.get("blacklisted_until", 0.0)),
            last_error_kind=str(data.get("last_error_kind", "")),
            recovery_samples=[
                SwitchRecoverySample.from_dict(s) for s in data.get("recovery_samples", [])
            ],
        )


@dataclass
class Decision:
    action: ActionType
    reason: str
    target_node: str | None = None
    current_node: str | None = None
    incident_id: str | None = None
    candidates_ranked: list[dict[str, Any]] = field(default_factory=list)
    next_interval_sec: float | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["action"] = self.action.value
        return d


@dataclass
class SwitchResult:
    attempted: bool
    control_succeeded: bool
    user_aborted: bool
    dry_run: bool
    from_node: str | None
    to_node: str
    reason: str
    detail: str = ""
    recovery_ms: float | None = None
    exit_ip_changed: bool | None = None
    dual_verify_ok: bool = False
    both_verify_timed_out: bool = False
    inconsistent_verify: bool = False
    verify_round: ProbeRound | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if self.verify_round is not None:
            d["verify_round"] = self.verify_round.to_dict()
        return d
