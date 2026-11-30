"""Independent existing-image adoption never calls a send/generation path."""
import hashlib
import base64
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import struct
import sys
import unittest
import zlib
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.integrations import factory_shadowbot_chatgpt as desktop

NODE = shutil.which('node') or str(Path.home()/'.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node')


class ExistingImageCaptureContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve();self.storage=self.root/'storage'
        self.instruction='完整原提示词\n只使用唯一已有图片'
        self.binding={'export_execution_id':'b'*32,'confirmation_id':'approved-confirmation','task_id':'unit-task',
            'prompt_id':'prompt09','original_execution_id':'a'*32,'original_prompt_turn_key':'original-864',
            'adopted_turn_key':'adopted-1fc','instruction_sha256':hashlib.sha256(' '.join(self.instruction.split()).encode()).hexdigest(),
            'conversation_url':'https://chatgpt.com/c/12345678-1234-1234-1234-123456789abc',
            'decision':'ADOPT_EXISTING_IMAGE'}

    def test_identity_has_independent_action_execution_confirmation_and_exact_source_turn(self):
        expected={'action':'adopt_approved_existing_image','execution_id':self.binding['export_execution_id'],
            **{k:self.binding[k] for k in ('confirmation_id','task_id','prompt_id','original_execution_id',
                'original_prompt_turn_key','adopted_turn_key','instruction_sha256','conversation_url')}}
        digest=hashlib.sha256(json.dumps(expected,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()
        self.assertEqual(desktop.approved_existing_image_identity(self.binding),digest)
        self.assertNotEqual(desktop.approved_existing_image_identity({**self.binding,'adopted_turn_key':'original-864'}),digest)

    def test_builder_locks_new_output_directory_and_cannot_reuse_original_execution(self):
        self.binding['export_identity']=desktop.approved_existing_image_identity(self.binding)
        directory=self.storage/'rpa/existing_image_adoptions/unit-task'/self.binding['export_execution_id']
        original=self.root/'original-request.json';original.write_text('{}')
        result=desktop.build_approved_existing_image_request(self.binding,original,self.instruction,directory)
        self.assertEqual(result['action'],'adopt_approved_existing_image')
        self.assertEqual(result['identity'],self.binding['export_identity'])
        self.assertEqual(result['paid_requests'],0)
        self.assertEqual(result['response_path'],str(directory/'rpa_response.json'))
        with self.assertRaises(ValueError):
            desktop.build_approved_existing_image_request({**self.binding,'export_execution_id':'a'*32},original,self.instruction,directory)

    def test_main_routes_new_action_before_any_legacy_generation_or_download_recovery(self):
        directory=self.storage/'rpa/existing_image_adoptions/unit-task'/('b'*32);directory.mkdir(parents=True)
        request={'action':'adopt_approved_existing_image','identity':'c'*64,'execution_id':'b'*32,
            'download_dir':str(directory),'response_path':str(directory/'rpa_response.json')}
        path=directory/'background_image_request.json';path.write_text(json.dumps(request))
        with patch.object(desktop,'FACTORY_ROOT',self.root), \
                patch.object(desktop,'legacy_consumer',side_effect=AssertionError('legacy is forbidden')), \
                patch.object(desktop,'run_approved_existing_image_capture',return_value={'status':'READY'},create=True) as capture:
            self.assertEqual(desktop.main({'request_path':str(path)})['status'],'READY')
            capture.assert_called_once_with(path)

    def test_builder_and_real_permission_validator_share_exact_persisted_byte_contract(self):
        from app.integrations.existing_background_adoption import validate_capture_permission
        binding={**self.binding,'run_id':'original-run','batch_id':'batch','queue_id':'queue','cursor':0,
            'person_asset_id':'person','source_asset_id':'source','manual_review_id':'human-review','first_review_id':'first-review',
            'rgb_sha256':'1'*64,'alpha_sha256':'2'*64,'manifest_sha256':'3'*64,'source_sha256':'4'*64,'identity':'5'*64}
        original=self.root/'original-request.json'
        original.write_text(json.dumps({'action':'generate','identity':binding['identity'],'execution_id':'a'*32,
            'instruction':self.instruction,'chatgpt_url':binding['conversation_url']}))
        binding['request_sha256']=hashlib.sha256(original.read_bytes()).hexdigest()
        binding['export_identity']=desktop.approved_existing_image_identity(binding)
        directory=self.storage/'rpa/existing_image_adoptions/unit-task'/('b'*32);directory.mkdir(parents=True)
        path=directory/'background_image_request.json'
        request=desktop.build_approved_existing_image_request(binding,original,self.instruction,directory)
        path.write_text(json.dumps(request,ensure_ascii=False))
        permit={k:request[k] for k in ('action','identity','execution_id','confirmation_id','task_id','prompt_id')}
        permit.update(schema='factory.approved-existing-image-permit.v1',binding=binding,paid_requests=0,
            request_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        permit_path=directory/'approved_existing_image_permit.json';permit_path.write_text(json.dumps(permit))
        self.assertEqual(validate_capture_permission(path,permit_path,binding)['identity'],binding['export_identity'])
        permit['request_sha256']='0'*64;permit_path.write_text(json.dumps(permit))
        with self.assertRaises(ValueError):validate_capture_permission(path,permit_path,binding)


@unittest.skipUnless(Path(NODE).is_file(), 'Runs the actual read-only selector in an isolated DOM')
class ExistingImageDOMTests(unittest.TestCase):
    def test_exact_approved_pair_is_selected_even_when_original_has_identical_prompt(self):
        script=r'''
        const bind=FUNCTION;
        const prompt='Exact original instruction';
        class N {
          constructor(attrs={},text='',children=[]) {this.attrs=attrs;this.textContent=text;this.children=children;children.forEach(c=>c.parentElement=this);}
          getAttribute(k){return this.attrs[k]??null;}
          querySelectorAll(s){const all=this.children.flatMap(c=>[c,...c.querySelectorAll('*')]);
            if(s==='*')return all;
            if(s==='[data-message-author-role]')return all.filter(c=>c.attrs['data-message-author-role']);
            if(s.includes('generated-image'))return all.filter(c=>c.attrs.gallery);
            if(s==='img')return all.filter(c=>c.attrs.img);
            return [];}
        }
        const image=new N({img:true});Object.assign(image,{naturalWidth:1024,naturalHeight:1536,currentSrc:'blob:approved-image',complete:true});
        const original=new N({'data-turn-key':'original-864'},prompt+' 你已达到 Free 套餐的图像生成请求上限。 这次未能调用图像生成工具，因此暂时无法为你生成这张梳妆台背景图。',[new N({},prompt)]);
        const adopted=new N({'data-turn-key':'adopted-1fc'},prompt+' 已生成图像',[new N({},prompt),new N({gallery:true},'', [image])]);
        global.location={href:'https://chatgpt.com/c/12345678-1234-1234-1234-123456789abc'};
        let turns=[original,adopted];global.document={querySelectorAll:s=>s==='[data-turn-key]'?turns:[]};
        const request={instruction:prompt,original_prompt_turn_key:'original-864',adopted_turn_key:'adopted-1fc',chatgpt_url:location.href};
        const good=JSON.parse(bind(null,JSON.stringify(request)));
        turns=[adopted,original];const reversed=JSON.parse(bind(null,JSON.stringify(request)));turns=[original,adopted];
        const foreign=JSON.parse(bind(null,JSON.stringify({...request,adopted_turn_key:'missing'})));
        adopted.children.push(new N({gallery:true},'',[Object.assign(new N({img:true}),{naturalWidth:1024,naturalHeight:1536,currentSrc:'blob:second',complete:true})]));
        const duplicate=JSON.parse(bind(null,JSON.stringify(request)));
        process.stdout.write(JSON.stringify({good,reversed,foreign,duplicate}));
        '''.replace('FUNCTION',desktop.BIND_APPROVED_EXISTING_IMAGE)
        result=subprocess.run([NODE,'-e',script],capture_output=True,text=True,timeout=10,check=True)
        value=json.loads(result.stdout)
        self.assertEqual(value['good']['status'],'READY')
        self.assertEqual(value['good']['original']['image_count'],0)
        self.assertTrue(value['good']['original']['quota_exhausted'])
        self.assertIn(value['good']['original']['quota_text'],value['good']['original']['observed_turn_text'])
        self.assertEqual(value['good']['adopted']['src'],'blob:approved-image')
        self.assertEqual(value['good']['adopted']['author_role'],'UNVERIFIED')
        self.assertEqual(value['good']['adopted']['source_scope'],'SAME_EXPLICIT_TURN_PAIR')
        self.assertLess(value['good']['original']['turn_index'],value['good']['adopted']['turn_index'])
        self.assertNotEqual(value['reversed']['status'],'READY')
        self.assertNotEqual(value['foreign']['status'],'READY')
        self.assertNotEqual(value['duplicate']['status'],'READY')


class ExistingImageExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve();self.storage=self.root/'storage';self.queue=self.storage/'rpa/rpa_queue';self.queue.mkdir(parents=True)
        self.directory=self.storage/'rpa/existing_image_adoptions/unit-task'/('b'*32);self.directory.mkdir(parents=True)
        self.path=self.directory/'background_image_request.json'
        self.request={'schema':'factory.approved-existing-image-request.v1','action':desktop.APPROVED_EXISTING_ACTION,
            'identity':'c'*64,'execution_id':'b'*32,'confirmation_id':'confirmation','task_id':'unit-task',
            'prompt_id':'prompt09','original_execution_id':'a'*32,'original_prompt_turn_key':'864','adopted_turn_key':'1fc',
            'instruction':'full instruction','instruction_sha256':hashlib.sha256(b'full instruction').hexdigest(),
            'chatgpt_url':'https://chatgpt.com/c/12345678-1234-1234-1234-123456789abc',
            'response_path':str(self.directory/'rpa_response.json'),'download_dir':str(self.directory),'paid_requests':0}
        self.path.write_text(json.dumps(self.request))
        (self.directory/'approved_existing_image_permit.json').write_text('{"UNIT_ONLY":"permission validator mocked separately"}')
        self.old=self.queue/('a'*32+'.download-recovery-6eb4a7f54926.claim.json');self.old.write_bytes(b'original immutable claim')
        self.old_response=self.root/'original-rpa-response.json';self.old_response.write_bytes(b'original unknown')
        self.evidence={'status':'READY','url':self.request['chatgpt_url'],
            'original':{'turn_key':'864','image_count':0,'quota_exhausted':True,'quota_text':'页面显示上限'},
            'adopted':{'turn_key':'1fc','src':'blob:approved','width':512,'height':768}}
        def chunk(kind,payload):
            return struct.pack('>I',len(payload))+kind+payload+struct.pack('>I',zlib.crc32(kind+payload)&0xffffffff)
        self.png=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',512,768,8,2,0,0,0))
        self.png+=chunk(b'IDAT',zlib.compress((b'\x00'+b'\x00'*512*3)*768))+chunk(b'IEND',b'')
        self.export={'status':'READY','src':'blob:approved','width':512,'height':768,
            'data':'data:image/png;base64,'+base64.b64encode(self.png).decode(),'before':self.evidence,'after':self.evidence}
        self.page=Mock();self.page.get_url.return_value=self.request['chatgpt_url']
        self.page.execute_javascript.side_effect=lambda script,**kwargs:json.dumps(self.export if script==desktop.EXPORT_APPROVED_EXISTING_IMAGE else self.evidence)
        self.web=Mock();self.web.get.return_value=self.page
        patches=[patch.object(desktop,'FACTORY_ROOT',self.root),
            patch.object(desktop,'_approved_existing_capture_permission',return_value=(self.path,self.request,{})),
            patch.object(desktop,'_configured_probe_conversation',return_value=True),
            patch.object(desktop,'legacy_consumer',side_effect=AssertionError('send/generate forbidden')),
            patch.dict(sys.modules,{'xbot':SimpleNamespace(web=self.web)})]
        for p in patches:p.start();self.addCleanup(p.stop)

    def ticket(self):
        ticket={k:self.request[k] for k in ('action','identity','execution_id','confirmation_id','task_id','prompt_id')}
        ticket.update(request_path=str(self.path),paid_requests=0)
        (self.queue/('b'*32+'.json')).write_text(json.dumps(ticket));return ticket

    def claim(self):
        self.ticket();self.assertEqual(desktop._next_approved_existing_image_capture(self.queue),str(self.path))

    def test_new_claim_is_once_across_handler_changes_and_old_failed_claim_is_untouched(self):
        self.claim()
        with patch.object(desktop,'HANDLER_FINGERPRINT','another-handler'):
            self.assertIsNone(desktop._next_approved_existing_image_capture(self.queue))
        with patch.object(desktop,'_approved_existing_capture_permission',side_effect=AssertionError('closed intents are not revisited')):
            self.assertIsNone(desktop._next_approved_existing_image_capture(self.queue))
        self.assertEqual(self.old.read_bytes(),b'original immutable claim')
        self.assertEqual(self.old_response.read_bytes(),b'original unknown')

    def test_consumed_adoption_does_not_block_the_next_ordinary_background_ticket(self):
        self.claim()
        legacy=SimpleNamespace(next_request=Mock(return_value='ordinary-BG10-request'))
        with patch.object(desktop,'legacy_consumer',return_value=legacy), \
                patch.object(desktop,'_approved_existing_capture_permission',side_effect=AssertionError('closed adoption stays history')):
            self.assertEqual(desktop.next_request(str(self.queue)),'ordinary-BG10-request')
        legacy.next_request.assert_called_once_with(str(self.queue))

    def test_actual_capture_route_writes_new_png_and_hashed_dom_sources_without_generation(self):
        self.claim();result=desktop.run_approved_existing_image_capture(self.path)
        self.assertEqual(result['status'],'READY')
        self.assertEqual(Path(result['image']).read_bytes(),self.png)
        self.assertEqual(result['image_sha256'],hashlib.sha256(self.png).hexdigest())
        for key in ('dom_evidence','original_evidence','claim','request','permit'):
            self.assertEqual(hashlib.sha256(Path(result[key+'_path']).read_bytes()).hexdigest(),result[key+'_sha256'])
        self.assertFalse(result['resized']);self.assertEqual(result['paid_requests'],0)
        self.assertFalse(self.web.get.call_args.kwargs['open_page'])
        self.assertEqual(self.old.read_bytes(),b'original immutable claim')
        self.assertEqual(self.old_response.read_bytes(),b'original unknown')

    def test_actual_mock_capture_passes_independent_permission_and_adoption_replay(self):
        from app.integrations.existing_background_adoption import validate_adoption
        binding={'export_execution_id':'b'*32,'confirmation_id':'confirmation','task_id':'unit-task',
            'prompt_id':'prompt09','original_execution_id':'a'*32,'original_prompt_turn_key':'864',
            'adopted_turn_key':'1fc','instruction_sha256':hashlib.sha256(b'full instruction').hexdigest(),
            'conversation_url':self.request['chatgpt_url'],'decision':'ADOPT_EXISTING_IMAGE',
            'run_id':'original-run','batch_id':'batch','queue_id':'queue','cursor':0,
            'person_asset_id':'person','source_asset_id':'source','manual_review_id':'manual','first_review_id':'first',
            'rgb_sha256':'1'*64,'alpha_sha256':'2'*64,'manifest_sha256':'3'*64,'source_sha256':'4'*64,'identity':'5'*64}
        original_path=self.storage/'rpa/backgrounds/unit-task/material/BG09/background_image_request.json'
        original_path.parent.mkdir(parents=True)
        original_path.write_text(json.dumps({'action':'generate','identity':binding['identity'],
            'execution_id':'a'*32,'instruction':'full instruction','chatgpt_url':binding['conversation_url']}))
        binding['request_sha256']=hashlib.sha256(original_path.read_bytes()).hexdigest()
        original={'identity':binding['identity'],'execution_id':'a'*32,'prompt_id':'prompt09','prompt_turn_key':'864',
            'late_bound_image_recovery':True,'lookup_only':True,'completed':False,'baseline_turn_keys':['baseline'],
            'request_sha256':binding['request_sha256'],'reservation_key':'material:BG09','reservation_authorization_id':'auth',
            **{k:'6'*64 for k in ('submit_receipt_sha256','presubmit_checkpoint_sha256','source_response_sha256',
                'original_claim_sha256','download_claim_sha256','reservation_ledger_sha256')}}
        binding.update({k:v for k,v in original.items() if k.endswith('_sha256') or k.startswith('reservation_')})
        binding['export_identity']=desktop.approved_existing_image_identity(binding)
        self.request=desktop.build_approved_existing_image_request(binding,original_path,'full instruction',self.directory)
        self.path.write_text(json.dumps(self.request))
        permit={k:self.request[k] for k in ('action','identity','execution_id','confirmation_id','task_id','prompt_id')}
        permit.update(schema='factory.approved-existing-image-permit.v1',binding=binding,paid_requests=0,
            request_sha256=hashlib.sha256(self.path.read_bytes()).hexdigest())
        (self.directory/'approved_existing_image_permit.json').write_text(json.dumps(permit))
        quota='你已达到 Free 套餐的图像生成请求上限。 这次未能调用图像生成工具，因此暂时无法为你生成这张梳妆台背景图。'
        self.evidence['original'].update(turn_index=0,container_count=1,prompt_exact_count=1,
            instruction_normalized='full instruction',observed_turn_text='full instruction '+quota,quota_text=quota)
        self.evidence['adopted'].update(turn_index=1,container_count=1,prompt_exact_count=1,instruction_normalized='full instruction',
            image_count=1,candidate_count=1,image_complete=True,source_scope='SAME_EXPLICIT_TURN_PAIR',author_role='UNVERIFIED')
        with patch.object(desktop,'_approved_existing_capture_permission',return_value=(self.path,self.request,binding)):
            self.claim();result=desktop.run_approved_existing_image_capture(self.path)
        self.assertEqual(result['status'],'READY')
        verified=validate_adoption(binding,original,result,Path(result['image']))
        self.assertEqual(verified['status'],'VALIDATED')
        self.assertEqual(verified['source_system'],'MANUAL_EXTERNAL_RETRY')
        self.assertEqual(verified['image_sha256'],hashlib.sha256(self.png).hexdigest())
        self.assertEqual(self.old.read_bytes(),b'original immutable claim')
        self.assertEqual(self.old_response.read_bytes(),b'original unknown')

    def test_canvas_failure_is_unknown_and_no_second_capture_is_attempted(self):
        self.claim();self.page.execute_javascript.side_effect=RuntimeError('canvas unavailable')
        result=desktop.run_approved_existing_image_capture(self.path)
        self.assertEqual(result['status'],'UNKNOWN');self.assertFalse((self.directory/'adopted_background.png').exists())
        calls=self.web.get.call_count
        self.assertEqual(desktop.run_approved_existing_image_capture(self.path),result)
        self.assertEqual(self.web.get.call_count,calls)
        self.assertIsNone(desktop._next_approved_existing_image_capture(self.queue))

    def test_changed_pair_or_export_source_never_writes_a_ready_image(self):
        self.claim();self.export={**self.export,'src':'blob:other'}
        result=desktop.run_approved_existing_image_capture(self.path)
        self.assertEqual(result['status'],'UNKNOWN');self.assertFalse((self.directory/'adopted_background.png').exists())

    def test_capture_cannot_run_without_new_once_claim(self):
        with self.assertRaisesRegex(ValueError,'NOT_CLAIMED'):
            desktop.run_approved_existing_image_capture(self.path)
        self.web.get.assert_not_called()


if __name__=='__main__':unittest.main()
