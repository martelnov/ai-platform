import importlib.util
import tempfile
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location('invokeai_model_sync', Path(__file__).resolve().parents[1] / 'host/invokeai_model_sync.py')
mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mod)
A = '/models/common/x.safetensors'
B = '/models/common/sub/y.safetensors'

class SyncTests(unittest.TestCase):
    def test_scans_and_skips_installed(self):
        calls = []
        def api(method, path, **kwargs):
            calls.append((method, path))
            return 200, [{'path': A, 'is_installed': True}]
        state, result = mod.sync_once(api, {})
        self.assertEqual(state, {})
        self.assertEqual(result['installed'], 1)
        self.assertEqual(len(calls), 1)

    def test_enqueue_inplace(self):
        calls = []
        def api(method, path, **kwargs):
            calls.append((method, path, kwargs))
            if method == 'GET': return 200, [{'path': B, 'is_installed': False}]
            return 201, {'id': 5, 'inplace': True, 'status': 'waiting'}
        state, result = mod.sync_once(api, {})
        self.assertEqual(state, {B: 5})
        self.assertEqual(calls[-1][2]['params']['inplace'], 'true')
        self.assertEqual(calls[-1][2]['body'], {})

    def test_existing_job_prevents_duplicate(self):
        def api(method, path, **kwargs):
            if path.endswith('scan_folder'): return 200, [{'path': B, 'is_installed': False}]
            self.assertEqual((method, path), ('GET', '/api/v2/models/install/5'))
            return 200, {'id': 5, 'status': 'waiting'}
        state, result = mod.sync_once(api, {B: 5})
        self.assertEqual(state, {B: 5})
        self.assertEqual(result['submitted'], [])

    def test_await_scan_for_completed(self):
        def api(method, path, **kwargs):
            if path.endswith('scan_folder'): return 200, [{'path': B, 'is_installed': False}]
            return 200, {'id': 5, 'status': 'completed'}
        state, result = mod.sync_once(api, {B: 5})
        self.assertEqual(state, {B: 5})
        self.assertEqual(result['submitted'], [])

    def test_purge_installed_job(self):
        def api(method, path, **kwargs):
            return 200, [{'path': B, 'is_installed': True}]
        state, result = mod.sync_once(api, {B: 5})
        self.assertEqual(state, {})

    def test_fail_closed_outside_path(self):
        def api(method, path, **kwargs):
            return 200, [{'path': '/models/user/private.safetensors', 'is_installed': False}]
        with self.assertRaises(RuntimeError): mod.sync_once(api, {})

    def test_no_retry_failed_jobs(self):
        def api(method, path, **kwargs):
            if path.endswith('scan_folder'): return 200, [{'path': B, 'is_installed': False}]
            return 200, {'id': 5, 'status': 'failed'}
        state, result = mod.sync_once(api, {B: 5})
        self.assertEqual(len(result['failed']), 1)
        self.assertEqual(state, {B: 5})

    def test_journal_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)/'state.json'
            mod.save_journal(p, {B: 5})
            self.assertEqual(mod.load_journal(p), {B: 5})
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)

if __name__ == '__main__': unittest.main()
