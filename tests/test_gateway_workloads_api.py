"""Tests for DB-driven service links in the universal workload API."""
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'control-plane'))

http_stub = types.ModuleType('fastapi')
class HTTPException(Exception):
    def __init__(self, status_code, detail):
        self.status_code, self.detail = status_code, detail
        super().__init__(detail)
class FastAPI:
    def __init__(self, **kwargs): pass
    def get(self, *args, **kwargs): return lambda f: f
    def post(self, *args, **kwargs): return lambda f: f
    def include_router(self, router): pass
http_stub.HTTPException = HTTPException
http_stub.Request = type('Request', (), {})
http_stub.FastAPI = FastAPI
fake_db = types.ModuleType('app.db')
fake_db.db_connect = lambda: None
fake_auth = types.ModuleType('app.connector_auth')
fake_auth.require_connector_auth = lambda request: None
fake_reservations = types.ModuleType('app.reservations')
fake_reservations.make_reservations_router = lambda resolver: None
with patch.dict(sys.modules, {'fastapi': http_stub, 'app.db': fake_db,
                              'app.connector_auth': fake_auth,
                              'app.reservations': fake_reservations}):
    from app import gateway_api as api


class ServiceConfigTests(unittest.TestCase):
    def test_multiple_services_are_built_from_database_config(self):
        result = api.gateway_workload_services(
            'ai-user.example.ts.net.', [8188, 11434, 8080],
            {'services': [
                {'id': 'webui', 'name': 'WebUI', 'port': 8080, 'target_port': 8080,
                 'scheme': 'https', 'public': True, 'primary': True},
                {'id': 'api', 'name': 'API', 'port': 11434, 'target_port': 11434,
                 'scheme': 'http', 'public': True},
                {'id': 'internal', 'name': 'Internal', 'port': 8188, 'target_port': 8188,
                 'scheme': 'http', 'public': False},
            ]})
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]['url'], 'https://ai-user.example.ts.net:8080/')
        self.assertEqual(result[1]['url'], 'http://ai-user.example.ts.net:11434/')
        self.assertTrue(result[0]['primary'])
        self.assertFalse(result[1]['primary'])

    def test_invalid_or_undeclared_services_are_omitted(self):
        result = api.gateway_workload_services(
            'ai-user.example.ts.net', [9090],
            {'services': [
                {'id': 'bad', 'name': 'Bad', 'port': 9091,
                 'scheme': 'https', 'public': True},
                {'id': 'evil', 'name': 'Evil', 'port': 9090,
                 'scheme': 'javascript', 'public': True},
            ]})
        self.assertEqual(result, [])

    def test_salamander_proxy_has_distinct_public_and_target_ports(self):
        services = api.gateway_workload_services(
            'ai-user.example.ts.net', [8090],
            {'services': [{
                'id': 'webui', 'name': 'SalamanderRS', 'port': 8443,
                'target_port': 8090, 'exposure': 'proxy',
                'scheme': 'https', 'public': True, 'primary': True,
            }]})
        self.assertEqual(len(services), 1)
        self.assertEqual(services[0]['exposure'], 'proxy')
        self.assertEqual(services[0]['target_port'], 8090)
        self.assertEqual(services[0]['url'], 'https://ai-user.example.ts.net:8443/')

    def test_direct_service_cannot_relabel_an_internal_port(self):
        result = api.gateway_workload_services(
            'ai-user.example.ts.net', [8090],
            {'services': [{
                'id': 'webui', 'name': 'Invalid direct', 'port': 8443,
                'target_port': 8090, 'exposure': 'direct',
                'scheme': 'https', 'public': True,
            }]})
        self.assertEqual(result, [])

    def test_unknown_exposure_rejected(self):
        result = api.gateway_workload_services(
            'ai-user.example.ts.net', [9090],
            {'services': [{
                'id': 'webui', 'name': 'Unknown', 'port': 9090,
                'exposure': 'magic', 'scheme': 'https', 'public': True,
            }]})
        self.assertEqual(result, [])

    def test_direct_invokeai_and_comfyui(self):
        for port in (8188, 9090):
            with self.subTest(port=port):
                result = api.gateway_workload_services(
                    'ai-user.example.ts.net', [port],
                    {'services': [{
                        'id': 'webui', 'name': 'WebUI', 'port': port,
                        'target_port': port, 'exposure': 'direct',
                        'scheme': 'https', 'public': True,
                    }]})
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0]['exposure'], 'direct')
                self.assertEqual(result[0]['url'], f'https://ai-user.example.ts.net:{port}/')

    def test_invalid_dns_is_never_returned(self):
        self.assertEqual(api.gateway_workload_services(
            'https://evil.example', [9090],
            {'services': [{'id': 'web', 'name': 'Web', 'port': 9090,
                           'scheme': 'https', 'public': True}]}), [])

    def test_legacy_config_uses_declared_ports_without_app_names(self):
        result = api.gateway_workload_services(
            'ai-user.example.ts.net', [1234, 5678], {})
        self.assertEqual([x['port'] for x in result], [1234, 5678])
        self.assertTrue(result[0]['primary'])


class InvokeAIProfileSelectionTests(unittest.TestCase):
    def test_reservation_gpu_count_selects_invokeai_profile(self):
        expected = {
            0: ("cpu-prep", "preparation"),
            1: ("gpu-1", "gpu"),
            2: ("gpu-2", "gpu"),
            3: ("gpu-3", "gpu"),
            4: ("gpu-4", "gpu"),
        }
        for count, result in expected.items():
            with self.subTest(count=count):
                self.assertEqual(api.invokeai_profile_for_gpu_count(count), result)

    def test_unsupported_invokeai_gpu_count_is_rejected(self):
        for count in (-1, 5, True, "2", None):
            with self.subTest(count=count):
                with self.assertRaises(api.HTTPException):
                    api.invokeai_profile_for_gpu_count(count)

    def _run_profile_transition(self, reservation, old_profile_id,
                                old_reservation_id, expected_profile_id,
                                expected_profile, expected_mode):
        from unittest.mock import MagicMock

        cursor = MagicMock()
        cursor.fetchone.side_effect = [
            reservation,
            (expected_profile_id,),
            (42,),
        ]
        cursor.fetchall.side_effect = [
            [(3,)],
            [(42, old_profile_id, 3, 10, old_reservation_id, "stopped")],
        ]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        identity = {"user": {"id": 5}, "connector": {"id": 10}}
        with patch.object(api, "gateway_workload_agent_call",
                          side_effect=[
                              {"ok": True, "status": "stopped"},
                              {"ok": True, "status": "stopped"},
                          ]) as agent_call:
            result = api.ensure_invokeai_workload(conn, identity)

        self.assertEqual(result, (42, expected_profile))
        update = next(
            call for call in cursor.execute.call_args_list
            if "UPDATE workloads SET application_profile_id" in call.args[0]
        )
        self.assertEqual(
            update.args[1],
            (expected_profile_id, reservation[0] if reservation else None,
             expected_mode, 42, 42),
        )
        self.assertEqual(
            [call.args for call in agent_call.call_args_list],
            [("workload_status", 42), ("workload_stop", 42)],
        )

    def test_cpu_to_gpu_profile_transition_preserves_workload_id(self):
        self._run_profile_transition(
            (90, 1), old_profile_id=10, old_reservation_id=None,
            expected_profile_id=11, expected_profile="gpu-1",
            expected_mode="gpu",
        )

    def test_gpu_one_to_gpu_two_profile_transition(self):
        self._run_profile_transition(
            (91, 2), old_profile_id=11, old_reservation_id=90,
            expected_profile_id=12, expected_profile="gpu-2",
            expected_mode="gpu",
        )

    def test_gpu_to_cpu_profile_transition(self):
        self._run_profile_transition(
            None, old_profile_id=12, old_reservation_id=91,
            expected_profile_id=10, expected_profile="cpu-prep",
            expected_mode="preparation",
        )

    def test_running_workload_rejects_profile_change(self):
        from unittest.mock import MagicMock

        cursor = MagicMock()
        cursor.fetchone.side_effect = [(90, 1), (11,)]
        cursor.fetchall.side_effect = [
            [(3,)],
            [(42, 10, 3, 10, None, "running")],
        ]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        identity = {"user": {"id": 5}, "connector": {"id": 10}}
        with patch.object(api, "gateway_workload_agent_call",
                          return_value={"ok": True, "status": "running"}) as agent_call:
            with self.assertRaises(api.HTTPException) as raised:
                api.ensure_invokeai_workload(conn, identity)
        self.assertEqual(raised.exception.status_code, 409)
        agent_call.assert_called_once_with("workload_status", 42)
        self.assertFalse(any(
            "UPDATE workloads SET" in call.args[0]
            for call in cursor.execute.call_args_list
        ))

    def test_running_workload_with_same_profile_is_reused(self):
        from unittest.mock import MagicMock

        cursor = MagicMock()
        cursor.fetchone.side_effect = [(90, 1), (11,)]
        cursor.fetchall.side_effect = [
            [(3,)],
            [(42, 11, 3, 10, 90, "running")],
        ]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        identity = {"user": {"id": 5}, "connector": {"id": 10}}
        with patch.object(api, "gateway_workload_agent_call",
                          return_value={"ok": True, "status": "running"}) as agent_call:
            result = api.ensure_invokeai_workload(conn, identity)
        self.assertEqual(result, (42, "gpu-1"))
        agent_call.assert_called_once_with("workload_status", 42)
        self.assertFalse(any(
            "UPDATE workloads SET" in call.args[0]
            for call in cursor.execute.call_args_list
        ))

if __name__ == '__main__':
    unittest.main()
