"""Run against the built app with isolated state. Never enable automation or press a favorite."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from auto_astrill.ipc_client import call_service, is_service_running


def main():
    with tempfile.TemporaryDirectory(dir='/tmp', prefix='astrill-test-') as work:
        env = dict(os.environ, AUTO_ASTRILL_HOME=work)
        app = [ROOT / 'dist/AutoAstrill.app/Contents/MacOS/AutoAstrill', '--headless']
        sock = Path(work) / 'control.sock'

        def request(action, **params):
            return call_service(action, params, socket_path=sock, timeout_sec=20)

        def cli(*args):
            result = subprocess.run([ROOT / 'bin/auto-astrill', *args, '--json'], env=env,
                                    capture_output=True, text=True, timeout=30)
            assert result.returncode in (0, 1), f'rc={result.returncode} stderr={result.stderr}'
            assert result.stdout.strip(), f'empty stdout for {args}: rc={result.returncode} stderr={result.stderr}'
            return json.loads(result.stdout)

        proc = subprocess.Popen(app, env=env)
        try:
            for _ in range(100):
                if is_service_running(sock):
                    break
                assert proc.poll() is None, 'app exited during startup'
                time.sleep(0.05)
            assert stat.S_IMODE(sock.stat().st_mode) == 0o600
            assert request('ping')['data']['pid'] == proc.pid
            assert subprocess.run(app, env=env, timeout=8, capture_output=True).returncode != 0
            status = cli('status')['data']
            assert status['pid'] == proc.pid and not status['auto_enabled']
            assert not request('recover', dry_run=True, max_attempts=0)['ok']
            assert not request('switch', target='Exit', dry_run=True, extra=True)['ok']
            assert not cli('switch', 'Exit', '--dry-run')['ok']
            favorites = cli('favorites')
            if status['ax_trusted']:
                rows = favorites['data']['ranked']
                assert rows
                sw_prev = cli('switch', rows[0]['name'], '--dry-run')
                # When Astrill is disconnected (Toggle ON), preview safely refuses; when connected, it succeeds.
                if not sw_prev['ok']:
                    assert '断开' in (sw_prev['data']['message'] or '') or 'Toggle ON' in (sw_prev['data']['message'] or '')
                print('Favorites', len(rows), 'regional', favorites['data']['unique_regional_names'], 'preview_ok', sw_prev['ok'])
            else:
                assert not favorites['ok']
                print('AX unavailable, verified safe rejection only')
            probe = request('probe')['data']
            print('Native probe', probe['mode'], probe.get('proxy_port'), probe['local_control'],
                  [(t['alias'], t['http_code'], t['error_kind']) for t in probe['targets']])
            recover = cli('recover', '--dry-run')['data']
            assert not recover.get('attempts')
            print('Recovery preview', recover['action'])
            if status['ax_trusted']:
                disc = cli('discover', '--limit', '4', '--dry-run')['data']
                assert disc['tested_count'] == 0
                print('Discover preview ok=', disc['ok'])
            sched_on = cli('schedule', 'on', '--hour', '3')
            assert sched_on['ok'] and sched_on['data']['enabled'] and sched_on['data']['hour'] == 3
            sched_off = cli('schedule', 'off')
            assert sched_off['ok'] and not sched_off['data']['enabled']
            assert request('auto', subcommand='pause', minutes=5)['ok']
            assert request('status')['data']['paused_remaining_sec'] > 0
            assert request('auto', subcommand='resume')['ok']
            assert request('cancel')['ok'] and request('history')['ok']
            assert request('shutdown')['ok'] and proc.wait(timeout=6) == 0
            assert not sock.exists()
            print('IPC permissions, singleton, validation, JSON and shutdown passed')
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)


if __name__ == '__main__':
    main()
