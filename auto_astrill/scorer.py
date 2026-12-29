from __future__ import annotations

import json
import tempfile
import statistics
from pathlib import Path
from typing import Any

from .config import AppConfig
from .models import (
    ActionType,
    Decision,
    ErrorKind,
    IncidentState,
    LocalControlStatus,
    NodeHealthState,
    ProxyMode,
    ProbeRound,
    SwitchRecoverySample,
)

_NON_NODE_BLAME_KINDS = {
    ErrorKind.TLS_CERT_ERROR,
    ErrorKind.CAPTIVE_OR_REDIRECT,
    ErrorKind.HTTP_RATE_OR_AUTH,
    ErrorKind.PATH_AMBIGUOUS,
    ErrorKind.MODE_UNSUPPORTED,
}


def build_node_ranking_entry(
    state: NodeHealthState,
    now: float,
    retention_sec: float = 7 * 86400.0,
) -> dict[str, Any]:
    """Transparent V2 recovery-first metrics for one node (no opaque magic score)."""
    state.prune_recovery_samples(now, retention_sec)
    samples = state.recovery_samples
    # Deduplicate max 1 sample per incident_id (keep latest per incident)
    by_inc: dict[str, SwitchRecoverySample] = {}
    unkeyed: list[SwitchRecoverySample] = []
    for s in samples:
        if s.incident_id:
            by_inc[s.incident_id] = s
        else:
            unkeyed.append(s)
    dedup = list(by_inc.values()) + unkeyed

    valid_attempts = len(dedup)
    confirmed_successes = [s for s in dedup if s.dual_verify_ok and s.confirmed_node_changed]
    succ_count = len(confirmed_successes)
    succ_times = [s.recovery_ms for s in confirmed_successes if s.recovery_ms is not None]
    median_ms = round(float(statistics.median(succ_times)), 1) if succ_times else None

    has_recent_success = any(s.timestamp >= now - 86400.0 for s in confirmed_successes)
    has_any_recent_sample = any(s.timestamp >= now - 86400.0 for s in dedup)

    if has_recent_success:
        tier = 0  # Tier 0: confirmed success within 24h
    elif valid_attempts == 0 or not has_any_recent_sample:
        tier = 1  # Tier 1: untested or stale (>24h)
    else:
        tier = 2  # Tier 2: recent failures only

    smooth_rate = (succ_count + 1.0) / (valid_attempts + 2.0)
    quarantine_rem = max(0.0, state.blacklisted_until - now) if state.is_blacklisted(now) else 0.0

    return {
        "name": state.name,
        "tier": tier,
        "smooth_recovery_rate": round(smooth_rate, 4),
        "recovery_successes": succ_count,
        "recovery_attempts": valid_attempts,
        "median_recovery_ms": median_ms,
        "last_success_at": state.last_ok_at,
        "online_success_rate": round(state.success_rate(), 3),
        "ewma_rtt_ms": state.ewma_rtt_ms,
        "quarantined_remaining_sec": round(quarantine_rem, 1),
        "favorite_order": state.favorite_order,
    }


class FailoverController:
    """V2 state machine: dual-target circuit breaker, transparent recovery-first ranking,
    persistent cross-round/cross-restart incident budget, exponential quarantine, and strict dry-run.
    """

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.live_favorites: list[str] | None = None
        self.states: dict[str, NodeHealthState] = {}
        self.current_node: str | None = None
        self.last_switch_at: float = 0.0
        self.consecutive_round_failures: int = 0
        self.incident: IncidentState | None = None
        self.last_exit_fingerprint: str | None = None  # in-memory only

        for idx, node in enumerate(cfg.nodes.candidates):
            self.ensure_node_state(node.name, favorite_order=idx)

    def ensure_node_state(self, name: str, favorite_order: int | None = None) -> NodeHealthState:
        if name not in self.states:
            self.states[name] = NodeHealthState(
                name=name,
                favorite_order=9999 if favorite_order is None else favorite_order,
            )
        elif favorite_order is not None:
            self.states[name].favorite_order = favorite_order
        return self.states[name]

    def sync_favorites_order(self, names: list[str]) -> None:
        self.live_favorites = list(names)
        for idx, name in enumerate(names):
            self.ensure_node_state(name, favorite_order=idx)

    def rank_candidates(
        self,
        now: float,
        exclude: set[str] | None = None,
        allow_blacklisted: bool = False,
    ) -> list[dict[str, Any]]:
        excluded = exclude or set()
        # Gather configured candidates + known favorite states
        enabled_names: list[str] = []
        if self.cfg.nodes.candidates:
            for spec in self.cfg.nodes.candidates:
                if spec.enabled and spec.name not in excluded:
                    enabled_names.append(spec.name)
        else:
            for name in self.live_favorites if self.live_favorites is not None else self.states:
                if name != "__active__" and name not in excluded:
                    enabled_names.append(name)

        entries: list[dict[str, Any]] = []
        for name in enabled_names:
            st = self.ensure_node_state(name)
            if st.is_blacklisted(now) and not allow_blacklisted:
                continue
            entries.append(
                build_node_ranking_entry(
                    st,
                    now=now,
                    retention_sec=self.cfg.failover.recovery_sample_retention_sec,
                )
            )

        # V2 ranking:
        # 1. Tier ASC (0 = confirmed ok within 24h, 1 = untested/stale, 2 = recent failures only)
        # 2. Laplace-smoothed recovery rate DESC
        # 3. Median recovery ms ASC (present before None)
        # 4. Favorite order ASC
        def sort_key(e: dict[str, Any]) -> tuple[float, float, int, float, int]:
            med = e["median_recovery_ms"]
            return (
                e["tier"],
                -e["smooth_recovery_rate"],
                0 if med is not None else 1,
                float(med) if med is not None else 1e12,
                e["favorite_order"],
            )

        entries.sort(key=sort_key)
        return entries

    def _quarantine_duration(self, st: NodeHealthState) -> float:
        steps = self.cfg.failover.quarantine_steps_sec or [900.0, 1800.0, 3600.0]
        idx = min(max(0, st.consecutive_confirmed_switch_failures - 1), len(steps) - 1)
        return float(steps[idx])

    def _open_or_get_incident(self, now: float) -> IncidentState:
        if self.incident is None:
            self.incident = IncidentState(
                incident_id=f"inc-{int(now)}",
                started_at=now,
                attempts_used=0,
                max_attempts=self.cfg.failover.max_switch_attempts_per_incident,
                budget_sec=self.cfg.failover.recovery_budget_sec,
                tried_nodes=[],
            )
        return self.incident

    def record_probe_round(
        self,
        probe_round: ProbeRound,
        monotonic_now: float,
        wall_now: float | None = None,
        current_node: str | None = None,
        dry_run: bool | None = None,
    ) -> Decision:
        now = probe_round.timestamp if wall_now is None else wall_now
        eff_dry_run = self.cfg.failover.dry_run if dry_run is None else dry_run
        if current_node is not None:
            self.current_node = current_node

        if not probe_round.all_targets_timed_out or probe_round.round_incomplete or len(probe_round.targets) < 2:
            self.consecutive_round_failures = 0

        # 1. Mode & path gating — never guess or fall back to direct internet!
        if probe_round.mode != ProxyMode.OPENWEB:
            self.consecutive_round_failures = 0
            if probe_round.mode == ProxyMode.DISCONNECTED:
                return Decision(
                    action=ActionType.NOTIFY_ONLY,
                    reason="Astrill 已断开连接（当前不自动重连断开状态的客户端）",
                    current_node=self.current_node,
                    next_interval_sec=self.cfg.probe.interval_sec,
                )
            return Decision(
                action=ActionType.PAUSE_MODE_UNSUPPORTED,
                reason=f"当前运行模式为 {probe_round.mode.value}，V2 自动切换仅在 OpenWeb 明确路径下生效",
                current_node=self.current_node,
                next_interval_sec=self.cfg.probe.interval_sec,
            )

        if probe_round.path_ambiguous:
            self.consecutive_round_failures = 0
            return Decision(
                action=ActionType.PAUSE_PATH_AMBIGUOUS,
                reason="OpenWeb 代理端口存在歧义（进程端口与系统代理不一致或多端口），暂停自动切换",
                current_node=self.current_node,
                next_interval_sec=self.cfg.probe.interval_sec,
            )

        # 2. Local network control gating
        if probe_round.local_control != LocalControlStatus.OK:
            self.consecutive_round_failures = 0
            return Decision(
                action=ActionType.PAUSE_LOCAL_OFFLINE,
                reason=f"本地对照网络状态为 {probe_round.local_control.value}，暂停自动切换以防误切",
                current_node=self.current_node,
                next_interval_sec=self.cfg.probe.interval_sec,
            )

        # 3. Incomplete round cannot be counted as dual-target failure
        if probe_round.round_incomplete or len(probe_round.targets) < 2:
            return Decision(
                action=ActionType.NOOP,
                reason="本轮探测未完整完成双目标校验（unknown），不计入故障轮次",
                current_node=self.current_node,
                next_interval_sec=self.cfg.probe.recheck_interval_sec,
            )

        # Update optional in-memory exit IP fingerprint (detects external/user manual switch!)
        if probe_round.exit_fingerprint:
            self.last_exit_fingerprint = probe_round.exit_fingerprint

        node_key = self.current_node or "__active__"
        st = self.ensure_node_state(node_key)

        # 4. Any non-node-blameable error (cert error, captive portal, 401/403/429) -> NEVER switch!
        for t in probe_round.targets:
            if t.error_kind in _NON_NODE_BLAME_KINDS:
                return Decision(
                    action=ActionType.ALERT_CERT_OR_CAPTIVE,
                    reason=f"{t.alias} 返回 {t.error_kind.value}（{t.error_detail}），停止自动切换并提示",
                    current_node=self.current_node,
                    next_interval_sec=self.cfg.probe.interval_sec,
                )

        # 5. All targets healthy -> reset circuit breaker & close incident; sticky mode NEVER switches for slowness!
        if probe_round.all_targets_ok:
            self.consecutive_round_failures = 0
            if self.incident is not None and not eff_dry_run:
                self.last_switch_at = now
                self.incident = None
            st.total_probes += 1
            st.success_probes += 1
            st.recent_results.append(True)
            st.recent_results = st.recent_results[-30:]
            st.consecutive_failures = 0
            st.last_ok_at = now
            rtt = probe_round.primary_rtt_ms
            if rtt is not None:
                st.last_rtt_ms = rtt
                a = self.cfg.scoring.ewma_alpha
                st.ewma_rtt_ms = rtt if st.ewma_rtt_ms is None else round(a * rtt + (1.0 - a) * st.ewma_rtt_ms, 1)
            st.last_error_kind = ErrorKind.NONE.value

            # Optional watched business site alert (never switches VPN!)
            if probe_round.watched_site is not None and not probe_round.watched_site.ok:
                return Decision(
                    action=ActionType.ALERT_SITE_ONLY,
                    reason=(
                        f"基础代理正常，但关注站点 {probe_round.watched_site.alias} 异常"
                        f"（{probe_round.watched_site.error_kind.value}），不轮换节点"
                    ),
                    current_node=self.current_node,
                    next_interval_sec=self.cfg.probe.interval_sec,
                )

            if rtt is not None and rtt >= self.cfg.probe.slow_threshold_ms:
                return Decision(
                    action=ActionType.ALERT_SLOW,
                    reason=f"当前连接可用但偏慢（{rtt:.0f} ms >= {self.cfg.probe.slow_threshold_ms:.0f} ms），粘性模式仅提示不切节点",
                    current_node=self.current_node,
                    next_interval_sec=self.cfg.probe.interval_sec,
                )

            return Decision(
                action=ActionType.NOOP,
                reason=f"双目标正常（{rtt:.0f} ms）" if rtt is not None else "双目标正常",
                current_node=self.current_node,
                next_interval_sec=self.cfg.probe.interval_sec,
            )

        # 6. Partial failure (1 target ok, 1 target failed) -> single-site flake, do NOT rotate VPN!
        if any(t.ok for t in probe_round.targets):
            failed = [t for t in probe_round.targets if not t.ok]
            return Decision(
                action=ActionType.ALERT_SITE_ONLY,
                reason=(
                    f"单目标异常（{failed[0].alias}: {failed[0].error_kind.value}），"
                    "另一独立目标正常，暂不轮换节点"
                ),
                current_node=self.current_node,
                next_interval_sec=self.cfg.probe.recheck_interval_sec,
            )

        # Only proxy_refused / non-timeout errors that aren't full node outage -> refresh ports first
        if not probe_round.all_targets_timed_out:
            return Decision(
                action=ActionType.ALERT_SITE_ONLY,
                reason=(
                    "双目标返回非超时错误（"
                    + ", ".join(f"{t.alias}:{t.error_kind.value}" for t in probe_round.targets)
                    + "），暂不自动切节点"
                ),
                current_node=self.current_node,
                next_interval_sec=self.cfg.probe.recheck_interval_sec,
            )

        # 7. Both independent targets timed out while local control == OK -> count toward circuit breaker!
        self.consecutive_round_failures += 1
        st.total_probes += 1
        st.recent_results.append(False)
        st.recent_results = st.recent_results[-30:]
        st.consecutive_failures = self.consecutive_round_failures
        st.last_fail_at = now
        st.last_error_kind = probe_round.targets[0].error_kind.value

        if self.consecutive_round_failures < self.cfg.failover.consecutive_failures_to_switch:
            return Decision(
                action=ActionType.NOOP,
                reason=(
                    f"双目标超时（连续第 {self.consecutive_round_failures}/"
                    f"{self.cfg.failover.consecutive_failures_to_switch} 轮），等待快速复检确认"
                ),
                current_node=self.current_node,
                next_interval_sec=self.cfg.probe.recheck_interval_sec,
            )

        # Circuit tripped! Check cooldown (5 min after last confirmed recovery)
        if self.last_switch_at > 0:
            elapsed_since_switch = now - self.last_switch_at
            if elapsed_since_switch < self.cfg.failover.min_switch_cooldown_sec:
                remain = self.cfg.failover.min_switch_cooldown_sec - elapsed_since_switch
                return Decision(
                    action=ActionType.COOLDOWN,
                    reason=f"距离上次成功恢复不足冷却期（剩余 {remain:.0f}s），暂停自动切换",
                    current_node=self.current_node,
                    next_interval_sec=self.cfg.probe.interval_sec,
                )

        # Check persistent incident budget (across rounds & restarts!)
        if self.incident is not None and not self.incident.can_attempt(monotonic_now):
            return Decision(
                action=ActionType.BUDGET_EXHAUSTED,
                reason=(
                    f"当前故障事件 {self.incident.incident_id} 已达尝试/时间上限"
                    f"（{self.incident.attempts_used}/{self.incident.max_attempts} 次），停止自动点击"
                ),
                current_node=self.current_node,
                incident_id=self.incident.incident_id,
                next_interval_sec=self.cfg.probe.interval_sec,
            )

        if eff_dry_run:
            inc_preview = self.incident or IncidentState(
                incident_id=f"dry-{int(now)}",
                started_at=monotonic_now,
                max_attempts=self.cfg.failover.max_switch_attempts_per_incident,
                budget_sec=self.cfg.failover.recovery_budget_sec,
            )
            exclude = {self.current_node} if self.current_node else set()
            exclude.update(inc_preview.tried_nodes)
            ranked = self.rank_candidates(now=now, exclude=exclude, allow_blacklisted=False)
            if not ranked:
                return Decision(
                    action=ActionType.CANDIDATES_EXHAUSTED,
                    reason="连续双目标超时，但无未隔离的可用收藏候选节点",
                    current_node=self.current_node,
                    candidates_ranked=[],
                    next_interval_sec=self.cfg.probe.interval_sec,
                )
            # Dry-run MUST NEVER mutate quarantine, incident, or node recovery stats!
            return Decision(
                action=ActionType.DRY_RUN_SWITCH,
                reason=f"连续 {self.consecutive_round_failures} 轮双目标超时（Dry-Run 建议切换 -> {ranked[0]['name']}）",
                current_node=self.current_node,
                target_node=ranked[0]["name"],
                incident_id=inc_preview.incident_id,
                candidates_ranked=ranked[:5],
                next_interval_sec=self.cfg.probe.recheck_interval_sec,
            )

        # Live failover decision: open/resume incident with remaining budget
        inc = self._open_or_get_incident(monotonic_now)
        if not inc.can_attempt(monotonic_now):
            return Decision(
                action=ActionType.BUDGET_EXHAUSTED,
                reason=f"故障事件 {inc.incident_id} 预算已用尽，停止自动点击",
                current_node=self.current_node,
                incident_id=inc.incident_id,
                next_interval_sec=self.cfg.probe.interval_sec,
            )

        exclude = {self.current_node} if self.current_node else set()
        exclude.update(inc.tried_nodes)
        ranked = self.rank_candidates(now=now, exclude=exclude, allow_blacklisted=False)
        target = ranked[0]["name"] if ranked else None
        return Decision(
            action=ActionType.SWITCH,
            reason=(
                f"连续 {self.consecutive_round_failures} 轮双目标超时且本地对照正常，"
                f"切换收藏节点 -> {target}"
            ),
            current_node=self.current_node,
            target_node=target,
            incident_id=inc.incident_id,
            candidates_ranked=ranked[:5],
            next_interval_sec=self.cfg.probe.recheck_interval_sec,
        )

    # ---- V2 Outcome Recording (Strictly separates control failures from node failures!) ----

    def current_incident_remaining_attempts(self) -> int:
        if self.incident is None:
            return self.cfg.failover.max_switch_attempts_per_incident
        return max(0, self.incident.max_attempts - self.incident.attempts_used)

    def next_candidate_in_incident(
        self,
        now: float,
        failed_node: str,
        monotonic_now: float | None = None,
    ) -> str | None:
        m_now = now if monotonic_now is None else monotonic_now
        inc = self._open_or_get_incident(m_now)
        if not inc.can_attempt(m_now):
            return None
        exclude = set(inc.tried_nodes)
        exclude.add(failed_node)
        if self.current_node:
            exclude.add(self.current_node)
        ranked = self.rank_candidates(now=now, exclude=exclude, allow_blacklisted=False)
        return ranked[0]["name"] if ranked else None

    def record_control_failure(self, target: str, detail: str, user_aborted: bool = False) -> None:
        """Control failure (AX denied / menu missing / click failed / user paused) MUST NEVER blame or quarantine target!"""
        if self.incident is not None:
            self.incident.last_error = "user_aborted" if user_aborted else "control_error"

    def record_self_healed(self, target: str, now: float) -> None:
        """Network recovered without proof that node changed -> stop clicking, DO NOT credit target's recovery stats!"""
        self.consecutive_round_failures = 0
        self.incident = None
        self.last_switch_at = now
        self.current_node = None

    def record_confirmed_recovery_success(
        self,
        node_name: str,
        now: float,
        monotonic_now: float,
        recovery_ms: float,
        incident_id: str | None = None,
    ) -> None:
        st = self.ensure_node_state(node_name)
        inc_id = incident_id or (self.incident.incident_id if self.incident else f"manual-{int(now)}")
        st.prune_recovery_samples(now, self.cfg.failover.recovery_sample_retention_sec)
        st.recovery_samples.append(
            SwitchRecoverySample(
                timestamp=now,
                incident_id=inc_id,
                confirmed_node_changed=True,
                dual_verify_ok=True,
                recovery_ms=recovery_ms,
                error_kind=ErrorKind.NONE.value,
            )
        )
        st.consecutive_confirmed_switch_failures = 0
        st.blacklisted_until = 0.0
        st.last_ok_at = now
        st.last_switch_at = now
        st.last_error_kind = ErrorKind.NONE.value
        self.current_node = node_name
        self.last_switch_at = now
        self.consecutive_round_failures = 0
        self.incident = None

    def record_confirmed_recovery_failure(
        self,
        node_name: str,
        now: float,
        monotonic_now: float,
        error_kind: str,
        incident_id: str | None = None,
    ) -> None:
        """Only called when switch succeeded, target actually failed BOTH verify timeouts while local control OK."""
        st = self.ensure_node_state(node_name)
        inc = self._open_or_get_incident(monotonic_now)
        eff_inc_id = incident_id or inc.incident_id
        st.prune_recovery_samples(now, self.cfg.failover.recovery_sample_retention_sec)
        st.recovery_samples.append(
            SwitchRecoverySample(
                timestamp=now,
                incident_id=eff_inc_id,
                confirmed_node_changed=True,
                dual_verify_ok=False,
                recovery_ms=None,
                error_kind=error_kind,
            )
        )
        st.consecutive_confirmed_switch_failures += 1
        st.last_fail_at = now
        st.last_error_kind = error_kind
        st.blacklisted_until = now + self._quarantine_duration(st)

        if node_name not in inc.tried_nodes:
            inc.tried_nodes.append(node_name)
            inc.attempts_used += 1
        inc.last_error = error_kind
        # Actual current machine connection is now node_name (do not pretend we are still on old A!)
        self.current_node = node_name

    def save_state(self, path: str | Path) -> None:
        p = Path(path)
        p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = {
            "schema_version": 2,
            "current_node": self.current_node,
            "last_switch_at": self.last_switch_at,
            "consecutive_round_failures": self.consecutive_round_failures,
            "incident": self.incident.to_dict() if self.incident else None,
            "nodes": {k: v.to_dict() for k, v in self.states.items()},
        }
        with tempfile.NamedTemporaryFile(mode="w", dir=p.parent, encoding="utf-8", delete=False) as tmp:
            json.dump(payload, tmp, ensure_ascii=False)
            tmp.write("\n")
        Path(tmp.name).replace(p)

    def load_state(self, path: str | Path) -> None:
        p = Path(path)
        if not p.exists():
            return
        raw = json.loads(p.read_text(encoding="utf-8"))
        if raw.get("schema_version") != 2:
            return
        self.current_node = raw.get("current_node")
        self.last_switch_at = float(raw.get("last_switch_at", 0.0))
        self.consecutive_round_failures = int(raw.get("consecutive_round_failures", 0))
        inc_raw = raw.get("incident")
        self.incident = IncidentState.from_dict(inc_raw) if isinstance(inc_raw, dict) else None
        for name, data in raw.get("nodes", {}).items():
            self.states[name] = NodeHealthState.from_dict(data)
