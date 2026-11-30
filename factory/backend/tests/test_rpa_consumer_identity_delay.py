"""Mock official state and virtual time only; all entries live in temporary roots."""
import copy
import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.integrations import rpa_probe as probe
from app.integrations import shadowbot_runtime_repair as runtime


class EmptyNameConsumerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.home=self.root/'home';self.factory=self.root/'factory';self.storage=self.root/'storage'
        self.expected=self.factory/'scripts/shadowbot_factory_task.py';self.expected.parent.mkdir(parents=True)
        self.expected.write_text('ISOLATED_FACTORY_ENTRY_ONLY')
        self.installed=self.home/'Library/Application Support/Shadowbot/users/955756821028474882/apps'/runtime.APP_ID/'xbot_robot/factory_task.py'
        self.installed.parent.mkdir(parents=True);self.installed.write_bytes(self.expected.read_bytes())
        self.entry_sha=hashlib.sha256(self.expected.read_bytes()).hexdigest()
        self.running={'appId':runtime.APP_ID,'appName':'','taskId':'same-official-task'}
        self.accepted={'status':'START_ACCEPTED','app_id':runtime.APP_ID,'action':'START_FACTORY_CONSUMER','paid_requests':0,
            'result':{'accepted':True,'taskId':self.running['taskId']}}
        self.receipt=self.storage/'rpa/consumer-repair.json';self.receipt.parent.mkdir(parents=True);self.save()
        self.calls=[];self.prepared=[]

    def save(self):self.receipt.write_text(json.dumps(self.accepted))

    def request(self,method,path,body=None):
        self.calls.append((method,path,body))
        self.assertEqual((method,path),('GET','/api/v1/system/state'))
        return {'loggedIn':True,'task':{'running':self.running,'queueLength':0}}

    def repair(self,**kwargs):
        from types import SimpleNamespace
        with patch.object(runtime.Path,'home',return_value=self.home),patch.object(runtime,'FACTORY_ENTRY_SHA256',self.entry_sha):
            return runtime.ensure_factory_consumer(self.storage,self.factory,'business-task',client=SimpleNamespace(request=self.request),
                probe_only=True,prepare_probe=lambda **options:self.prepared.append(options),**kwargs)

    def test_accepted_exact_empty_name_loop_gets_only_unpaid_probe_without_post(self):
        before=self.receipt.read_bytes();result=self.repair()
        self.assertTrue(result['observe_probe']);self.assertEqual(result['paid_requests'],0)
        self.assertEqual(self.prepared,[{'consumer_running':True}]);self.assertEqual(len(self.calls),1)
        proof=result['consumer_identity'];self.assertEqual(proof['task_id'],self.running['taskId'])
        self.assertEqual(proof['entry_sha256'],self.entry_sha);self.assertEqual(proof['receipt_sha256'],hashlib.sha256(before).hexdigest())
        self.assertEqual(before,self.receipt.read_bytes());self.assertFalse(any(method=='POST'for method,_,_ in self.calls))

    def test_nonempty_other_name_missing_name_and_other_app_are_never_accepted(self):
        for field,value in [('appName','Another app'),('appName',None),('appName',[]),('appId','other'),('taskId','other-task'),('taskId','')]:
            with self.subTest(field=field,value=value):
                self.running={'appId':runtime.APP_ID,'appName':'','taskId':'same-official-task'};self.running[field]=value
                self.calls=[];self.prepared=[];result=self.repair()
                self.assertEqual(result['error_code'],'RPA_TASK_ALREADY_RUNNING');self.assertEqual(self.prepared,[])
                self.assertTrue(all(method=='GET'for method,_,_ in self.calls))

    def test_missing_or_unknown_or_mismatched_start_evidence_never_delivers_probe(self):
        original=copy.deepcopy(self.accepted)
        cases=[('status','START_REQUESTED'),('app_id','other'),('action','OTHER'),('paid_requests',1),('paid_requests',False)]
        for key,value in cases:
            with self.subTest(key=key,value=value):
                self.accepted=copy.deepcopy(original);self.accepted[key]=value;self.save();self.prepared=[]
                self.assertEqual(self.repair()['error_code'],'RPA_TASK_ALREADY_RUNNING');self.assertEqual(self.prepared,[])
        for result in ({'accepted':True,'taskId':'other'}, {'accepted':False,'taskId':'same-official-task'}, {'accepted':True},
                       {'accepted':True,'taskId':'same-official-task','appId':'other'}):
            self.accepted=copy.deepcopy(original);self.accepted['result']=result;self.save();self.prepared=[]
            self.assertEqual(self.repair()['error_code'],'RPA_TASK_ALREADY_RUNNING');self.assertEqual(self.prepared,[])
        self.receipt.unlink();self.assertEqual(self.repair()['error_code'],'RPA_TASK_ALREADY_RUNNING')
        self.receipt.write_text('{bad');self.assertEqual(self.repair()['error_code'],'RPA_TASK_ALREADY_RUNNING')

    def test_both_entries_must_match_known_hash_not_just_each_other(self):
        for which in ('project','installed','both'):
            with self.subTest(which=which):
                self.expected.write_text('ISOLATED_FACTORY_ENTRY_ONLY');self.installed.write_bytes(self.expected.read_bytes())
                for path in ([self.expected,self.installed]if which=='both'else[self.expected if which=='project'else self.installed]):path.write_text('OTHER_ISOLATED_ENTRY')
                self.prepared=[];result=self.repair()
                self.assertEqual(result['error_code'],'RPA_FACTORY_ENTRY_CHANGED');self.assertEqual(self.prepared,[])
                self.assertFalse(any(method=='POST'for method,_,_ in self.calls))

    def test_symlinked_receipt_and_entry_do_not_create_name_exception(self):
        data=self.receipt.read_bytes();self.receipt.unlink();target=self.root/'other-receipt.json';target.write_bytes(data);self.receipt.symlink_to(target)
        self.assertEqual(self.repair()['error_code'],'RPA_TASK_ALREADY_RUNNING');self.assertEqual(self.prepared,[])
        self.receipt.unlink();self.receipt.write_bytes(data);data=self.installed.read_bytes();self.installed.unlink()
        target=self.root/'other-entry.py';target.write_bytes(data);self.installed.symlink_to(target)
        self.assertEqual(self.repair()['error_code'],'RPA_FACTORY_ENTRY_CHANGED');self.assertEqual(self.prepared,[])

    def test_unresolved_business_still_blocks_even_verified_empty_name(self):
        queue=self.storage/'rpa/rpa_queue';queue.mkdir();directory=self.storage/'rpa/backgrounds/old/BG01';directory.mkdir(parents=True)
        request=directory/'background_image_request.json';request.write_text(json.dumps({'action':'generate','identity':'a'*64,'execution_id':'b'*32}))
        (queue/('b'*32+'.json')).write_text(json.dumps({'request_path':str(request),'identity':'a'*64,'execution_id':'b'*32}))
        before=request.read_bytes();result=self.repair()
        self.assertEqual(result['error_code'],'RPA_BUSINESS_REQUEST_UNCONFIRMED');self.assertEqual(self.prepared,[]);self.assertEqual(self.calls,[])
        self.assertEqual(request.read_bytes(),before)


class DelayedProbeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.consumer=self.root/'consumer.py';self.consumer.write_text('ISOLATED_UNPAID_PROBE_CONSUMER')
        self.hash=hashlib.sha256(self.consumer.read_bytes()).hexdigest();self.url='https://chatgpt.com/c/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        self.clock=0.;self.epoch=time.time();self.deliver_at=None;self.delivered=False
        self.patches=[patch.object(probe,'CONSUMER_SHA256',self.hash),patch.object(probe.time,'time',side_effect=lambda:self.epoch+self.clock),
            patch.object(probe.time,'monotonic',side_effect=lambda:self.clock),patch.object(probe.time,'sleep',side_effect=self.sleep)]
        for context in self.patches:context.start();self.addCleanup(context.stop)
        self.initial=probe.create_probe(self.root,self.url,self.consumer);self.request_path=Path(self.initial['request_path']);self.request=json.loads(self.request_path.read_text())

    def sleep(self,seconds):
        self.clock+=seconds
        if self.deliver_at is not None and self.clock>=self.deliver_at and not self.delivered:self.respond()

    def respond(self):
        request=self.request;claim={key:request[key]for key in ('identity','execution_id')}
        claim.update(request_path=str(self.request_path),claimed_at=self.epoch+self.clock)
        probe.write_json(self.root/'rpa/rpa_queue'/(request['execution_id']+'.claim.json'),claim)
        path=Path(request['response_path']);probe.write_json(path,{'identity':request['identity'],'execution_id':request['execution_id'],'status':'completed',
            'snapshot':{'url':self.url,'page_alerts':[],'buttons':[],'editors':[{'tag':'DIV','id':'','role':'textbox','editable':'true','label':'询问 ChatGPT','input_text':'','disabled':False}]}})
        os.utime(path,(self.epoch+self.clock,self.epoch+self.clock));self.delivered=True

    def test_default_covers_real_17_second_delay_without_second_probe(self):
        self.deliver_at=17.457;result=probe.refresh_probe(self.root,self.url,self.consumer)
        self.assertEqual(result['status'],'READY');self.assertGreaterEqual(self.clock,17.457);self.assertLess(self.clock,18)
        self.assertEqual(result['execution_id'],self.initial['execution_id']);self.assertEqual(result['paid_requests'],0)
        self.assertEqual(len(list((self.root/'rpa/probes').iterdir())),1)

    def test_response_after_short_wait_is_consumed_from_original_ticket(self):
        first=probe.refresh_probe(self.root,self.url,self.consumer,wait_s=5)
        self.assertFalse(first['ok']);self.assertEqual(first['execution_id'],self.initial['execution_id'])
        self.deliver_at=17.457;second=probe.refresh_probe(self.root,self.url,self.consumer)
        self.assertEqual(second['status'],'READY');self.assertEqual(second['execution_id'],self.initial['execution_id'])
        before=self.request_path.read_bytes();self.clock+=10
        late=probe.refresh_probe(self.root,self.url,self.consumer,wait_s=0)
        self.assertEqual(late['status'],'READY');self.assertEqual(late['execution_id'],self.initial['execution_id']);self.assertEqual(self.request_path.read_bytes(),before)
        self.assertEqual(len(list((self.root/'rpa/probes').iterdir())),1)

    def test_explicit_wait_is_bounded_inside_parent_30_second_deadline(self):
        result=probe.refresh_probe(self.root,self.url,self.consumer,wait_s=9999)
        self.assertFalse(result['ok']);self.assertGreaterEqual(self.clock,25);self.assertLess(self.clock,25.3)
        self.assertEqual(result['execution_id'],self.initial['execution_id']);self.assertEqual(len(list((self.root/'rpa/probes').iterdir())),1)
