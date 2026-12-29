from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import os
import math
import tomllib
from urllib.parse import urlsplit

from .models import NodeSpec


DEFAULT_APP_HOME = Path.home() / "Library" / "Application Support" / "auto-astrill"


def resolve_runtime_dir(configured: str | None = None) -> Path:
    env = os.environ.get("AUTO_ASTRILL_HOME")
    if env:
        return Path(env).expanduser()
    if configured:
        return Path(configured).expanduser()
    return DEFAULT_APP_HOME


@dataclass
class ProbeTargetConfig:
    alias: str
    url: str
    expected_code: int = 204
    expected_contains: str = ""


@dataclass
class ProbeConfig:
    targets: list[str] = field(
        default_factory=lambda: [
            "https://www.google.com/generate_204",
            "https://cp.cloudflare.com/generate_204",
        ]
    )
    trace_url: str = "https://www.cloudflare.com/cdn-cgi/trace"
    watched_site_url: str = ""
    watched_site_alias: str = "business-site"
    timeout_sec: float = 4.0
    connect_timeout_sec: float = 3.0
    interval_sec: float = 20.0
    recheck_interval_sec: float = 2.0
    round_budget_sec: float = 8.0
    slow_threshold_ms: float = 1500.0
    local_control_enabled: bool = True
    direct_check_url: str = "http://captive.apple.com/hotspot-detect.html"
    direct_check_expected_contains: str = "<TITLE>Success</TITLE>"
    direct_check_timeout_sec: float = 3.0

    def target_specs(self) -> list[ProbeTargetConfig]:
        aliases = ["google-204", "cloudflare-204", "target-3", "target-4"]
        specs: list[ProbeTargetConfig] = []
        for idx, url in enumerate(self.targets):
            alias = aliases[idx] if idx < len(aliases) else f"target-{idx + 1}"
            code = 204 if "generate_204" in url else 200
            specs.append(ProbeTargetConfig(alias=alias, url=url, expected_code=code))
        return specs

    def validate(self) -> list[str]:
        errors: list[str] = []
        parsed = [urlsplit(url) for url in self.targets]
        if len({url.hostname for url in parsed}) < 2 or any(url.scheme != "https" or not url.hostname for url in parsed):
            errors.append("probe.targets must contain at least two independent HTTPS URLs")
        if self.timeout_sec < 1.0:
            errors.append("probe.timeout_sec must be >= 1.0")
        if self.interval_sec < 2.0:
            errors.append("probe.interval_sec must be >= 2.0")
        if self.recheck_interval_sec < 1.0:
            errors.append("probe.recheck_interval_sec must be >= 1.0")
        return errors


@dataclass
class FailoverConfig:
    dry_run: bool = True
    consecutive_failures_to_switch: int = 3  # 3 full dual-target failure rounds
    min_switch_cooldown_sec: float = 300.0  # 5 minutes post-recovery cooldown
    quarantine_steps_sec: list[float] = field(default_factory=lambda: [900.0, 1800.0, 3600.0])
    post_switch_wait_sec: float = 2.0
    post_switch_verify_timeout_sec: float = 12.0
    max_switch_attempts_per_incident: int = 3
    recovery_budget_sec: float = 60.0
    recovery_sample_retention_sec: float = 7 * 86400.0


@dataclass
class ScoringConfig:
    ewma_alpha: float = 0.35


@dataclass
class AstrillConfig:
    app_path: str = "/Applications/Astrill.app"
    ax_helper_path: str = "bin/press-favorite"
    menu_helper_path: str = "bin/astrill-menu"
    service_app_path: str = "dist/AutoAstrill.app"


@dataclass
class NodesConfig:
    candidates: list[NodeSpec] = field(default_factory=list)


@dataclass
class StorageConfig:
    runtime_dir: str = ""
    state_file: str = ""
    history_file: str = ""
    control_socket: str = ""

    def resolve_paths(self) -> tuple[Path, Path, Path, Path]:
        base = resolve_runtime_dir(self.runtime_dir or None)
        state = Path(self.state_file).expanduser() if self.state_file else base / "python-state.json"
        hist = Path(self.history_file).expanduser() if self.history_file else base / "events.jsonl"
        sock = Path(self.control_socket).expanduser() if self.control_socket else base / "control.sock"
        return base, state, hist, sock


@dataclass
class AppConfig:
    probe: ProbeConfig = field(default_factory=ProbeConfig)
    failover: FailoverConfig = field(default_factory=FailoverConfig)
    scoring: ScoringConfig = field(default_factory=ScoringConfig)
    astrill: AstrillConfig = field(default_factory=AstrillConfig)
    nodes: NodesConfig = field(default_factory=NodesConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    source_path: str | None = None

    def validate(self) -> list[str]:
        errors: list[str] = list(self.probe.validate())
        if self.failover.consecutive_failures_to_switch < 1:
            errors.append("failover.consecutive_failures_to_switch must be >= 1")
        if self.failover.max_switch_attempts_per_incident < 1:
            errors.append("failover.max_switch_attempts_per_incident must be >= 1")
        if not (0.05 <= self.scoring.ewma_alpha <= 1.0):
            errors.append("scoring.ewma_alpha must be in [0.05, 1.0]")
        positive = [self.probe.timeout_sec, self.probe.interval_sec, self.probe.recheck_interval_sec,
                    self.probe.round_budget_sec, self.probe.connect_timeout_sec, self.probe.direct_check_timeout_sec,
                    self.failover.recovery_budget_sec, self.failover.post_switch_verify_timeout_sec,
                    self.failover.recovery_sample_retention_sec, *self.failover.quarantine_steps_sec]
        if any(not math.isfinite(n) or n <= 0 for n in positive):
            errors.append("timeouts, intervals and recovery budgets must be positive finite numbers")
        if not self.failover.quarantine_steps_sec or not self.probe.direct_check_expected_contains.strip():
            errors.append("quarantine steps and local control marker must not be empty")
        if not isinstance(self.failover.dry_run, bool) or not isinstance(self.probe.local_control_enabled, bool):
            errors.append("dry_run and local_control_enabled must be TOML booleans")
        base, state, history, sock = self.storage.resolve_paths()
        paths = [state, history, sock, base / 'state.json', base / 'service.lock']
        if len({p.resolve() for p in paths}) != len(paths):
            errors.append("state, history, socket, native state and lock paths must be distinct")
        return errors


def load_config(path: str | Path | None = None) -> AppConfig:
    cfg = AppConfig()
    candidates_paths: list[Path] = []
    if path is not None:
        candidates_paths.append(Path(path))
    else:
        candidates_paths.append(Path(__file__).resolve().parents[1] / "config.toml")

    chosen: Path | None = None
    for p in candidates_paths:
        if p.exists():
            chosen = p
            break

    if chosen is None:
        if path is not None:
            raise FileNotFoundError(f"Config file not found: {path}")
        return cfg

    with chosen.open("rb") as f:
        raw = tomllib.load(f)

    cfg.source_path = str(chosen)

    if "probe" in raw:
        p = raw["probe"]
        cfg.probe = ProbeConfig(
            targets=list(p.get("targets", cfg.probe.targets)),
            trace_url=str(p.get("trace_url", cfg.probe.trace_url)),
            watched_site_url=str(p.get("watched_site_url", cfg.probe.watched_site_url)),
            watched_site_alias=str(p.get("watched_site_alias", cfg.probe.watched_site_alias)),
            timeout_sec=float(p.get("timeout_sec", cfg.probe.timeout_sec)),
            connect_timeout_sec=float(p.get("connect_timeout_sec", cfg.probe.connect_timeout_sec)),
            interval_sec=float(p.get("interval_sec", cfg.probe.interval_sec)),
            recheck_interval_sec=float(
                p.get("recheck_interval_sec", p.get("degraded_interval_sec", cfg.probe.recheck_interval_sec))
            ),
            round_budget_sec=float(p.get("round_budget_sec", cfg.probe.round_budget_sec)),
            slow_threshold_ms=float(p.get("slow_threshold_ms", cfg.probe.slow_threshold_ms)),
            local_control_enabled=p.get("local_control_enabled", cfg.probe.local_control_enabled),
            direct_check_url=str(p.get("direct_check_url", cfg.probe.direct_check_url)),
            direct_check_expected_contains=str(
                p.get("direct_check_expected_contains", cfg.probe.direct_check_expected_contains)
            ),
            direct_check_timeout_sec=float(
                p.get("direct_check_timeout_sec", cfg.probe.direct_check_timeout_sec)
            ),
        )

    if "failover" in raw:
        fo = raw["failover"]
        cfg.failover = FailoverConfig(
            dry_run=fo.get("dry_run", cfg.failover.dry_run),
            consecutive_failures_to_switch=int(
                fo.get("consecutive_failures_to_switch", cfg.failover.consecutive_failures_to_switch)
            ),
            min_switch_cooldown_sec=float(fo.get("min_switch_cooldown_sec", cfg.failover.min_switch_cooldown_sec)),
            quarantine_steps_sec=[
                float(x) for x in fo.get("quarantine_steps_sec", cfg.failover.quarantine_steps_sec)
            ],
            post_switch_wait_sec=float(fo.get("post_switch_wait_sec", cfg.failover.post_switch_wait_sec)),
            post_switch_verify_timeout_sec=float(
                fo.get("post_switch_verify_timeout_sec", cfg.failover.post_switch_verify_timeout_sec)
            ),
            max_switch_attempts_per_incident=int(
                fo.get("max_switch_attempts_per_incident", cfg.failover.max_switch_attempts_per_incident)
            ),
            recovery_budget_sec=float(fo.get("recovery_budget_sec", cfg.failover.recovery_budget_sec)),
            recovery_sample_retention_sec=float(
                fo.get("recovery_sample_retention_sec", cfg.failover.recovery_sample_retention_sec)
            ),
        )

    if "scoring" in raw:
        sc = raw["scoring"]
        cfg.scoring = ScoringConfig(
            ewma_alpha=float(sc.get("ewma_alpha", cfg.scoring.ewma_alpha)),
        )

    if "astrill" in raw:
        a = raw["astrill"]
        cfg.astrill = AstrillConfig(
            app_path=str(a.get("app_path", cfg.astrill.app_path)),
            ax_helper_path=str(a.get("ax_helper_path", cfg.astrill.ax_helper_path)),
            menu_helper_path=str(a.get("menu_helper_path", cfg.astrill.menu_helper_path)),
            service_app_path=str(a.get("service_app_path", cfg.astrill.service_app_path)),
        )

    if "nodes" in raw:
        n = raw["nodes"]
        cands = [NodeSpec.from_dict(item) for item in n.get("candidates", [])]
        cfg.nodes = NodesConfig(
            candidates=cands,
        )

    if "storage" in raw:
        st = raw["storage"]
        cfg.storage = StorageConfig(
            runtime_dir=str(st.get("runtime_dir", "")),
            state_file=str(st.get("state_file", "")),
            history_file=str(st.get("history_file", "")),
            control_socket=str(st.get("control_socket", "")),
        )

    errors = cfg.validate()
    if errors:
        raise ValueError("Invalid configuration:\n- " + "\n- ".join(errors))
    return cfg
