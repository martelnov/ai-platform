import importlib.util
import pathlib
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
code = (ROOT / 'host/ai-platform-agent.py').read_text(encoding='utf-8')
spec = importlib.util.spec_from_file_location('invokeai_tls_runtime', ROOT / 'host/invokeai_runtime.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class InvokeAITLSTests(unittest.TestCase):
    def test_https_bootstrap_with_hostname_validation(self):
        with patch.object(mod.subprocess, 'run') as run:
            run.return_value.returncode = 0
            run.return_value.stdout = '{"found":2}'
            mod._sync_container_models('ai-generic-7', 'print("hello")')
        injected = run.call_args.kwargs['input']
        compile(injected, '<docker-stdin>', 'exec')
        self.assertIn('https://', injected)
        self.assertIn('sys.argv = ["-", "--url", url]', injected)
        self.assertNotIn('http://127.0.0.1:9090', injected)

    def test_tls_precedes_gpu_allocation(self):
        start = code[code.index('def generic_workload_start('):]
        self.assertLess(start.index('comfyui_prepare_tls('), start.index('workload-allocate-gpus'))

    def test_sync_only_from_generic(self):
        comfy = code[code.index('def comfyui_workload_start('):code.index('def generic_workload_start(')]
        self.assertNotIn('schedule_invokeai_model_sync', comfy)
        generic = code[code.index('def generic_workload_start('):]
        self.assertEqual(generic.count('schedule_invokeai_model_sync(name)'), 2)

    def test_readonly_certificate_mount_and_environment(self):
        generic = code[code.index('def generic_workload_start('):]
        self.assertIn('COMFYUI_TLS_MOUNT, True', generic)
        self.assertIn('INVOKEAI_SSL_CERTFILE=', generic)
        self.assertIn('INVOKEAI_SSL_KEYFILE=', generic)
        self.assertIn('invokeai_validate_tls_container(current, connector_id)', generic)


if __name__ == '__main__':
    unittest.main()
