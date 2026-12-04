"""No database, GPU, NFS, or production models needed."""
import importlib.util
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / 'host' / 'model_manager_scanner.py'
spec = importlib.util.spec_from_file_location('model_manager_scanner', SOURCE)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class FakeRepo:
    def __init__(self):
        self.files = {}
        self.hashes = {}

    def known_unchanged(self, path, st):
        row = self.files.get(str(path))
        return row is not None and row[1] == mod.identity(st)

    def register(self, path, owner, visibility, sha, st):
        self.files[str(path)] = (sha, mod.identity(st), owner, visibility)
        self.hashes.setdefault(sha, set()).add(str(path))
        return len(self.hashes[sha]) > 1


class ScannerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'common' / 'loras').mkdir(parents=True)
        (self.root / 'users' / 'martin' / 'loras').mkdir(parents=True)
        (self.root / 'users' / 'honza' / 'loras').mkdir(parents=True)
        self.repo = FakeRepo()

    def write(self, name, data=b'weights'):
        path = self.root / name
        path.write_bytes(data)
        return path

    def test_hash_same_bytes_detects_duplicate_different_name(self):
        self.write('users/martin/loras/a.safetensors')
        self.write('users/honza/loras/b.safetensors')
        result = mod.scan(self.root, self.repo, min_age_seconds=0)
        self.assertEqual(result['hashed'], 2)
        self.assertEqual(result['duplicates'], 1)
        self.assertEqual(len(self.repo.hashes), 1)

    def test_subsequent_scan_uses_metadata_not_hash(self):
        self.write('common/loras/x.safetensors')
        mod.scan(self.root, self.repo, min_age_seconds=0)
        with patch.object(mod, 'hash_stable_file', side_effect=AssertionError('unexpected rehash')):
            self.assertEqual(mod.scan(self.root, self.repo, 0)['unchanged'], 1)

    def test_mutated_file_gets_rehashed(self):
        path = self.write('common/loras/x.safetensors')
        mod.scan(self.root, self.repo, min_age_seconds=0)
        path.write_bytes(b'other contents')
        self.assertEqual(mod.scan(self.root, self.repo, min_age_seconds=0)['hashed'], 1)

    def test_too_recent_deferred(self):
        self.write('common/loras/x.safetensors')
        self.assertEqual(mod.scan(self.root, self.repo, min_age_seconds=3600)['deferred'], 1)
        self.assertFalse(self.repo.files)

    def test_symlinks_are_never_followed(self):
        outside = self.root / 'private.safetensors'
        outside.write_bytes(b'private')
        os.symlink(outside, self.root / 'common' / 'loras' / 'escape.safetensors')
        os.symlink(self.root / 'users' / 'martin', self.root / 'common' / 'external')
        self.assertEqual(mod.scan(self.root, self.repo, 0)['hashed'], 0)

    def test_legacy_mnt_not_indexed(self):
        (self.root / 'users' / 'test' / 'mnt').mkdir(parents=True)
        (self.root / 'users' / 'test' / 'mnt' / 'legacy.safetensors').write_bytes(b'legacy')
        self.assertEqual(mod.scan(self.root, self.repo, 0)['hashed'], 0)

    def test_user_mounted_volume_traversed(self):
        (self.root / 'users' / 'martin' / 'mnt').mkdir()
        (self.root / 'users' / 'martin' / 'mnt' / 'volume.safetensors').write_bytes(b'data')
        self.assertEqual(mod.scan(self.root, self.repo, 0)['hashed'], 1)

    def test_unrelated_file_ignored(self):
        self.write('common/loras/readme.txt')
        self.assertEqual(mod.scan(self.root, self.repo, 0)['hashed'], 0)

    def test_file_altered_during_read_rejected(self):
        path = self.write('common/loras/x.safetensors')
        with patch.object(mod, 'identity', side_effect=[(1,2,3,4,5), (1,2,3,4,6), (1,2,3,4,6)]):
            self.assertIsNone(mod.hash_stable_file(path, 0))

    def test_private_owner_and_common_visibility(self):
        self.write('users/martin/loras/m.safetensors')
        self.write('common/loras/c.safetensors')
        mod.scan(self.root, self.repo, 0)
        rows = list(self.repo.files.values())
        self.assertIn(('martin', 'private'), [(r[2],r[3]) for r in rows])
        self.assertIn((None, 'common'), [(r[2],r[3]) for r in rows])


class DatabaseConfigTests(unittest.TestCase):
    def test_reads_control_plane_password_file(self):
        with tempfile.TemporaryDirectory() as folder:
            secret = Path(folder) / 'password'
            secret.write_text('complex:pass@word\n')
            env = {'DB_HOST': 'postgres', 'DB_NAME': 'ai_platform',
                   'DB_USER': 'ai_platform', 'DB_PORT': '5432',
                   'DB_PASSWORD_FILE': str(secret)}
            self.assertEqual(mod.connection_kwargs(env), {
                'host': 'postgres', 'dbname': 'ai_platform',
                'user': 'ai_platform', 'password': 'complex:pass@word', 'port': 5432,
            })

    def test_missing_secret_fails_closed(self):
        with self.assertRaisesRegex(ValueError, 'DB_PASSWORD_FILE'):
            mod.connection_kwargs({'DB_HOST': 'postgres', 'DB_NAME': 'db', 'DB_USER': 'u'})

    def test_database_url_fallback(self):
        self.assertEqual(mod.connection_kwargs({'DATABASE_URL': 'postgresql://example'}),
                         {'conninfo': 'postgresql://example'})

    def test_invalid_port_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            secret = Path(folder) / 'password'
            secret.write_text('test')
            env = {'DB_HOST': 'postgres', 'DB_NAME': 'db', 'DB_USER': 'user',
                   'DB_PASSWORD_FILE': str(secret), 'DB_PORT': '70000'}
            with self.assertRaisesRegex(ValueError, 'Invalid DB_PORT'):
                mod.connection_kwargs(env)


if __name__ == '__main__':
    unittest.main()
