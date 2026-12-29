from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from .config import AppConfig
from .models import (
    ActionType,
    Decision,
    ErrorKind,
    LocalControlStatus,
    ProxyMode,
    ProbeRound,
    ProbeTargetResult,
    RuntimeSnapshot,
    SwitchResult,
)
from .notifier import append_history, notify_macos
from .prober import run_probe_round
from .proxy_detect import detect_runtime
from .scorer import FailoverController
from .switcher import Switcher


RuntimeDetector = Callable[[], RuntimeSnapshot]
ProbeRoundFunc = Callable[[Any, RuntimeSnapshot, str | None, float | None, bool, bool], ProbeRound]
SleepFunc = Callable[[float], None]
MonotonicFunc = Callable[[], float]
CancelCheck = Callable[[], bool]


@contextmanager
def single_writer_lock(lock_path: str | Path) -> Iterator[None]:
    """Ensure only one actor (daemon / recover / scan / manual switch) clicks Astrill at a time."""
    p = Path(lock_path)
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with p.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _resolve_lock_path(cfg: AppConfig, record_telemetry: bool) -> Path:
    base, _, _, _ = cfg.storage.resolve_paths()
    if not record_telemetry and not cfg.storage.runtime_dir and not os.environ.get("AUTO_ASTRILL_HOME"):
        # Use session-unique temp lock when tests run with telemetry disabled so tests never contend with live service!
        return Path(tempfile.gettempdir()) / f"auto-astrill-test-{os.getpid()}.lock"
    return base / "service.lock"


@dataclass
class CycleReport:
    timestamp: float
    runtime: RuntimeSnapshot
    probe_round: ProbeRound | None
    decision: Decision
    switch_results: list[SwitchResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "runtime": self.runtime.to_dict(),
            "probe_round": self.probe_round.to_dict() if self.probe_round else None,
            "decision": self.decision.to_dict(),
            "switch_results": [s.to_dict() for s in self.switch_results],
        }


class AutoAstrillEngine:
    """V2 core orchestrator: dual-target probing, transparent recovery-first ranking,
    single-writer locking, persistent incident budget, user-intervention abort, and dual verification.
    """

    def __init__(
        self,
        cfg: AppConfig,
        controller: FailoverController | None = None,
        switcher: Switcher | None = None,
        runtime_detector: RuntimeDetector = detect_runtime,
        round_prober: ProbeRoundFunc = run_probe_round,
        dry_run_override: bool | None = None,
        enable_notifications: bool = True,
        record_telemetry: bool = True,
        sleep_fn: SleepFunc = time.sleep,
        monotonic_fn: MonotonicFunc = time.monotonic,
        wall_clock_fn: Callable[[], float] = time.time,
    ) -> None:
        self.cfg = cfg
        self._real_control = switcher is None
        self.controller = controller or FailoverController(cfg)
        if switcher is None:
            from .switcher import MacOSFavoriteSwitcher

            self.switcher: Switcher = MacOSFavoriteSwitcher(cfg)
        else:
            self.switcher = switcher
        self.runtime_detector = runtime_detector
        self.round_prober = round_prober
        self.dry_run_override = dry_run_override
        self.enable_notifications = enable_notifications
        self.record_telemetry = record_telemetry
        self.sleep_fn = sleep_fn
        self.monotonic_fn = monotonic_fn
        self.wall_clock_fn = wall_clock_fn

    @property
    def is_dry_run(self) -> bool:
        if self.dry_run_override is not None:
            return self.dry_run_override
        return self.cfg.failover.dry_run

    def _log_event(self, event_type: str, payload: dict[str, Any]) -> None:
        if not self.record_telemetry:
            return
        _, state_path, hist_path, _ = self.cfg.storage.resolve_paths()
        append_history(hist_path, {"timestamp": self.wall_clock_fn(), "event_type": event_type, **payload})
        if not self.is_dry_run:
            self.controller.save_state(state_path)

    def _run_round(
        self,
        timeout_override: float | None = None,
        check_trace: bool = False,
        check_watched_site: bool = False,
    ) -> tuple[RuntimeSnapshot, ProbeRound]:
        rt = self.runtime_detector()
        pr = self.round_prober(
            self.cfg.probe,
            rt,
            self.controller.last_exit_fingerprint,
            timeout_override,
            check_trace,
            check_watched_site,
        )
        return rt, pr

    def _verify_after_click(
        self,
        m_start: float,
        pre_exit_fp: str | None,
        cancel_check: CancelCheck | None = None,
    ) -> tuple[ProbeRound | None, bool]:
        """Wait for path stability (up to 12s), then execute 2 independent HTTPS verify requests (<= 8s)."""
        if self.cfg.failover.post_switch_wait_sec > 0:
            self.sleep_fn(self.cfg.failover.post_switch_wait_sec)
        if cancel_check and cancel_check():
            return None, True

        stabilize_deadline = m_start + self.cfg.failover.post_switch_verify_timeout_sec
        last_round: ProbeRound | None = None

        for _ in range(13):
            if cancel_check and cancel_check():
                return last_round, True
            rt, pr = self._run_round(
                timeout_override=min(4.0, self.cfg.probe.timeout_sec),
                check_trace=bool(pre_exit_fp is not None),
                check_watched_site=False,
            )
            last_round = pr

            # If both independent targets already passed -> confirm stability with 2nd independent round if needed
            if not pr.all_targets_timed_out or pr.round_incomplete:
                return pr, False

            if pr.local_control != LocalControlStatus.OK:
                return pr, False

            if self.monotonic_fn() >= stabilize_deadline:
                return last_round, False

            self.sleep_fn(min(1.0, max(0.0, stabilize_deadline - self.monotonic_fn())))

        return last_round, False

    def _execute_attempt_sequence(
        self,
        candidates: list[str],
        incident_id: str,
        budget_sec: float,
        reason: str,
        pre_exit_fp: str | None,
        explicit_user_trigger: bool = False,
        credit_stats: bool = True,
        cancel_check: CancelCheck | None = None,
    ) -> tuple[ActionType, list[SwitchResult], str]:
        """Try candidate favorites in order with strict monotonic recovery budget and dual verification."""
        m_window_start = self.monotonic_fn()
        results: list[SwitchResult] = []
        last_status = ActionType.SWITCH_CONTROL_ERROR
        last_msg = "未执行任何切换"

        for idx, target in enumerate(candidates):
            if cancel_check and cancel_check():
                self.controller.record_control_failure(target, "cancelled by user", user_aborted=True)
                return ActionType.SWITCH_USER_ABORTED, results, "用户已取消操作"

            elapsed = self.monotonic_fn() - m_window_start
            remaining = budget_sec - elapsed
            if remaining <= 0.0:
                return ActionType.BUDGET_EXHAUSTED, results, f"已达到恢复时间预算（{budget_sec:.0f}s），停止继续点击"

            # Pre-click user-intervention check: verify Astrill is still running in unambiguous OpenWeb!
            pre_rt = self.runtime_detector()
            if pre_rt.mode != ProxyMode.OPENWEB or pre_rt.path_ambiguous:
                self.controller.record_control_failure(target, "runtime changed before click", user_aborted=True)
                return (
                    ActionType.SWITCH_USER_ABORTED,
                    results,
                    f"点击前检测到 Astrill 状态变更（mode={pre_rt.mode.value}, ambiguous={pre_rt.path_ambiguous}），已退让中止",
                )

            # If we don't yet have an exit fingerprint on an automatic failover and targets aren't all dead,
            # sample pre-click exit IP briefly (diagnostic only) to avoid misattributing self-heals.
            eff_pre_fp = pre_exit_fp
            if eff_pre_fp is None and not explicit_user_trigger and idx == 0 and self.controller.consecutive_round_failures == 0:
                _, snap_r = self._run_round(timeout_override=min(2.5, self.cfg.probe.timeout_sec), check_trace=True)
                if snap_r.exit_fingerprint:
                    eff_pre_fp = snap_r.exit_fingerprint
                    self.controller.last_exit_fingerprint = eff_pre_fp

            if cancel_check and cancel_check():
                return ActionType.SWITCH_USER_ABORTED, results, "已取消"
            if self.monotonic_fn() - m_window_start >= budget_sec:
                return ActionType.BUDGET_EXHAUSTED, results, "已达到时间上限"
            inc = self.controller.incident
            if not explicit_user_trigger and inc is not None:
                if not inc.can_attempt(self.monotonic_fn()) or target in inc.tried_nodes:
                    return ActionType.BUDGET_EXHAUSTED, results, "当前故障预算已耗尽"
                inc.attempts_used += 1
                inc.tried_nodes.append(target)
                if self.record_telemetry:
                    self.controller.save_state(self.cfg.storage.resolve_paths()[1])
            pre_exit_fp = eff_pre_fp
            from_node = self.controller.current_node
            m_click = self.monotonic_fn()
            sw = self.switcher.switch_to(
                target_node=target,
                reason=reason,
                from_node=from_node,
                dry_run=False,
            )
            results.append(sw)
            wall_now = self.wall_clock_fn()

            if not sw.control_succeeded:
                # Control failures NEVER blame or quarantine candidate nodes!
                self.controller.record_control_failure(target, sw.detail, user_aborted=False)
                self._log_event(
                    "switch_control_error",
                    {"target": target, "incident_id": incident_id, "detail": sw.detail},
                )
                if self.enable_notifications:
                    notify_macos("AutoAstrill 切换受阻", f"无法切换至 {target}", sw.detail[:140])
                return ActionType.SWITCH_CONTROL_ERROR, results, f"控制失败（未扣节点分）：{sw.detail}"

            sw.user_aborted = bool(cancel_check and cancel_check())
            verify_round, aborted = self._verify_after_click(
                m_start=m_click,
                pre_exit_fp=pre_exit_fp,
                cancel_check=cancel_check,
            )
            sw.verify_round = verify_round
            recovery_ms = round((self.monotonic_fn() - m_click) * 1000.0, 1)
            sw.recovery_ms = recovery_ms

            if aborted or sw.user_aborted or (cancel_check and cancel_check()):
                sw.user_aborted = True
                self.controller.record_control_failure(target, "cancelled during verify", user_aborted=True)
                return ActionType.SWITCH_USER_ABORTED, results, "操作已被用户取消"

            if verify_round is None:
                self.controller.record_control_failure(target, "no verify round")
                return ActionType.SWITCH_CONTROL_ERROR, results, "切后复验未能完成"

            # Check exit IP fingerprint delta strictly in memory (diagnostic evidence, not sole identity)
            exit_changed: bool | None = None
            if pre_exit_fp and verify_round.exit_fingerprint:
                exit_changed = verify_round.exit_fingerprint != pre_exit_fp
            sw.exit_ip_changed = exit_changed
            if verify_round.exit_fingerprint:
                self.controller.last_exit_fingerprint = verify_round.exit_fingerprint

            wall_verify = self.wall_clock_fn()
            m_verify = self.monotonic_fn()

            # Outcome 1: Dual independent HTTPS verification PASSED!
            if verify_round.round_incomplete or len(verify_round.targets) < 2 or verify_round.proxy_port != pre_rt.effective_proxy_port:
                return ActionType.SWITCH_INCONSISTENT, results, "复验不完整或端口变化，停止切换"
            if verify_round.all_targets_ok and verify_round.local_control == LocalControlStatus.OK:
                sw.dual_verify_ok = True
                rtt = verify_round.primary_rtt_ms or 0.0
                node_identity_confirmed = exit_changed is True
                if credit_stats and node_identity_confirmed:
                    self.controller.record_confirmed_recovery_success(
                        node_name=target,
                        now=wall_verify,
                        monotonic_now=m_verify,
                        recovery_ms=recovery_ms,
                        incident_id=incident_id,
                    )
                    note = f"双目标复验通过（{rtt:.0f}ms，出口{'已变化' if exit_changed else '与切换前一致'}）"
                else:
                    self.controller.record_self_healed(target, now=wall_verify)
                    if node_identity_confirmed:
                        self.controller.current_node = target
                    note = f"网络已恢复（{rtt:.0f}ms），未向 {target} 记切入成功分"
                sw.detail = note
                self._log_event(
                    "switch_recovered",
                    {
                        "target": target,
                        "incident_id": incident_id,
                        "recovery_ms": recovery_ms,
                        "exit_changed": exit_changed,
                        "credited": bool(credit_stats and node_identity_confirmed),
                        "round": verify_round.to_dict(),
                    },
                )
                if self.enable_notifications:
                    notify_macos(
                        "AutoAstrill 网络已恢复",
                        f"当前：{target}",
                        note,
                    )
                return (
                    ActionType.SWITCH_VERIFIED if node_identity_confirmed else ActionType.SWITCH_SELF_HEALED,
                    results,
                    note,
                )

            # Outcome 2: Local Wi-Fi / router dropped during verification -> pause, DO NOT blame node!
            if verify_round.local_control != LocalControlStatus.OK:
                self.controller.record_control_failure(target, "local network offline during verify")
                return (
                    ActionType.PAUSE_LOCAL_OFFLINE,
                    results,
                    "切后复验期间本地网络中断，暂停操作且不扣节点分",
                )

            # Outcome 3: Non-node-blameable error (cert/captive/401/403/429) -> stop immediately!
            for t in verify_round.targets:
                if t.error_kind in (
                    ErrorKind.TLS_CERT_ERROR,
                    ErrorKind.CAPTIVE_OR_REDIRECT,
                    ErrorKind.HTTP_RATE_OR_AUTH,
                ):
                    self.controller.record_control_failure(target, t.error_detail)
                    return (
                        ActionType.ALERT_CERT_OR_CAPTIVE,
                        results,
                        f"切换至 {target} 后出现 {t.error_kind.value}（{t.error_detail}），停止自动轮换",
                    )

            # Outcome 4: Inconsistent verification (1 target ok, 1 target failed) -> stop clicking, report partial!
            if any(t.ok for t in verify_round.targets):
                sw.inconsistent_verify = True
                self._log_event(
                    "switch_inconsistent",
                    {"target": target, "incident_id": incident_id, "round": verify_round.to_dict()},
                )
                return (
                    ActionType.SWITCH_INCONSISTENT,
                    results,
                    f"切换至 {target} 后复验结果不一致（单目标通、单目标失败），停止继续点击",
                )

            # Outcome 5: BOTH independent targets timed out while local control == OK -> quarantine & cascade!
            if not verify_round.all_targets_timed_out:
                return ActionType.SWITCH_INCONSISTENT, results, "非双目标超时，停止切换"
            pre_exit_fp = verify_round.exit_fingerprint
            sw.both_verify_timed_out = True
            if not exit_changed or not credit_stats:
                self.controller.current_node = None
                last_msg = sw.detail = "双目标超时，未确认切入或未启用计分，不隔离"
                continue
            err_kind = verify_round.targets[0].error_kind.value if verify_round.targets else "verify_timeout"
            if credit_stats:
                self.controller.record_confirmed_recovery_failure(
                    node_name=target,
                    now=wall_verify,
                    monotonic_now=m_verify,
                    error_kind=err_kind,
                    incident_id=incident_id,
                )
            self._log_event(
                "switch_node_failed_verify",
                {"target": target, "incident_id": incident_id, "error_kind": err_kind, "round": verify_round.to_dict()},
            )
            last_status = ActionType.SWITCH_CONTROL_ERROR
            last_msg = f"节点 {target} 双目标复验均超时（{err_kind}），已短期隔离"
            reason = f"上一候选 {target} 双目标复验超时，顺延下一候选"

        return ActionType.CANDIDATES_EXHAUSTED, results, last_msg

    def run_once(
        self,
        now: float | None = None,
        in_incident_attempts: int = 0,
        cancel_check: CancelCheck | None = None,
    ) -> CycleReport:
        ts = self.wall_clock_fn() if now is None else now
        m_now = self.monotonic_fn()
        rt, pr = self._run_round(check_watched_site=True)

        if self._real_control and not self.cfg.nodes.candidates and pr.all_targets_timed_out:
            live = self.switcher.list_live_favorites()
            self.controller.sync_favorites_order(live.get("favorites", []))
        decision = self.controller.record_probe_round(
            pr,
            monotonic_now=m_now,
            wall_now=ts,
            current_node=self.controller.current_node,
            dry_run=self.is_dry_run,
        )
        switch_results: list[SwitchResult] = []

        if decision.action == ActionType.DRY_RUN_SWITCH:
            # V2 fix: dry-run ALSO previews exact favorite selector and notifies once!
            if decision.target_node:
                prev = self.switcher.preview_target(decision.target_node)
                if not prev.get("ok"):
                    decision.reason += f"（警告：预检收藏路径失败：{prev.get('detail') or prev.get('error')}）"
                if self.enable_notifications:
                    notify_macos(
                        "AutoAstrill (Dry-Run)",
                        f"建议切换：{decision.target_node}",
                        decision.reason,
                    )
        elif decision.action == ActionType.SWITCH and decision.target_node:
            lock_path = _resolve_lock_path(self.cfg, self.record_telemetry or self._real_control)
            with single_writer_lock(lock_path):
                inc = self.controller.incident
                rem_attempts = max(0, self.controller.current_incident_remaining_attempts() - in_incident_attempts)
                budget = inc.budget_remaining(self.monotonic_fn()) if inc else self.cfg.failover.recovery_budget_sec
                inc_id = decision.incident_id or (inc.incident_id if inc else f"inc-{int(ts)}")

                # Build candidate sequence up to remaining attempt budget
                queue: list[str] = [decision.target_node]
                seen = {self.controller.current_node, decision.target_node}
                if inc:
                    seen.update(inc.tried_nodes)
                for entry in self.controller.rank_candidates(now=ts, exclude=seen):
                    if len(queue) >= rem_attempts:
                        break
                    queue.append(entry["name"])
                    seen.add(entry["name"])

                action, switch_results, detail = self._execute_attempt_sequence(
                    candidates=queue[:rem_attempts],
                    incident_id=inc_id,
                    budget_sec=budget,
                    reason=decision.reason,
                    pre_exit_fp=self.controller.last_exit_fingerprint,
                    explicit_user_trigger=False,
                    credit_stats=True,
                    cancel_check=cancel_check,
                )
                decision.action = action
                decision.reason = detail
                if switch_results:
                    decision.target_node = switch_results[-1].to_node

        report = CycleReport(
            timestamp=ts,
            runtime=rt,
            probe_round=pr,
            decision=decision,
            switch_results=switch_results,
        )
        self._log_event("probe_cycle", report.to_dict())
        return report

    def recover_now(
        self,
        max_attempts: int = 5,
        budget_sec: float = 60.0,
        dry_run: bool = False,
        cancel_check: CancelCheck | None = None,
    ) -> dict[str, Any]:
        """One-Click Recovery: Step 1 re-probe current node first; if already healthy -> keep it!"""
        ts = self.wall_clock_fn()
        rt, pr = self._run_round(check_trace=True, check_watched_site=False)

        if rt.mode != ProxyMode.OPENWEB or rt.path_ambiguous:
            return {
                "ok": False,
                "action": ActionType.PAUSE_PATH_AMBIGUOUS.value,
                "message": f"当前运行路径不可自动切换（mode={rt.mode.value}, ambiguous={rt.path_ambiguous}）",
                "probe_round": pr.to_dict(),
                "attempts": [],
            }

        if pr.local_control != LocalControlStatus.OK:
            return {
                "ok": False,
                "action": ActionType.PAUSE_LOCAL_OFFLINE.value,
                "message": f"本地网络异常或存在认证门户（{pr.local_control.value}），请先检查 Wi-Fi / 路由器",
                "probe_round": pr.to_dict(),
                "attempts": [],
            }

        if pr.all_targets_ok:
            return {
                "ok": True,
                "action": "already_healthy",
                "message": f"当前连接已恢复正常（{pr.primary_rtt_ms:.0f} ms），无需切换",
                "probe_round": pr.to_dict(),
                "attempts": [],
            }

        if not pr.all_targets_timed_out or pr.round_incomplete or len(pr.targets) < 2:
            return {"ok": False, "action": ActionType.ALERT_SITE_ONLY.value, "message": "未发生双目标超时，未切换", "attempts": []}
        if hasattr(self.switcher, "list_live_favorites"):
            live = self.switcher.list_live_favorites()
            self.controller.sync_favorites_order(live.get("favorites", []))
        ranked = self.controller.rank_candidates(
            now=ts,
            exclude={self.controller.current_node} if self.controller.current_node else set(),
        )
        queue = [e["name"] for e in ranked[:max_attempts]]
        if not queue:
            return {
                "ok": False,
                "action": ActionType.CANDIDATES_EXHAUSTED.value,
                "message": "没有可用的收藏候选节点",
                "probe_round": pr.to_dict(),
                "attempts": [],
            }

        if dry_run:
            previews = [self.switcher.preview_target(name) for name in queue]
            return {
                "ok": all(p.get("ok") for p in previews),
                "action": ActionType.DRY_RUN_SWITCH.value,
                "message": f"Dry-Run 预演将依次尝试：{', '.join(queue)}",
                "probe_round": pr.to_dict(),
                "previews": previews,
                "attempts": [],
            }

        lock_path = _resolve_lock_path(self.cfg, self.record_telemetry or self._real_control)
        with single_writer_lock(lock_path):
            action, results, msg = self._execute_attempt_sequence(
                candidates=queue,
                incident_id=f"recover-{int(ts)}",
                budget_sec=budget_sec,
                reason="用户触发一键恢复",
                pre_exit_fp=pr.exit_fingerprint,
                explicit_user_trigger=True,
                credit_stats=True,
                cancel_check=cancel_check,
            )
            self._log_event(
                "manual_recover",
                {
                    "action": action.value,
                    "message": msg,
                    "attempts": [r.to_dict() for r in results],
                },
            )
            return {
                "ok": action in (ActionType.SWITCH_VERIFIED, ActionType.SWITCH_SELF_HEALED),
                "action": action.value,
                "message": msg,
                "probe_round": pr.to_dict(),
                "attempts": [r.to_dict() for r in results],
            }

    def switch_single(self, target_node: str, dry_run: bool = False) -> dict[str, Any]:
        """Explicitly switch to one exact favorite node and run dual HTTPS verification."""
        prev = self.switcher.preview_target(target_node)
        if not prev.get("ok"):
            return {
                "ok": False,
                "action": ActionType.SWITCH_CONTROL_ERROR.value,
                "message": f"预检失败（未点击）：{prev.get('detail') or prev.get('error')}",
                "preview": prev,
            }
        if dry_run:
            return {
                "ok": True,
                "action": ActionType.DRY_RUN_SWITCH.value,
                "message": f"Dry-Run 预检通过：{prev.get('path')}",
                "preview": prev,
            }

        lock_path = _resolve_lock_path(self.cfg, self.record_telemetry or self._real_control)
        with single_writer_lock(lock_path):
            rt0, pr0 = self._run_round(check_trace=True)
            action, results, msg = self._execute_attempt_sequence(
                candidates=[target_node],
                incident_id=f"manual-{int(self.wall_clock_fn())}",
                budget_sec=25.0,
                reason="用户指定收藏节点切换",
                pre_exit_fp=pr0.exit_fingerprint,
                explicit_user_trigger=True,
                credit_stats=True,
            )
            return {
                "ok": action in (ActionType.SWITCH_VERIFIED, ActionType.SWITCH_SELF_HEALED),
                "action": action.value,
                "message": msg,
                "attempts": [r.to_dict() for r in results],
            }

    def scan_favorites(
        self,
        limit: int = 8,
        return_to: str | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> dict[str, Any]:
        """User-initiated idle benchmark across top N favorites (never runs unattended)."""
        if not hasattr(self.switcher, "list_live_favorites"):
            return {"ok": False, "message": "当前 switcher 不支持读取收藏列表", "tested": []}

        live = self.switcher.list_live_favorites()
        if not live.get("ok"):
            return {"ok": False, "message": live.get("error", "读取收藏失败"), "tested": []}

        favs: list[str] = live["favorites"]
        self.controller.sync_favorites_order(favs)
        ranked = self.controller.rank_candidates(now=self.wall_clock_fn())
        targets = [e["name"] for e in ranked[: max(1, limit)]]

        if return_to and return_to not in favs:
            return {"ok": False, "message": f"回切目标 '{return_to}' 不在收藏夹中，已中止测速", "tested": []}

        lock_path = _resolve_lock_path(self.cfg, self.record_telemetry or self._real_control)
        tested: list[dict[str, Any]] = []
        inc_id = f"scan-{int(self.wall_clock_fn())}"

        with single_writer_lock(lock_path):
            _, initial = self._run_round(check_trace=True)
            fp = initial.exit_fingerprint
            for name in targets:
                if cancel_check and cancel_check():
                    break
                res = self._execute_attempt_sequence(
                    candidates=[name],
                    incident_id=inc_id,
                    budget_sec=15.0,
                    reason="用户闲时整理收藏节点",
                    pre_exit_fp=fp,
                    explicit_user_trigger=True,
                    credit_stats=True,
                    cancel_check=cancel_check,
                )
                action, sw_list, msg = res
                if action not in (ActionType.SWITCH_VERIFIED, ActionType.SWITCH_SELF_HEALED, ActionType.CANDIDATES_EXHAUSTED):
                    return {"ok": False, "message": msg, "tested": tested}
                fp = sw_list[-1].verify_round.exit_fingerprint if sw_list and sw_list[-1].verify_round else None
                rtt = (
                    sw_list[-1].verify_round.primary_rtt_ms
                    if sw_list and sw_list[-1].verify_round and sw_list[-1].verify_round.all_targets_ok
                    else None
                )
                tested.append(
                    {
                        "name": name,
                        "ok": action in (ActionType.SWITCH_VERIFIED, ActionType.SWITCH_SELF_HEALED),
                        "rtt_ms": rtt,
                        "recovery_ms": sw_list[-1].recovery_ms if sw_list else None,
                        "detail": msg,
                    }
                )

            if cancel_check and cancel_check():
                return {"ok": False, "message": "已取消", "tested": tested}
            returned_ok = True
            if return_to and not (cancel_check and cancel_check()):
                ret_action, _, ret_msg = self._execute_attempt_sequence(
                    candidates=[return_to],
                    incident_id=inc_id,
                    budget_sec=15.0,
                    reason="闲时测速结束后按用户设置回切原节点",
                    pre_exit_fp=fp,
                    explicit_user_trigger=True,
                    credit_stats=False,
                    cancel_check=cancel_check,
                )
                returned_ok = ret_action == ActionType.SWITCH_VERIFIED

        return {
            "ok": any(t["ok"] for t in tested) and returned_ok,
            "tested": tested,
            "returned_to": return_to,
            "returned_ok": returned_ok,
        }
