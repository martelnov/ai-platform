"""Watcher tests do not need PostgreSQL, Docker or real model directories."""
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest

SRC = Path(__file__).resolve().parents[1] / 'host'
import sys
sys.path.insert(0, str(SRC))
spec = importlib.util.spec_from_file_location('model_manager_watch', SRC / 'model_manager_watch.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'common' / 'loras').mkdir(parents=True)
        (self.root / 'users' / 'a' / 'checkpoints').mkdir(parents=True)

    def test_recursive_discovery(self):
        paths = set(mod.watch_directories(self.root))
        self.assertIn(self.root / 'users' / 'a' / 'checkpoints', paths)
        self.assertIn(self.root / 'common' / 'loras', paths)

    def test_symlinks_not_followed(self):
        (self.root / 'common' / 'escape').symlink_to(self.root / 'users' / 'a')
        self.assertNotIn(self.root / 'common' / 'escape', set(mod.watch_directories(self.root)))

    def test_legacy_mnt_skipped(self):
        (self.root / 'users' / 'test' / 'mnt' / 'legacy').mkdir(parents=True)
        paths = set(mod.watch_directories(self.root))
        self.assertNotIn(self.root / 'users' / 'test' / 'mnt', paths)

    def test_user_mount_subdirectory_allowed(self):
        (self.root / 'users' / 'a' / 'mnt' / 'more').mkdir(parents=True)
        self.assertIn(self.root / 'users' / 'a' / 'mnt' / 'more',
                      set(mod.watch_directories(self.root)))

    def test_new_directory_watch_installed(self):
        with_watcher = mod.DirectoryWatcher()
        self.addCleanup(with_watcher.close)
        before = with_watcher.refresh(self.root)
        (self.root / 'common' / 'new_models').mkdir()
        after = with_watcher.refresh(self.root)
        self.assertEqual(after, before + 1)

    def test_detect_new_file(self):
        watcher = mod.DirectoryWatcher()
        self.addCleanup(watcher.close)
        watcher.refresh(self.root)
        (self.root / 'common' / 'loras' / 'new.safetensors').write_bytes(b'test')
        changed, _, overflow = watcher.consume()
        self.assertTrue(changed)
        self.assertFalse(overflow)


if __name__ == '__main__':
    unittest.main()
