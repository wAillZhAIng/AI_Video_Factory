import hashlib,json,unittest
from types import SimpleNamespace
from unittest.mock import Mock,patch,AsyncMock
from app.integrations import factory_shadowbot_chatgpt as h
from app.integrations.production_service import ProductionService
from test_system_page_one_click_recovery import SystemOriginalProofTests

class HistoryHoldFixture(SystemOriginalProofTests):
    def setup_history(self):
        self.prep(); old=(self.directory/'rpa_response.json').read_bytes();sha=hashlib.sha256(old).hexdigest();(self.directory/('rpa_response_presubmit_'+sha[:16]+'.json')).write_bytes(old)
        fingerprint='9389dab0e1c5';req=self.request;path=self.directory/'background_image_request.json'
        self.write('rpa_response.json',{'identity':req['identity'],'execution_id':req['execution_id'],'status':'failed','handler_fingerprint':fingerprint,'recovery':'before_submit','budget_reservation_reused':True,'error':'UNKNOWN_EXTERNAL_REQUEST: 固定对话历史未确认或已有相同提示词；未再次发送'})
        self.write('one_click_download_repair.json',{'identity':req['identity'],'execution_id':req['execution_id'],'handler_fingerprint':fingerprint,'action':'resume_before_submit','source_response_sha256':sha,'paid_requests':0})
        queue=self.storage/'rpa/rpa_queue';claim={'identity':req['identity'],'execution_id':req['execution_id'],'request_path':str(path),'handler_fingerprint':fingerprint,'action':'resume_before_submit','paid_requests':0,'budget_reservation_reused':True}
        (queue/(req['execution_id']+'.presubmit-recovery.claim.json')).write_text(json.dumps(claim))
        self.task['context']['production']={'system_background_recovery':{'status':'PENDING','run_id':self.run['id'],'identity':req['identity'],'execution_id':req['execution_id'],'prompt_id':'prompt-unit','source_response_sha256':sha}}
    def test_exact_hold_is_read_only_and_preserves_original_claim(self):
        self.setup_history();files=list(self.directory.iterdir())+list((self.storage/'rpa/rpa_queue').iterdir());before={str(p):p.read_bytes() for p in files}
        proof=self.proof();self.assertTrue(proof['history_hold']);self.assertFalse(proof['completed']);self.assertEqual(before,{str(p):p.read_bytes() for p in files})
    def test_forged_or_late_submission_never_classified(self):
        self.setup_history();response=self.directory/'rpa_response.json';original=json.loads(response.read_text())
        for field,value in [('identity','bad'),('execution_id','bad'),('handler_fingerprint','bad'),('error','different'),('budget_reservation_reused',False)]:
            response.write_text(json.dumps({**original,field:value}));self.assertIsNone(self.proof())
        response.write_text(json.dumps(original));checkpoint=self.directory/'rpa_presubmit_checkpoint.json';checkpoint.write_text('{}');self.assertIsNone(self.proof())

class HistoryObservationTests(unittest.TestCase):
    def test_bounded_read_only_observation_never_infers_complete(self):
        page=Mock();legacy=Mock();req={'chatgpt_url':'https://chatgpt.com/c/id','instruction':'private text'}
        initial={'url':req['chatgpt_url'],'turn_count':1,'turn_keys':['private-turn'],'instruction_count':0}
        result=h._observe_history_without_submission(page,legacy,req,initial,wait_seconds=0)
        self.assertEqual(result['history_complete'],'UNVERIFIED');self.assertEqual(result['samples'][0]['turn_count'],1);self.assertNotIn('private',json.dumps(result));self.assertEqual(result['paid_requests'],0);page.execute_javascript.assert_not_called();page.click.assert_not_called()
    def test_later_partial_dom_still_unverified(self):
        page=Mock();legacy=Mock();legacy.SNAPSHOT='snap';req={'chatgpt_url':'https://chatgpt.com/c/id','instruction':'private'}
        first={'url':req['chatgpt_url'],'turn_count':0,'turn_keys':[],'instruction_count':0};second={**first,'turn_count':4,'turn_keys':['x']}
        page.execute_javascript.side_effect=lambda script,argument=None: json.dumps(second if script==h.CHECK_UNSUBMITTED else {'editors':[],'buttons':[]})
        with patch.object(h,'_business_page_guard'),patch.object(h.time,'sleep'),patch.object(h.time,'monotonic',side_effect=[0,0,0,1,2,3,4,5,6,7,8]):result=h._observe_history_without_submission(page,legacy,req,first,wait_seconds=2)
        self.assertEqual(result['history_complete'],'UNVERIFIED');self.assertGreaterEqual(len(result['samples']),2);self.assertEqual(result['samples'][-1]['turn_count'],4)

class DispatcherTests(unittest.IsolatedAsyncioTestCase):
    async def test_history_hold_remains_diagnostic_when_background_run_is_not_latest(self):
        service=ProductionService.__new__(ProductionService);service.settings=SimpleNamespace();task={'id':'task','status':'FAILED','context':{'production':{}}}
        run={'id':'run','task_id':'task','stage':'background','provider':'BackgroundRPAAdapter','status':'failed','error_code':'LEGACY_STAGE_FAILED','created_at':'1'}
        later={'id':'new','task_id':'task','stage':'quality','status':'success','created_at':'2'};state={'tasks':[task],'runs':[run,later]}
        service.repository=SimpleNamespace(state=lambda:state);service._ai_cutout_repair_plan=Mock(return_value=None);proof={'history_hold':True}
        with patch('app.integrations.production_service.bound_download_proof',return_value=proof):plan=service._repair_plan('task')
        self.assertEqual(plan['action'],'DIAGNOSE_SYSTEM_HISTORY_HOLD');self.assertEqual(plan['run_id'],'run')

    async def test_diagnosis_revalidates_and_never_launches(self):
        service=ProductionService.__new__(ProductionService);service.settings=SimpleNamespace();task={'id':'task'};run={'id':'run'}
        service.repository=SimpleNamespace(state=lambda:{'tasks':[task],'runs':[run]});service.start=AsyncMock();proof={'history_hold':True,'identity':'x'};plan={'action':'DIAGNOSE_SYSTEM_HISTORY_HOLD','run_id':'run','download_proof':proof}
        with patch('app.integrations.production_service.bound_download_proof',return_value=proof):result=await service._apply_repair_plan('task',plan)
        self.assertEqual(result['status'],'WAITING_MANUAL');self.assertEqual(result['paid_requests'],0);service.start.assert_not_awaited()
        with patch('app.integrations.production_service.bound_download_proof',return_value=None):result=await service._apply_repair_plan('task',plan)
        self.assertEqual(result['error_code'],'RPA_HISTORY_EVIDENCE_CHANGED');service.start.assert_not_awaited()
