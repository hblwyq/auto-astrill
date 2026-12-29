import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import plistlib
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from auto_astrill import __version__
from auto_astrill.cli import main
from auto_astrill.config import load_config
from auto_astrill.models import LocalControlStatus, RuntimeSnapshot
from auto_astrill.notifier import append_history, read_history

ROOT = Path(__file__).resolve().parents[1]


class ReleaseTests(unittest.TestCase):
    def test_versions_and_license(self):
        project = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']
        app = plistlib.loads((ROOT / 'app/AutoAstrill/Info.plist').read_bytes())
        self.assertEqual(project['version'], __version__)
        self.assertEqual(app['CFBundleShortVersionString'], __version__)
        self.assertIn('SPDX-License-Identifier: ' + project['license'], (ROOT / 'LICENSE').read_text())

    def test_history_only_writes_structured_diagnostics(self):
        with tempfile.TemporaryDirectory() as work:
            history = Path(work) / 'log.jsonl'
            append_history(history, {'event_type': 'probe_cycle', 'message': 'private',
                                     'runtime': {'notes': ['private'], 'system_proxy_host': 'private'},
                                     'probe_round': {'exit_fingerprint': 'private', 'targets': [
                                         {'http_code': 204, 'url_host': 'private', 'error_detail': 'private'}]},
                                     'decision': {'target_node': 'private', 'reason': 'private'}})
            self.assertNotIn('private', history.read_text())
            self.assertEqual(read_history(history)[0]['probe_round']['targets'], [{'http_code': 204}])
            self.assertEqual(history.stat().st_mode & 0o777, 0o600)

    def test_diagnostics_are_allowlisted(self):
        output = io.StringIO()
        with patch('auto_astrill.cli.detect_runtime', return_value=RuntimeSnapshot(False, notes=['private'])), \
             patch('auto_astrill.cli.is_service_running', return_value=False), \
             patch('auto_astrill.cli.MacOSFavoriteSwitcher'), \
             patch('auto_astrill.cli.check_local_control', return_value=(LocalControlStatus.UNKNOWN, 'private')), \
             redirect_stdout(output):
            self.assertEqual(main(['doctor', '--redacted']), 0)
        self.assertNotIn('private', output.getvalue())
        self.assertEqual(set(json.loads(output.getvalue())), {
            'version', 'macos_major', 'service_running', 'service_ax_trusted', 'app_built',
            'astrill_installed', 'mode', 'path_ambiguous', 'local_control'})

    def test_disallow_overlapping_native_and_python_state(self):
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, AUTO_ASTRILL_HOME=work):
            cfg = Path(work) / 'custom.toml'
            cfg.write_text(f'[storage]\nstate_file = "{work}/state.json"\n')
            with self.assertRaises(ValueError):
                load_config(cfg)

    def test_config_cannot_enable_switching_by_coercion(self):
        with tempfile.TemporaryDirectory() as work:
            cfg = Path(work) / 'custom.toml'
            cfg.write_text('[failover]\ndry_run = 0\n')
            with self.assertRaises(ValueError):
                load_config(cfg)
