"""Only an explicitly refused idle download intent permits web maintenance.

All tickets/SQLite/API replies are isolated fixtures. No consumer or provider is
started, and maintenance never resolves the UNKNOWN receipt or consumes a permit.
"""
import copy
import hashlib
import json
import sqlite3
import unittest
from unittest.mock import Mock, patch

import test_launcher_late_download as base
from app.integrations import shadowbot_runtime_repair as runtime
from app.integrations.background_download_repair import permit_bound_download


class RefusedDownloadMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.fixture=base.LauncherLateDownloadTests('runTest');self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        f=self.fixture
        self.root,self.storage,self.run,self.db=f.root,f.storage,f.run,f.database
        self.proof=f.fixture.proof();permit_bound_download(self.proof)
        self.directory=f.fixture.directory
        self.binding={'version':'late-bound-background-v1','task_id':'unit-task','run_id':self.run['id'],
            'batch_id':'batch','queue_id':'queue','cursor':0,'person_asset_id':'person','rgb_sha256':'b'*64,
            'alpha_sha256':'c'*64,'manifest_sha256':'d'*64,'source_asset_id':'source',
            'source_sha256':hashlib.sha256(f.fixture.fixture.source.read_bytes()).hexdigest(),
            'ordinary_review_id':None,'manual_review_id':'human-review','prompt_id':self.proof['prompt_id'],
            **{k:self.proof[k] for k in base.late_fixtures.desktop.LATE_DOWNLOAD_PROOF_KEYS}}
        self.intent={'status':'PENDING','run_id':self.run['id'],'person_asset_id':'person',
            'prompt_id':self.proof['prompt_id'],'identity':self.proof['identity'],
            'execution_id':self.proof['execution_id'],'requested_at':'2026-11-02T04:00:00+00:00',
            'late_download_binding':self.binding}
        self.refusal={'action':'RECOVER_BOUND_BACKGROUND','run_id':self.run['id'],'stage':'background',
            'status':'READY_TO_REPAIR','error_code':'RPA_LATE_DOWNLOAD_CONSUMER_NOT_RUNNING',
            'accepted':False,'checked_at':'2026-11-02T04:01:00+00:00'}
        self.acceptance={'mode':'HUMAN_PERSON_ACCEPTANCE','review_id':'human-review','person_asset_id':'person',
            'person_sha256':self.binding['rgb_sha256'],'alpha_sha256':self.binding['alpha_sha256'],
            'manifest_sha256':self.binding['manifest_sha256'],'source_asset_id':'source',
            'source_sha256':self.binding['source_sha256']}
        self.context={'production':{'current_person_asset_id':'person','batch_id':'batch',
            'bound_download_recovery':self.intent,'one_click_repair':self.refusal,
            'manual_person_review':self.acceptance}}
        self.person_ref={'alpha_sha256':self.binding['alpha_sha256'],'manifest_sha256':self.binding['manifest_sha256'],
            'source_asset_id':'source','source_sha256':self.binding['source_sha256']}
        with sqlite3.connect(self.db) as c:
            c.execute('CREATE TABLE tasks(id TEXT,status TEXT,current_stage TEXT,execution_mode TEXT,context TEXT)')
            c.execute('INSERT INTO tasks VALUES(?,?,?,?,?)',('unit-task','WAITING_MANUAL','background','integration',json.dumps(self.context)))
            c.execute('CREATE TABLE video_assets(id TEXT,task_id TEXT,type TEXT,status TEXT,registry_status TEXT,sha256 TEXT,legacy_reference TEXT)')
            c.execute('INSERT INTO video_assets VALUES(?,?,?,?,?,?,?)',('person','unit-task','person','approved','registered',self.binding['rgb_sha256'],json.dumps(self.person_ref)))
            c.execute('INSERT INTO video_assets VALUES(?,?,?,?,?,?,?)',('source','unit-task','source','READY','registered',self.binding['source_sha256'],'{}'))
            c.execute('CREATE TABLE reviews(id TEXT,task_id TEXT,asset_id TEXT,status TEXT)')
            c.execute('INSERT INTO reviews VALUES(?,?,?,?)',('human-review','unit-task','person','approved'))
        self.client=Mock();self.client.request.return_value={'loggedIn':True,'task':{'running':None,'queueLength':0}}
        self.runtime_patch=patch.object(base.launcher,'_late_download_maintenance_runtime',return_value=runtime,create=True)
        self.runtime_patch.start();self.addCleanup(self.runtime_patch.stop)
        self.client_patch=patch.object(runtime,'ShadowbotLocalClient',return_value=self.client)
        self.client_patch.start();self.addCleanup(self.client_patch.stop)

    def save_context(self):
        with sqlite3.connect(self.db) as c:c.execute('UPDATE tasks SET context=?',(json.dumps(self.context),))

    def allowed(self):
        return base.launcher.stopped_late_download_receipt(self.run,database=self.db)

    def test_exact_refused_intent_and_official_idle_state_allow_maintenance_without_mutation(self):
        before={p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()}
        db_before=hashlib.sha256(self.db.read_bytes()).hexdigest()
        self.assertTrue(self.allowed());self.assertEqual(base.launcher.active_work(self.db),[])
        self.assertEqual(before,{p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()})
        self.assertEqual(db_before,hashlib.sha256(self.db.read_bytes()).hexdigest())
        self.assertTrue(all(call.args==('GET','/api/v1/system/state') for call in self.client.request.call_args_list))

    def test_pending_intent_without_exact_later_refusal_is_never_a_maintenance_proof(self):
        original=copy.deepcopy(self.refusal)
        for changes in ({'accepted':True},{'accepted':0},{'action':'CONTINUE'}, {'run_id':'other'},
                        {'status':'RUNNING'},{'error_code':'RPA_START_RESULT_UNKNOWN'},
                        {'checked_at':self.intent['requested_at']},{'checked_at':'unknown'}):
            with self.subTest(changes=changes):
                self.context['production']['one_click_repair']={**original,**changes};self.save_context()
                self.assertFalse(self.allowed())

    def test_official_state_must_explicitly_prove_login_empty_running_and_zero_queue(self):
        for state in ({},{'loggedIn':True},{'loggedIn':False,'task':{'running':None,'queueLength':0}},
                      {'loggedIn':1,'task':{'running':None,'queueLength':0}},
                      {'loggedIn':True,'task':{'queueLength':0}},
                      {'loggedIn':True,'task':{'running':None}},
                      {'loggedIn':True,'task':{'running':{},'queueLength':0}},
                      {'loggedIn':True,'task':{'running':None,'queueLength':False}},
                      {'loggedIn':True,'task':{'running':None,'queueLength':1}}):
            with self.subTest(state=state):
                self.client.request.return_value=state;self.assertFalse(self.allowed())
        self.client.request.side_effect=OSError('offline');self.assertFalse(self.allowed())

    def test_current_task_person_review_and_material_binding_remain_required(self):
        original=copy.deepcopy(self.context)
        for field,value in [('status','CONSUMED'),('run_id','other'),('execution_id','f'*32),('person_asset_id','other')]:
            self.context=copy.deepcopy(original);self.context['production']['bound_download_recovery'][field]=value
            self.save_context();self.assertFalse(self.allowed(),field)
        for field in ('person_asset_id','rgb_sha256','alpha_sha256','manifest_sha256','source_asset_id','source_sha256','manual_review_id','prompt_turn_key'):
            self.context=copy.deepcopy(original);self.context['production']['bound_download_recovery']['late_download_binding'][field]='foreign'
            self.save_context();self.assertFalse(self.allowed(),field)
        self.context=copy.deepcopy(original);self.save_context()
        with sqlite3.connect(self.db) as c:c.execute("UPDATE reviews SET status='rejected'")
        self.assertFalse(self.allowed())

    def test_either_permit_changed_or_additional_claim_or_image_keeps_stop_blocked(self):
        for name in ('one_click_download_repair.json','late_bound_download_intent.json'):
            path=self.directory/name;original=path.read_bytes();row=json.loads(original);row['paid_requests']=1
            path.write_text(json.dumps(row));self.assertFalse(self.allowed());path.write_bytes(original)
        claim=self.fixture.fixture.queue/(self.proof['execution_id']+'.download-recovery-new.claim.json')
        claim.write_text('{}');self.assertFalse(self.allowed());claim.unlink()
        image=self.directory/'background.png';image.write_bytes(b'image');self.assertFalse(self.allowed());image.unlink()
        with patch.object(base.launcher,'process_exited',return_value=False):self.assertFalse(self.allowed())

    def test_unresolved_consumer_start_and_other_unknowns_still_prevent_maintenance(self):
        receipt=self.storage/'rpa/consumer-repair.json'
        for status in ('START_REQUESTED','UNKNOWN','START_RESULT_UNKNOWN'):
            receipt.write_text(json.dumps({'status':status}));self.assertFalse(self.allowed(),status)
        receipt.unlink()
        with sqlite3.connect(self.db) as c:
            self.fixture.insert(c,{**self.run,'id':'other','provider':'PaidVisionProvider'})
        self.assertTrue(base.launcher.active_work(self.db))

    def test_other_unconfirmed_file_ticket_blocks_even_without_a_database_run(self):
        other=self.storage/'rpa/backgrounds/other-task'/('f'*64)/'BG01'
        other.mkdir(parents=True)
        execution='9'*32
        request={**self.fixture.fixture.request,'execution_id':execution,
            'response_path':str(other/'rpa_response.json'),'download_dir':str(other)}
        path=other/'background_image_request.json';path.write_text(json.dumps(request))
        (other/'rpa_response.json').write_text(json.dumps({'identity':request['identity'],
            'execution_id':execution,'status':'failed','error':'unknown'}))
        (self.storage/'rpa/rpa_queue'/(execution+'.json')).write_text(json.dumps({
            'identity':request['identity'],'execution_id':execution,'request_path':str(path)}))
        self.assertFalse(self.allowed())


if __name__=='__main__':unittest.main()
