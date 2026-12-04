"""Static deployment safety checks. Live PostgreSQL remains the authority."""
from pathlib import Path
import unittest

SQL = (Path(__file__).resolve().parents[1] / 'db/migrations/022_invokeai.sql').read_text()


class Migration022SafetyTests(unittest.TestCase):
    def test_transactional_and_versioned(self):
        self.assertIn('BEGIN;', SQL)
        self.assertTrue(SQL.rstrip().endswith('COMMIT;'))
        self.assertIn('version = 21', SQL)
        self.assertIn('VALUES (22)', SQL)

    def test_disabled_on_registration(self):
        self.assertIn("'ghcr.io/invoke-ai/invokeai:latest'", SQL)
        self.assertIn('    false,', SQL)
        self.assertIn("WHERE code = 'invokeai'", SQL)
        self.assertIn('must remain disabled after migration 022', SQL)

    def test_single_default_with_no_gpu(self):
        self.assertIn("('cpu-prep'::text, false", SQL)
        self.assertIn('0, true)', SQL)
        self.assertEqual(SQL.count(', true),'), 1)

    def test_gpu_profiles(self):
        for count in range(1, 5):
            self.assertIn(f"('gpu-{count}'::text, true", SQL)

    def test_persistent_root_and_no_custom_command(self):
        self.assertIn('"INVOKEAI_ROOT":"/invokeai"', SQL)
        self.assertIn('v.gpus, v.gpus, NULL,', SQL)


if __name__ == '__main__':
    unittest.main()
