import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

RUNTIME = Path(__file__).resolve().parents[1] / 'host' / 'invokeai_runtime.py'
spec = importlib.util.spec_from_file_location('invokeai_runtime_test', RUNTIME)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class IntegrationTests(unittest.TestCase):
    def test_config_created_and_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.object(mod.os, 'fchown'):
                # Current process owns the file when fchown is mocked.
                uid = os.getuid()
                gid = os.getgid()
                mod.ensure_invokeai_single_user(d, uid, gid)
                self.assertEqual(
                    (Path(d) / 'invokeai.yaml').read_text(),
                    'schema_version: 4.0.3\nmultiuser: false\n'
                )
                mod.ensure_invokeai_single_user(d, uid, gid)

    def test_existing_multiuser_true_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / 'invokeai.yaml').write_text('multiuser: true\n')
            with self.assertRaisesRegex(RuntimeError, 'multiuser: false'):
                mod.ensure_invokeai_single_user(d, os.getuid(), os.getgid())

    def test_symlink_config_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / 'foreign').write_text('multiuser: false\n')
            (Path(d) / 'invokeai.yaml').symlink_to('foreign')
            with self.assertRaisesRegex(RuntimeError, 'symlink'):
                mod.ensure_invokeai_single_user(d, os.getuid(), os.getgid())

    def test_ambiguous_config_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / 'invokeai.yaml').write_text('multiuser: false\nmultiuser: true\n')
            with self.assertRaises(RuntimeError):
                mod.ensure_invokeai_single_user(d, os.getuid(), os.getgid())

    def test_sync_bootstrap_uses_docker_exec_and_stdin(self):
        with patch.object(mod.subprocess, 'run') as call:
            call.return_value.returncode = 0
            call.return_value.stdout = '{"found":2}'
            mod._sync_container_models('ai-workload-3', 'print("hello")')
            kwargs = call.call_args.kwargs
            self.assertEqual(call.call_args.args[0][:3], ['docker','exec','-i'])
            self.assertIn('print("hello")', kwargs['input'])
            self.assertEqual(kwargs['timeout'], 240)

    def test_schedule_rejects_bad_names(self):
        with self.assertRaises(ValueError):
            mod.schedule_invokeai_model_sync('hello; rm -rf /')


if __name__ == '__main__':
    unittest.main()
