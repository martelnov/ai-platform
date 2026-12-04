"""Offline admin InvokeAI lifecycle checks; Docker is always mocked."""
import importlib.util
from pathlib import Path
from contextlib import nullcontext
import unittest
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / 'host/admin_invokeai_runtime.py'
spec = importlib.util.spec_from_file_location('admin_invokeai_runtime_test', MODULE)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def valid_inspect(ip='100.99.153.117'):
    return {
        'Config': {'Image': mod.IMAGE, 'User': '19000:19000',
                   'Env': [f'INVOKEAI_SSL_CERTFILE={mod.TLS_MOUNT}/cert.pem',
                           f'INVOKEAI_SSL_KEYFILE={mod.TLS_MOUNT}/key.pem'],
                   'Labels': {'ai.platform.component': 'admin-app-test',
                              'ai.platform.application': 'invokeai'}},
        'HostConfig': {'NetworkMode': 'bridge', 'DeviceRequests': [],
                       'PortBindings': {'9090/tcp': [{'HostIp': ip, 'HostPort': '9090'}]}},
        'Mounts': [{'Source': str(mod.ROOT), 'Destination': '/invokeai', 'RW': True},
                   {'Source': str(mod.COMMON_MODELS), 'Destination': '/models/common', 'RW': False},
                   {'Source': str(mod.TLS_DIR), 'Destination': mod.TLS_MOUNT, 'RW': False}],
        'State': {'Running': True},
    }


class AdminRuntimeTests(unittest.TestCase):
    def test_validate_existing_container(self):
        self.assertEqual(mod._verify_container(valid_inspect()), '100.99.153.117')

    def test_reject_wildcard_listener(self):
        with self.assertRaises(RuntimeError):
            mod._verify_container(valid_inspect('0.0.0.0'))

    def test_reject_user_mount(self):
        info = valid_inspect()
        info['Mounts'].append({'Source': '/private/user', 'Destination': '/models', 'RW': False})
        with self.assertRaises(RuntimeError):
            mod._verify_container(info)

    def test_reject_common_models_rw(self):
        info = valid_inspect()
        info['Mounts'][1]['RW'] = True
        with self.assertRaises(RuntimeError):
            mod._verify_container(info)

    def test_legacy_container_readable_but_not_startable(self):
        info = valid_inspect()
        info['Mounts'].pop()  # old HTTP instance: workspace + common models
        info['Config']['Env'] = []
        with patch.object(mod, '_docker_inspect', return_value=info):
            self.assertEqual(mod.status()['url'], 'http://100.99.153.117:9090')
        self.assertEqual(mod._verify_container(info, allow_legacy=True), '100.99.153.117')

    def test_reject_gpu(self):
        info = valid_inspect()
        info['HostConfig']['DeviceRequests'] = [{'Driver': 'nvidia'}]
        with self.assertRaises(RuntimeError):
            mod._verify_container(info)

    def test_reject_foreign_container(self):
        info = valid_inspect()
        info['Config']['User'] = '20000:20000'
        with self.assertRaises(RuntimeError):
            mod._verify_container(info)

    def test_start_existing_is_idempotent(self):
        with patch.object(mod, '_host_ip', return_value='100.99.153.117'), \
             patch.object(mod, '_docker_inspect', return_value=valid_inspect()), \
             patch.object(mod, '_run') as command, \
             patch.object(mod, '_tls_serialized', return_value=nullcontext()), \
             patch.object(mod, '_prepare_tls', return_value=('ailab1.tail05a1b5.ts.net', False)):
            self.assertTrue(mod.start()['existing'])
            command.assert_not_called()

    def test_start_new_creates_nonroot_cpu_container(self):
        captured = []
        def fake_run(argv, **kwargs):
            captured.append(argv)
        with patch.object(mod, '_host_ip', return_value='100.99.153.117'), \
             patch.object(mod, '_docker_inspect', side_effect=[None, valid_inspect()]), \
             patch.object(mod, '_tls_serialized', return_value=nullcontext()), \
             patch.object(mod, '_prepare_tls', return_value=('ailab1.tail05a1b5.ts.net', False)), \
             patch.object(mod, '_storage'), patch.object(Path, 'is_dir', return_value=True), \
             patch.object(Path, 'is_symlink', return_value=False), \
             patch.object(mod, '_run', side_effect=fake_run):
            self.assertFalse(mod.start()['existing'])
        args = next(a for a in captured if a[:2] == ['docker', 'run'])
        self.assertIn('100.99.153.117:9090:9090', args)
        self.assertIn('19000:19000', args)
        self.assertNotIn('--gpus', args)
        self.assertIn('/opt/venv/bin/invokeai-web', args)
        self.assertIn(str(mod.ROOT), ' '.join(args))
        self.assertIn('type=bind,src=/AI/models/common,dst=/models/common,readonly', args)

    def test_stop_refuses_foreign_container(self):
        info = valid_inspect()
        info['Config']['Image'] = 'arbitrary:latest'
        with patch.object(mod, '_docker_inspect', return_value=info), \
             patch.object(mod, '_run') as command:
            with self.assertRaises(RuntimeError):
                mod.stop()
            command.assert_not_called()

    def test_only_known_actions(self):
        with self.assertRaises(ValueError):
            mod.perform('rm')


if __name__ == '__main__':
    unittest.main()
