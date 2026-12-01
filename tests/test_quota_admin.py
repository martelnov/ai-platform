import importlib.util
import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'control-plane'))
from app.quota_admin import parse_quota_limits, quota_form_values, quota_matches

spec = importlib.util.spec_from_file_location('quota_test_agent', ROOT / 'host/ai-platform-agent.py')
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class QuotaTests(unittest.TestCase):
    def test_existing_small_limits_round_trip(self):
        limits = (48 * 1024**2, 64 * 1024**2)
        self.assertEqual(quota_form_values(*limits), ('48', '64', 'MiB'))
        self.assertEqual(parse_quota_limits(*quota_form_values(*limits)), limits)

    def test_gib_and_unlimited(self):
        self.assertEqual(parse_quota_limits('10', '20', 'GiB'), (10*1024**3, 20*1024**3))
        self.assertEqual(parse_quota_limits('0', '0', 'MiB'), (None, None))
        self.assertEqual(parse_quota_limits('1', '0', 'MiB'), (1024**2, None))

    def test_fractional_mib(self):
        self.assertEqual(parse_quota_limits('0.0009765625', '1.5', 'MiB'), (1024, 1572864))

    def test_invalid_inputs(self):
        for args in [('2', '1', 'GiB'), ('-1', '2', 'MiB'), ('', '1', 'MiB'),
                     ('0.1', '2', 'MiB'), ('1', '2', 'GB'), ('1e3', '2', 'MiB'),
                     ('1000001', '0', 'GiB')]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                parse_quota_limits(*args)

    def test_effective_status(self):
        self.assertTrue(quota_matches(None, 0))
        self.assertTrue(quota_matches(1025, 2048))
        self.assertFalse(quota_matches(None, None))
        self.assertFalse(quota_matches(1024, 2048))

    def call_agent(self, user_id):
        handler = object.__new__(agent.AgentHandler)
        handler.rfile = io.BytesIO(json.dumps({'op': 'user_quota_apply', 'user_id': user_id}).encode() + b'\n')
        handler.wfile = io.BytesIO()
        with patch.object(agent, 'run', return_value=SimpleNamespace(stdout='applied')) as run:
            handler.handle()
        return json.loads(handler.wfile.getvalue()), run

    def test_agent_fixed_command(self):
        result, run = self.call_agent(1)
        self.assertTrue(result['ok'])
        run.assert_called_once_with([agent.WORKLOAD_HELPER, 'quota-apply', '1'], timeout=180)

    def test_agent_rejects_invalid_user(self):
        for value in (True, 0, -1, '1', None):
            result, run = self.call_agent(value)
            self.assertFalse(result['ok'])
            run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
