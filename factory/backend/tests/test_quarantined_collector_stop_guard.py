"""Read-only shutdown proof never resolves the unknown external request."""
import hashlib
import sqlite3
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
import test_factory_launcher as fixture

l=fixture.launcher

class QuarantinedCollectorStopTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.database=Path(temp.name)/'isolated.db'
        with sqlite3.connect(self.database) as db:
            db.execute('CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, current_stage TEXT)')
            db.execute("INSERT INTO tasks VALUES ('task-unit', 'QUARANTINED', 'collector')")
            db.execute('CREATE TABLE processing_runs (id TEXT, task_id TEXT, status TEXT, provider TEXT, stage TEXT, error_code TEXT, exit_code INTEGER, finished_at TEXT, pid INTEGER)')
            db.execute("INSERT INTO processing_runs VALUES ('run-unit','task-unit','failed','LegacyCollectorAdapter','collector','UNKNOWN_EXTERNAL_REQUEST',NULL,'2026-10-30T03:38:33+00:00',86853)")

    def update(self,table,field,value):
        with sqlite3.connect(self.database) as db:db.execute(f'UPDATE {table} SET {field}=?',(value,))

    def test_dead_failed_quarantined_collector_allows_stop_without_writing_database(self):
        before=hashlib.sha256(self.database.read_bytes()).hexdigest()
        with patch.object(l,'process_exited',return_value=True) as proof:
            self.assertEqual(l.active_work(self.database),[]);proof.assert_called_once_with(86853)
        self.assertEqual(hashlib.sha256(self.database.read_bytes()).hexdigest(),before)
        with sqlite3.connect(self.database) as db:
            self.assertEqual(db.execute('SELECT error_code,exit_code FROM processing_runs').fetchone(),('UNKNOWN_EXTERNAL_REQUEST',None))
            self.assertEqual(db.execute('SELECT status FROM tasks').fetchone()[0],'QUARANTINED')

    def test_live_pid_still_blocks_stop(self):
        with patch.object(l,'process_exited',return_value=False):self.assertTrue(l.active_work(self.database))

    def test_uninspectable_pid_still_blocks_stop(self):
        for error in (PermissionError(),OSError('process visibility unknown')):
            with self.subTest(error=type(error).__name__),patch.object(l.os,'kill',side_effect=error):
                self.assertTrue(l.active_work(self.database))

    def test_task_must_remain_quarantined_at_collector_boundary(self):
        for field,value in [('status','WAITING_REVIEW'),('status','FAILED'),('status','RUNNING'),('status','PAUSED'),('current_stage','quality')]:
            with self.subTest(field=field,value=value):
                with sqlite3.connect(self.database) as db:db.execute("UPDATE tasks SET status='QUARANTINED',current_stage='collector'")
                self.update('tasks',field,value)
                with patch.object(l,'process_exited',return_value=True) as proof:
                    self.assertTrue(l.active_work(self.database));proof.assert_not_called()

    def test_every_terminal_collector_receipt_field_remains_required(self):
        for field,value in [('provider','BackgroundRPAAdapter'),('provider','PaidVisionProvider'),('stage','background'),('stage','publish'),('status','RUNNING'),('status','QUEUED'),('finished_at',None),('pid',None),('pid',0),('task_id','other-task'),('exit_code',1)]:
            with self.subTest(field=field,value=value):
                with sqlite3.connect(self.database) as db:
                    db.execute("UPDATE processing_runs SET provider='LegacyCollectorAdapter',stage='collector',status='failed',finished_at='finished',pid=86853,task_id='task-unit',exit_code=NULL")
                self.update('processing_runs',field,value)
                with patch.object(l,'process_exited',return_value=True) as proof:
                    self.assertTrue(l.active_work(self.database));proof.assert_not_called()

    def test_missing_owning_task_table_is_not_a_shutdown_proof(self):
        with sqlite3.connect(self.database) as db:db.execute('DROP TABLE tasks')
        with patch.object(l,'process_exited',return_value=True) as proof:
            self.assertTrue(l.active_work(self.database));proof.assert_not_called()

    def test_background_and_publishing_unknowns_are_not_hidden(self):
        with sqlite3.connect(self.database) as db:
            db.execute("INSERT INTO processing_runs VALUES ('background-unit','task-unit','failed','BackgroundRPAAdapter','background','UNKNOWN_EXTERNAL_REQUEST',NULL,'finished',86854)")
            db.execute('CREATE TABLE publish_runs (status TEXT,error_code TEXT,provider TEXT,stage TEXT,exit_code INTEGER,finished_at TEXT,pid INTEGER,task_id TEXT)')
            db.execute("INSERT INTO publish_runs VALUES ('FAILED','UNKNOWN_EXTERNAL_RESULT','LegacyCollectorAdapter','collector',NULL,'finished',86855,'task-unit')")
        with patch.object(l,'process_exited',return_value=True) as proof:
            blockers=l.active_work(self.database);proof.assert_called_once_with(86853)
        self.assertEqual(len(blockers),2)
        self.assertTrue(any('processing_runs: 1' in row for row in blockers))
        self.assertTrue(any('publish_runs: 1' in row for row in blockers))

    def test_unknown_status_itself_remains_a_blocker_even_when_local_pid_is_dead(self):
        self.update('processing_runs','status','UNKNOWN_EXTERNAL_REQUEST')
        with patch.object(l,'process_exited',return_value=True) as proof:
            self.assertTrue(l.active_work(self.database));proof.assert_not_called()
