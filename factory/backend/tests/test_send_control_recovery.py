import json
from pathlib import Path
from unittest.mock import patch, Mock
from types import SimpleNamespace
import unittest
import test_factory_rpa_presubmit_recovery as f
from app.integrations import factory_shadowbot_chatgpt as handler
from app.integrations.background_download_repair import permit_bound_download

class SendControlRecoveryTests(unittest.TestCase):
    setUp=f.FactoryRPAPresubmitRecoveryTests.setUp
    write_response=f.FactoryRPAPresubmitRecoveryTests.write_response
    def prepare(self):
        self.write_response({**self.response,'error':'chatgpt_control_not_unique:send:0; browser preserved'})
        self.legacy.save_response(self.directory/'rpa_ui_state.json',dict(identity=self.request['identity'],status='submitting',conversation_url=self.request['chatgpt_url']))
        self.legacy.save_response(self.directory/'rpa_presubmit_checkpoint.json',dict(identity=self.request['identity'],execution_id=self.request['execution_id'],status='verified_not_submitted',instruction_count=0,turn_keys=['original'],url=self.request['chatgpt_url']))
    def test_before_send_failure_needs_no_click_receipt_and_explicit_button_intent(self):
        self.prepare();original=self.path.read_bytes()
        self.assertTrue(handler.send_recovery(self.path,self.request));self.assertEqual(handler.next_request(self.queue),'')
        permit_bound_download(dict(request_path=str(self.path),identity=self.request['identity'],execution_id=self.request['execution_id'],handler_fingerprint=handler.HANDLER_FINGERPRINT,send_ready=True))
        self.assertEqual(handler.next_request(self.queue),str(self.path));self.assertEqual(handler.next_request(self.queue),'')
        self.assertEqual(self.path.read_bytes(),original)
        (self.directory/'rpa_submit_receipt.json').write_text('{}')
        self.assertFalse(handler.send_recovery(self.path,self.request))
    def run_resume(self,draft):
        self.prepare();page=Mock();page.get_url.return_value=self.request['chatgpt_url']
        snapshot=dict(text='',buttons=[],images=[],editors=[dict(input_text=draft,disabled=False)])
        evidence=dict(url=self.request['chatgpt_url'],turn_count=1,instruction_count=0,turn_keys=['original'])
        page.execute_javascript.side_effect=lambda script,argument=None:json.dumps(evidence if script==handler.CHECK_UNSUBMITTED else dict(prompt_matches=True,prompt_count=1,count=1,src='blob:new',turn_key='new') if script==handler.BIND_IMAGE else snapshot)
        clock=[0];self.legacy.control=Mock();self.legacy.download_image=Mock(return_value={'image':'unit-original.png'})
        with patch.dict('sys.modules',{'xbot':SimpleNamespace(web=SimpleNamespace(get=lambda **kw:page))}),patch.object(handler.time,'monotonic',side_effect=lambda:clock[0]),patch.object(handler.time,'sleep',side_effect=lambda n:clock.__setitem__(0,clock[0]+n)):
            return handler.run_existing_conversation(self.legacy,self.path,self.request,recovery='send_ready')
    def test_identical_original_draft_is_sent_once_without_repasting(self):
        result=self.run_resume(self.request['instruction']);self.assertEqual(result['status'],'completed')
        self.legacy.control.return_value.click.assert_called_once();self.legacy.download_image.assert_called_once()
    def test_foreign_draft_is_preserved_without_click(self):
        result=self.run_resume('foreign unsent draft');self.assertEqual(result['status'],'failed')
        self.legacy.control.assert_not_called();self.legacy.download_image.assert_not_called()
