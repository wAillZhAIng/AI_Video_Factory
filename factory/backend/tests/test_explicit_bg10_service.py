"""Isolated control tests; no provider, SDK or production DB calls."""
import asyncio
import copy
import importlib.util
import json
import tempfile
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SERVICE=Path(__file__).resolve().parents[1]/'app/integrations/production_service.py'
spec=importlib.util.spec_from_file_location('bg10_staged_service', SERVICE)
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)

class MemoryRepo:
    def __init__(self,s):self.s=s
    def state(self):return copy.deepcopy(self.s)
    def mutate(self,fn):
        value=copy.deepcopy(self.s);result=fn(value);self.s=value;return result

class BG10ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);(self.root/'external_budget').mkdir()
        (self.root/'external_budget'/'active.json').write_text(json.dumps({'id':'test-auth'}))
        (self.root/'rpa/rpa_queue').mkdir(parents=True)
        self.task_id='test-task';self.old_entry={'family':'background','request_key':'old-key','status':'RESERVED'}
        from app.integrations.existing_background_adoption import _canonical_digest
        self.basis={'once_key':'a'*64,'original_run_id':'old-run','prompt_id':'prompt',
            'original_reservation_authorization_id':'test-auth','original_reservation_key':'old-key',
            'original_reservation_entry_sha256':_canonical_digest(self.old_entry)}
        self.repo=MemoryRepo({'tasks':[{'id':self.task_id,'context':{'production':{}}}],'audits':[],'runs':[],'batches':[]})
        self.s=module.ProductionService.__new__(module.ProductionService)
        self.s.settings=SimpleNamespace(storage_root=self.root);self.s.start_lock=asyncio.Lock();self.s.repository=self.repo
        self.s._explicit_bg10_basis=lambda state,task_id,verify_media=False: copy.deepcopy(self.basis)
        self.s._external_authorization=lambda *_:{'ready':True}
        self.s._existing_background_consumer_ready=lambda:True
        self.fake=SimpleNamespace(POLICY='test-policy',TASK=self.task_id,ORIGINAL_RUN='old-run')
        self.patches=[patch.dict(sys.modules,{'app.integrations.explicit_background_retry':self.fake}),
                      patch('app.integrations.explicit_background_retry',self.fake,create=True),
                      patch.object(module,'audit',lambda *a,**kw:None),
                      patch.object(module,'unresolved_business_tickets',lambda *a,**kw:None),
                      patch.object(module,'bound_download_proof',lambda *a,**kw:{'token':'old-proof'})]
        for p in self.patches:p.start();self.addCleanup(p.stop)

    async def confirm(self):
        return await self.s.confirm_explicit_bg10_retry(self.task_id,True,'允许 BG10 重新提交一次')

    async def test_confirmation_only_records_user_choice_and_is_idempotent(self):
        with patch('app.integrations.external_budget.reserve',side_effect=AssertionError('no reserve')):
            first=await self.confirm();second=await self.confirm()
        self.assertEqual(first['consent_id'],second['consent_id'])
        record=self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']
        self.assertEqual(record['status'],'CONSENTED');self.assertEqual(record['user_message'],'允许 BG10 重新提交一次')
        self.assertEqual(self.repo.s['runs'],[]);self.assertEqual(list((self.root/'rpa/rpa_queue').iterdir()),[])

    async def test_unconfirmed_or_different_message_rejected(self):
        for confirmed,message in ((False,'允许 BG10 重新提交一次'),(True,'different')):
            with self.assertRaises(module.HTTPException):await self.s.confirm_explicit_bg10_retry(self.task_id,confirmed,message)
        self.assertNotIn('explicit_background_retry',self.repo.s['tasks'][0]['context']['production'])

    async def test_consumed_and_changed_basis_do_not_rearm(self):
        await self.confirm();task=self.repo.s['tasks'][0]
        self.assertTrue(self.s._explicit_bg10_retry_plan(self.repo.s,task)['can_auto_repair'])
        task['context']['production']['explicit_background_retry']['status']='RESERVING'
        self.assertFalse(self.s._explicit_bg10_retry_plan(self.repo.s,task)['can_auto_repair'])
        task['context']['production']['explicit_background_retry']['status']='CONSENTED';self.basis['once_key']='b'*64
        self.assertFalse(self.s._explicit_bg10_retry_plan(self.repo.s,task)['can_auto_repair'])

    async def test_reserve_failure_consumes_attempt_and_is_not_retried(self):
        await self.confirm();self.repo.s['runs']=[{'id':'old-run'}]
        plan=self.s._explicit_bg10_retry_plan(self.repo.s,self.repo.s['tasks'][0])
        with patch('app.integrations.external_budget.reserve',side_effect=OSError('simulated crash')) as reserve, \
             patch('app.integrations.existing_background_adoption._matching_reservation',return_value=(None,b'{}',{'authorization_id':'test-auth'},self.old_entry)):
            with self.assertRaises(OSError):await self.s._dispatch_explicit_bg10_retry(self.task_id,plan)
            self.assertEqual(self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']['status'],'RESERVING')
            with self.assertRaises(module.HTTPException):await self.s._dispatch_explicit_bg10_retry(self.task_id,plan)
            self.assertEqual(reserve.call_count,1)
        self.assertEqual(list((self.root/'rpa/rpa_queue').iterdir()),[])

    async def test_isolated_dispatch_only_publishes_one_new_execution(self):
        old_path=self.root/'old-request.json';old_path.write_text('{"old":"unchanged"}')
        self.basis.update(original_files={'request':str(old_path)},original_identity='b'*64)
        await self.confirm();self.repo.s['runs']=[{'id':'old-run','status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST'}]
        plan=self.s._explicit_bg10_retry_plan(self.repo.s,self.repo.s['tasks'][0]);entry={'family':'background','request_key':'reserved','status':'RESERVED'}
        self.fake.validate_retry_permission=lambda *_:True;self.fake.validate_retry_state=lambda *_:True
        def builder(binding,instruction,directory):
            return {'action':'approved_background_retry','identity':binding['new_identity'],
                'execution_id':binding['new_execution_id'],'once_key':binding['once_key'],
                'consent_id':binding['consent_id'],'task_id':self.task_id,'prompt_id':'prompt'}
        with patch('app.integrations.external_budget.reserve',return_value=entry) as reserved, \
             patch('app.integrations.existing_background_adoption._matching_reservation',side_effect=[(None,b'{}',{'authorization_id':'test-auth'},self.old_entry),(None,None,{'authorization_id':'test-auth'},entry)]), \
             patch.object(module.desktop,'read_request',return_value=(old_path,{'instruction':'test'})), \
             patch.object(module.desktop,'build_approved_background_retry_request',side_effect=builder,create=True):
            result=await self.s._dispatch_explicit_bg10_retry(self.task_id,plan)
            self.assertTrue(result['accepted']);self.assertEqual(reserved.call_count,1)
            self.assertNotEqual(result['execution_id'],'old-run')
            current=self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']
            self.assertEqual(current['status'],'PENDING_SUBMISSION')
            self.assertEqual(len(list((self.root/'rpa/rpa_queue').glob('*.json'))),1)
            self.assertEqual(old_path.read_text(),'{"old":"unchanged"}')
            self.assertEqual(self.repo.s['runs'][0]['error_code'],'UNKNOWN_EXTERNAL_REQUEST')
            with self.assertRaises(module.HTTPException):await self.s._dispatch_explicit_bg10_retry(self.task_id,plan)
            self.assertEqual(reserved.call_count,1)

    async def test_unknown_result_marks_new_run_unknown_without_touching_old(self):
        directory=self.root/'unit-result';directory.mkdir();req=directory/'background_image_request.json'
        binding={'new_request_path':str(req),'new_identity':'b'*64,'new_execution_id':'e'*32,
                 'once_key':'a'*64,'consent_id':'consent','prompt_id':'prompt','new_run_id':'new-run'}
        self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']={'status':'PENDING_SUBMISSION','binding':binding}
        self.repo.s['runs']=[{'id':'old-run','task_id':self.task_id,'status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST'},
                             {'id':'new-run','task_id':self.task_id,'status':'queued'}]
        response={'schema':'factory.approved-background-retry-result.v1','status':'UNKNOWN','action':'approved_background_retry',
                  'identity':'b'*64,'execution_id':'e'*32,'once_key':'a'*64,'consent_id':'consent',
                  'task_id':self.task_id,'prompt_id':'prompt'}
        (directory/'rpa_response.json').write_text(json.dumps(response))
        old=copy.deepcopy(self.repo.s['runs'][0]);await self.s._observe_explicit_bg10_retry(self.repo.state())
        self.assertEqual(self.repo.s['runs'][0],old)
        self.assertEqual(self.repo.s['runs'][1]['status'],'waiting_review')
        self.assertEqual(self.repo.s['runs'][1]['error_code'],'UNKNOWN_EXTERNAL_REQUEST')
        self.assertEqual(self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']['status'],'UNKNOWN')
        self.assertEqual(list((self.root/'rpa/rpa_queue').iterdir()),[])

    async def test_unverified_ready_cannot_launch_or_change_status(self):
        directory=self.root/'unit-result';directory.mkdir();req=directory/'background_image_request.json'
        binding={'new_request_path':str(req),'new_identity':'b'*64,'new_execution_id':'e'*32,
                 'once_key':'a'*64,'consent_id':'consent','prompt_id':'prompt','new_run_id':'new-run'}
        self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']={'status':'PENDING_SUBMISSION','binding':binding}
        response={'schema':'factory.approved-background-retry-result.v1','status':'READY','action':'approved_background_retry',
                  'identity':'b'*64,'execution_id':'e'*32,'once_key':'a'*64,'consent_id':'consent',
                  'task_id':self.task_id,'prompt_id':'prompt'}
        (directory/'rpa_response.json').write_text(json.dumps(response))
        self.repo.s['runs']=[{'id':'new-run','task_id':self.task_id,'status':'queued'}]
        async def rejected(_):raise ValueError('invalid proof')
        self.s._complete_explicit_bg10_retry=rejected
        self.s.launch=lambda *_:(_ for _ in ()).throw(AssertionError('launch forbidden'))
        await self.s._observe_explicit_bg10_retry(self.repo.state())
        self.assertEqual(self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']['status'],'VALIDATION_FAILED')
        self.assertEqual(self.repo.s['runs'][0]['error_code'],'UNKNOWN_EXTERNAL_REQUEST')

    async def test_verified_result_registers_new_asset_and_requeues_original_batch(self):
        directory=self.root/'unit-result';directory.mkdir();req=directory/'background_image_request.json';image=directory/'background.png'
        image.write_bytes(b'isolated-test-image');response_path=directory/'rpa_response.json'
        binding={'new_request_path':str(req),'new_identity':'b'*64,'new_execution_id':'e'*32,'once_key':'a'*64,
                 'consent_id':'consent','prompt_id':'prompt','new_run_id':'new-run','original_run_id':'old-run',
                 'original_execution_id':'old-exec','batch_id':'batch','queue_id':'queue','cursor':0}
        response_path.write_text(json.dumps({'status':'READY','image':str(image)}))
        self.repo.s['tasks'][0]['status']='WAITING_MANUAL'
        production=self.repo.s['tasks'][0]['context']['production']
        production['explicit_background_retry']={'status':'PENDING_SUBMISSION','binding':binding}
        production['waiting']={'reason':'UNKNOWN_EXTERNAL_REQUEST','prompt_id':'prompt'}
        self.repo.s['tasks'][0]['context']['person_serial_queues']=[{'id':'queue','status':'ACTIVE','cursor':0,
            'items':[{'task_id':self.task_id}]}]
        self.repo.s['runs']=[{'id':'old-run','task_id':self.task_id,'status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST'},
                             {'id':'new-run','task_id':self.task_id,'status':'queued'}]
        self.repo.s['batches']=[{'id':'batch','status':'COMPLETED_WITH_ERRORS','task_ids':[self.task_id],
                                  'items':[{'task_id':self.task_id,'status':'WAITING_MANUAL'}]}]
        self.repo.s['assets']=[]
        image_sha=module.file_hash(image);verified={'status':'VALIDATED','image_sha256':image_sha,
                                                   'new_ack_turn_key':'new-turn','result_key':'c'*64}
        self.fake.validate_retry_state=lambda *_:True;self.fake.validate_retry_permission=lambda *_:True
        self.fake.validate_retry_result=lambda *_:verified
        self.fake.reconciled_explicit_background_retry=lambda state,task,**kw: {'original_run_id':'old-run',
            'new_run_id':'new-run','image_asset_id':'new-asset'} if task['context']['production']['explicit_background_retry']['status']=='CONSUMED' else None
        self.s._fingerprint=lambda *_:'d'*64
        def register(task,evidence,kind,run_id,**kwargs):
            asset={'id':'new-asset','task_id':self.task_id,'type':'background','source_system':evidence['source_system'],
                   'sha256':evidence['sha256'],'legacy_reference':evidence['legacy_reference']}
            self.repo.s['assets'].append(asset);return copy.deepcopy(asset)
        self.s.registry=SimpleNamespace(register=register)
        old=copy.deepcopy(self.repo.s['runs'][0]);out=await self.s._complete_explicit_bg10_retry(self.task_id)
        self.assertTrue(out['accepted']);self.assertEqual(out['batch_id'],'batch')
        self.assertEqual(self.repo.s['runs'][0],old);self.assertEqual(self.repo.s['runs'][1]['status'],'success')
        self.assertEqual(self.repo.s['batches'][0]['status'],'QUEUED')
        record=self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']
        self.assertEqual(record['status'],'CONSUMED');self.assertEqual(record['resolution']['image_asset_id'],'new-asset')

    def test_resolved_old_run_does_not_exempt_another_unknown(self):
        self.fake.reconciled_explicit_background_retry=lambda state,task,**kw:{'original_run_id':'old-run'}
        state={'tasks':[{'id':self.task_id,'context':{}}], 'runs':[
            {'id':'old-run','task_id':self.task_id,'status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST'}]}
        with patch('app.integrations.existing_background_adoption.reconciled_existing_background',return_value=None):
            self.assertFalse(module._serial_unknown_run_blocks(state,self.task_id,self.root))
            state['runs'].append({'id':'new-unknown','task_id':self.task_id,'status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST'})
            self.assertTrue(module._serial_unknown_run_blocks(state,self.task_id,self.root))

    async def test_original_result_candidate_remains_held_and_cannot_rearm(self):
        directory=self.root/'unit-result';directory.mkdir();req=directory/'background_image_request.json'
        binding={'new_request_path':str(req),'new_identity':'b'*64,'new_execution_id':'e'*32,
                 'once_key':'a'*64,'consent_id':'consent','prompt_id':'prompt','new_run_id':'new-run'}
        self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']={'status':'PENDING_SUBMISSION','binding':binding}
        self.repo.s['runs']=[{'id':'old-run','task_id':self.task_id,'status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST'},
                             {'id':'new-run','task_id':self.task_id,'status':'queued'}]
        response={'schema':'factory.approved-background-retry-result.v1','status':'NO_SUBMISSION_ORIGINAL_AVAILABLE',
                  'action':'approved_background_retry','identity':'b'*64,'execution_id':'e'*32,'once_key':'a'*64,
                  'consent_id':'consent','task_id':self.task_id,'prompt_id':'prompt'}
        (directory/'rpa_response.json').write_text(json.dumps(response));await self.s._observe_explicit_bg10_retry(self.repo.state())
        self.assertEqual(self.repo.s['runs'][0]['error_code'],'UNKNOWN_EXTERNAL_REQUEST')
        self.assertEqual(self.repo.s['runs'][1]['error_code'],'UNKNOWN_EXTERNAL_REQUEST')
        self.assertEqual(self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']['status'],'UNKNOWN')

    async def test_send_boundary_failure_marks_unknown_never_rearms(self):
        old_path=self.root/'old-request.json';old_path.write_text('{"old":"unchanged"}')
        self.basis.update(original_files={'request':str(old_path)},original_identity='b'*64)
        await self.confirm();self.repo.s['runs']=[{'id':'old-run','status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST'}]
        plan=self.s._explicit_bg10_retry_plan(self.repo.s,self.repo.s['tasks'][0]);entry={'family':'background','request_key':'reserved','status':'RESERVED'}
        self.fake.validate_retry_permission=lambda *_:True
        def reject(*_):raise ValueError('revoked')
        self.fake.validate_retry_state=reject
        def builder(binding,instruction,directory):
            return {'action':'approved_background_retry','identity':binding['new_identity'],'execution_id':binding['new_execution_id'],
                'once_key':binding['once_key'],'consent_id':binding['consent_id'],'task_id':self.task_id,'prompt_id':'prompt'}
        with patch('app.integrations.external_budget.reserve',return_value=entry) as reserved, \
             patch('app.integrations.existing_background_adoption._matching_reservation',side_effect=[(None,b'{}',{'authorization_id':'test-auth'},self.old_entry),(None,None,{'authorization_id':'test-auth'},entry)]), \
             patch.object(module.desktop,'read_request',return_value=(old_path,{'instruction':'test'})), \
             patch.object(module.desktop,'build_approved_background_retry_request',side_effect=builder,create=True):
            with self.assertRaises(ValueError):await self.s._dispatch_explicit_bg10_retry(self.task_id,plan)
            self.assertEqual(self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']['status'],'UNKNOWN')
            self.assertEqual(self.repo.s['runs'][-1]['error_code'],'UNKNOWN_EXTERNAL_REQUEST')
            with self.assertRaises(module.HTTPException):await self.s._dispatch_explicit_bg10_retry(self.task_id,plan)
            self.assertEqual(reserved.call_count,1);self.assertEqual(list((self.root/'rpa/rpa_queue').iterdir()),[])

    async def test_unclaimed_invalid_permission_holds_without_new_claim_or_reserve(self):
        directory=self.root/'unit-result';directory.mkdir();req=directory/'background_image_request.json'
        binding={'new_request_path':str(req),'new_identity':'b'*64,'new_execution_id':'e'*32,
                 'once_key':'a'*64,'consent_id':'consent','prompt_id':'prompt','new_run_id':'new-run'}
        self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']={
            'status':'PENDING_SUBMISSION','binding':binding,'authorized_at':'2020-01-01T00:00:00+00:00'}
        self.repo.s['runs']=[{'id':'old-run','task_id':self.task_id,'status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST'},
                             {'id':'new-run','task_id':self.task_id,'status':'queued'}]
        def fail(*_):raise ValueError('revoked')
        self.fake.validate_retry_state=fail
        await self.s._observe_explicit_bg10_retry(self.repo.state())
        self.assertEqual(self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']['status'],'UNKNOWN')
        self.assertEqual(self.repo.s['runs'][1]['error_code'],'UNKNOWN_EXTERNAL_REQUEST')
        self.assertEqual(list((self.root/'rpa/rpa_queue').iterdir()),[])

    async def test_unchanged_unclaimed_state_is_not_rehashed_each_poll(self):
        directory=self.root/'unit-result';directory.mkdir();req=directory/'background_image_request.json'
        binding={'new_request_path':str(req),'new_identity':'b'*64,'new_execution_id':'e'*32,
                 'once_key':'a'*64,'consent_id':'consent','prompt_id':'prompt','new_run_id':'new-run'}
        self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']={
            'status':'PENDING_SUBMISSION','binding':binding,'authorized_at':'2020-01-01T00:00:00+00:00'}
        self.repo.s['runs']=[{'id':'new-run','task_id':self.task_id,'status':'queued'}]
        self.repo.s['reviews']=[];calls=[]
        self.fake.validate_retry_state=lambda *_:calls.append(1) or True
        await self.s._observe_explicit_bg10_retry(self.repo.state());await self.s._observe_explicit_bg10_retry(self.repo.state())
        self.assertEqual(len(calls),1)
        self.repo.s['reviews'].append({'id':'review','task_id':self.task_id,'status':'rejected','asset_id':'person'})
        await self.s._observe_explicit_bg10_retry(self.repo.state());self.assertEqual(len(calls),2)

    async def test_unclaimed_state_rechecks_at_bounded_interval(self):
        directory=self.root/'unit-result';directory.mkdir();req=directory/'background_image_request.json'
        binding={'new_request_path':str(req),'new_identity':'b'*64,'new_execution_id':'e'*32,
                 'once_key':'a'*64,'consent_id':'consent','prompt_id':'prompt','new_run_id':'new-run'}
        self.repo.s['tasks'][0]['context']['production']['explicit_background_retry']={
            'status':'PENDING_SUBMISSION','binding':binding,'authorized_at':'2020-01-01T00:00:00+00:00'}
        self.repo.s['runs']=[{'id':'new-run','task_id':self.task_id,'status':'queued'}];calls=[]
        self.fake.validate_retry_state=lambda *_:calls.append(1) or True
        await self.s._observe_explicit_bg10_retry(self.repo.state())
        await self.s._observe_explicit_bg10_retry(self.repo.state())
        self.assertEqual(len(calls),1)
        self.s._explicit_bg10_preclaim_signatures['a'*64]['checked_at']-=301
        await self.s._observe_explicit_bg10_retry(self.repo.state())
        self.assertEqual(len(calls),2)
