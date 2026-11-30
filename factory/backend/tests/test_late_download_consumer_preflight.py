"""Read-only revalidation before starting a late-download consumer."""
from test_late_bound_manual_person import ManualPersonLateDownloadTests
import copy
import json

class LateConsumerPreflightTests(ManualPersonLateDownloadTests):
    async def test_preflight_verifies_exact_intent_and_rejects_identity_changes(self):
        original=self.fixture.proof();binding=self.binding(original)
        observed={}
        def handler(storage,factory,task_id,*,expected_business_recovery,verify_late_download=None):
            self.assertIsNotNone(verify_late_download)
            observed['valid']=verify_late_download()
            before=self.repository.state()
            for name,change in [
                ('intent',lambda s:s['tasks'][0]['context']['production']['bound_download_recovery'].update(execution_id='foreign')),
                ('approval',lambda s:s['reviews'][0].update(status='pending')),
                ('other_unknown',lambda s:s['runs'].append({'id':'foreign','task_id':task_id,'status':'failed','error_code':'UNKNOWN_EXTERNAL_REQUEST','stage':'background'})),
                ('pause',lambda s:s['batches'][0].update(status='PAUSED')),
                ('binding',lambda s:s['tasks'][0]['context']['production']['bound_download_recovery']['late_download_binding'].update(manual_review_id='foreign')),
            ]:
                self.repository.value=copy.deepcopy(before);self.repository.mutate(change)
                observed[name]=verify_late_download()
            self.repository.value=before
            permit=self.fixture.directory/'one_click_download_repair.json'
            data=permit.read_bytes(); damaged=json.loads(data);damaged['prompt_turn_key']='foreign-turn'
            permit.write_text(json.dumps(damaged)); observed['permit']=verify_late_download();permit.write_bytes(data)
            manifest=self.fixture.fixture.root/'manifest.json'
            data=manifest.read_bytes();manifest.write_bytes(b'tampered');observed['media']=verify_late_download();manifest.write_bytes(data)
            return {'ready':False,'error_code':'UNIT_ONLY'}
        self.production.rpa_runtime_repair=handler
        result=await self.production._recover_bound_background(self.task_id,{'run_id':'run-unit', 'download_proof':original,'late_download_binding':binding})
        self.assertFalse(result['accepted'])
        self.assertTrue(observed['valid'])
        self.assertFalse(any(observed[name] for name in ('intent','approval','other_unknown','pause','binding','permit','media')))
