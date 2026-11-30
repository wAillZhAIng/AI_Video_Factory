"""Isolated contracts for an explicitly adopted, independently generated image."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import struct
import zlib

from app.integrations.existing_background_adoption import validate_adoption, validate_capture_permission, capture_original_ledger, reconciled_existing_background
from unittest.mock import patch


def sha(data):return hashlib.sha256(data).hexdigest()

class ExistingBackgroundAdoptionTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);self.root=Path(temp.name)
        self.text='complete original instruction';self.norm=sha(self.text.encode())
        self.binding={'task_id':'task-1','run_id':'original-run','batch_id':'batch','queue_id':'queue','cursor':0,
            'prompt_id':'prompt-9','confirmation_id':'confirmation-unique','decision':'ADOPT_EXISTING_IMAGE',
            'person_asset_id':'person','rgb_sha256':'a'*64,'alpha_sha256':'b'*64,'manifest_sha256':'c'*64,
            'source_asset_id':'source','source_sha256':'d'*64,'manual_review_id':'human-review',
            'first_review_id':'first-review','conversation_url':'https://chatgpt.com/c/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
            'original_execution_id':'1'*32,'original_prompt_turn_key':'old-turn',
            'adopted_turn_key':'new-turn','instruction_sha256':self.norm,
            'export_identity':'4'*64,'export_execution_id':'5'*32}
        self.original={'identity':'2'*64,'execution_id':'1'*32,'prompt_id':'prompt-9','prompt_turn_key':'old-turn',
            'late_bound_image_recovery':True,'lookup_only':True,'completed':False,'baseline_turn_keys':['baseline-1'],
            **{k:'3'*64 for k in ('request_sha256','submit_receipt_sha256','presubmit_checkpoint_sha256',
                'source_response_sha256','original_claim_sha256','download_claim_sha256','reservation_ledger_sha256')},
            'reservation_key':'task-1:key:BG09','reservation_authorization_id':'auth'}
        ledger_dir=self.root/'external_budget';ledger_dir.mkdir()
        self.ledger=ledger_dir/'auth.json';self.ledger.write_text(json.dumps({'authorization_id':'auth','requests':[
            {'family':'background','request_key':'task-1:key:BG09','reserved_at':'2030-01-01T00:00:00Z','status':'RESERVED'}]}))
        self.original['reservation_ledger_sha256']=sha(self.ledger.read_bytes())
        from app.integrations.factory_shadowbot_chatgpt import build_approved_existing_image_request, approved_existing_image_identity
        self.rpa=self.root/'rpa';self.queue=self.rpa/'rpa_queue';self.queue.mkdir(parents=True)
        self.capture_dir=self.rpa/'existing_image_adoptions'/'task-1'/('5'*32);self.capture_dir.mkdir(parents=True)
        self.old_file=self.rpa/'backgrounds'/'task-1'/'key'/'BG09'/'background_image_request.json';self.old_file.parent.mkdir(parents=True)
        self.old_file.write_text(json.dumps({'action':'generate','identity':self.original['identity'],
            'execution_id':self.binding['original_execution_id'],'chatgpt_url':self.binding['conversation_url'],'instruction':self.text}))
        self.binding.update(identity=self.original['identity'],request_sha256=sha(self.old_file.read_bytes()),request_path=str(self.old_file))
        self.original['request_sha256']=self.binding['request_sha256']
        self.binding.update({k:self.original[k] for k in ('submit_receipt_sha256','presubmit_checkpoint_sha256','source_response_sha256','original_claim_sha256','download_claim_sha256','reservation_ledger_sha256','reservation_key','reservation_authorization_id')})
        self.binding['export_identity']=approved_existing_image_identity(self.binding)
        self.req_path=self.capture_dir/'background_image_request.json'
        req=build_approved_existing_image_request(self.binding,self.old_file,self.text,self.capture_dir);self.req_path.write_text(json.dumps(req))
        permit={'schema':'factory.approved-existing-image-permit.v1','action':req['action'],'identity':req['identity'],
            'execution_id':req['execution_id'],'confirmation_id':req['confirmation_id'],'task_id':req['task_id'],
            'prompt_id':req['prompt_id'],'request_sha256':sha(self.req_path.read_bytes()),'binding':self.binding,'paid_requests':0}
        self.permit_path=self.capture_dir/'approved_existing_image_permit.json';self.permit_path.write_text(json.dumps(permit))
        original_dom={'turn_key':'old-turn','turn_index':4,'container_count':1,'prompt_exact_count':1,
            'instruction_normalized':self.text,'quota_exhausted':True,
            'quota_text':'你已达到 Free 套餐的图像生成请求上限。上限将在 23小时 后重置，届时可创建更多图像。 这次未能调用图像生成工具，因此暂时无法为你生成这张梳妆台背景图。',
            'observed_turn_text':self.text+' 你已达到 Free 套餐的图像生成请求上限。上限将在 23小时 后重置，届时可创建更多图像。 这次未能调用图像生成工具，因此暂时无法为你生成这张梳妆台背景图。','image_count':0}
        selected_dom={'turn_key':'new-turn','turn_index':5,'container_count':1,'prompt_exact_count':1,
            'instruction_normalized':self.text,'image_count':1,'candidate_count':1,
            'src':'blob:unit-only','width':941,'height':1672,'source_scope':'SAME_EXPLICIT_TURN_PAIR', 'author_role':'UNVERIFIED','image_complete':True}
        self.quota=self.capture_dir/'quota.json';self.quota.write_text(json.dumps({'schema':'factory.original-quota-observation.v1','conversation_url':self.binding['conversation_url'],'turn':original_dom},ensure_ascii=False))
        self.dom=self.capture_dir/'dom.json';self.dom.write_text(json.dumps({'schema':'factory.approved-existing-image-dom.v1','before':{'status':'READY','url':self.binding['conversation_url'],'original':original_dom,'adopted':selected_dom},
            'after':{'status':'READY','url':self.binding['conversation_url'],'original':original_dom,'adopted':selected_dom}},ensure_ascii=False))
        def chunk(tag,data):return struct.pack('>I',len(data))+tag+data+struct.pack('>I',zlib.crc32(tag+data))
        png=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',941,1672,8,2,0,0,0))+chunk(b'IDAT',zlib.compress((b'\0'+b'\xff'*(941*3))*1672))+chunk(b'IEND',b'')
        self.image=self.capture_dir/'image.png';self.image.write_bytes(png)
        self.claim=self.queue/('5'*32+'.claim.json');self.claim.write_text(json.dumps({'schema':'factory.approved-existing-image-claim.v1','identity':req['identity'],'execution_id':'5'*32,'confirmation_id':'confirmation-unique','task_id':'task-1','prompt_id':'prompt-9','request_path':str(self.req_path),'request_sha256':sha(self.req_path.read_bytes()),'permit_path':str(self.permit_path),'permit_sha256':sha(self.permit_path.read_bytes()),'action':'adopt_approved_existing_image','paid_requests':0}))
        self.export={'schema':'factory.approved-existing-image-export.v1','status':'READY',
            'action':'adopt_approved_existing_image','identity':req['identity'],'execution_id':'5'*32,'original_execution_id':'1'*32,
            'confirmation_id':'confirmation-unique','task_id':'task-1','prompt_id':'prompt-9',
            'conversation_url':self.binding['conversation_url'],'instruction_sha256':self.norm,
            'original_prompt_turn_key':'old-turn','adopted_turn_key':'new-turn','paid_requests':0,
            'image':str(self.image),'image_sha256':sha(self.image.read_bytes()),'export_width':941,'export_height':1672,
            'resized':False,'dom_evidence_path':str(self.dom),'dom_evidence_sha256':sha(self.dom.read_bytes()),
            'original_evidence_path':str(self.quota),'original_evidence_sha256':sha(self.quota.read_bytes()),
            'claim_path':str(self.claim),'claim_sha256':sha(self.claim.read_bytes()),
            'request_path':str(self.req_path),'request_sha256':sha(self.req_path.read_bytes()),
            'permit_path':str(self.permit_path),'permit_sha256':sha(self.permit_path.read_bytes())}

    def test_ledger_snapshot_allows_only_unchanged_original_and_new_reservations(self):
        raw,entry_sha=capture_original_ledger(self.root,self.original)
        self.assertEqual(sha(raw),self.original['reservation_ledger_sha256'])
        self.assertEqual(len(entry_sha),64)
        changed=json.loads(raw);changed['requests'][0]['status']='FAILED';self.ledger.write_text(json.dumps(changed))
        with self.assertRaises(ValueError):capture_original_ledger(self.root,self.original)

    def test_unrelated_authorizations_without_request_lists_do_not_block_target_ledger(self):
        directory=self.root/'external_budget'
        (directory/'other-approval.json').write_text(json.dumps({'id':'other','status':'APPROVED'}))
        (directory/'collector-vision.json').write_text(json.dumps({'authorization_id':'unrelated','limit':1}))
        raw,_=capture_original_ledger(self.root,self.original)
        self.assertEqual(raw,self.ledger.read_bytes())

    def test_matching_authorization_missing_requests_or_duplicate_still_rejected(self):
        directory=self.root/'external_budget'
        original=self.ledger.read_bytes()
        self.ledger.write_text(json.dumps({'authorization_id':'auth'}))
        with self.assertRaises(ValueError):capture_original_ledger(self.root,self.original)
        self.ledger.write_bytes(original)
        (directory/'duplicate.json').write_text(json.dumps({'authorization_id':'auth','requests':[]}))
        with self.assertRaises(ValueError):capture_original_ledger(self.root,self.original)

    def test_consumed_resolution_replays_after_other_background_reservation_is_appended(self):
        raw,entry_sha=capture_original_ledger(self.root,self.original)
        snapshot=self.capture_dir/'original-ledger-snapshot.json';snapshot.write_bytes(raw)
        self.export.update(capture_handler_sha256='6'*64,capture_policy='approved-existing-turn-pair-capture-v1')
        response=self.capture_dir/'rpa_response.json';response.write_text(json.dumps(self.export))
        result=self.check();resolution={'schema':'factory.manual-external-retry-resolution.v1',
            'original_run_id':'original-run','original_execution_id':'1'*32,'export_execution_id':'5'*32,
            'image_asset_id':'adopted','image_sha256':self.export['image_sha256'],'adoption_key':result['adoption_key'],
            'response_path':str(response),'response_sha256':sha(response.read_bytes()),'ledger_snapshot_path':str(snapshot),
            'ledger_snapshot_sha256':sha(raw),'ledger_entry_sha256':entry_sha,'validated_at':'2030-01-01T01:00:00Z'}
        b=self.binding;person={'id':'person','task_id':'task-1','type':'person','status':'approved','registry_status':'registered','sha256':b['rgb_sha256'],
            'legacy_reference':{k:b[k] for k in ('alpha_sha256','manifest_sha256','source_asset_id','source_sha256')}}
        source={'id':'source','task_id':'task-1','type':'source','status':'approved','registry_status':'registered','sha256':b['source_sha256']}
        first={'id':'first-composition','task_id':'task-1','type':'compose','status':'approved','registry_status':'registered','sha256':'7'*64}
        first_bg={'id':'first-background','task_id':'task-1','type':'background','status':'READY','registry_status':'registered','sha256':'9'*64}
        ref={'confirmation_id':b['confirmation_id'],'original_run_id':b['run_id'],'original_execution_id':b['original_execution_id'],
            'export_execution_id':b['export_execution_id'],'adoption_key':result['adoption_key'],'response_path':str(response),'response_sha256':sha(response.read_bytes())}
        background={'id':'adopted','task_id':'task-1','type':'background','status':'READY','registry_status':'registered',
            'sha256':self.export['image_sha256'],'source_system':'MANUAL_EXTERNAL_RETRY','storage_path':str(self.image),
            'legacy_reference':{'prompt_id':b['prompt_id'],'factory_fingerprint':'8'*64,'manual_external_retry':ref}}
        item={k:b[k] for k in ('task_id','person_asset_id','rgb_sha256','alpha_sha256','source_asset_id','source_sha256','manual_review_id')}
        production={'current_person_asset_id':'person','manual_person_review':{'mode':'HUMAN_PERSON_ACCEPTANCE','review_id':'human-review',
            'person_asset_id':'person','person_sha256':b['rgb_sha256'],**{k:b[k] for k in ('alpha_sha256','manifest_sha256','source_asset_id','source_sha256')}},
            'first_composition':{'status':'PASS','human_review':'APPROVED','review_id':'first-review','person_asset_id':'person',
            'source_sha256':b['source_sha256'],'rgb_sha256':b['rgb_sha256'],'alpha_sha256':b['alpha_sha256'],
            'composition_asset_id':'first-composition','composition_sha256':'7'*64,'background_asset_id':'first-background','background_sha256':'9'*64},
            'existing_background_adoption':{'status':'CONSUMED','decision':'ADOPT_EXISTING_IMAGE','authority':'EXPLICIT_USER_CHOICE',
            'confirmation_id':b['confirmation_id'],'basis':{'request_path':str(self.old_file)},'binding':b,
            'resolution':resolution,'export_request_path':str(self.req_path),'capture_handler_sha256':'6'*64}}
        # The request and permit are tied to the full persisted binding.
        production['existing_background_adoption']['basis']={}
        # Include the original request path in the signed binding exactly as the producer does.
        production['existing_background_adoption']['basis']={'request_path':str(self.old_file)}
        task={'id':'task-1','execution_mode':'integration','status':'RUNNING','context':{'production':production,
            'person_serial_queues':[{'id':'queue','cursor':1,'items':[item,{'task_id':'next'}]}]}}
        state={'tasks':[task],'assets':[person,source,first,first_bg,background],'runs':[{'id':'original-run','task_id':'task-1','stage':'background',
            'provider':'BackgroundRPAAdapter','error_code':'UNKNOWN_EXTERNAL_REQUEST','status':'waiting_review'}],
            'batches':[{'id':'batch','task_ids':['task-1'],'items':[{'task_id':'task-1'}],'status':'RUNNING'}],
            'prompts':[{'id':'prompt-9','task_id':'task-1','status':'READY','ordinal':9}],
            'reviews':[{'id':'human-review','task_id':'task-1','asset_id':'person','status':'approved'},
                       {'id':'first-review','task_id':'task-1','asset_id':'first-composition','status':'approved'}],
            'audits':[{'task_id':'task-1','action':'review.approve','entity_id':k} for k in ('human-review','first-review')]}
        from app.integrations import factory_shadowbot_chatgpt as desktop
        def old_proof(*args):return {**self.original,'reservation_ledger_sha256':sha(self.ledger.read_bytes())}
        with patch.object(desktop,'rpa_storage_root',return_value=self.rpa),patch.object(desktop,'read_request',return_value=(self.old_file,{})),patch.object(desktop,'late_submitted_download_proof',side_effect=old_proof):
            # Existing fixture request binding lacks basis.request_path; use exact persisted binding below.
            self.assertIsNotNone(reconciled_existing_background(state,task,storage_root=self.root))
            for change in (
                lambda s:s['reviews'][0].update(status='rejected'),
                lambda s:s['reviews'][1].update(status='pending'),
                lambda s:s['reviews'].append({'id':'review-20300102000000-new','task_id':'task-1','asset_id':'person','status':'pending'}),
                lambda s:s['assets'][3].update(sha256='0'*64),
                lambda s:s['assets'][4].update(storage_path=str(self.old_file)),
                lambda s:s['runs'][0].update(error_code='OTHER'),
                lambda s:s['tasks'][0]['context']['production']['existing_background_adoption'].update(status='PENDING_CAPTURE'),
            ):
                changed=copy.deepcopy(state);change(changed)
                self.assertIsNone(reconciled_existing_background(changed,changed['tasks'][0],storage_root=self.root))
            live=json.loads(self.ledger.read_text());live['requests'].append({'family':'background','request_key':'task-1:key:BG10','status':'RESERVED','reserved_at':'2030-01-01T01:00:00Z'})
            self.ledger.write_text(json.dumps(live));self.assertIsNotNone(reconciled_existing_background(state,task,storage_root=self.root))
            live['requests'][0]['status']='FAILED';self.ledger.write_text(json.dumps(live));self.assertIsNone(reconciled_existing_background(state,task,storage_root=self.root))

    def check(self,b=None,o=None,e=None,p=None):return validate_adoption(b or self.binding,o or self.original,e or self.export,p or self.image)
    def test_exact_confirmed_independent_image_binds_both_turns_and_original_history(self):
        out=self.check();self.assertEqual(out['source_system'],'MANUAL_EXTERNAL_RETRY')
        self.assertEqual(out['original_execution_id'],self.original['execution_id'])
        self.assertEqual(out['export_execution_id'],self.export['execution_id'])
        self.assertEqual(out['image_sha256'],self.export['image_sha256'])
        self.assertNotEqual(out['original_execution_id'],out['export_execution_id'])
    def test_missing_or_wrong_user_confirmation_and_bindings_refuse(self):
        for key in ('task_id','run_id','batch_id','queue_id','prompt_id','person_asset_id','source_asset_id',
                    'manual_review_id','first_review_id','confirmation_id'):
            b=copy.deepcopy(self.binding);b[key]='';
            with self.subTest(key=key),self.assertRaises(ValueError):self.check(b=b)
        for key in ('decision','original_prompt_turn_key','adopted_turn_key','conversation_url','instruction_sha256'):
            b=copy.deepcopy(self.binding);b[key]='foreign'
            with self.subTest(key=key),self.assertRaises(ValueError):self.check(b=b)
    def test_tampered_original_or_cross_execution_refuses(self):
        for key,value in [('execution_id','f'*32),('prompt_turn_key','wrong'),('prompt_id','other'),
                          ('completed',True),('source_response_sha256','corrupt')]:
            o=copy.deepcopy(self.original);o[key]=value
            with self.subTest(key=key),self.assertRaises(ValueError):self.check(o=o)
        e=copy.deepcopy(self.export);e['execution_id']=self.original['execution_id']
        with self.assertRaises(ValueError):self.check(e=e)
        e=copy.deepcopy(self.export);e['original_execution_id']='f'*32
        with self.assertRaises(ValueError):self.check(e=e)
    def test_quota_and_single_distinct_turn_images_and_response_hash_are_mandatory(self):
        for key,value in [('paid_requests',1),('original_prompt_turn_key','new-turn'),('adopted_turn_key','old-turn'),
                          ('image_sha256','0'*64),('dom_evidence_sha256','0'*64),('original_evidence_sha256','0'*64)]:
            e=copy.deepcopy(self.export);e[key]=value
            with self.subTest(key=key),self.assertRaises(ValueError):self.check(e=e)
        self.image.write_bytes(b'changed image')
        with self.assertRaises(ValueError):self.check()
    def test_dom_replay_rejects_quota_spoof_multiple_image_or_changed_after(self):
        baseline=json.loads(self.dom.read_text());baseline_quota=json.loads(self.quota.read_text())
        for side,which,key,value in [('before','original','quota_exhausted',False),('after','original','image_count',1),
                    ('before','adopted','candidate_count',2),('after','adopted','turn_key','other'),
                    ('before','adopted','source_scope','adjacent_turn')]:
            data=copy.deepcopy(baseline);data[side][which][key]=value;self.dom.write_text(json.dumps(data,ensure_ascii=False))
            e={**self.export,'dom_evidence_sha256':sha(self.dom.read_bytes())}
            with self.subTest(side=side,key=key),self.assertRaises(ValueError):self.check(e=e)
        baseline_quota['turn']['quota_text']='请生成一个背景图';self.quota.write_text(json.dumps(baseline_quota,ensure_ascii=False))
        e={**self.export,'original_evidence_sha256':sha(self.quota.read_bytes())}
        with self.assertRaises(ValueError):self.check(e=e)

    def test_valid_header_but_truncated_png_and_reverse_turn_order_are_rejected(self):
        self.image.write_bytes(self.image.read_bytes()[:33])
        with self.assertRaises(ValueError):self.check(e={**self.export,'image_sha256':sha(self.image.read_bytes())})
        data=json.loads(self.dom.read_text())
        for side in ('before','after'):data[side]['original']['turn_index']=6
        self.dom.write_text(json.dumps(data,ensure_ascii=False))
        self.quota.write_text(json.dumps({'schema':'factory.original-quota-observation.v1',
            'conversation_url':self.binding['conversation_url'],'turn':data['before']['original']},ensure_ascii=False))
        with self.assertRaises(ValueError):self.check(e={**self.export,'dom_evidence_sha256':sha(self.dom.read_bytes()),
            'original_evidence_sha256':sha(self.quota.read_bytes())})

    def test_capture_permission_replays_exact_signed_request_and_original_bytes(self):
        from app.integrations.factory_shadowbot_chatgpt import build_approved_existing_image_request, approved_existing_image_identity
        original_file=self.root/'original.json'
        original_file.write_text(json.dumps({'action':'generate','identity':self.original['identity'],
            'execution_id':self.binding['original_execution_id'],'chatgpt_url':self.binding['conversation_url'],
            'instruction':self.text}))
        b={**self.binding,'identity':self.original['identity'],'request_sha256':sha(original_file.read_bytes())}
        b['export_identity']=approved_existing_image_identity(b)
        req=build_approved_existing_image_request(b,original_file,self.text,self.root)
        req_path=self.root/'background_image_request.json';req_path.write_text(json.dumps(req))
        permit={'schema':'factory.approved-existing-image-permit.v1','action':req['action'],'identity':req['identity'],
            'execution_id':req['execution_id'],'confirmation_id':req['confirmation_id'],'task_id':req['task_id'],
            'prompt_id':req['prompt_id'],'request_sha256':sha(req_path.read_bytes()),'binding':b,'paid_requests':0}
        permit_path=self.root/'approved_existing_image_permit.json';permit_path.write_text(json.dumps(permit))
        self.assertEqual(validate_capture_permission(req_path,permit_path,b)['execution_id'],b['export_execution_id'])
        for field,value in [('confirmation_id','foreign'),('request_sha256','0'*64),('paid_requests',1)]:
            changed={**permit,field:value};permit_path.write_text(json.dumps(changed))
            with self.subTest(field=field),self.assertRaises(ValueError):validate_capture_permission(req_path,permit_path,b)
        permit_path.write_text(json.dumps(permit));original_file.write_text('{}')
        with self.assertRaises(ValueError):validate_capture_permission(req_path,permit_path,b)
