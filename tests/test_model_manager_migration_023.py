"""Static deployment safety checks for migration 023 (not DB integration)."""
from pathlib import Path
import unittest

SQL = (Path(__file__).resolve().parents[1] / 'db/migrations/023_model_manager.sql').read_text()


class ModelManagerMigrationTests(unittest.TestCase):
    def test_transactional_and_ordered(self):
        self.assertIn('BEGIN;', SQL)
        self.assertTrue(SQL.rstrip().endswith('COMMIT;'))
        self.assertIn('version = 22', SQL)
        self.assertIn('VALUES (23)', SQL)

    def test_content_addressed_identity(self):
        self.assertIn('sha256 CHAR(64) NOT NULL UNIQUE', SQL)
        self.assertIn("sha256 ~ '^[0-9a-f]{64}$'", SQL)
        self.assertIn('blob_id BIGINT REFERENCES model_blobs(id)', SQL)

    def test_paths_and_access_are_distinct(self):
        self.assertIn('path TEXT NOT NULL UNIQUE', SQL)
        self.assertIn('filename TEXT NOT NULL', SQL)
        self.assertIn('owner_code TEXT', SQL)
        self.assertIn("visibility IN ('common', 'private')", SQL)

    def test_hash_invalid_for_pending_files(self):
        self.assertIn("blob_id IS NULL OR state IN ('verified', 'missing')", SQL)
        self.assertIn('blob_id IS NULL OR verified_at IS NOT NULL', SQL)

    def test_model_sync_is_per_instance(self):
        self.assertIn('UNIQUE (model_file_id, application_code, instance_key)', SQL)
        self.assertIn('ON DELETE CASCADE', SQL)

    def test_no_destructive_operations(self):
        for forbidden in ('DROP TABLE', 'TRUNCATE', 'DELETE FROM', 'UPDATE applications', 'CREATE TRIGGER'):
            self.assertNotIn(forbidden, SQL)


if __name__ == '__main__':
    unittest.main()
