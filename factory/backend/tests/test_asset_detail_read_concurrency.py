import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from sqlalchemy.orm import Session

from app import models as m
from app.repository import StateRepository


class AssetDetailReadConcurrencyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repository = StateRepository(
            "sqlite:///" + str(Path(directory.name) / "fixture.db"),
            Path(__file__).parents[1] / "app/seed.json",
        )
        self.addCleanup(self.repository.engine.dispose)
        with self.repository.engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
        self.asset = self.repository.read_assets()[0]
        self.before = self.repository.read_asset_context(self.asset["id"], scope="raw")

    def test_asset_detail_is_available_while_unrelated_python_writer_lock_is_held(self):
        acquired, release = threading.Event(), threading.Event()

        def hold_lock():
            with self.repository.lock:
                acquired.set()
                release.wait(5)

        holder = threading.Thread(target=hold_lock)
        holder.start()
        self.assertTrue(acquired.wait(1))
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(self.repository.read_asset_context, self.asset["id"], scope="raw")
            result = future.result(timeout=1)
            self.assertEqual(result, self.before)
        finally:
            release.set()
            holder.join(2)
            pool.shutdown(wait=True)

    def test_all_detail_selects_share_first_select_snapshot_during_concurrent_commit(self):
        original = self.repository._read_rows
        changed = False
        failures = []

        def commit_change():
            try:
                with Session(self.repository.engine) as session:
                    task = session.get(m.Task, self.asset["task_id"])
                    asset = session.get(m.VideoAsset, self.asset["id"])
                    task.keyword = "new concurrent keyword"
                    asset.name = "new concurrent asset name"
                    session.commit()
            except BaseException as exc:
                failures.append(exc)

        def read_rows(session, key, statement=None):
            nonlocal changed
            if key == "tasks" and not changed:
                changed = True
                writer = threading.Thread(target=commit_change)
                writer.start()
                writer.join(2)
                self.assertFalse(writer.is_alive(), "WAL writer should commit during read transaction")
                self.assertEqual(failures, [])
            return original(session, key, statement)

        with patch.object(self.repository, "_read_rows", side_effect=read_rows):
            observed = self.repository.read_asset_context(self.asset["id"], scope="raw")
        self.assertTrue(changed)
        self.assertEqual(observed, self.before)
        after = self.repository.read_asset_context(self.asset["id"], scope="raw")
        self.assertEqual(after["tasks"][0]["keyword"], "new concurrent keyword")
        self.assertEqual(next(row for row in after["assets"] if row["id"] == self.asset["id"])["name"],
                         "new concurrent asset name")


if __name__ == "__main__":
    unittest.main()
