import importlib.util
import pathlib
import unittest
from decimal import Decimal

PATH = pathlib.Path(__file__).resolve().parents[1] / 'control-plane/app/app_admin.py'
spec = importlib.util.spec_from_file_location('app_admin', PATH)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def app():
    return dict(code='invokeai', image='ghcr.io/invoke-ai/invokeai:7.0.0',
                ports=[9090], config={'runtime': 'generic-docker-v1'},
                profiles=[dict(name='cpu-prep', enabled=True, default=True,
                               cpu=Decimal('2'), memory=4294967296,
                               gpu_min=0, gpu_max=0, reservation=False)])


class ApplicationPreflightTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(module.application_preflight(app()), [])

    def test_latest_rejected(self):
        value = app()
        value['image'] = 'ghcr.io/invoke-ai/invokeai:latest'
        self.assertTrue(module.application_preflight(value))

    def test_gpu_requires_reservation(self):
        value = app()
        value['profiles'][0].update(gpu_min=1, gpu_max=1)
        self.assertTrue(module.application_preflight(value))

    def test_default_unique(self):
        value = app()
        value['profiles'].append(dict(value['profiles'][0]))
        self.assertTrue(module.application_preflight(value))

    def test_memory_format(self):
        self.assertEqual(module.format_memory(17179869184), '16 GiB')


if __name__ == '__main__':
    unittest.main()
