"""TLS admin InvokeAI integration tests; all Docker and Tailscale calls mocked."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import nullcontext
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / 'host/admin_invokeai_runtime.py'
spec = importlib.util.spec_from_file_location('admin_invokeai_tls_test', MODULE)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def inspect(*, tls, running=True):
    mounts = [
        {'Source': str(mod.ROOT), 'Destination': '/invokeai', 'RW': True},
        {'Source': str(mod.COMMON_MODELS), 'Destination': '/models/common', 'RW': False},
    ]
    env = []
    if tls:
        mounts.append({'Source': str(mod.TLS_DIR), 'Destination': mod.TLS_MOUNT, 'RW': False})
        env += [f'INVOKEAI_SSL_CERTFILE={mod.TLS_MOUNT}/cert.pem',
                f'INVOKEAI_SSL_KEYFILE={mod.TLS_MOUNT}/key.pem']
    return {
        'Config': {'Image': mod.IMAGE, 'User': '19000:19000', 'Env': env,
                   'Labels': {'ai.platform.component': 'admin-app-test',
                              'ai.platform.application': 'invokeai'}},
        'HostConfig': {'NetworkMode': 'bridge', 'DeviceRequests': [],
                       'PortBindings': {'9090/tcp': [{'HostIp': '100.99.153.117', 'HostPort': '9090'}]}},
        'Mounts': mounts, 'State': {'Running': running},
    }


class AdminTlsTests(unittest.TestCase):
    def test_https_mount_and_env_required(self):
        info = inspect(tls=True)
        mod._verify_container(info)
        info['Config']['Env'].pop()
        with self.assertRaisesRegex(RuntimeError, 'TLS environment'):
            mod._verify_container(info)

    def test_http_legacy_is_allowed_only_explicitly(self):
        info = inspect(tls=False)
        with self.assertRaises(RuntimeError):
            mod._verify_container(info)
        mod._verify_container(info, allow_legacy=True)

    def test_tls_mount_must_be_readonly(self):
        info = inspect(tls=True)
        info['Mounts'][-1]['RW'] = True
        with self.assertRaisesRegex(RuntimeError, 'mounts mismatch'):
            mod._verify_container(info)

    def test_reject_foreign_container_before_restart(self):
        info = inspect(tls=False)
        info['Config']['User'] = '0:0'
        with patch.object(mod, '_docker_inspect', return_value=info), \
             patch.object(mod, '_host_ip', return_value='100.99.153.117'), \
             patch.object(mod, '_tls_serialized', return_value=nullcontext()):
            with self.assertRaisesRegex(RuntimeError, 'foreign'):
                mod.start()

    def test_existing_http_is_migrated_without_deleting_workspace(self):
        calls = []
        def fake_run(args, **kw):
            calls.append(args)
            return None
        with patch.object(mod, '_docker_inspect', side_effect=[inspect(tls=False), inspect(tls=True)]), \
             patch.object(mod, '_host_ip', return_value='100.99.153.117'), \
             patch.object(mod, '_tls_serialized', return_value=nullcontext()), \
             patch.object(mod, '_prepare_tls', return_value=('ailab1.tail05a1b5.ts.net', False)), \
             patch.object(mod, '_storage'), \
             patch.object(mod.COMMON_MODELS.__class__, 'is_symlink', return_value=False), \
             patch.object(mod.COMMON_MODELS.__class__, 'is_dir', return_value=True), \
             patch.object(mod, '_run', side_effect=fake_run):
            result = mod.start()
        self.assertEqual(result['url'], 'https://ailab1.tail05a1b5.ts.net:9090')
        self.assertIn(['docker', 'stop', '--time', '20', mod.NAME], calls)
        self.assertIn(['docker', 'rm', mod.NAME], calls)
        self.assertFalse(any('-v' in call for call in calls))
        args = next(call for call in calls if call[:2] == ['docker', 'run'])
        self.assertIn(f'type=bind,src={mod.TLS_DIR},dst={mod.TLS_MOUNT},readonly', args)
        self.assertIn(f'INVOKEAI_SSL_CERTFILE={mod.TLS_MOUNT}/cert.pem', args)

    def test_fail_closed_if_tls_unavailable_before_stop(self):
        with patch.object(mod, '_docker_inspect', return_value=inspect(tls=False)), \
             patch.object(mod, '_host_ip', return_value='100.99.153.117'), \
             patch.object(mod, '_tls_serialized', return_value=nullcontext()), \
             patch.object(mod, '_prepare_tls', side_effect=RuntimeError('cert failed')), \
             patch.object(mod, '_run') as run:
            with self.assertRaisesRegex(RuntimeError, 'cert failed'):
                mod.start()
        run.assert_not_called()

    def test_renew_only_restarts_changed_running_tls(self):
        for changed, expected in ((True, True), (False, False)):
            with self.subTest(changed=changed):
                with patch.object(mod, '_docker_inspect', return_value=inspect(tls=True)), \
                     patch.object(mod, '_tls_serialized', return_value=nullcontext()), \
                     patch.object(mod, '_prepare_tls', return_value=('ailab1.tail05a1b5.ts.net', changed)), \
                     patch.object(mod, '_run') as run:
                    response = mod.renew_tls()
                self.assertEqual(response['restarted'], expected)
                self.assertEqual(run.called, expected)

    def test_renew_does_not_restart_legacy_http(self):
        with patch.object(mod, '_docker_inspect', return_value=inspect(tls=False)), \
             patch.object(mod, '_tls_serialized', return_value=nullcontext()), \
             patch.object(mod, '_prepare_tls', return_value=('ailab1.tail05a1b5.ts.net', True)), \
             patch.object(mod, '_run') as run:
            self.assertFalse(mod.renew_tls()['restarted'])
        run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
