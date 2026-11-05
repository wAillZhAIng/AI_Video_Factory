"""Container startup uses temporary volumes and never launches external engines."""
import importlib.util
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("docker_entrypoint", ROOT / "docker/backend_entrypoint.py")
entrypoint = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entrypoint)


@unittest.skipIf(sys.platform == "win32", "entrypoint runs inside Linux containers")
class DockerConsoleTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="factory-docker-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.database = self.root / "data/factory.db"
        self.storage = self.root / "storage"

    def prepare(self):
        return entrypoint.prepare_database(self.database, self.storage, backend=ROOT / "backend")

    def test_first_boot_migrates_new_volume_and_seeds_no_business_records(self):
        self.assertEqual(self.prepare(), "created")
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute("SELECT version_num FROM alembic_version").fetchone(),
                             ("0011_collection_identity",))
            for table in ("tasks", "processing_runs", "video_assets", "reviews", "production_batches", "publishing_tasks"):
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0, table)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM projects").fetchone()[0], 1)
        self.assertTrue(self.storage.is_dir())

    def test_restart_keeps_existing_database_bytes(self):
        self.prepare()
        before = self.database.read_bytes()
        self.assertEqual(self.prepare(), "existing")
        self.assertEqual(self.database.read_bytes(), before)

    def test_unversioned_existing_database_is_never_migrated_or_reset(self):
        self.database.parent.mkdir()
        with sqlite3.connect(self.database) as connection:
            connection.execute("CREATE TABLE retained_evidence (value TEXT)")
            connection.execute("INSERT INTO retained_evidence VALUES ('UNIT_ONLY')")
        before = self.database.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "EXPLICIT_MIGRATION"):
            self.prepare()
        self.assertEqual(self.database.read_bytes(), before)

    def test_outdated_revision_requires_explicit_migration(self):
        self.prepare()
        with sqlite3.connect(self.database) as connection:
            connection.execute("UPDATE alembic_version SET version_num='old-unit-revision'")
        before = self.database.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "EXPLICIT_MIGRATION"):
            self.prepare()
        self.assertEqual(self.database.read_bytes(), before)

    def test_orphaned_sidecar_blocks_creation_without_deleting_it(self):
        self.database.parent.mkdir()
        sidecar = Path(str(self.database) + "-wal")
        sidecar.write_bytes(b"UNIT_RETAINED_EVIDENCE")
        with self.assertRaisesRegex(RuntimeError, "ORPHANED_DATABASE_SIDECAR"):
            self.prepare()
        self.assertEqual(sidecar.read_bytes(), b"UNIT_RETAINED_EVIDENCE")
        self.assertFalse(self.database.exists())

    def test_symlinked_storage_is_refused(self):
        target = self.root / "external"
        target.mkdir()
        self.storage.symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "SYMLINK"):
            self.prepare()
        self.assertFalse(self.database.exists())

    def test_corrupt_database_is_not_replaced(self):
        self.database.parent.mkdir()
        self.database.write_bytes(b"UNIT_NOT_SQLITE")
        with self.assertRaises(sqlite3.DatabaseError):
            self.prepare()
        self.assertEqual(self.database.read_bytes(), b"UNIT_NOT_SQLITE")

    def test_compose_defaults_are_local_safe_and_persistent(self):
        compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
        backend = compose["services"]["backend"]
        frontend = compose["services"]["frontend"]
        environment = backend["environment"]
        self.assertEqual(environment["APP_MODE"], "integration")
        self.assertEqual(environment["INTEGRATION_DRY_RUN"], "true")
        self.assertEqual(environment["PRODUCTION_RECOVERY_ENABLED"], "false")
        self.assertEqual(environment["EXTERNAL_RECOVERY_ENABLED"], "false")
        self.assertNotIn("ports", backend)
        self.assertEqual(backend["volumes"], ["factory-data:/app/data", "factory-storage:/app/storage"])
        self.assertEqual(frontend["depends_on"]["backend"]["condition"], "service_healthy")
        self.assertTrue(all(port.startswith("127.0.0.1:") for port in frontend["ports"]))
        for service in (backend, frontend):
            self.assertNotIn("env_file", service)
            self.assertTrue(service["init"])
            self.assertIn("healthcheck", service)
            self.assertNotIn("privileged", service)
            self.assertNotIn("network_mode", service)


if __name__ == "__main__":
    unittest.main()
