import importlib.util
from pathlib import Path
import unittest

MODULE = Path(__file__).resolve().parents[1] / 'host' / 'generic_docker_runtime.py'
spec = importlib.util.spec_from_file_location('generic_docker_runtime', MODULE)
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


class GenericDockerRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.kw = dict(container_name='ai-invokeai-11', image='ghcr.io/invoke-ai/invokeai:latest',
                       connector_id=12, user_id=4, workload_id=11, uid=20004, gid=20004)

    def test_isolation_and_no_proxy(self):
        args = runtime.docker_run_argv(**self.kw)
        self.assertIn('container:ai-ts-12', args)
        self.assertNotIn('-p', args)
        self.assertIn('no-new-privileges:true', args)
        self.assertIn('ALL', args)

    def test_multiple_allocated_gpus(self):
        uuids = ('GPU-00000000-0000-0000-0000-000000000001',
                 'GPU-00000000-0000-0000-0000-000000000002')
        args = runtime.docker_run_argv(**self.kw, gpu_uuids=uuids)
        self.assertEqual(args[args.index('--gpus') + 1], 'device=' + ','.join(uuids))

    def test_reject_unsafe_mount(self):
        with self.assertRaises(ValueError):
            runtime.docker_run_argv(**self.kw, mounts=[('/data/../secret', '/data', True)])

    def test_reject_duplicate_gpu(self):
        uuid = 'GPU-00000000-0000-0000-0000-000000000001'
        with self.assertRaises(ValueError):
            runtime.docker_run_argv(**self.kw, gpu_uuids=[uuid, uuid])

    def test_reject_host_network_name(self):
        with self.assertRaises(ValueError):
            runtime.docker_run_argv(**dict(self.kw, container_name='a; echo bad'))


if __name__ == '__main__':
    unittest.main()
