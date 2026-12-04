"""Offline InvokeAI integration checks; no Docker, database or GPU needed."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
path = ROOT / "host" / "invokeai_runtime.py"
spec = importlib.util.spec_from_file_location("invokeai_runtime_test", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def base_spec():
    return {
        "application_code": "invokeai",
        "application_config": {"runtime": "generic-docker-v1", "kind": "invokeai"},
        "image": "ghcr.io/invoke-ai/invokeai:latest",
        "command": None, "mode": "gpu", "gpu_min": 2, "gpu_max": 2,
        "environment": {"INVOKEAI_ROOT": "/invokeai", "INVOKEAI_HOST": "0.0.0.0",
                        "INVOKEAI_PORT": "9090", "INVOKEAI_GENERATION_DEVICES": "auto",
                        "HOME": "/invokeai"},
    }


class InvokeAIRuntimeTests(unittest.TestCase):
    def test_unprivileged_entrypoint(self):
        args = module.invokeai_docker_overrides()
        self.assertEqual(args[:2], ["--entrypoint", "/opt/venv/bin/invokeai-web"])
        self.assertNotIn("--user", args)
        self.assertNotIn("--privileged", args)
        self.assertIn("HF_HOME=/invokeai/.cache/huggingface", args)

    def test_valid_config(self):
        module.validate_invokeai_spec(base_spec())

    def test_reject_ephemeral_root(self):
        row = base_spec()
        row["environment"]["INVOKEAI_ROOT"] = "/tmp"
        with self.assertRaises(ValueError):
            module.validate_invokeai_spec(row)

    def test_reject_arbitrary_image(self):
        row = base_spec()
        row["image"] = "evil/invokeai:latest"
        with self.assertRaises(ValueError):
            module.validate_invokeai_spec(row)

    def test_reject_custom_command(self):
        row = base_spec()
        row["command"] = ["sh"]
        with self.assertRaises(ValueError):
            module.validate_invokeai_spec(row)

    def test_reject_unexpected_env(self):
        row = base_spec()
        row["environment"]["SOMETHING"] = "anything"
        with self.assertRaises(ValueError):
            module.validate_invokeai_spec(row)

    def test_workspace_and_symlink_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(module.os, 'chown'):
                # Root is owned by current process in this isolated test.
                import os
                uid, gid = os.getuid(), os.getgid()
                if uid < 20000 or gid < 20000:
                    with self.assertRaises(ValueError):
                        module.prepare_invokeai_workspace(root, uid, gid)
                outside = root / 'outside'
                outside.mkdir()
                (root / 'apps').symlink_to(outside, target_is_directory=True)
                with self.assertRaises(RuntimeError):
                    module.prepare_invokeai_workspace(root, 20000, 20000)


if __name__ == "__main__":
    unittest.main()
