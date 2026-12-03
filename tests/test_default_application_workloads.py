"""Contract checks for automatic per-user application workload assignment."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "db/migrations/021_default_user_applications.sql"


class DefaultApplicationWorkloadMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def test_existing_default_profiles_are_marked(self):
        self.assertIn("a.code = 'salamander' AND p.name = 'default'", self.sql)
        self.assertIn("a.code = 'comfyui' AND p.name = 'cpu-prep'", self.sql)
        self.assertIn("is_default_for_user = true", self.sql)

    def test_new_users_and_connectors_get_defaults(self):
        self.assertIn("CREATE TRIGGER users_default_workloads_insert", self.sql)
        self.assertIn("CREATE TRIGGER user_connectors_default_workloads_insert", self.sql)

    def test_new_applications_and_default_profiles_get_existing_users(self):
        self.assertIn("CREATE TRIGGER applications_default_workloads_insert", self.sql)
        self.assertIn("CREATE TRIGGER application_profiles_default_workloads_insert", self.sql)

    def test_enabled_apps_require_exactly_one_default_profile(self):
        self.assertIn("CREATE CONSTRAINT TRIGGER applications_require_default_profile", self.sql)
        self.assertIn("CREATE CONSTRAINT TRIGGER application_profiles_require_default_profile", self.sql)
        self.assertIn("v_default_count <> 1", self.sql)

    def test_assignment_is_stopped_and_idempotent(self):
        self.assertIn("'stopped'", self.sql)
        self.assertIn("ON CONFLICT DO NOTHING", self.sql)
        self.assertIn("workloads_user_application_profile_unique", self.sql)

    def test_existing_non_default_workload_is_preserved(self):
        self.assertIn("existing_profile.application_id = a.id", self.sql)
        self.assertIn("reservation_id, mode, status", self.sql)

    def test_default_profile_cannot_require_gpu_reservation(self):
        self.assertIn("p.requires_reservation = true OR p.gpu_min <> 0", self.sql)


if __name__ == "__main__":
    unittest.main()
