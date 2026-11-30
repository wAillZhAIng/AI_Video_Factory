"""Only a canonically replayed consumed adoption excludes its two file tickets."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app.integrations import existing_background_adoption as contract
from app.integrations import factory_shadowbot_chatgpt as desktop
from app.integrations import shadowbot_runtime_repair as runtime


class RuntimeAdoptionQueueTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve();self.storage=self.root/'storage';self.queue=self.storage/'rpa/rpa_queue'
        self.queue.mkdir(parents=True);(self.root/'backend').mkdir()
        self.old='a'*32;self.new='b'*32;self.task='task-1'
        self.original=self.storage/'rpa/backgrounds'/self.task/'material/BG09/background_image_request.json'
        self.export=self.storage/'rpa/existing_image_adoptions'/self.task/self.new/'background_image_request.json'
        self.write_ticket(self.old,self.original,'c'*64,'failed')
        self.write_ticket(self.new,self.export,'d'*64,'READY',action='adopt_approved_existing_image')
        self.record={'status':'CONSUMED','confirmation_id':'confirmed','decision':'ADOPT_EXISTING_IMAGE','authority':'EXPLICIT_USER_CHOICE',
            'binding':{'task_id':self.task,'run_id':'original-run','batch_id':'original-batch','prompt_id':'prompt09','original_execution_id':self.old,
                'export_execution_id':self.new,'identity':'c'*64,'export_identity':'d'*64},
            'basis':{'request_path':str(self.original)},'export_request_path':str(self.export),
            'resolution':{'original_run_id':'original-run','original_execution_id':self.old,'export_execution_id':self.new,
                'image_asset_id':'background','adoption_key':'e'*64}}
        self.database=self.root/'backend/factory.db'
        with sqlite3.connect(self.database) as db:
            db.execute('CREATE TABLE tasks(id TEXT,status TEXT,current_stage TEXT,execution_mode TEXT,context TEXT)')
            db.execute('CREATE TABLE video_assets(id TEXT,task_id TEXT,legacy_reference TEXT,probe_metadata TEXT)')
            db.execute('CREATE TABLE reviews(id TEXT,task_id TEXT,issues TEXT)')
            db.execute('CREATE TABLE audit_logs(id TEXT,task_id TEXT)')
            db.execute('CREATE TABLE processing_runs(id TEXT,task_id TEXT,input_assets TEXT,output_assets TEXT)')
            db.execute('CREATE TABLE production_batches(id TEXT,task_ids TEXT,items TEXT,summary TEXT)')
            db.execute('CREATE TABLE prompts(id TEXT,task_id TEXT,status TEXT)')
            db.execute('INSERT INTO tasks VALUES(?,?,?,?,?)',(self.task,'RUNNING','background','integration',self.context()))
            db.execute('INSERT INTO video_assets VALUES(?,?,?,?)',('person',self.task,'{"source_sha256":"real"}','{}'))
            db.execute('INSERT INTO reviews VALUES(?,?,?)',('human',self.task,'[]'))
            db.execute('INSERT INTO audit_logs VALUES(?,?)',('approved',self.task))
            db.execute('INSERT INTO processing_runs VALUES(?,?,?,?)',('original-run',self.task,'[]','[]'))
            db.execute('INSERT INTO production_batches VALUES(?,?,?,?)',('original-batch','["task-1"]','[]','{}'))
            db.execute('INSERT INTO prompts VALUES(?,?,?)',('prompt09',self.task,'READY'))
        p=patch.object(desktop,'FACTORY_ROOT',self.root);p.start();self.addCleanup(p.stop)

    def context(self):
        return json.dumps({'production':{'existing_background_adoption':self.record,'current_person_asset_id':'person'},
            'task_context':{'keyword':'original'},'person_serial_queues':[{'id':'original-queue'}],
            'ai_cutout':{'must_not_load':'x'*100000}})

    def save(self):
        with sqlite3.connect(self.database) as db:db.execute('UPDATE tasks SET context=?',(self.context(),))

    def write_ticket(self,execution,path,identity,status,action='generate'):
        path.parent.mkdir(parents=True,exist_ok=True)
        request={'execution_id':execution,'identity':identity,'action':action}
        path.write_text(json.dumps(request))
        (path.parent/'rpa_response.json').write_text(json.dumps({'status':status,'execution_id':execution,'identity':identity}))
        ticket={'execution_id':execution,'identity':identity,'request_path':str(path)}
        (self.queue/(execution+'.json')).write_text(json.dumps(ticket))
        (self.queue/(execution+'.claim.json')).write_text(json.dumps(ticket))

    def canonical(self,state,task,*,storage_root,verify_media=False):
        self.assertEqual(storage_root,self.storage)
        self.assertNotIn('ai_cutout',task['context'])
        self.assertEqual(task['context']['task_context'],{'keyword':'original'})
        self.assertEqual(state['assets'][0]['legacy_reference'],{'source_sha256':'real'})
        self.assertEqual(state['reviews'][0]['issues'],[])
        self.assertEqual(state['runs'][0]['id'],'original-run')
        self.assertEqual(state['batches'][0]['task_ids'],[self.task])
        self.assertEqual(task['context']['person_serial_queues'],[{'id':'original-queue'}])
        self.assertEqual(state['prompts'][0]['id'],'prompt09')
        return self.record['resolution']

    def test_consumed_canonical_adoption_excludes_only_original_and_its_independent_export(self):
        before={p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()}
        with patch.object(contract,'reconciled_existing_background',side_effect=self.canonical,create=True) as verify:
            self.assertIsNone(runtime.unresolved_business_tickets(self.storage))
        verify.assert_called_once()
        self.assertEqual(before,{p:p.read_bytes() for p in self.storage.rglob('*') if p.is_file()})

    def test_pending_missing_or_rejected_canonical_proof_never_excludes_unknown(self):
        for status in ('PENDING_CAPTURE','UNKNOWN','FAILED'):
            with self.subTest(status=status):
                self.record['status']=status;self.save()
                with patch.object(contract,'reconciled_existing_background',return_value=self.record['resolution'],create=True) as verify:
                    self.assertEqual(runtime.unresolved_business_tickets(self.storage),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
                verify.assert_not_called()
        self.record['status']='CONSUMED';self.save()
        for result in (None,{}):
            with patch.object(contract,'reconciled_existing_background',return_value=result,create=True):
                self.assertEqual(runtime.unresolved_business_tickets(self.storage),'RPA_BUSINESS_REQUEST_UNCONFIRMED')

    def test_other_unknown_and_orphan_claim_keep_global_guard_closed(self):
        with patch.object(contract,'reconciled_existing_background',side_effect=self.canonical,create=True):
            other='f'*32;path=self.storage/'rpa/backgrounds/other/material/BG01/background_image_request.json'
            self.write_ticket(other,path,'0'*64,'failed')
            self.assertEqual(runtime.unresolved_business_tickets(self.storage),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
            (self.queue/(other+'.json')).unlink()
            self.assertEqual(runtime.unresolved_business_tickets(self.storage),'RPA_QUEUE_IDENTITY_INVALID')

    def test_same_execution_foreign_request_path_or_identity_is_not_excluded(self):
        with patch.object(contract,'reconciled_existing_background',side_effect=self.canonical,create=True):
            moved=self.storage/'rpa/backgrounds/task-1/other/BG09/background_image_request.json'
            self.write_ticket(self.old,moved,'c'*64,'failed')
            self.assertEqual(runtime.unresolved_business_tickets(self.storage),'RPA_BUSINESS_REQUEST_UNCONFIRMED')


if __name__=='__main__':unittest.main()
