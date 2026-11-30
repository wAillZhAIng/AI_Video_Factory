"""Real SQLite contract + original-receipt repair; no provider/network invocation."""
import asyncio
import copy
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from fastapi import HTTPException
from app.domain import now
from app.integrations.production_service import ProductionService
from app.repository import StateRepository


class BackgroundWaitRepairSQLiteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = StateRepository('sqlite:///' + str(self.root / 'state.db'), Path(__file__).parents[1] / 'app/seed.json')
        self.addCleanup(self.repo.engine.dispose)
        self.task_id = self.repo.state()['tasks'][0]['id']
        self.run_id = 'unit-real-sqlite-wait'
        def setup(s):
            for row in s['runs']:
                if row['task_id']==self.task_id:
                    row.update(status='success',finished_at=now())
            task = next(t for t in s['tasks'] if t['id'] == self.task_id)
            task.update(status='FAILED',current_stage='prompt')
            task['context'] = {'task_context':{'context_id':'unit-context'},'production':{
                'external_recovery':{'status':'PENDING','auto_resume':True,'stage':'prompt'}}}
            if not any(r['task_id']==self.task_id and r['name']=='prompt' for r in s['stages']):
                s['stages'].append(dict(id='unit-stage-prompt',task_id=self.task_id,name='prompt',status='failed',start_time=None,end_time=None,duration=0,retry_count=0,error='ValidationError'))
            s['runs'].append(dict(id=self.run_id,task_id=self.task_id,stage='prompt',provider='LegacyPromptAdapter',
                status='failed',progress=0,logs=[],created_at=now(),finished_at=now(),pid=987654321,exit_code=2,
                error_code='STAGE_RESULT_INVALID',error_message='ValidationError'))
        self.repo.mutate(setup)
        self.service = ProductionService.__new__(ProductionService)
        self.service.repository=self.repo
        self.service.settings=SimpleNamespace(storage_root=self.root)
        self.service.start=AsyncMock(side_effect=AssertionError('MUST NOT START'))
        self.service.continue_task=AsyncMock(side_effect=AssertionError('MUST NOT CONTINUE'))
        self.directory=self.root/'runs'/self.run_id
        (self.directory/'logs').mkdir(parents=True)
        self.result=dict(task_id=self.task_id,context_id='unit-context',stage='prompt',provider='video_auto.prompt',
            status='WAITING_REVIEW',error_code='EXTERNAL_TASK_NOT_AUTHORIZED',error_message='当前task_id不在费用许可中',
            prompts=[],assets=[],metadata={},retryable=False)
        self.write_receipt()
        self.repo.mutate(lambda s:next(r for r in s['runs'] if r['id']==self.run_id).update(stdout_log_path=str(self.directory/'logs/collector-stdout.log')))

    def write_receipt(self):
        (self.directory/'result.json').write_text(json.dumps(self.result),encoding='utf-8')

    def run_record(self):
        return next(r for r in self.repo.state()['runs'] if r['id']==self.run_id)

    async def test_actual_record_result_accepts_wait_status_in_sqlite(self):
        self.service._record_result(self.task_id,self.run_id,'prompt',self.result,{'pid':987654321,'exit_code':2},time.monotonic(),None,{})
        run=self.run_record()
        self.assertEqual(run['status'],'waiting_review')
        self.assertEqual(run['error_code'],'EXTERNAL_TASK_NOT_AUTHORIZED')
        self.assertEqual(run['exit_code'],2)

    async def test_one_click_repairs_real_sqlite_without_run_asset_or_authorization_creation(self):
        before=self.repo.state()
        result=await self.service.repair(self.task_id)
        after=self.repo.state()
        self.assertTrue(result['repaired'])
        self.assertEqual(result['paid_requests'],0)
        self.assertFalse(result['accepted'])
        self.assertEqual(self.run_record()['status'],'waiting_review')
        for key in ('assets','prompts','reviews'):
            self.assertEqual(after[key],before[key])
        self.assertEqual(len(after['runs']),len(before['runs']))
        self.assertFalse((self.root/'external_budget/active.json').exists())
        task=next(t for t in after['tasks'] if t['id']==self.task_id)
        self.assertEqual(task['status'],'WAITING_MANUAL')
        self.assertFalse(task['context']['production']['external_recovery']['auto_resume'])
        again=await self.service.repair(self.task_id)
        self.assertTrue(again['already_repaired'])
        self.assertEqual(len(self.repo.state()['audits']),len(after['audits']))
        self.service.start.assert_not_awaited()
        self.service.continue_task.assert_not_awaited()

    async def test_foreign_receipt_cannot_offer_automatic_repair(self):
        self.result['task_id']='another-task';self.write_receipt()
        self.assertNotEqual(self.service.repair_plan(self.task_id)['action'],'RESTORE_EXTERNAL_WAIT')

    async def test_unknown_external_history_is_never_automatically_repaired(self):
        self.repo.mutate(lambda s:s['runs'].append(dict(id='unit-unknown',task_id=self.task_id,stage='background',status='waiting_review',progress=0,logs=[],created_at=now(),error_code='UNKNOWN_EXTERNAL_REQUEST')))
        self.assertNotEqual(self.service.repair_plan(self.task_id)['action'],'RESTORE_EXTERNAL_WAIT')

    async def test_live_process_blocks_even_with_valid_denial_receipt(self):
        self.repo.mutate(lambda s:next(r for r in s['runs'] if r['id']==self.run_id).update(pid=os.getpid()))
        with self.assertRaises(HTTPException) as exc:
            await self.service.repair(self.task_id)
        self.assertIn('STILL_ALIVE',exc.exception.detail)

    async def test_receipt_changed_between_plan_and_apply_is_rejected(self):
        plan=self.service.repair_plan(self.task_id)
        self.result['error_message']='changed';self.write_receipt()
        with self.assertRaises(HTTPException):
            self.service._restore_authorization_wait(self.task_id,self.run_id,plan['receipt_sha256'])

    async def test_newer_success_cannot_be_rolled_back_to_old_wait(self):
        self.repo.mutate(lambda s:s['runs'].append(dict(id='unit-later-success',task_id=self.task_id,stage='prompt',status='success',progress=100,logs=[],created_at=now(),finished_at=now())))
        self.assertNotEqual(self.service.repair_plan(self.task_id)['action'],'RESTORE_EXTERNAL_WAIT')
