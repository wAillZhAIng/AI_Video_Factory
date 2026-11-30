"""Only a proven, permitted original ticket may start its idle consumer."""
import hashlib
import json
from unittest.mock import patch

from app.integrations.shadowbot_runtime_repair import APP_ID, ensure_factory_consumer
from test_shadowbot_runtime_repair import ShadowbotRuntimeRepairTests


class LateDownloadIdleConsumerTests(ShadowbotRuntimeRepairTests):
    def setUp(self):
        super().setUp()
        self.proof={'late_bound_image_recovery':True,'request_path':str(self.storage/'rpa/backgrounds/unit-current-task/key/BG09/background_image_request.json')}
        self.verifier=lambda:True
        self.guard=patch('app.integrations.shadowbot_runtime_repair.unresolved_business_tickets',return_value=None)
        self.guard.start();self.addCleanup(self.guard.stop)
        self.entry=patch('app.integrations.shadowbot_runtime_repair.FACTORY_ENTRY_SHA256',hashlib.sha256(self.expected.read_bytes()).hexdigest())
        self.entry.start();self.addCleanup(self.entry.stop)
        for name,value in [('read_request',(None,{'chatgpt_url':'https://chatgpt.com/c/unit'})),('_configured_probe_conversation',True)]:
            mocked=patch('app.integrations.factory_shadowbot_chatgpt.'+name,return_value=value)
            mocked.start();self.addCleanup(mocked.stop)
    def run_late(self):
        self.state['rendererWindows']=[]
        return ensure_factory_consumer(self.storage,self.factory,'unit-current-task',client=self.client,
            expected_business_recovery=self.proof,verify_late_download=self.verifier)
    def test_idle_authorized_ticket_starts_exact_official_consumer_without_generation(self):
        result=self.run_late()
        self.assertTrue(result['started']);self.assertEqual(result['paid_requests'],0)
        posts=[call for call in self.calls if call[0]=='POST']
        self.assertEqual(posts,[('POST','/api/v1/tasks',{'appId':APP_ID,'appType':'developed','inputs':{}})])
        receipt=json.loads((self.storage/'rpa/consumer-repair.json').read_text())
        self.assertEqual(receipt['status'],'START_ACCEPTED');self.assertEqual(receipt['paid_requests'],0)
    def test_missing_or_changed_business_proof_never_starts(self):
        self.verifier=lambda:False
        result=self.run_late();self.assertFalse(result.get('started',False))
        self.assertFalse(any(x[0]=='POST' for x in self.calls))
    def test_absent_or_changed_final_proof_never_starts(self):
        self.verifier=None
        self.assertFalse(self.run_late().get('started',False))
        self.calls=[]
        answers=iter([True,False]);self.verifier=lambda:next(answers)
        self.assertFalse(self.run_late().get('started',False))
        self.assertFalse(any(x[0]=='POST' for x in self.calls))
    def test_fixed_conversation_mismatch_and_foreign_busy_slot_never_start(self):
        with patch('app.integrations.factory_shadowbot_chatgpt._configured_probe_conversation',return_value=False):
            self.assertFalse(self.run_late().get('started',False))
        self.state['task']['running']={'taskId':'other','appId':'foreign'}
        self.assertFalse(self.run_late().get('started',False))
        self.assertFalse(any(x[0]=='POST' for x in self.calls))
    def test_other_unresolved_ticket_never_starts(self):
        with patch('app.integrations.shadowbot_runtime_repair.unresolved_business_tickets',return_value='RPA_BUSINESS_REQUEST_UNCONFIRMED'):
            self.assertFalse(self.run_late().get('started',False))
        self.assertFalse(any(x[0]=='POST' for x in self.calls))
    def test_official_task_slot_changes_at_start_boundary_never_starts(self):
        calls=0
        def changed(method,path,body=None):
            nonlocal calls
            if path=='/api/v1/system/state':
                calls+=1
                if calls==2:return {'loggedIn':True,'task':{'running':{'taskId':'other'},'queueLength':0}}
            return self.request(method,path,body)
        self.client.request.side_effect=changed
        self.assertEqual(self.run_late()['error_code'],'RPA_TASK_ALREADY_RUNNING')
        self.assertFalse(any(x[0]=='POST' for x in self.calls))
    def test_entry_hash_must_match_pinned_identity_not_only_each_other(self):
        self.expected.write_text('both changed');self.installed.write_text('both changed')
        result=self.run_late();self.assertEqual(result['error_code'],'RPA_FACTORY_ENTRY_CHANGED')
        self.assertFalse(any(x[0]=='POST' for x in self.calls))
    def test_start_timeout_is_preserved_and_never_automatically_repeated(self):
        request=self.request
        def unknown(method,path,body=None):
            if path=='/api/v1/tasks':raise TimeoutError('unknown')
            return request(method,path,body)
        self.client.request.side_effect=unknown
        with self.assertRaises(TimeoutError):self.run_late()
        self.assertEqual(json.loads((self.storage/'rpa/consumer-repair.json').read_text())['status'],'START_REQUESTED')
        self.client.request.side_effect=request;self.calls=[]
        self.assertEqual(self.run_late()['error_code'],'RPA_START_RESULT_UNKNOWN')
        self.assertFalse(any(x[0]=='POST' for x in self.calls))
