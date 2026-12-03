"""Direct native HTTPS: per-connector certificate and readiness checks."""
import importlib.util
import os
import shutil
import ssl
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('comfyui_tls_agent', ROOT / 'host/ai-platform-agent.py')
agent = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(agent)
HOSTNAME = 'ai-test.example.ts.net'
STATUS = {'Self': {'DNSName': HOSTNAME + '.'}}
REMOTE = '/tmp/ai-comfy-tls.A1b2C3d4'


class ComfyTLSValidationTests(unittest.TestCase):
    def test_dns_normalization(self):
        self.assertEqual(agent.comfyui_tls_hostname('AI-Test.example.ts.net.'), HOSTNAME)
        for name in ('', None, '100.77.188.73', 'evil.net', 'x.ts.net:8188', 'x.example.ts.net/path'):
            self.assertIsNone(agent.comfyui_tls_hostname(name))

    def test_name_mismatch_rejected_before_certificate_request(self):
        with patch.object(agent, 'run') as command:
            with self.assertRaisesRegex(RuntimeError, 'missing or mismatched'):
                agent.comfyui_prepare_tls(1, 20000, STATUS, 'other.example.ts.net')
            command.assert_not_called()

    def test_readiness_uses_verified_tls_and_loopback(self):
        with patch.object(agent, 'run', return_value=SimpleNamespace(returncode=0)) as command:
            self.assertTrue(agent.comfyui_http_ready('ai-comfy-1'))
        probe = command.call_args.args[0][-1]
        compile(probe, '<TLS probe>', 'exec')
        self.assertIn("('127.0.0.1', 8188)", probe)
        self.assertIn('ssl.create_default_context()', probe)
        self.assertIn('server_hostname=hostname', probe)
        self.assertNotIn('_create_unverified_context', probe)


@unittest.skipUnless(os.geteuid() == 0 and shutil.which('openssl'),
                     'root and openssl required for permission/certificate test')
class ComfyTLSFilesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cert = self.root / 'test-cert.pem'
        self.key = self.root / 'test-key.pem'
        # Test-only self-signed certificate. Production uses tailscale cert.
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048',
                        '-nodes', '-days', '30', '-subj', '/CN=' + HOSTNAME,
                        '-addext', 'subjectAltName=DNS:' + HOSTNAME,
                        '-keyout', str(self.key), '-out', str(self.cert)],
                       check=True, capture_output=True)
        self.store = self.root / 'tls'
        self.commands = []
        self.fail_cert = False
        self.bad_key = False

    def run_docker(self, args, **kwargs):
        self.commands.append(args)
        if 'mktemp' in args:
            return SimpleNamespace(stdout=REMOTE + '\n', returncode=0)
        if args[:2] == ['docker', 'cp']:
            dest = Path(args[-1])
            if self.bad_key and dest.name == 'key.pem':
                dest.write_text('invalid private key')
            else:
                shutil.copyfile(self.key if dest.name == 'key.pem' else self.cert, dest)
        if 'cert' in args and self.fail_cert:
            return SimpleNamespace(stdout='', returncode=1)
        return SimpleNamespace(stdout='', returncode=0)

    def prepare(self):
        with patch.object(agent, 'COMFYUI_TLS_ROOT', self.store), \
             patch.object(agent, 'run', side_effect=self.run_docker):
            return agent.comfyui_prepare_tls(1, 20000, STATUS, HOSTNAME)

    def test_valid_certificate_and_permissions(self):
        self.assertEqual(self.prepare(), HOSTNAME)
        target = self.store / '1'
        self.assertEqual((target / 'hostname').read_text(), HOSTNAME + '\n')
        self.assertEqual(stat.S_IMODE(self.store.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o750)
        for name in ('cert.pem', 'key.pem', 'hostname'):
            st = (target / name).stat()
            self.assertEqual(stat.S_IMODE(st.st_mode), 0o440)
            self.assertEqual((st.st_uid, st.st_gid), (0, 20000))
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(target / 'cert.pem'), str(target / 'key.pem'))
        cert_command = next(cmd for cmd in self.commands if 'cert' in cmd)
        self.assertIn('ai-ts-1', cert_command)
        self.assertIn('--min-validity=336h', cert_command)
        self.assertEqual(cert_command[-1], HOSTNAME)
        self.assertIn(['docker', 'exec', '--user', '0:0', 'ai-ts-1', 'rm', '-rf', REMOTE], self.commands)
        self.assertEqual(list(self.store.iterdir()), [target])

    def test_certificate_failure_fails_closed_and_cleans_up(self):
        self.fail_cert = True
        with self.assertRaisesRegex(RuntimeError, 'tailscale cert failed'):
            self.prepare()
        self.assertFalse((self.store / '1').exists())
        self.assertFalse(any(cmd[:2] == ['docker', 'cp'] for cmd in self.commands))
        self.assertIn(['docker', 'exec', '--user', '0:0', 'ai-ts-1', 'rm', '-rf', REMOTE], self.commands)
        self.assertEqual(list(self.store.iterdir()), [])

    def test_invalid_key_not_installed(self):
        self.bad_key = True
        with self.assertRaises(ssl.SSLError):
            self.prepare()
        self.assertFalse((self.store / '1').exists())
        self.assertEqual(list(self.store.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
