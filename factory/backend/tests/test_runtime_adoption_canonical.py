"""Real SQLite + ACK/claims/ledger/capture replay; no SDK or provider calls."""
import hashlib
import copy
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from app.integrations import existing_background_adoption as contract
from app.integrations import factory_shadowbot_chatgpt as desktop
from app.integrations import shadowbot_runtime_repair as runtime
from test_existing_background_adoption import ExistingBackgroundAdoptionTests


def sha(data):return hashlib.sha256(data).hexdigest()


class CanonicalRuntimeAdoptionTests(unittest.TestCase):
    def setUp(self):
        self.f=ExistingBackgroundAdoptionTests('runTest');self.f.setUp();self.addCleanup(self.f.doCleanups)
        f=self.f;self.root=f.root.resolve();self.db=self.root/'backend/factory.db';self.db.parent.mkdir()
        (self.root/'config').mkdir();(self.root/'config/launcher.local.json').write_text(json.dumps(
            {'storage_root':str(self.root),'database_path':str(self.db)}))
        p=patch.object(desktop,'FACTORY_ROOT',self.root);p.start();self.addCleanup(p.stop)
        self.write(f.old_file.parent/'background_image.json',{})
        old_identity=sha(json.dumps({'instruction':f.text,'app_id':runtime.APP_ID},ensure_ascii=False,sort_keys=True).encode())
        req={'action':'generate','identity':old_identity,'execution_id':f.binding['original_execution_id'],
            'chatgpt_url':f.binding['conversation_url'],'instruction':f.text,'response_path':str(f.old_file.parent/'rpa_response.json'),
            'download_dir':str(f.old_file.parent)}
        self.write(f.old_file,req);self.write(f.old_file.parent/'background_image.json',dict(req,app_id=runtime.APP_ID))
        core={k:req[k] for k in ('identity','execution_id')};directory=f.old_file.parent
        self.write(directory/'rpa_response.json',dict(core,status='failed',error=desktop.IDENTITY_UNCONFIRMED+': UNIT_ONLY',recovery='download_only',paid_requests=0))
        self.write(directory/('rpa_response_'+req['execution_id']+'_download_control_failed.json'),dict(core,status='failed',error=desktop.IMAGE_TIMEOUT+': UNIT_ONLY'))
        self.write(directory/'rpa_submit_receipt.json',dict(core,status='acknowledged',conversation_url=req['chatgpt_url'],baseline_turn_keys=['baseline-1'],prompt_turn_key='old-turn'))
        self.write(directory/'rpa_presubmit_checkpoint.json',dict(core,status='verified_not_submitted',url=req['chatgpt_url'],instruction_count=0,turn_keys=['baseline-1']))
        self.write(directory/'rpa_ui_state.json',dict(core,status='submitted',conversation_url=req['chatgpt_url']))
        ticket=dict(core,request_path=str(f.old_file))
        for suffix in ('.json','.claim.json','.download-recovery.claim.json'):
            self.write(f.queue/(req['execution_id']+suffix),dict(ticket,action='resume_download_only',paid_requests=0) if 'download-recovery' in suffix else ticket)
        path,read=desktop.read_request(f.old_file)
        self.original=desktop.late_submitted_download_proof(path,read)
        self.assertIsNotNone(self.original)
        self.original['prompt_id']=f.binding['prompt_id']
        f.binding.update({k:self.original[k] for k in desktop.LATE_DOWNLOAD_PROOF_KEYS if k!='prompt_turn_key'})
        f.binding['export_identity']=desktop.approved_existing_image_identity(f.binding)
        new=desktop.build_approved_existing_image_request(f.binding,f.old_file,f.text,f.capture_dir)
        self.write(f.req_path,new)
        permit={k:new[k] for k in ('action','identity','execution_id','confirmation_id','task_id','prompt_id')}
        permit.update(schema='factory.approved-existing-image-permit.v1',binding=f.binding,paid_requests=0,request_sha256=sha(f.req_path.read_bytes()))
        self.write(f.permit_path,permit)
        claim={k:new[k] for k in ('action','identity','execution_id','confirmation_id','task_id','prompt_id')}
        claim.update(schema='factory.approved-existing-image-claim.v1',paid_requests=0,request_path=str(f.req_path),
            request_sha256=sha(f.req_path.read_bytes()),permit_path=str(f.permit_path),permit_sha256=sha(f.permit_path.read_bytes()))
        self.write(f.claim,claim)
        self.write(f.queue/(new['execution_id']+'.json'),{k:claim[k] for k in ('action','identity','execution_id','confirmation_id','task_id','prompt_id','request_path')})
        f.export.update(identity=new['identity'],claim_sha256=sha(f.claim.read_bytes()),request_sha256=sha(f.req_path.read_bytes()),
            permit_sha256=sha(f.permit_path.read_bytes()),capture_handler_sha256=sha(Path(desktop.__file__).read_bytes()),capture_policy=desktop.APPROVED_EXISTING_POLICY)
        self.response=f.capture_dir/'rpa_response.json';self.write(self.response,f.export)
        result=contract.validate_adoption(f.binding,self.original,f.export,f.image)
        raw,entry=contract.capture_original_ledger(self.root,self.original)
        snapshot=f.capture_dir/'original-ledger-snapshot.json';snapshot.write_bytes(raw)
        self.resolution={'schema':'factory.manual-external-retry-resolution.v1','original_run_id':'original-run',
            'original_execution_id':f.binding['original_execution_id'],'export_execution_id':f.binding['export_execution_id'],
            'image_asset_id':'adopted','image_sha256':f.export['image_sha256'],'adoption_key':result['adoption_key'],
            'response_path':str(self.response),'response_sha256':sha(self.response.read_bytes()),'validated_at':'2030-01-01T01:00:00Z',
            'ledger_snapshot_path':str(snapshot),'ledger_snapshot_sha256':sha(raw),'ledger_entry_sha256':entry}
        b=f.binding
        person={'id':'person','task_id':'task-1','type':'person','status':'approved','registry_status':'registered','sha256':b['rgb_sha256'],
            'legacy_reference':{k:b[k] for k in ('alpha_sha256','manifest_sha256','source_asset_id','source_sha256')}}
        source={'id':'source','task_id':'task-1','type':'source','status':'approved','registry_status':'registered','sha256':b['source_sha256']}
        first={'id':'first-composition','task_id':'task-1','type':'compose','status':'approved','registry_status':'registered','sha256':'7'*64}
        first_bg={'id':'first-background','task_id':'task-1','type':'background','status':'READY','registry_status':'registered','sha256':'9'*64}
        ref={k:self.resolution[k] for k in ('original_run_id','original_execution_id','export_execution_id','adoption_key','response_path','response_sha256')}
        ref['confirmation_id']=b['confirmation_id']
        image={'id':'adopted','task_id':'task-1','type':'background','status':'READY','registry_status':'registered',
            'sha256':f.export['image_sha256'],'source_system':'MANUAL_EXTERNAL_RETRY','storage_path':str(f.image),
            'legacy_reference':{'prompt_id':b['prompt_id'],'factory_fingerprint':'8'*64,'manual_external_retry':ref}}
        production={'current_person_asset_id':'person','manual_person_review':{'mode':'HUMAN_PERSON_ACCEPTANCE','review_id':'human-review',
            'person_asset_id':'person','person_sha256':b['rgb_sha256'],**{k:b[k] for k in ('alpha_sha256','manifest_sha256','source_asset_id','source_sha256')}},
            'first_composition':{'status':'PASS','human_review':'APPROVED','review_id':'first-review','person_asset_id':'person',
            'source_sha256':b['source_sha256'],'rgb_sha256':b['rgb_sha256'],'alpha_sha256':b['alpha_sha256'],
            'composition_asset_id':'first-composition','composition_sha256':'7'*64,'background_asset_id':'first-background','background_sha256':'9'*64},
            'existing_background_adoption':{'status':'CONSUMED','decision':'ADOPT_EXISTING_IMAGE','authority':'EXPLICIT_USER_CHOICE',
            'confirmation_id':b['confirmation_id'],'basis':{'request_path':str(f.old_file)},'binding':b,'resolution':self.resolution,
            'export_request_path':str(f.req_path),'capture_handler_sha256':f.export['capture_handler_sha256']}}
        item={k:b[k] for k in ('task_id','person_asset_id','rgb_sha256','alpha_sha256','source_asset_id','source_sha256','manual_review_id')}
        self.task={'id':'task-1','execution_mode':'integration','status':'RUNNING','current_stage':'background','context':{'production':production,
            'person_serial_queues':[{'id':'queue','cursor':1,'items':[item,{'task_id':'next'}]}]}}
        self.state={'tasks':[self.task],'assets':[person,source,first,first_bg,image],
            'runs':[{'id':'original-run','task_id':'task-1','stage':'background','provider':'BackgroundRPAAdapter','error_code':'UNKNOWN_EXTERNAL_REQUEST','status':'waiting_review'}],
            'batches':[{'id':'batch','task_ids':['task-1'],'items':[{'task_id':'task-1'}],'status':'RUNNING'}],
            'prompts':[{'id':'prompt-9','task_id':'task-1','status':'READY','ordinal':9}],
            'reviews':[{'id':'human-review','task_id':'task-1','asset_id':'person','status':'approved'},
                {'id':'first-review','task_id':'task-1','asset_id':'first-composition','status':'approved'}],
            'audits':[{'task_id':'task-1','action':'review.approve','entity_id':k} for k in ('human-review','first-review')]}
        self.assertIsNotNone(contract.reconciled_existing_background(self.state,self.task,storage_root=self.root))
        self.persist()

    @staticmethod
    def write(path,value):path.write_text(json.dumps(value))

    def persist(self):
        tables={'tasks':'tasks','assets':'video_assets','runs':'processing_runs','batches':'production_batches','prompts':'prompts','reviews':'reviews','audits':'audit_logs'}
        self.schemas=getattr(self,'schemas',{})
        with sqlite3.connect(self.db) as db:
            for key,table in tables.items():
                rows=self.state[key];columns=sorted(set().union(*(x.keys() for x in rows))) if rows else self.schemas[table][0]
                db.execute('DROP TABLE IF EXISTS '+table)
                types={c:('INTEGER' if any(type(x.get(c)) is int for x in rows) else 'TEXT') for c in columns}
                self.schemas[table]=(columns,types)
                db.execute('CREATE TABLE '+table+'('+','.join('"'+c+'" '+types[c] for c in columns)+')')
                for row in rows:
                    db.execute('INSERT INTO '+table+' VALUES('+','.join('?' for _ in columns)+')',
                        [json.dumps(row[c]) if isinstance(row.get(c),(dict,list)) else row.get(c) for c in columns])

    def test_actual_sqlite_canonical_replay_then_bg10_append_and_normal_claim(self):
        before={p:p.read_bytes() for p in self.f.old_file.parent.iterdir() if p.is_file()}
        self.assertIsNone(runtime.unresolved_business_tickets(self.root))
        ledger=json.loads(self.f.ledger.read_text());ledger['requests'].append({'family':'background','request_key':'task-1:key:BG10','status':'RESERVED','reserved_at':'2030-01-01T02:00:00Z'})
        self.write(self.f.ledger,ledger);self.assertIsNone(runtime.unresolved_business_tickets(self.root))
        directory=self.f.old_file.parent.parent/'BG10';directory.mkdir()
        text='UNIT_ONLY BG10';identity=sha(json.dumps({'instruction':text,'app_id':runtime.APP_ID},ensure_ascii=False,sort_keys=True).encode())
        request={'action':'generate','identity':identity,'execution_id':'9'*32,'instruction':text,'chatgpt_url':self.f.binding['conversation_url'],
            'response_path':str(directory/'rpa_response.json'),'download_dir':str(directory)}
        path=directory/'background_image_request.json';self.write(path,request);self.write(directory/'background_image.json',dict(request,app_id=runtime.APP_ID))
        self.write(self.f.queue/('9'*32+'.json'),dict(identity=identity,execution_id='9'*32,request_path=str(path)))
        self.assertEqual(runtime.unresolved_business_tickets(self.root),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
        self.assertEqual(Path(desktop.next_request(str(self.f.queue))).resolve(),path.resolve())
        self.assertEqual(before,{p:p.read_bytes() for p in self.f.old_file.parent.iterdir() if p.is_file()})

    def test_actual_replay_blocks_original_entry_and_current_approval_changes(self):
        self.assertIsNone(runtime.unresolved_business_tickets(self.root))
        raw=self.f.ledger.read_bytes();ledger=json.loads(raw);ledger['requests'][0]['status']='FAILED';self.write(self.f.ledger,ledger)
        self.assertEqual(runtime.unresolved_business_tickets(self.root),'RPA_BUSINESS_REQUEST_UNCONFIRMED')
        self.f.ledger.write_bytes(raw);self.state['reviews'][0]['status']='rejected';self.persist()
        self.assertEqual(runtime.unresolved_business_tickets(self.root),'RPA_BUSINESS_REQUEST_UNCONFIRMED')

    def test_preconsumption_gate_inside_sqlite_writer_transaction_excludes_only_verified_pair(self):
        self.task['context']['production']['existing_background_adoption']['status']='PENDING_CAPTURE'
        self.state['batches'][0]['status']='COMPLETED_WITH_ERRORS';self.persist()
        expected={'binding':self.f.binding,'original':self.original,'export_response':self.f.export}
        with sqlite3.connect(self.db,timeout=1) as writer:
            writer.execute("UPDATE tasks SET status='RUNNING'")
            self.assertIsNone(runtime.unresolved_business_tickets(self.root,allowed_completed_adoption=expected))
        extra=self.f.queue/('f'*32+'.claim.json');self.write(extra,{'identity':'f'*64,'execution_id':'f'*32,'request_path':str(self.f.old_file)})
        self.assertEqual(runtime.unresolved_business_tickets(self.root,allowed_completed_adoption=expected),'RPA_QUEUE_IDENTITY_INVALID')

    def test_capture_permission_rechecks_pause_reviews_materials_prompt_and_other_unknown_runs(self):
        self.task['context']['production']['existing_background_adoption']['status']='PENDING_CAPTURE'
        self.state['batches'][0]['status']='COMPLETED_WITH_ERRORS';self.persist()
        self.assertEqual(desktop._approved_existing_capture_permission(self.f.req_path)[2],self.f.binding)
        baseline=copy.deepcopy(self.state)
        mutations=(
            lambda s:s['tasks'][0].update(status='CANCELLED'),
            lambda s:s['batches'][0].update(status='PAUSED'),
            lambda s:s['batches'][0].update(status='RUNNING'),
            lambda s:s['reviews'][0].update(status='rejected'),
            lambda s:s['reviews'][1].update(status='pending'),
            lambda s:s['audits'].clear(),
            lambda s:s['assets'][0].update(sha256='f'*64),
            lambda s:s['assets'][0]['legacy_reference'].update(alpha_sha256='f'*64),
            lambda s:s['assets'][1].update(sha256='f'*64),
            lambda s:s['prompts'][0].update(status='FAILED'),
            lambda s:s['tasks'][0]['context']['production'].update(requested_action='pause'),
            lambda s:s['runs'].append({'id':'other-unknown','task_id':'task-1','stage':'background','provider':'BackgroundRPAAdapter','status':'failed','error_code':'UNKNOWN_EXTERNAL_REQUEST'}),
            lambda s:s['runs'].append({'id':'other-active','task_id':'task-1','stage':'background','provider':'BackgroundRPAAdapter','status':'running'}),
        )
        for index,mutation in enumerate(mutations):
            self.state=copy.deepcopy(baseline);mutation(self.state);self.persist()
            with self.subTest(index=index),self.assertRaises(ValueError):
                desktop._approved_existing_capture_permission(self.f.req_path)


if __name__=='__main__':unittest.main()
