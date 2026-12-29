from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from auto_astrill.config import AppConfig
from auto_astrill.engine import AutoAstrillEngine
from auto_astrill.models import (
    ActionType,
    ErrorKind,
    LocalControlStatus,
    NodeSpec,
    ProbeRound,
    ProbeTargetResult,
    ProxyMode,
    RuntimeSnapshot,
    SwitchResult,
)
from auto_astrill.prober import classify_curl_result
from auto_astrill.proxy_detect import build_runtime_snapshot
from auto_astrill.scorer import FailoverController, build_node_ranking_entry


def _ok_round(ts: float, rtt_ms: float = 220.0, port: int = 3213, fp: str | None = "fp-A") -> ProbeRound:
    return ProbeRound(
        mode=ProxyMode.OPENWEB,
        proxy_port=port,
        path_ambiguous=False,
        local_control=LocalControlStatus.OK,
        targets=[
            ProbeTargetResult("google-204", "www.google.com", True, 204, 200, 204, total_ms=rtt_ms, timestamp=ts),
            ProbeTargetResult("cloudflare-204", "cp.cloudflare.com", True, 204, 200, 204, total_ms=rtt_ms, timestamp=ts),
        ],
        all_targets_ok=True,
        all_targets_timed_out=False,
        round_incomplete=False,
        exit_fingerprint=fp,
        timestamp=ts,
    )


def _dual_timeout_round(ts: float) -> ProbeRound:
    return ProbeRound(
        mode=ProxyMode.OPENWEB,
        proxy_port=3213,
        path_ambiguous=False,
        local_control=LocalControlStatus.OK,
        targets=[
            ProbeTargetResult(
                "google-204", "www.google.com", False, 204, 200, 0, 1.0, 0.0, 0.0, 4001.0, 28,
                ErrorKind.TLS_HANDSHAKE_TIMEOUT, "SSL connection timeout", "http://127.0.0.1:3213", ts,
            ),
            ProbeTargetResult(
                "cloudflare-204", "cp.cloudflare.com", False, 204, 200, 0, 1.0, 0.0, 0.0, 4002.0, 28,
                ErrorKind.TLS_HANDSHAKE_TIMEOUT, "SSL connection timeout", "http://127.0.0.1:3213", ts,
            ),
        ],
        all_targets_ok=False,
        all_targets_timed_out=True,
        timestamp=ts,
    )


class TestProxyDetectV2(unittest.TestCase):
    def test_port_conflict_marks_path_ambiguous(self) -> None:
        scutil = "HTTPEnable : 1\nHTTPPort : 3214\nHTTPProxy : 127.0.0.1\nHTTPSEnable : 1\nHTTPSPort : 3214\nHTTPSProxy : 127.0.0.1\n"
        pgrep = (
            "100 /Applications/Astrill.app/Contents/MacOS/astrill\n"
            "101 /Applications/Astrill.app/Contents/MacOS/asproxy exec /Applications/Astrill.app/Contents/MacOS/openweb -p 10000 --proxy-ip 127.0.0.1 --proxy-port 3213\n"
        )
        snap = build_runtime_snapshot(scutil, pgrep, now=100.0)
        self.assertEqual(snap.mode, ProxyMode.OPENWEB)
        self.assertTrue(snap.port_drift_detected)
        self.assertTrue(snap.path_ambiguous)

    def test_aligned_openweb_unambiguous(self) -> None:
        scutil = "HTTPEnable : 1\nHTTPPort : 3213\nHTTPProxy : 127.0.0.1\nHTTPSEnable : 1\nHTTPSPort : 3213\nHTTPSProxy : 127.0.0.1\n"
        pgrep = (
            "100 /Applications/Astrill.app/Contents/MacOS/astrill\n"
            "101 /Applications/Astrill.app/Contents/MacOS/asproxy exec /Applications/Astrill.app/Contents/MacOS/openweb -p 10000 --proxy-ip 127.0.0.1 --proxy-port 3213\n"
        )
        snap = build_runtime_snapshot(scutil, pgrep, now=100.0)
        self.assertEqual(snap.mode, ProxyMode.OPENWEB)
        self.assertFalse(snap.path_ambiguous)
        self.assertEqual(snap.effective_proxy_port, 3213)

    def test_multiple_openweb_ports_marks_ambiguous(self) -> None:
        pgrep = (
            "10 /Applications/Astrill.app/Contents/MacOS/openweb --proxy-port 3213\n"
            "11 /Applications/Astrill.app/Contents/MacOS/openweb --proxy-port 3214\n"
        )
        snap = build_runtime_snapshot("", pgrep, now=100.0)
        self.assertTrue(snap.path_ambiguous)
        self.assertIsNone(snap.effective_proxy_port)

    def test_wireguard_and_disconnected_modes(self) -> None:
        snap_tun = build_runtime_snapshot("", "401 /Applications/Astrill.app/Contents/MacOS/aswgvpnc start\n")
        self.assertEqual(snap_tun.mode, ProxyMode.TUN)
        snap_disc = build_runtime_snapshot("", "400 /Applications/Astrill.app/Contents/MacOS/astrill\n")
        self.assertEqual(snap_disc.mode, ProxyMode.DISCONNECTED)


class TestProberClassificationV2(unittest.TestCase):
    def test_curl_60_cert_error_takes_precedence_over_connect_200_zero(self) -> None:
        res = classify_curl_result(
            returncode=60,
            meta={"http_connect": "200", "http_code": "000", "time_connect": "0.001", "time_total": "0.2"},
            stderr="curl: (60) SSL certificate problem: unable to get local issuer certificate",
            via_proxy="http://127.0.0.1:3213",
            url="https://www.google.com/generate_204",
            timestamp=100.0,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.error_kind, ErrorKind.TLS_CERT_ERROR)

    def test_204_probe_rejects_200_captive_portal_html(self) -> None:
        res = classify_curl_result(
            returncode=0,
            meta={"http_connect": "200", "http_code": "200", "time_total": "0.08"},
            stderr="",
            via_proxy="http://127.0.0.1:3213",
            url="https://www.google.com/generate_204",
            timestamp=100.0,
            expected_code=204,
            response_body="<html>Login to Airport Wi-Fi</html>",
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.error_kind, ErrorKind.CAPTIVE_OR_REDIRECT)

    def test_direct_control_requires_expected_body_marker(self) -> None:
        res_bad = classify_curl_result(
            returncode=0,
            meta={"http_code": "200", "time_total": "0.05"},
            stderr="",
            via_proxy=None,
            url="http://captive.apple.com/hotspot-detect.html",
            timestamp=100.0,
            expected_code=200,
            expected_contains="<TITLE>Success</TITLE>",
            response_body="<html><body>Welcome to Hotel WiFi</body></html>",
        )
        self.assertFalse(res_bad.ok)
        self.assertEqual(res_bad.error_kind, ErrorKind.CAPTIVE_OR_REDIRECT)

        res_ok = classify_curl_result(
            returncode=0,
            meta={"http_code": "200", "time_total": "0.04"},
            stderr="",
            via_proxy=None,
            url="http://captive.apple.com/hotspot-detect.html",
            timestamp=100.0,
            expected_code=200,
            expected_contains="<TITLE>Success</TITLE>",
            response_body="<HTML><HEAD><TITLE>Success</TITLE></HEAD><BODY>Success</BODY></HTML>",
        )
        self.assertTrue(res_ok.ok)

    def test_distinguishes_tls_handshake_vs_ttfb_timeout(self) -> None:
        tls_hang = classify_curl_result(
            returncode=28,
            meta={"http_connect": "200", "http_code": "0", "time_appconnect": "0.0", "time_total": "4.0"},
            stderr="SSL connection timeout",
            via_proxy="http://127.0.0.1:3213",
            url="https://www.google.com/generate_204",
            timestamp=100.0,
        )
        self.assertEqual(tls_hang.error_kind, ErrorKind.TLS_HANDSHAKE_TIMEOUT)

        ttfb = classify_curl_result(
            returncode=28,
            meta={"http_connect": "200", "http_code": "0", "time_appconnect": "0.18", "time_total": "4.0"},
            stderr="Operation timed out",
            via_proxy="http://127.0.0.1:3213",
            url="https://www.google.com/generate_204",
            timestamp=100.0,
        )
        self.assertEqual(ttfb.error_kind, ErrorKind.TTFB_TIMEOUT)

    def test_http_403_429_never_rotate(self) -> None:
        res = classify_curl_result(
            returncode=0,
            meta={"http_connect": "200", "http_code": "429", "time_total": "0.1"},
            stderr="",
            via_proxy="http://127.0.0.1:3213",
            url="https://www.google.com/generate_204",
            timestamp=100.0,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.error_kind, ErrorKind.HTTP_RATE_OR_AUTH)


class TestFailoverControllerV2(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = AppConfig()
        self.cfg.nodes.candidates = [
            NodeSpec("Node A", "Japan", 95),
            NodeSpec("Node B", "Taiwan", 90),
            NodeSpec("Node C", "Singapore", 85),
        ]

    def test_single_site_cert_and_captive_never_switch(self) -> None:
        ctrl = FailoverController(self.cfg)
        ctrl.current_node = "Node A"

        # 1. Single target fail
        r_partial = ProbeRound(
            ProxyMode.OPENWEB, 3213, False, LocalControlStatus.OK,
            [
                ProbeTargetResult("google-204", "www.google.com", True, 204, 200, 204, total_ms=200, timestamp=100),
                ProbeTargetResult("cloudflare-204", "cp.cloudflare.com", False, 204, 200, 0, error_kind=ErrorKind.TIMEOUT, timestamp=100),
            ],
            all_targets_ok=False, all_targets_timed_out=False, timestamp=100,
        )
        self.assertEqual(ctrl.record_probe_round(r_partial, 10.0, dry_run=False).action, ActionType.ALERT_SITE_ONLY)

        # 2. Cert error
        r_cert = ProbeRound(
            ProxyMode.OPENWEB, 3213, False, LocalControlStatus.OK,
            [
                ProbeTargetResult("google-204", "www.google.com", False, 204, 200, 0, error_kind=ErrorKind.TLS_CERT_ERROR, timestamp=104),
                ProbeTargetResult("cloudflare-204", "cp.cloudflare.com", False, 204, 200, 0, error_kind=ErrorKind.TIMEOUT, timestamp=104),
            ],
            timestamp=104,
        )
        self.assertEqual(ctrl.record_probe_round(r_cert, 14.0, dry_run=False).action, ActionType.ALERT_CERT_OR_CAPTIVE)

        # 3. Local offline/captive
        r_off = _dual_timeout_round(108.0)
        r_off.local_control = LocalControlStatus.OFFLINE_OR_CAPTIVE
        self.assertEqual(ctrl.record_probe_round(r_off, 18.0, dry_run=False).action, ActionType.PAUSE_LOCAL_OFFLINE)
        self.assertFalse(ctrl.states["Node A"].is_blacklisted(108.0))

    def test_sticky_slow_only_alerts_never_switches(self) -> None:
        ctrl = FailoverController(self.cfg)
        ctrl.current_node = "Node A"
        for t in range(100, 300, 10):
            d = ctrl.record_probe_round(_ok_round(t, rtt_ms=3200.0), float(t), dry_run=False)
            self.assertEqual(d.action, ActionType.ALERT_SLOW)

    def test_dry_run_does_not_mutate_quarantine_or_incident(self) -> None:
        ctrl = FailoverController(self.cfg)
        ctrl.current_node = "Node A"
        ctrl.record_probe_round(_dual_timeout_round(100.0), 10.0, dry_run=True)
        ctrl.record_probe_round(_dual_timeout_round(102.0), 12.0, dry_run=True)
        d = ctrl.record_probe_round(_dual_timeout_round(104.0), 14.0, dry_run=True)
        self.assertEqual(d.action, ActionType.DRY_RUN_SWITCH)
        self.assertIsNone(ctrl.incident)
        self.assertFalse(ctrl.states["Node A"].is_blacklisted(104.0))
        self.assertEqual(ctrl.states["Node B"].blacklisted_until, 0.0)

    def test_v2_recovery_first_ranking_tiers_and_laplace(self) -> None:
        ctrl = FailoverController(self.cfg)
        now = 200_000.0
        # Node B: 3/4 recovery successes recently (median 4000ms) -> Tier 0
        for i in range(3):
            ctrl.record_confirmed_recovery_success("Node B", now - 600 * (i + 1), 10.0, 4000.0, f"inc-b-{i}")
        ctrl.record_confirmed_recovery_failure("Node B", now - 100, 10.0, "timeout", "inc-b-fail")

        # Node C: 1/1 recovery success 4 days ago (stale > 24h) -> Tier 1
        ctrl.record_confirmed_recovery_success("Node C", now - 4 * 86400, 10.0, 1200.0, "inc-c-0")

        # Node A: recent failure only -> Tier 2
        ctrl.record_confirmed_recovery_failure("Node A", now - 300, 10.0, "timeout", "inc-a-0")

        ranked = ctrl.rank_candidates(now=now, exclude=set(), allow_blacklisted=True)
        self.assertEqual([r["name"] for r in ranked[:1]], ["Node B"])
        # Confirm quarantined Node B (failure 100s ago) is excluded when allow_blacklisted=False
        ranked_active = ctrl.rank_candidates(now=now, exclude=set(), allow_blacklisted=False)
        self.assertNotIn("Node B", [r["name"] for r in ranked_active])
        eb = build_node_ranking_entry(ctrl.states["Node B"], now)
        self.assertEqual(eb["tier"], 0)
        self.assertEqual(eb["recovery_successes"], 3)
        self.assertEqual(eb["recovery_attempts"], 4)
        self.assertAlmostEqual(eb["smooth_recovery_rate"], 4 / 6, places=3)

    def test_incident_budget_persists_across_restart(self) -> None:
        cfg = AppConfig()
        cfg.nodes.candidates = [NodeSpec("A"), NodeSpec("B"), NodeSpec("C"), NodeSpec("D")]
        ctrl = FailoverController(cfg)
        ctrl.record_confirmed_recovery_failure("A", 100.0, 10.0, "timeout", "inc-1")
        ctrl.record_confirmed_recovery_failure("B", 110.0, 20.0, "timeout", "inc-1")
        ctrl.record_confirmed_recovery_failure("C", 120.0, 30.0, "timeout", "inc-1")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "state.json"
            ctrl.save_state(p)
            ctrl2 = FailoverController(cfg)
            ctrl2.load_state(p)
            self.assertIsNotNone(ctrl2.incident)
            assert ctrl2.incident is not None
            self.assertEqual(ctrl2.incident.attempts_used, 3)
            self.assertFalse(ctrl2.incident.can_attempt(35.0))
            # Next round sees exhausted persistent budget
            ctrl2.record_probe_round(_dual_timeout_round(101.0), 10.0, dry_run=False)
            ctrl2.record_probe_round(_dual_timeout_round(103.0), 12.0, dry_run=False)
            d3 = ctrl2.record_probe_round(_dual_timeout_round(105.0), 14.0, dry_run=False)
            self.assertEqual(d3.action, ActionType.BUDGET_EXHAUSTED)


class TestEngineV2SafetyInvariants(unittest.TestCase):
    def _make_cfg(self) -> AppConfig:
        cfg = AppConfig()
        cfg.failover.dry_run = False
        cfg.failover.consecutive_failures_to_switch = 1
        cfg.failover.post_switch_wait_sec = 0.0
        cfg.failover.post_switch_verify_timeout_sec = 1.0
        cfg.nodes.candidates = [
            NodeSpec("Node A", "Japan", 95),
            NodeSpec("Node B", "Taiwan", 90),
            NodeSpec("Node C", "Singapore", 85),
        ]
        return cfg

    def test_control_failure_does_not_quarantine_or_blame_candidate(self) -> None:
        cfg = self._make_cfg()
        ctrl = FailoverController(cfg)
        ctrl.current_node = "Node A"

        class DeniedSwitcher:
            def preview_target(self, target: str) -> dict:
                return {"ok": False, "error": "denied"}

            def switch_to(self, target_node: str, reason: str, from_node: str | None = None, dry_run: bool = True) -> SwitchResult:
                return SwitchResult(True, False, False, False, from_node, target_node, reason, detail="AX denied")

        clock = {"m": 100.0}
        engine = AutoAstrillEngine(
            cfg, ctrl, DeniedSwitcher(),  # type: ignore[arg-type]
            runtime_detector=lambda: RuntimeSnapshot(True, mode=ProxyMode.OPENWEB, effective_proxy_port=3213),
            round_prober=lambda *_a: _dual_timeout_round(100.0),
            enable_notifications=False, record_telemetry=False,
            sleep_fn=lambda s: clock.__setitem__("m", clock["m"] + s),
            monotonic_fn=lambda: clock["m"],
            wall_clock_fn=lambda: 100.0,
        )
        rep = engine.run_once(now=100.0)
        self.assertEqual(rep.decision.action, ActionType.SWITCH_CONTROL_ERROR)
        # Critical P0 invariant: Node B MUST NOT be blamed or blacklisted!
        self.assertEqual(ctrl.states["Node B"].blacklisted_until, 0.0)
        self.assertEqual(len(ctrl.states["Node B"].recovery_samples), 0)
        self.assertEqual(ctrl.current_node, "Node A")

    def test_self_heal_without_exit_change_stops_and_does_not_credit_target(self) -> None:
        cfg = self._make_cfg()
        ctrl = FailoverController(cfg)
        ctrl.current_node = "Node A"
        ctrl.last_exit_fingerprint = "fp-SAME"
        calls = {"verify": 0}

        class OkSwitcher:
            def preview_target(self, target: str) -> dict:
                return {"ok": True}

            def switch_to(self, target_node: str, reason: str, from_node: str | None = None, dry_run: bool = True) -> SwitchResult:
                return SwitchResult(True, True, False, False, from_node, target_node, reason)

        def prober_fn(_c, _rt, _fp, _to, _tr, _w):
            calls["verify"] += 1
            if calls["verify"] == 1:
                return _dual_timeout_round(100.0)
            # Network recovered, but exit fingerprint is IDENTICAL to before!
            return _ok_round(102.0, rtt_ms=180.0, fp="fp-SAME")

        clock = {"m": 100.0}
        engine = AutoAstrillEngine(
            cfg, ctrl, OkSwitcher(),  # type: ignore[arg-type]
            runtime_detector=lambda: RuntimeSnapshot(True, mode=ProxyMode.OPENWEB, effective_proxy_port=3213),
            round_prober=prober_fn,
            enable_notifications=False, record_telemetry=False,
            sleep_fn=lambda s: clock.__setitem__("m", clock["m"] + s),
            monotonic_fn=lambda: clock["m"],
            wall_clock_fn=lambda: 100.0,
        )
        rep = engine.run_once(now=100.0)
        self.assertEqual(rep.decision.action, ActionType.SWITCH_SELF_HEALED)
        self.assertEqual(len(rep.switch_results), 1)
        # Target Node B must NOT receive a fake recovery success sample on ambiguous self-heal!
        self.assertEqual(len(ctrl.states["Node B"].recovery_samples), 0)

    def test_confirmed_failure_quarantines_b_and_cascades_to_c(self) -> None:
        cfg = self._make_cfg()
        ctrl = FailoverController(cfg)
        ctrl.current_node = "Node A"
        ctrl.last_exit_fingerprint = "fp-OLD-A"
        switched: list[str] = []

        class FakeSwitcher:
            def preview_target(self, target: str) -> dict:
                return {"ok": True}

            def switch_to(self, target_node: str, reason: str, from_node: str | None = None, dry_run: bool = True) -> SwitchResult:
                switched.append(target_node)
                return SwitchResult(True, True, False, False, from_node, target_node, reason)

        def prober_fn(_c, _rt, _fp, _to, _tr, _w):
            if len(switched) == 0:
                return _dual_timeout_round(100.0)
            if len(switched) == 1:
                # Node B fails both targets on verify!
                failed = _dual_timeout_round(103.0)
                failed.exit_fingerprint = "fp-NEW-B"
                return failed
            # Node C passes dual verification with new exit IP!
            return _ok_round(100.0 + (clock["m"] - 100.0), rtt_ms=210.0, fp="fp-NEW-C")

        clock = {"m": 100.0}
        engine = AutoAstrillEngine(
            cfg, ctrl, FakeSwitcher(),  # type: ignore[arg-type]
            runtime_detector=lambda: RuntimeSnapshot(True, mode=ProxyMode.OPENWEB, effective_proxy_port=3213),
            round_prober=prober_fn,
            enable_notifications=False, record_telemetry=False,
            sleep_fn=lambda s: clock.__setitem__("m", clock["m"] + s),
            monotonic_fn=lambda: clock["m"],
            wall_clock_fn=lambda: 100.0 + clock["m"] - 100.0,
        )
        rep = engine.run_once(now=100.0)
        self.assertEqual(switched, ["Node B", "Node C"])
        self.assertEqual(rep.decision.action, ActionType.SWITCH_VERIFIED)
        self.assertEqual(ctrl.current_node, "Node C")
        # Node B quarantined 15 minutes (900s)
        self.assertTrue(ctrl.states["Node B"].is_blacklisted(200.0))
        self.assertEqual(len(ctrl.states["Node C"].recovery_samples), 1)
        self.assertTrue(ctrl.states["Node C"].recovery_samples[0].dual_verify_ok)
        # Cooldown active for 5 minutes
        self.assertEqual(ctrl.last_switch_at, rep.switch_results[-1].verify_round.timestamp)  # type: ignore[union-attr]

    def test_inconsistent_verify_stops_clicking(self) -> None:
        cfg = self._make_cfg()
        ctrl = FailoverController(cfg)
        ctrl.current_node = "Node A"
        switched: list[str] = []

        class FakeSwitcher:
            def preview_target(self, target: str) -> dict:
                return {"ok": True}

            def switch_to(self, target_node: str, reason: str, from_node: str | None = None, dry_run: bool = True) -> SwitchResult:
                switched.append(target_node)
                return SwitchResult(True, True, False, False, from_node, target_node, reason)

        def prober_fn(_c, _rt, _fp, _to, _tr, _w):
            if not switched:
                return _dual_timeout_round(100.0)
            return ProbeRound(
                ProxyMode.OPENWEB, 3213, False, LocalControlStatus.OK,
                [
                    ProbeTargetResult("google-204", "www.google.com", True, 204, 200, 204, total_ms=200, timestamp=103.0),
                    ProbeTargetResult("cloudflare-204", "cp.cloudflare.com", False, 204, 200, 0, error_kind=ErrorKind.TIMEOUT, timestamp=103.0),
                ],
                timestamp=103.0,
            )

        clock = {"m": 100.0}
        engine = AutoAstrillEngine(
            cfg, ctrl, FakeSwitcher(),  # type: ignore[arg-type]
            runtime_detector=lambda: RuntimeSnapshot(True, mode=ProxyMode.OPENWEB, effective_proxy_port=3213),
            round_prober=prober_fn,
            enable_notifications=False, record_telemetry=False,
            sleep_fn=lambda s: clock.__setitem__("m", clock["m"] + s),
            monotonic_fn=lambda: clock["m"],
            wall_clock_fn=lambda: 100.0,
        )
        rep = engine.run_once(now=100.0)
        self.assertEqual(rep.decision.action, ActionType.SWITCH_INCONSISTENT)
        self.assertEqual(switched, ["Node B"])


if __name__ == "__main__":
    unittest.main()
