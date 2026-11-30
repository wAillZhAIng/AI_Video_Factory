"""Actual capture/ACK/ledger replay through registration, no production effects."""
import asyncio, copy, hashlib, json
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from fastapi import HTTPException
from app.integrations.production_service import ProductionService, _serial_unknown_run_blocks
from test_runtime_adoption_canonical import CanonicalRuntimeAdoptionTests
from test_real_review import MemoryRepository

class AdoptionRegistrationIntegrationTests(TestCase):
    def setUp(self):
        self.f=CanonicalRuntimeAdoptionTests('runTest');self.f.setUp();self.addCleanup(self.f.doCleanups)
        f=self.f;b=f.f.binding;state=f.state;task=f.task;prod=task['context']['production'];record=prod['existing_background_adoption']
        directory=Path(record['export_request_path']).parent
        image=directory/'adopted_background.png';image.write_bytes(f.f.image.read_bytes())
        f.f.export['image']=str(image);f.f.export['image_sha256']=hashlib.sha256(image.read_bytes()).hexdigest()
        f.response.write_text(json.dumps(f.f.export))
        basis={k:b[k] for k in ('run_id','batch_id','prompt_id','execution_id','request_path')}
        record.update(status='PENDING_CAPTURE',basis=basis);record.pop('resolution',None)
        task['status']='WAITING_MANUAL';task['context']['person_serial_queues'][0].update(cursor=0,status='ACTIVE')
        prod.update(batch_id='batch',active_run_id='original-run',waiting={'reason':'UNKNOWN_EXTERNAL_REQUEST','stage':'background','prompt_id':'prompt-9'})
        state['batches'][0].update(status='COMPLETED_WITH_ERRORS');state['batches'][0]['items'][0].update(status='WAITING_MANUAL',stage='background')
        state['assets']=[a for a in state['assets'] if a['id']!='adopted']
        state['settings']={'production_policy':{'auto_advance':True,'auto_resume':True}}
        f.persist()
        self.repo=MemoryRepository(state);self.service=ProductionService.__new__(ProductionService)
        self.service.repository=self.repo;self.service.settings=SimpleNamespace(storage_root=f.root)
        self.service.start_lock=asyncio.Lock();self.service._fingerprint=lambda *a,**k:'8'*64
        self.service._existing_background_basis=lambda state,task_id,verify_media=False:basis
        def register(task,evidence,kind,run_id,*,prompt_id=None):
            asset={'id':'adopted','task_id':task['id'],'type':kind,'status':'READY','registry_status':'registered',
                'sha256':evidence['sha256'],'source_system':evidence['source_system'],'storage_path':evidence['path'],
                'legacy_reference':{**evidence['legacy_reference'],'prompt_id':prompt_id}}
            self.repo.mutate(lambda s:s['assets'].append(asset));return asset
        self.service.registry=SimpleNamespace(register=register)
        self.original=copy.deepcopy(state['runs'][0]);self.bound=patch('app.integrations.production_service.bound_download_proof',return_value=f.original)
        self.bound.start();self.addCleanup(self.bound.stop)

    def test_actual_capture_replay_commits_original_batch_without_rewriting_unknown(self):
        result=asyncio.run(self.service._resume_existing_background_adoption('task-1'))
        state=self.repo.state();task=state['tasks'][0]
        self.assertTrue(result['accepted']);self.assertEqual(result['batch_id'],'batch')
        self.assertEqual(state['runs'][0],self.original);self.assertEqual(state['runs'][0]['error_code'],'UNKNOWN_EXTERNAL_REQUEST')
        self.assertEqual(task['context']['production']['existing_background_adoption']['status'],'CONSUMED')
        self.assertEqual(state['batches'][0]['status'],'QUEUED')
        self.assertFalse(_serial_unknown_run_blocks(state,'task-1',self.f.root))
        state['reviews'][0]['status']='rejected'
        self.assertTrue(_serial_unknown_run_blocks(state,'task-1',self.f.root))
