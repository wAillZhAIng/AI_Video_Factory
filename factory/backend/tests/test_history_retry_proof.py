import json
from app.integrations.history_retry_proof import validate_history_retry_chain
from test_history_hold_diagnostic import HistoryHoldFixture

class HistoryRetryProofTest(HistoryHoldFixture):
    def test_exact_chain_and_mutations(self):
        self.setup_history()
        queue=self.storage/'rpa/rpa_queue';req=self.request;path=self.directory/'background_image_request.json'
        response=self.directory/'rpa_response.json';data=json.loads(response.read_text())
        data['conversation_url']=req['chatgpt_url'];response.write_text(json.dumps(data))
        self.assertEqual(validate_history_retry_chain(path,queue,req)['status'],'PROVEN_BEFORE_INPUT')
        for name in ('rpa_ui_state.json','rpa_presubmit_checkpoint.json','rpa_submit_receipt.json','rpa_generated_image.json'):
            p=self.directory/name;p.write_text('{}');self.assertIsNone(validate_history_retry_chain(path,queue,req));p.unlink()
        for key,value in [('identity','x'),('execution_id','x'),('error','unexpected'),('handler_fingerprint','x'),('budget_reservation_reused',False)]:
            response.write_text(json.dumps({**data,key:value}));self.assertIsNone(validate_history_retry_chain(path,queue,req))
        response.write_text(json.dumps(data))
        p=queue/(req['execution_id']+'.presubmit-recovery.claim.json'); claim=json.loads(p.read_text());p.write_text(json.dumps({**claim,'budget_reservation_reused':False}));self.assertIsNone(validate_history_retry_chain(path,queue,req))
