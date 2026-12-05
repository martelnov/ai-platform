"""Unit coverage of generic workload validation; no Docker or DB needed."""
import importlib.util
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

AGENT = Path(__file__).resolve().parents[1] / 'host' / 'ai-platform-agent.py'
sys.path.insert(0, str(AGENT.parent))
spec = importlib.util.spec_from_file_location('ai_platform_agent_for_generic_tests', AGENT)
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)

UUID1 = 'GPU-12345678-1234-1234-1234-123456789abc'
UUID2 = 'GPU-12345678-1234-1234-1234-123456789abd'


def gpu_spec():
    return {
        'id': 42, 'application_code': 'invokeai',
        'application_config': {'runtime': 'generic-docker-v1', 'kind': 'invokeai'},
        'status': 'stopped',
        'host_name': 'ailab1', 'host_id': 3,
        'user_id': 5, 'connector_id': 10, 'uid': 20005, 'gid': 20005,
        'username': 'tester', 'image': 'ghcr.io/invoke-ai/invokeai:latest',
        'mode': 'gpu', 'gpu_min': 2, 'gpu_max': 2, 'requires_reservation': True,
        'cpu_limit': 8.0, 'memory_limit_bytes': 8 * 1024**3,
        'environment': {'INVOKEAI_ROOT': '/invokeai', 'INVOKEAI_HOST': '0.0.0.0', 'INVOKEAI_PORT': '9090', 'INVOKEAI_GENERATION_DEVICES': 'auto', 'HOME': '/invokeai'}, 'command': None,
        'reservation_id': 9, 'reservation': {
            'id': 9, 'user_id': 5, 'gpu_count': 2, 'valid_now': True,
        },
        'allocated_gpus': [
            {'gpu_uuid': u, 'host_id': 3, 'enabled': True, 'present': True}
            for u in (UUID1, UUID2)
        ],
        'user_enabled': True, 'connector_enabled': True,
        'application_enabled': True, 'profile_enabled': True,
        'provisioning_status': 'ready', 'connector_status': 'running',
    }


class GenericAgentTests(unittest.TestCase):
    def setUp(self):
        self.cfg = patch.object(agent, 'load_config', return_value={'node': {'name': 'ailab1'}})
        self.cfg.start()
        self.addCleanup(self.cfg.stop)

    def test_multi_gpu_allocation(self):
        row = gpu_spec()
        self.assertEqual(agent.generic_validate(row, start=True)[:2], (5, 10))
        self.assertEqual(agent.generic_gpu_uuids(row), [UUID1, UUID2])

    def test_reject_invalid_reservation(self):
        row = gpu_spec()
        row['reservation']['valid_now'] = False
        with self.assertRaises(ValueError):
            agent.generic_validate(row, start=True)

    def test_reject_wrong_gpu_host(self):
        row = gpu_spec()
        row['allocated_gpus'][0]['host_id'] = 999
        with self.assertRaises(ValueError):
            agent.generic_gpu_uuids(row)

    def test_reject_missing_allocations(self):
        row = gpu_spec()
        row['allocated_gpus'] = []
        agent.generic_validate(row, start=True, require_allocation=False)
        with self.assertRaises(ValueError):
            agent.generic_validate(row, start=True)

    def test_reject_unknown_runtime(self):
        row = gpu_spec()
        row['application_config']['runtime'] = 'unknown'
        self.assertFalse(agent.is_generic_workload(row))
        with self.assertRaises(ValueError):
            agent.generic_validate(row)

    def test_reject_different_owner(self):
        row = gpu_spec()
        info = {'Config': {'Image': row['image'], 'User': '20005:20005',
                           'Labels': {'ai.platform.component': 'generic-workload',
                                      'ai.platform.application': 'invokeai',
                                      'ai.platform.user_id': '6',
                                      'ai.platform.connector_id': '10',
                                      'ai.platform.workload_id': '42'}}}
        with self.assertRaises(RuntimeError):
            agent.generic_container_validate(info, row)

    def test_stopped_gpu_workload_status_without_allocation(self):
        row = gpu_spec()
        row["allocated_gpus"] = []
        with patch.object(agent, "inspect_container", return_value=None):
            result = agent.generic_workload_status(row)
        self.assertEqual(result["status"], "stopped")

    def test_stopped_gpu_workload_can_be_stopped_without_allocation(self):
        row = gpu_spec()
        row["allocated_gpus"] = []
        with patch.object(agent, "inspect_container", return_value=None), \
             patch.object(agent, "helper_workload_command") as helper:
            result = agent.generic_workload_stop(row)
        self.assertEqual(result["status"], "stopped")
        self.assertIn("workload-set-stopped",
                      [call.args[0] for call in helper.call_args_list])
        self.assertNotIn("workload-release-gpus",
                         [call.args[0] for call in helper.call_args_list])

    def test_no_gpu_release_if_container_remains(self):
        row = gpu_spec()
        info = {'Config': {'Image': row['image'], 'User': '20005:20005',
                           'Labels': {'ai.platform.component': 'generic-workload',
                                      'ai.platform.application': 'invokeai',
                                      'ai.platform.user_id': '5',
                                      'ai.platform.connector_id': '10',
                                      'ai.platform.workload_id': '42'}},
                'State': {'Running': False}}
        with patch.object(agent, 'inspect_container', return_value=info), \
             patch.object(agent, 'run') as command, \
             patch.object(agent, 'helper_workload_command') as helper:
            with self.assertRaises(RuntimeError):
                agent.generic_workload_stop(row)
            self.assertTrue(command.called)
            self.assertNotIn('workload-release-gpus', [x.args[0] for x in helper.call_args_list])


if __name__ == '__main__':
    unittest.main()
