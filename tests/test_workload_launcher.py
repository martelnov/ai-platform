"""Generic workload proxy routing and browser-action protection."""
import importlib.util
import os
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "gateway" / "launcher.py"
spec = importlib.util.spec_from_file_location("workload_launcher_test", PATH)
launcher = importlib.util.module_from_spec(spec)
with patch.dict(os.environ, {
    "AI_CONNECTOR_PROVIDER_ID": "node-A",
    "AI_CONNECTOR_AUTH_TOKEN": "1" * 64,
}):
    spec.loader.exec_module(launcher)


class FakeUpstream:
    status = 200
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def read(self, n): return b'{"workloads":[]}'


class WorkloadLauncherTests(unittest.TestCase):
    def handler(self, path, headers=None):
        h = object.__new__(launcher.Handler)
        h.path = path
        h.headers = headers or {}
        h.respond = Mock()
        return h

    def test_list_uses_server_side_connector_auth(self):
        h = self.handler('/api/workloads')
        with patch.object(launcher, 'urlopen', return_value=FakeUpstream()) as call:
            h.do_GET()
        req = call.call_args.args[0]
        self.assertTrue(req.full_url.endswith('/v1/workloads'))
        self.assertEqual(req.get_header('X-ai-connector-id'), 'node-A')
        self.assertEqual(h.respond.call_args.args[0], 200)

    def test_workload_status_path_is_numeric_allowlisted(self):
        h = self.handler('/api/workloads/123')
        with patch.object(launcher, 'urlopen', return_value=FakeUpstream()) as call:
            h.do_GET()
        self.assertTrue(call.call_args.args[0].full_url.endswith('/v1/workloads/123'))

    def test_start_requires_matching_action_header(self):
        h = self.handler('/api/workloads/123/start', {'X-AI-Platform-Action': 'stop'})
        with patch.object(launcher, 'urlopen') as call:
            h.do_POST()
        call.assert_not_called()
        self.assertEqual(h.respond.call_args.args[0], 403)

    def test_start_proxies_fixed_workload_route(self):
        h = self.handler('/api/workloads/123/start', {
            'X-AI-Platform-Action': 'start', 'Content-Length': '0'})
        with patch.object(launcher, 'urlopen', return_value=FakeUpstream()) as call:
            h.do_POST()
        req = call.call_args.args[0]
        self.assertEqual(req.get_method(), 'POST')
        self.assertTrue(req.full_url.endswith('/v1/workloads/123/start'))

    def test_arbitrary_workload_path_is_not_forwarded(self):
        h = self.handler('/api/workloads/123/anything', {'X-AI-Platform-Action': 'start'})
        with patch.object(launcher, 'urlopen') as call:
            h.do_POST()
        call.assert_not_called()
        self.assertEqual(h.respond.call_args.args[0], 404)


if __name__ == '__main__':
    unittest.main()
