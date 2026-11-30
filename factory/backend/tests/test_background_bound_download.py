"""Exact-original receipt and natural image export regression coverage; no external calls."""
import asyncio
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, AsyncMock

from app.integrations import factory_shadowbot_chatgpt as handler
from app.integrations.background_download_repair import bound_download_proof
from app.integrations.legacy.video_worker import entry_for


class OriginalDownloadProofTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve();self.storage=self.root/'storage'
        self.settings=SimpleNamespace(storage_root=self.storage,legacy_video_auto_root=self.root)
        self.source=self.root/'source.mp4';self.source.write_bytes(b'original-video')
        self.ref=self.root/'reference.jpg';self.ref.write_bytes(b'original-product')
        self.job=dict(id='BG02',prompt='Exact saved scene',negative_prompt='no people',scene='hotel')
        self.context=dict(task_id='unit-task',project_id='proj-unit',context_id='ctx-unit',product_id='prod-unit',
            country='Mexico',keyword='unit product',video_id='123',source_document='https://example.org',
            source_row=1,source_video=str(self.source),product_images=[str(self.ref)],job=self.job,run_id='run-unit')
        self.config=dict(rpa_app_id='unit-app',rpa_chatgpt_url='https://chatgpt.com/c/12345678-1234-1234-1234-123456789abc')
        (self.root/'config.yaml').write_text(json.dumps(self.config))
        self.run=dict(id='run-unit',stage='background',provider='BackgroundRPAAdapter',error_code='BACKGROUND_IMAGE_IDENTITY_UNCONFIRMED')
        d=self.storage/'runs/run-unit';(d/'logs').mkdir(parents=True);(d/'context.json').write_text(json.dumps(self.context))
        self.run['stdout_log_path']=str(d/'logs/stdout.log')
        self.task=dict(id='unit-task',context={'task_context':self.context})
        self.state={'prompts':[dict(id='prompt-unit',task_id='unit-task',status='READY',ordinal=2,prompt=self.job['prompt'],negative_prompt='no people',scene_type='hotel')],
                    'assets':[dict(task_id='unit-task',type='source',registry_status='registered',sha256=hashlib.sha256(self.source.read_bytes()).hexdigest())]}
        identity=hashlib.sha256(json.dumps(dict(entry=entry_for(self.context),job=self.job,source_sha256=self.state['assets'][0]['sha256'],
            app_id='unit-app',chatgpt_url=self.config['rpa_chatgpt_url'],width=1080,height=1920),sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        self.directory=self.storage/'rpa/backgrounds/unit-task'/identity/'BG02';self.directory.mkdir(parents=True)
        instruction=(f"请直接生成一张背景图片，单张静态实景摄影图，用于Mexico市场的unit product产品人像视频背景。画幅比例 1080:1920。"
            "画面中不要出现人物、手、产品、包装、品牌Logo、水印或文字；中央留出人物位置。"
            "不要生成视频、拼图或多张图片。场景要求：\n"+self.job['prompt']+"\n避免以下内容：\nno people");rid=hashlib.sha256(json.dumps(dict(instruction=instruction,app_id='unit-app'),sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        self.request=dict(action='generate',identity=rid,execution_id='a'*32,instruction=instruction,chatgpt_url=self.config['rpa_chatgpt_url'],
            response_path=str(self.directory/'rpa_response.json'),download_dir=str(self.directory))
        self.write('background_image_request.json',self.request)
        self.write('background_image.json',dict(identity=rid,execution_id='a'*32,app_id='unit-app',instruction=instruction))
        self.generated=dict(identity=rid,execution_id='a'*32,conversation_url=self.config['rpa_chatgpt_url'],prompt_matches=True,prompt_count=1,count=1,turn_key='original-turn',src='blob:original')
        self.write('rpa_generated_image.json',self.generated)
        self.response=dict(identity=rid,execution_id='a'*32,status='failed',error=handler.IDENTITY_UNCONFIRMED)
        self.write('rpa_response.json',self.response)
        self.write('rpa_ui_state.json',dict(identity=rid,status='submitted',conversation_url=self.config['rpa_chatgpt_url']))
        queue=self.storage/'rpa/rpa_queue';queue.mkdir()
        ticket=dict(identity=rid,execution_id='a'*32,request_path=str(self.directory/'background_image_request.json'))
        for suffix in ('.json','.claim.json'):(queue/('a'*32+suffix)).write_text(json.dumps(ticket))
        for obj,name,value in ((handler,'FACTORY_ROOT',self.root),
                               (handler,'rpa_storage_root',lambda: self.storage/'rpa')):
            p=patch.object(obj,name,value);p.start();self.addCleanup(p.stop)
        p=patch('app.integrations.background_download_repair.probe_media',return_value=dict(width=1080,height=1920));p.start();self.addCleanup(p.stop)
    def write(self,name,value):(self.directory/name).write_text(json.dumps(value))
    def proof(self):return bound_download_proof(self.settings,self.state,self.task,self.run)
    def test_exact_original_proof_recovers_lost_prompt_id_without_new_request(self):
        original=(self.directory/'background_image_request.json').read_bytes()
        self.assertEqual(self.proof()['prompt_id'],'prompt-unit')
        self.assertEqual((self.directory/'background_image_request.json').read_bytes(),original)
        self.assertFalse((self.directory/'one_click_download_repair.json').exists())
    def test_changed_prompt_source_config_or_generated_identity_cannot_recover(self):
        self.state['prompts'][0]['prompt']='changed';self.assertIsNone(self.proof());self.state['prompts'][0]['prompt']=self.job['prompt']
        self.source.write_bytes(b'changed');self.assertIsNone(self.proof());self.source.write_bytes(b'original-video')
        self.write('rpa_generated_image.json',{**self.generated,'execution_id':'b'*32});self.assertIsNone(self.proof())
        self.write('rpa_generated_image.json',self.generated)
        (self.root/'config.yaml').write_text(json.dumps({**self.config,'rpa_app_id':'changed'}));self.assertIsNone(self.proof())
    def test_completed_response_requires_original_file_and_hash(self):
        image=self.directory/'chatgpt_background.png';image.write_bytes(b'original image')
        completed={**self.response,'status':'completed','image':str(image),'image_sha256':hashlib.sha256(image.read_bytes()).hexdigest()}
        self.write('rpa_response.json',completed);self.assertTrue(self.proof()['completed'])
        image.write_bytes(b'changed');self.assertIsNone(self.proof())

    def test_acknowledged_multiple_image_ticket_is_recoverable_download_only(self):
        self.run['error_code']='UNKNOWN_EXTERNAL_REQUEST'
        self.write('rpa_response.json',{**self.response,'error':'chatgpt_multiple_generated_images: 请人工确认图片，当前页面保留',
            'handler_fingerprint':'fad1d4006442'})
        self.write('rpa_ui_state.json',dict(identity=self.request['identity'],execution_id='a'*32,status='submitted',
            conversation_url=self.config['rpa_chatgpt_url']))
        self.write('rpa_submit_receipt.json',dict(identity=self.request['identity'],execution_id='a'*32,
            conversation_url=self.config['rpa_chatgpt_url'],status='acknowledged',baseline_turn_keys=['old-1','old-2'],
            prompt_turn_key='original-prompt-turn'))
        self.write('rpa_presubmit_checkpoint.json',dict(identity=self.request['identity'],execution_id='a'*32,
            url=self.config['rpa_chatgpt_url'],status='verified_not_submitted',instruction_count=0))
        (self.directory/'rpa_generated_image.json').unlink()
        proof=self.proof()
        self.assertTrue(proof['multiple_images_recovery'])
        self.assertTrue(proof['lookup_only'])
        self.assertEqual(proof['prompt_id'],'prompt-unit')
        self.assertFalse((self.directory/'one_click_download_repair.json').exists())

    def test_runtime_guard_allows_only_the_permitted_multiple_image_lookup_ticket(self):
        from app.integrations.shadowbot_runtime_repair import unresolved_business_tickets
        self.run['error_code']='UNKNOWN_EXTERNAL_REQUEST'
        self.write('rpa_response.json',{**self.response,'error':'chatgpt_multiple_generated_images: 保留原回执',
            'handler_fingerprint':'fad1d4006442'})
        self.write('rpa_ui_state.json',dict(identity=self.request['identity'],execution_id='a'*32,status='submitted',
            conversation_url=self.config['rpa_chatgpt_url']))
        self.write('rpa_submit_receipt.json',dict(identity=self.request['identity'],execution_id='a'*32,
            conversation_url=self.config['rpa_chatgpt_url'],status='acknowledged',baseline_turn_keys=['old-1'],
            prompt_turn_key='original-prompt-turn'))
        self.write('rpa_presubmit_checkpoint.json',dict(identity=self.request['identity'],execution_id='a'*32,
            url=self.config['rpa_chatgpt_url'],status='verified_not_submitted',instruction_count=0))
        (self.directory/'rpa_generated_image.json').unlink()
        proof=self.proof()
        self.assertTrue(proof['lookup_only'])
        permit=dict(identity=self.request['identity'],execution_id='a'*32,
            handler_fingerprint=handler.HANDLER_FINGERPRINT,action='resume_download_only',paid_requests=0,
            selection_policy='first_ordered_candidate')
        self.write('one_click_download_repair.json',permit)
        self.assertIsNone(unresolved_business_tickets(self.storage,allowed_system_presubmit=proof))
        (self.directory/'one_click_download_repair.json').unlink()
        self.assertEqual(unresolved_business_tickets(self.storage,allowed_system_presubmit=proof),
                         'RPA_BUSINESS_REQUEST_UNCONFIRMED')

    def test_completed_first_image_from_multiple_image_turn_remains_recoverable(self):
        self.run['error_code']='UNKNOWN_EXTERNAL_REQUEST'
        image=self.directory/'chatgpt_background.png';image.write_bytes(b'first-original-candidate')
        prompt_turn='original-prompt-turn'
        self.write('rpa_ui_state.json',dict(identity=self.request['identity'],execution_id='a'*32,status='image_verified',
            conversation_url=self.config['rpa_chatgpt_url'],target_path=str(image)))
        self.write('rpa_submit_receipt.json',dict(identity=self.request['identity'],execution_id='a'*32,
            conversation_url=self.config['rpa_chatgpt_url'],status='acknowledged',baseline_turn_keys=['old-1'],
            prompt_turn_key=prompt_turn))
        self.write('rpa_presubmit_checkpoint.json',dict(identity=self.request['identity'],execution_id='a'*32,
            url=self.config['rpa_chatgpt_url'],status='verified_not_submitted',instruction_count=0))
        generated={**self.generated,'prompt_turn_key':prompt_turn,'turn_key':prompt_turn,
            'selection_policy':'first_ordered_candidate','paid_requests':0}
        self.write('rpa_generated_image.json',generated)
        response={**self.response,'status':'completed','recovery':'download_only','paid_requests':0,
            'handler_fingerprint':'f0a83882e7ac','conversation_url':self.config['rpa_chatgpt_url'],
            'image':str(image),'image_sha256':hashlib.sha256(image.read_bytes()).hexdigest(),
            'generated_turn_key':prompt_turn,'generated_src':generated['src']}
        self.write('rpa_response.json',response)
        self.write('one_click_download_repair.json',dict(identity=self.request['identity'],execution_id='a'*32,
            handler_fingerprint='f0a83882e7ac',action='resume_download_only',paid_requests=0,
            selection_policy='first_ordered_candidate'))
        proof=self.proof()
        self.assertTrue(proof['completed'])
        self.assertFalse(proof.get('lookup_only',False))
        self.assertEqual(proof['image_sha256'],response['image_sha256'])
        image.write_bytes(b'tampered')
        self.assertIsNone(self.proof())


class NaturalExportTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'),'Node required')
    def test_actual_export_refuses_other_turns_duplicate_prompts_and_changed_source(self):
        script='''const exportImage=FUNCTION;
        let draws=0;const image={naturalWidth:941,naturalHeight:1672,currentSrc:'blob:original',complete:true,setAttribute(){}};
        const turn=(key,text,images)=>({textContent:text,getAttribute(n){return n==='data-turn-key'?key:null},querySelectorAll(s){return s==='[data-testid="generated-image-preview"] img'?images:[]}});
        let turns=[turn('old','old scene',[]),turn('original','full original instruction',[image])];
        global.document={querySelectorAll(s){if(s==='[data-turn-key]')return turns;if(s==='[data-factory-background-image="background"]')return [image];return []},
         createElement(){return {getContext(){return {drawImage(){draws++}}},toDataURL(){return 'data:image/png;base64,unit'}}}};
        const expected={request:{instruction:'full original instruction'},src:'blob:original',turn_key:'original',prompt_turn_key:'original'};
        const exact=JSON.parse(exportImage(null,JSON.stringify(expected)));
        const wrongTurn=JSON.parse(exportImage(null,JSON.stringify({...expected,turn_key:'foreign'})));
        image.currentSrc='blob:foreign';const wrongSource=JSON.parse(exportImage(null,JSON.stringify(expected)));image.currentSrc='blob:original';
        turns.push(turn('duplicate','full original instruction',[image]));const duplicate=JSON.parse(exportImage(null,JSON.stringify(expected)));
        process.stdout.write(JSON.stringify({exact,wrongTurn,wrongSource,duplicate,draws}));'''.replace('FUNCTION',handler.EXPORT_BOUND_PNG)
        result=json.loads(subprocess.run([shutil.which('node'),'-e',script],capture_output=True,text=True,check=True).stdout)
        self.assertEqual((result['exact']['width'],result['exact']['height']),(941,1672));self.assertEqual(result['draws'],1)
        for k in ('wrongTurn','wrongSource','duplicate'):self.assertEqual(result[k]['status'],'UNCONFIRMED')

    @unittest.skipUnless(shutil.which('node'),'Node required')
    def test_multi_image_recovery_selects_first_only_from_unique_prompt_turn(self):
        script='''const bind=FUNCTION;
        const marked=[];
        const img=src=>({naturalWidth:941,naturalHeight:1672,currentSrc:src,setAttribute(){marked.push(src)},removeAttribute(){}});
        const images=[img('blob:first'),img('blob:second')];
        const turn={textContent:'exact prompt',getAttribute(n){return n==='data-turn-key'?'turn-1':null},querySelectorAll(s){
          if(s==='[data-testid="generated-image-gallery"], [data-testid="generated-image-preview"]')return [{}];
          if(s==='[data-testid="generated-image-preview"] img, [data-testid="generated-image-gallery"] img')return images;
          return [];
        }};
        global.document={querySelectorAll(s){if(s==='[data-turn-key]')return [turn];if(s==='[data-factory-background-image]')return [];if(s==='[role="dialog"]')return [];return []}};
        const selected=JSON.parse(bind(null,JSON.stringify({instruction:'exact prompt',select_first_image:true})));
        process.stdout.write(JSON.stringify({selected,marked}));'''.replace('FUNCTION',handler.BIND_IMAGE)
        result=json.loads(subprocess.run([shutil.which('node'),'-e',script],capture_output=True,text=True,check=True).stdout)
        self.assertEqual(result['selected']['prompt_count'],1)
        self.assertEqual(result['selected']['count'],1)
        self.assertEqual(result['selected']['candidate_count'],2)
        self.assertEqual(result['selected']['selection_policy'],'first_ordered_candidate')
        self.assertEqual(result['selected']['src'],'blob:first')
        self.assertEqual(result['marked'],['blob:first'])

class BoundDownloadDispatcherTests(unittest.IsolatedAsyncioTestCase):
    async def test_completed_original_is_imported_by_same_repair_entry(self):
        from app.integrations.production_service import ProductionService
        from app.integrations.background_repair import matched_repair
        service=ProductionService.__new__(ProductionService);service.start_lock=asyncio.Lock()
        state={'tasks':[{'id':'task-unit','status':'WAITING_MANUAL','context':{'production':{}}}],
               'runs':[{'id':'run-unit','status':'waiting_review'}],'batches':[]}
        proof={'completed':True,'prompt_id':'prompt-unit','execution_id':'original-execution'}
        service.repository=SimpleNamespace(state=lambda:state);service.settings=SimpleNamespace()
        service.continue_task=AsyncMock(return_value={'accepted':True,'batch_id':'batch-unit'})
        service._repair_rpa_dependency=AsyncMock(side_effect=AssertionError('No download startup needed'))
        plan=matched_repair({'action':'RECOVER_BOUND_BACKGROUND','run_id':'run-unit','download_proof':proof})
        with patch('app.integrations.production_service.bound_download_proof',return_value=proof), \
                patch('app.integrations.production_service.permit_bound_download') as permit:
            result=await service._apply_repair_plan('task-unit',plan)
        self.assertEqual(result['paid_requests'],0);self.assertEqual(result['recovered_execution_id'],'original-execution')
        permit.assert_not_called();service._repair_rpa_dependency.assert_not_awaited()
        service.continue_task.assert_awaited_once_with('task-unit',stage='background',prompt_id='prompt-unit',explicit=True)

    async def test_other_active_work_does_not_create_recovery_permit_or_batch(self):
        from app.integrations.production_service import ProductionService
        service=ProductionService.__new__(ProductionService);service.start_lock=asyncio.Lock()
        service.repository=SimpleNamespace(state=lambda:{'runs':[],'batches':[{'status':'RUNNING'}]})
        with patch('app.integrations.production_service.permit_bound_download') as permit:
            result=await service._recover_bound_background('task-unit',{'run_id':'unit'})
        self.assertFalse(result['accepted']);self.assertEqual(result['status'],'WAITING_QUEUE');permit.assert_not_called()
