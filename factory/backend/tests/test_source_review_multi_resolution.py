"""UNIT_ONLY: each unknown run needs its own completed resolution."""
import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from app.integrations import existing_background_adoption

path=Path(os.environ.get('FACTORY_STAGED_SOURCE_REVIEW',str(Path(__file__).resolve().parents[1]/'app/integrations/source_review.py')))
spec=importlib.util.spec_from_file_location('staged_multi_source_review',path)
source=importlib.util.module_from_spec(spec);spec.loader.exec_module(source)

class OriginReached(Exception):pass

class MultipleResolutionTests(unittest.TestCase):
    def setUp(self):
        self.state={'tasks':[{'id':'unit-task'}], 'runs':[
            {'id':run,'task_id':'unit-task','error_code':'UNKNOWN_EXTERNAL_REQUEST'}
            for run in ('old9','old10')]}
        collector=SimpleNamespace(_verified_source_origin=lambda *a,**k: (_ for _ in ()).throw(OriginReached()))
        self.service=source.SourceWatermarkReview(SimpleNamespace(state=lambda:self.state),
            SimpleNamespace(storage_root=Path('/private/tmp')),collector,vidbee=object())
        self.retry=types.ModuleType('app.integrations.explicit_background_retry')
        self.retry.reconciled_explicit_background_retry=lambda *a,**k:{'original_run_id':'old10'}
        self.new=patch.dict(sys.modules,{'app.integrations.explicit_background_retry':self.retry});self.new.start();self.addCleanup(self.new.stop)
        self.old=patch.object(existing_background_adoption,'reconciled_existing_background',return_value={'original_run_id':'old9'})
        self.old_mock=self.old.start();self.addCleanup(self.old.stop)

    def test_two_completed_canonicals_reach_normal_source_checks_without_rewriting_history(self):
        before=repr(self.state)
        with self.assertRaises(OriginReached):self.service._evidence('unit-task')
        self.assertEqual(repr(self.state),before)

    def test_unfinished_or_foreign_new_resolution_blocks(self):
        for result in (None,{'original_run_id':'foreign'}):
            self.retry.reconciled_explicit_background_retry=lambda *a,result=result,**k:result
            with self.assertRaises(HTTPException) as ctx:self.service._evidence('unit-task')
            self.assertEqual(ctx.exception.status_code,409)

    def test_new_unknown_is_never_covered_by_old_retry_resolution(self):
        self.state['runs'].append({'id':'new10','task_id':'unit-task','error_code':'UNKNOWN_EXTERNAL_REQUEST'})
        with self.assertRaises(HTTPException):self.service._evidence('unit-task')

    def test_missing_old_resolution_still_blocks(self):
        self.old_mock.return_value=None
        with self.assertRaises(HTTPException):self.service._evidence('unit-task')

    def test_broken_retry_verifier_does_not_bypass_or_break_a_resolved_old_only_source(self):
        self.retry.reconciled_explicit_background_retry=lambda *a,**k: (_ for _ in ()).throw(ValueError('changed proof'))
        with self.assertRaises(HTTPException):self.service._evidence('unit-task')
        self.state['runs']=self.state['runs'][:1]
        with self.assertRaises(OriginReached):self.service._evidence('unit-task')

if __name__=='__main__':unittest.main()
