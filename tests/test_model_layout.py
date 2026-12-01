import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('model_layout_helper', ROOT / 'host/ai-platform-helper.py')
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


class ModelLayoutTests(unittest.TestCase):
    def test_matches_common_paths(self):
        text = (ROOT / 'apps/comfyui/extra_model_paths.yaml').read_text()
        entries = text.split('common_models:', 1)[1].split('user_downloads:', 1)[0]
        names = {line.strip().split(':')[0] for line in entries.splitlines() if ':' in line} - {'base_path'}
        self.assertEqual(names, set(helper.MODEL_DIRECTORIES))

    def test_common_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            common = root / 'common'
            common.mkdir()
            with patch.object(helper, 'check_mount'):
                helper.create_common_model_layout(root)
                marker = common / 'loras' / 'existing.safetensors'
                marker.write_text('keep')
                helper.create_common_model_layout(root)
            self.assertEqual(marker.read_text(), 'keep')
            self.assertEqual({p.name for p in common.iterdir()}, set(helper.MODEL_DIRECTORIES))
            self.assertEqual((common / 'checkpoints').stat().st_mode & 0o777, 0o755)

    def test_user_runs_unprivileged(self):
        with patch.object(helper.subprocess, 'run') as run:
            helper.create_user_model_layout(Path('/models/users/test'), 20000, 20000)
        args, kwargs = run.call_args
        self.assertEqual(kwargs, dict(user=20000, group=20000, extra_groups=[], check=True))
        self.assertEqual(set(args[0][5:]), {'/models/users/test/' + name for name in helper.MODEL_DIRECTORIES})
