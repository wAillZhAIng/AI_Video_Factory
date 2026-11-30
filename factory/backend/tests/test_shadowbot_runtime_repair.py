"""UNIT_ONLY official-local-API repair contracts; no real browser or paid calls."""
import json
from pathlib import Path
import tempfile
from unittest.mock import Mock, patch
import unittest

from app.integrations.shadowbot_runtime_repair import APP_ID, APP_NAME, ShadowbotRejected, ensure_factory_consumer


class ShadowbotRuntimeRepairTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name);self.factory=self.home/'Factory';self.storage=self.factory/'storage'
        self.expected=self.factory/'scripts/shadowbot_factory_task.py';self.expected.parent.mkdir(parents=True)
        self.expected.write_text('UNIT_ONLY_CONSUMER')
        self.installed=self.home/'Library/Application Support/Shadowbot/users/955756821028474882/apps'/APP_ID/'xbot_robot/factory_task.py'
        self.installed.parent.mkdir(parents=True);self.installed.write_bytes(self.expected.read_bytes())
        replacement=patch('app.integrations.shadowbot_runtime_repair.Path.home',return_value=self.home)
        replacement.start();self.addCleanup(replacement.stop)
        installed=patch('app.integrations.shadowbot_runtime_repair._installed_entry',return_value=self.installed)
        installed.start();self.addCleanup(installed.stop)
        self.state={'loggedIn':True,'task':{'running':None,'queueLength':0},'rendererWindows':[{'page':'pages/Studio'}]}
        self.client=Mock()
        self.client.request.side_effect=self.request
        self.calls=[]

    def request(self,method,path,body=None):
        self.calls.append((method,path,body))
        if path=='/api/v1/system/state':return self.state
        if path=='/api/v1/operator/app/current':return {'appId':APP_ID,'name':APP_NAME}
        if path=='/api/v1/tasks':return {'accepted':True,'taskId':'unit-consumer'}
        return {}

    def run_repair(self):
        return ensure_factory_consumer(self.storage,self.factory,'unit-current-task',client=self.client)

    def test_own_app_is_saved_synchronized_then_run_as_main_flow(self):
        result=self.run_repair()
        self.assertTrue(result['started']);self.assertFalse(result['ready'])
        self.assertEqual([row[1] for row in self.calls],['/api/v1/system/state','/api/v1/operator/app/current',
            '/api/v1/operator/app/current/save','/api/v1/operator/app/current/sync-close','/api/v1/tasks'])
        self.assertEqual(self.calls[-1][2],{'appId':APP_ID,'appType':'developed','inputs':{}})
        receipt=json.loads((self.storage/'rpa/consumer-repair.json').read_text())
        self.assertEqual(receipt['paid_requests'],0)

    def test_foreign_application_is_never_saved_closed_or_started(self):
        original=self.request
        self.client.request.side_effect=lambda m,p,b=None: {'appId':'other-app','name':'Other'} if p.endswith('/current') else original(m,p,b)
        result=self.run_repair()
        self.assertEqual(result['error_code'],'RPA_OTHER_APP_EDITING')
        self.assertFalse(any(row[0]=='POST' for row in self.calls))

    def test_existing_running_task_prevents_parallel_consumer(self):
        self.state['task']['running']={'taskId':'already-running'}
        self.assertEqual(self.run_repair()['error_code'],'RPA_TASK_ALREADY_RUNNING')
        self.assertFalse(any(row[0]=='POST' for row in self.calls))

    def test_factory_debugger_blocks_editor_calls_and_main_flow(self):
        self.state['rendererWindows'].append({'page':'pages/StudioDebugController'})
        result=self.run_repair()
        self.assertEqual(result['error_code'],'RPA_FACTORY_DEBUG_SESSION_ACTIVE')
        self.assertFalse(any(row[0]=='POST' for row in self.calls))

    def test_conflict_is_rechecked_without_a_second_close_or_a_parallel_start(self):
        def conflict(method,path,body=None):
            if path.endswith('/sync-close'):
                self.calls.append((method,path,body))
                self.state['rendererWindows'].append({'page':'pages/StudioDebugController'})
                raise ShadowbotRejected('RPA_LOCAL_API_REJECTED_4091')
            return self.request(method,path,body)
        self.client.request.side_effect=conflict
        self.assertEqual(self.run_repair()['error_code'],'RPA_FACTORY_DEBUG_SESSION_ACTIVE')
        self.assertEqual(sum(p.endswith('/sync-close') for _,p,_ in self.calls),1)
        self.assertFalse(any(p=='/api/v1/tasks' for _,p,_ in self.calls))

    def test_close_conflict_can_continue_only_after_second_idle_observation(self):
        def conflict(method,path,body=None):
            if path.endswith('/sync-close'):
                self.state['rendererWindows']=[]
                raise ShadowbotRejected('RPA_LOCAL_API_REJECTED_4091')
            return self.request(method,path,body)
        self.client.request.side_effect=conflict
        self.assertTrue(self.run_repair()['started'])
        self.assertEqual(sum(p=='/api/v1/system/state' for _,p,_ in self.calls),2)
        self.assertEqual(sum(p=='/api/v1/tasks' for _,p,_ in self.calls),1)

    def test_unknown_start_response_is_never_automatically_repeated(self):
        original=self.request
        def fail(method,path,body=None):
            if path=='/api/v1/tasks':raise TimeoutError('UNIT_ONLY unknown response')
            return original(method,path,body)
        self.client.request.side_effect=fail
        with self.assertRaises(TimeoutError):self.run_repair()
        self.assertEqual(json.loads((self.storage/'rpa/consumer-repair.json').read_text())['status'],'START_REQUESTED')
        self.calls=[];self.client.request.side_effect=original
        self.assertEqual(self.run_repair()['error_code'],'RPA_START_RESULT_UNKNOWN')
        self.assertFalse(any(row[0]=='POST' for row in self.calls))

    def test_changed_installed_entry_prevents_any_studio_mutation(self):
        self.installed.write_text('UNIT_ONLY_CHANGED')
        self.assertEqual(self.run_repair()['error_code'],'RPA_FACTORY_ENTRY_CHANGED')
        self.assertFalse(any(row[0]=='POST' for row in self.calls))

    def test_other_pending_generation_stays_preserved(self):
        directory=self.storage/'rpa/backgrounds/other-task/BG01';directory.mkdir(parents=True)
        request=directory/'background_image_request.json';request.write_text(json.dumps({'action':'generate','identity':'other','execution_id':'other'}))
        queue=self.storage/'rpa/rpa_queue';queue.mkdir()
        (queue/'other.json').write_text(json.dumps({'request_path':str(request)}))
        before=request.read_bytes()
        self.assertEqual(self.run_repair()['error_code'],'RPA_OTHER_PENDING_REQUEST')
        self.assertFalse(any(row[0]=='POST' for row in self.calls));self.assertEqual(before,request.read_bytes())
