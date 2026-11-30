"""Isolated recovery contracts; no image requests or production DB changes."""
import copy
import unittest
from unittest.mock import Mock,AsyncMock
import test_deferred_production_continue as deferred_fixtures
from test_real_review import ReviewFixture

class BackgroundExpansionRepairTests(ReviewFixture,unittest.IsolatedAsyncioTestCase):
    first_fixture=deferred_fixtures.DeferredProductionContinueTests.first_fixture
    async def asyncSetUp(self):
        await deferred_fixtures.DeferredProductionContinueTests.asyncSetUp(self)
        self.production._external_authorization=Mock(return_value={'ready':True})
        self.repository.mutate(lambda s:s.update(prompts=[{'id':f'prompt-{n:02d}','task_id':'unit-task','ordinal':n,'status':'READY'} for n in range(1,21)]))
        original=self.production._asset
        self.production._asset=Mock(side_effect=lambda t,k,p=None,**kw:original(t,k,p,**kw) if k=='person' else None)
    def history(self):
        self.repository.mutate(lambda s:s['batches'].append({'id':'paused-history','status':'PAUSED','task_ids':['historical'],
            'items':[{'task_id':'historical','status':'PAUSED','stage':'cutout'}],'active_task_id':None,'summary':{'preserve':True}}))
        return copy.deepcopy(self.repository.state()['batches'][0])
    async def test_one_click_uses_new_batch_and_preserves_paused_history(self):
        before=self.history()
        plan=self.production.repair_plan('unit-task')
        self.assertEqual(plan['action'],'CONTINUE_APPROVED_BACKGROUNDS')
        self.assertEqual(plan['pending_ordinals'],list(range(2,21)))
        result=await self.production.repair('unit-task')
        self.assertTrue(result['accepted']);self.assertNotEqual(result['batch_id'],'paused-history')
        self.assertEqual(self.repository.state()['batches'][0],before)
        self.assertEqual(self.repository.state()['batches'][1]['task_ids'],['unit-task'])
        again=await self.production.repair('unit-task')
        self.assertFalse(again.get('accepted',False));self.assertEqual(len(self.repository.state()['batches']),2)
    async def test_implicit_review_still_does_not_join_paused_history(self):
        before=self.history();result=await self.production.continue_task('unit-task')
        self.assertEqual(result['reason'],'OTHER_BATCH_PAUSED');self.assertEqual(self.repository.state()['batches'],[before])
    async def test_tampered_first_media_blocks_isolated_expansion(self):
        before=self.history()
        asset=next(a for a in self.repository.state()['assets'] if a['id']=='unit-composition-01')
        from pathlib import Path
        Path(asset['storage_path']).write_bytes(b'tampered fixture')
        result=await self.production.continue_task('unit-task',stage='background',explicit=True)
        self.assertFalse(result.get('accepted',False));self.assertEqual(self.repository.state()['batches'],[before])
    async def test_other_live_run_keeps_serial_execution(self):
        self.history();self.repository.mutate(lambda s:s['runs'].append({'id':'other','task_id':'another-task','stage':'background','status':'running'}))
        plan=self.production.repair_plan('unit-task');self.assertEqual(plan['status'],'WAITING_QUEUE');self.assertFalse(plan['can_auto_repair'])
        result=await self.production.continue_task('unit-task',stage='background',explicit=True)
        self.assertEqual(result['reason'],'OTHER_TASK_RUNNING')
    async def test_resolved_local_history_does_not_mask_approved_handoff(self):
        self.repository.mutate(lambda s:s['runs'].extend([
            {'id':'old','task_id':'unit-task','stage':'person','status':'failed','error_code':'RuntimeError','finished_at':'2026-01-01'},
            {'id':'new','task_id':'unit-task','stage':'person','status':'success','finished_at':'2026-01-02'}]))
        self.assertEqual(self.production.repair_plan('unit-task')['action'],'CONTINUE_APPROVED_BACKGROUNDS')
    async def test_unknown_external_request_is_never_cleared_by_later_success(self):
        self.repository.mutate(lambda s:s['runs'].extend([
            {'id':'old','task_id':'unit-task','stage':'background','status':'failed','error_code':'UNKNOWN_EXTERNAL_REQUEST','finished_at':'2026-01-01'},
            {'id':'new','task_id':'unit-task','stage':'background','status':'success','finished_at':'2026-01-02'}]))
        p=self.production.repair_plan('unit-task');self.assertEqual(p['action'],'CONFIRM_EXTERNAL');self.assertFalse(p['can_auto_repair'])
    async def test_completed_twenty_variants_do_not_offer_generation(self):
        def ready(state):
            for n in range(2,21):
                for kind in ('background','compose'):
                    state['assets'].append({'id':kind+str(n),'task_id':'unit-task','type':kind,'registry_status':'registered','status':'READY',
                        'legacy_reference':{'prompt_id':f'prompt-{n:02d}','person_asset_id':self.person['id'],'background_asset_id':'background'+str(n)}})
        self.repository.mutate(ready)
        self.assertEqual(self.production.repair_plan('unit-task')['status'],'NONE')

if __name__=='__main__':unittest.main()
