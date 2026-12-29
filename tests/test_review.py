import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from auto_astrill.config import AppConfig, load_config
from auto_astrill.engine import AutoAstrillEngine
from auto_astrill.models import LocalControlStatus, ProxyMode, RuntimeSnapshot
from auto_astrill.prober import run_probe_round
from auto_astrill.proxy_detect import build_runtime_snapshot
from auto_astrill.scorer import FailoverController
from test_auto_astrill import _dual_timeout_round, _ok_round


class ReviewRegressionTests(unittest.TestCase):
    def setUp(self):
        self.cfg = AppConfig()
        self.rt = RuntimeSnapshot(True, mode=ProxyMode.OPENWEB, effective_proxy_host='127.0.0.1', effective_proxy_port=3213)

    def test_two_timeouts_then_partial_breaks_streak(self):
        ctrl = FailoverController(self.cfg)
        partial = _dual_timeout_round(3)
        partial.targets[0] = _ok_round(3).targets[0]
        partial.all_targets_timed_out = False
        for r in [_dual_timeout_round(1), _dual_timeout_round(2), partial, _dual_timeout_round(4)]:
            ctrl.record_probe_round(r, r.timestamp)
        self.assertEqual(ctrl.consecutive_round_failures, 1)

    def test_partial_recovery_does_not_click(self):
        partial = _dual_timeout_round(1)
        partial.targets[0] = _ok_round(1).targets[0]
        partial.all_targets_timed_out = False
        switcher = Mock()
        engine = AutoAstrillEngine(self.cfg, switcher=switcher, runtime_detector=lambda: self.rt,
                                   round_prober=lambda *_: partial, record_telemetry=False)
        self.assertFalse(engine.recover_now()['ok'])
        switcher.switch_to.assert_not_called()

    def test_proxy_conflict_cannot_hide_behind_https(self):
        system = 'HTTPEnable : 1\nHTTPPort : 3214\nHTTPProxy : 127.0.0.1\nHTTPSEnable : 1\nHTTPSPort : 3213\nHTTPSProxy : 127.0.0.1'
        proc = '1 /Applications/Astrill.app/Contents/MacOS/openweb --proxy-port 3213'
        self.assertTrue(build_runtime_snapshot(system, proc).path_ambiguous)
        self.assertTrue(build_runtime_snapshot('', proc).path_ambiguous)

    def test_example_and_independent_targets(self):
        cfg = load_config(Path(__file__).resolve().parents[1] / 'config.example.toml')
        self.assertEqual(cfg.failover.max_switch_attempts_per_incident, 3)
        self.assertEqual(cfg.probe.interval_sec, 20)
        cfg.probe.targets = [cfg.probe.targets[0]] * 2
        self.assertTrue(cfg.validate())

    @patch('auto_astrill.prober.check_local_control', return_value=(LocalControlStatus.OK, 'ok'))
    @patch('auto_astrill.prober.probe_single_url')
    def test_watched_site_and_missing_fingerprint(self, fetch, _):
        self.cfg.probe.watched_site_url = 'https://example.org/'
        fetch.return_value = (_ok_round(1).targets[0], '')
        result = run_probe_round(self.cfg.probe, self.rt, 'stale', check_watched_site=True)
        self.assertIsNone(result.exit_fingerprint)
        self.assertTrue(result.watched_site.ok)
        self.assertEqual(fetch.call_args.args[0], self.cfg.probe.watched_site_url)

    def test_dry_run_does_not_overwrite_live_state(self):
        with tempfile.TemporaryDirectory() as work:
            self.cfg.storage.runtime_dir = work
            state = self.cfg.storage.resolve_paths()[1]
            state.write_text('preserve')
            engine = AutoAstrillEngine(self.cfg, runtime_detector=lambda: self.rt, round_prober=lambda *_: _ok_round(1))
            engine.run_once()
            self.assertEqual(state.read_text(), 'preserve')

    def test_removed_and_synthetic_nodes_are_not_candidates(self):
        ctrl = FailoverController(self.cfg)
        ctrl.ensure_node_state('__active__')
        ctrl.sync_favorites_order(['A', 'B'])
        ctrl.sync_favorites_order(['B'])
        self.assertEqual([row['name'] for row in ctrl.rank_candidates(now=123)], ['B'])
