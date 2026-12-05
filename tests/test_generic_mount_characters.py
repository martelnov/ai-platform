"""Regression: mount checks must reject CR/LF, not letters n and r."""
import importlib.util
import pathlib
import unittest

MODULE = pathlib.Path(__file__).resolve().parents[1] / 'host' / 'generic_docker_runtime.py'
spec = importlib.util.spec_from_file_location('generic_docker_runtime', MODULE)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class MountCharacterTests(unittest.TestCase):
    def argv(self, source):
        return mod.docker_run_argv(
            container_name='ai-workload-12', image='alpine:3.20',
            connector_id=2, user_id=2, workload_id=12, uid=20002, gid=20002,
            mounts=[(source, '/models/user', False)],
        )

    def test_normal_user_models_path(self):
        result = self.argv('/AI/models/users/martin')
        self.assertIn('type=bind,src=/AI/models/users/martin,dst=/models/user', result)

    def test_newline_rejected(self):
        for path in ('/AI/models/users/a\nb', '/AI/models/users/a\rb'):
            with self.subTest(path=repr(path)), self.assertRaisesRegex(ValueError, 'invalid mount'):
                self.argv(path)

    def test_colon_and_comma_rejected(self):
        for path in ('/data/a:b', '/data/a,b'):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'invalid mount'):
                self.argv(path)


if __name__ == '__main__':
    unittest.main()
