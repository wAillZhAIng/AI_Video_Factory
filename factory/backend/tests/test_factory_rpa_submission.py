import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.integrations import factory_shadowbot_chatgpt as handler


@unittest.skipUnless(shutil.which("node"), "Node needed for actual RPA DOM marking")
class FactoryRPASubmissionTests(unittest.TestCase):
    def setUp(self):
        self.consumer = handler.legacy_consumer()

    def javascript(self, script):
        script = script.replace("MARK_FUNCTION", self.consumer.MARK_CONTROL).replace("NEW_IMAGE_FUNCTION", self.consumer.NEW_IMAGE)
        result = subprocess.run([shutil.which("node"), "-e", script], capture_output=True, text=True, timeout=10, check=True)
        return json.loads(result.stdout)

    def test_two_tickets_replace_send_marker_and_never_click_hidden_old_control(self):
        cases = self.javascript("""const mark=MARK_FUNCTION;
        const button=(text,marker)=>({innerText:text,visible:true,clicks:0,attrs:{'data-video-auto-control':marker},
            get offsetWidth(){return this.visible?20:0;},offsetHeight:0,getClientRects(){return [];},
            getAttribute(k){return this.attrs[k]??null;},setAttribute(k,v){this.attrs[k]=v;},
            removeAttribute(k){delete this.attrs[k];},click(){this.clicks++;}});
        const oldSend=button('发送'),newSend=button('发送'),download=button('下载','download');
        newSend.visible=false;
        const controls=[oldSend,newSend,download];
        global.document={querySelectorAll(s){
            if(s==='button,[role=switch],a')return controls;
            if(s==='[data-video-auto-control]')return controls.filter(e=>e.getAttribute('data-video-auto-control'));
            throw Error(s);
        }};
        const spec=JSON.stringify({marker:'send',labels:['发送']});
        const first=JSON.parse(mark(null,spec));
        oldSend.visible=false;newSend.visible=true;
        const second=JSON.parse(mark(null,spec));
        const marked=controls.filter(e=>e.getAttribute('data-video-auto-control')==='send');
        marked[0].click();
        process.stdout.write(JSON.stringify({first,second,sendCount:marked.length,oldMarker:oldSend.getAttribute('data-video-auto-control'),
            oldClicks:oldSend.clicks,newClicks:newSend.clicks,downloadMarker:download.getAttribute('data-video-auto-control')}));""")
        self.assertEqual(cases["first"], {"count": 1})
        self.assertEqual(cases["second"], {"count": 1})
        self.assertEqual(cases["sendCount"], 1)
        self.assertIsNone(cases["oldMarker"])
        self.assertEqual(cases["oldClicks"], 0)
        self.assertEqual(cases["newClicks"], 1)
        self.assertEqual(cases["downloadMarker"], "download")

    def test_next_background_replaces_previous_image_marker_before_opening_viewer(self):
        cases = self.javascript("""const inspect=NEW_IMAGE_FUNCTION;
        const image=src=>({currentSrc:src,naturalWidth:941,naturalHeight:1672,attrs:{},clicks:0,
            setAttribute(k,v){this.attrs[k]=v;},removeAttribute(k){delete this.attrs[k];},
            getAttribute(k){return this.attrs[k]??null;},click(){this.clicks++;}});
        const bg01=image('blob:BG01'),bg02=image('blob:BG02');
        const turn=(key,img)=>({getAttribute(k){return k==='data-turn-key'?key:null;},
            querySelectorAll(s){if(s==='[data-testid="generated-image-preview"] img')return [img];throw Error(s);}});
        let turns=[turn('turn01',bg01)];
        global.document={querySelectorAll(s){
            if(s==='[data-turn-key]')return turns;
            if(s==='[data-video-auto-image]')return [bg01,bg02].filter(e=>e.getAttribute('data-video-auto-image'));
            throw Error(s);
        }};
        const first=JSON.parse(inspect(null,JSON.stringify({sources:[],turn_keys:[]})));
        turns.push(turn('turn02',bg02));
        const second=JSON.parse(inspect(null,JSON.stringify({sources:['blob:BG01'],turn_keys:['turn01']})));
        const marked=[bg01,bg02].filter(e=>e.getAttribute('data-video-auto-image')==='background');
        marked[0].click();
        process.stdout.write(JSON.stringify({first,second,count:marked.length,oldMarker:bg01.getAttribute('data-video-auto-image'),
            oldClicks:bg01.clicks,newClicks:bg02.clicks}));""")
        self.assertEqual(cases["first"]["src"], "blob:BG01")
        self.assertEqual(cases["second"], {"count": 1, "src": "blob:BG02", "turn_key": "turn02"})
        self.assertEqual(cases["count"], 1)
        self.assertIsNone(cases["oldMarker"])
        self.assertEqual(cases["oldClicks"], 0)
        self.assertEqual(cases["newClicks"], 1)

    def test_marker_fix_does_not_modify_legacy_consumer_file(self):
        self.assertEqual(hashlib.sha256(handler.LEGACY_CONSUMER.read_bytes()).hexdigest(), handler.LEGACY_SHA256)


class FactoryRPAConfirmedSendTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.legacy = handler.legacy_consumer()
        self.request = {"identity": "a" * 64, "execution_id": "b" * 32,
            "chatgpt_url": "https://chatgpt.com/c/12345678-1234-1234-1234-123456789abc",
            "instruction": "Exact current background instruction", "download_dir": str(self.directory)}
        self.before = {"instruction_count": 0, "turn_keys": ["turn-old"], "prompt_turn_key": None}
        self.button = Mock()
        self.page = Mock()
        self.page.get_url.return_value = self.request["chatgpt_url"]

    def configure(self, after, *, text="", draft=None, disabled=False, viewer_open=False):
        evidence = iter([self.before, after])
        self.page.execute_javascript.side_effect = lambda script, argument=None: json.dumps(
            next(evidence) if script == handler.CHECK_UNSUBMITTED else {"viewer_open": viewer_open}
            if script == handler.VERIFY_VIEWER else {"text": text,
                "editors": [{"input_text": self.request["instruction"] if draft is None else draft}],
                "marked_controls": [{"marker": "send", "visible": True, "disabled": disabled}], "buttons": []})
        return handler.ConfirmedSend(self.page, self.button, self.legacy, self.request)

    def receipt(self):
        return json.loads((self.directory / "rpa_submit_receipt.json").read_text())

    def test_new_unique_prompt_turn_acknowledges_one_send(self):
        sender = self.configure({"instruction_count": 1, "turn_keys": ["turn-old", "turn-new"],
                                 "prompt_turn_key": "turn-new"})
        sender.click()
        self.button.click.assert_called_once_with()
        receipt = self.receipt()
        self.assertEqual(receipt["status"], "acknowledged")
        self.assertEqual(receipt["prompt_turn_key"], "turn-new")
        self.assertEqual(receipt["baseline_turn_keys"], ["turn-old"])
        self.assertEqual(receipt["identity"], self.request["identity"])
        self.assertEqual(receipt["execution_id"], self.request["execution_id"])

    def test_unacknowledged_or_reused_turn_never_clicks_again(self):
        for after in (self.before, {"instruction_count": 1, "turn_keys": ["turn-old"], "prompt_turn_key": "turn-old"}):
            with self.subTest(after=after):
                self.button.reset_mock()
                sender = self.configure(after)
                with patch.object(handler.time, "monotonic", side_effect=[0, 0, 31]), patch.object(handler.time, "sleep") as sleep:
                    with self.assertRaisesRegex(RuntimeError, "UNKNOWN_EXTERNAL_REQUEST"):
                        sender.click()
                self.button.click.assert_called_once_with()
                sleep.assert_not_called()
                self.assertEqual(self.receipt()["status"], "unconfirmed")

    def test_existing_prompt_prevents_even_first_click(self):
        self.before = {"instruction_count": 1, "turn_keys": ["turn-old"], "prompt_turn_key": "turn-old"}
        with self.assertRaisesRegex(RuntimeError, "UNKNOWN_EXTERNAL_REQUEST"):
            self.configure(self.before).click()
        self.button.click.assert_not_called()
        self.assertFalse((self.directory / "rpa_submit_receipt.json").exists())

    def test_verification_before_click_blocks_submission(self):
        sender = self.configure({"instruction_count": 1, "turn_keys": ["turn-old", "turn-new"],
                                 "prompt_turn_key": "turn-new"}, text="verify you are human")
        with self.assertRaisesRegex(RuntimeError, "chatgpt_verification_required"):
            sender.click()
        self.button.click.assert_not_called()
        self.assertFalse((self.directory / "rpa_submit_receipt.json").exists())

    def test_changed_draft_blocks_submission_without_replacing_user_text(self):
        sender = self.configure(self.before, draft="Different private draft")
        with self.assertRaisesRegex(RuntimeError, "UNKNOWN_EXTERNAL_REQUEST"):
            sender.click()
        self.button.click.assert_not_called()
        self.assertFalse((self.directory / "rpa_submit_receipt.json").exists())
        self.assertEqual(self.page.execute_javascript.call_count, 2)

    def test_disabled_send_times_out_without_any_click_or_submission_receipt(self):
        sender = self.configure(self.before, disabled=True)
        with patch.object(handler.time, "monotonic", side_effect=[0, 31]), patch.object(handler.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "UNKNOWN_EXTERNAL_REQUEST"):
                sender.click()
        self.button.click.assert_not_called()
        sleep.assert_not_called()
        self.assertFalse((self.directory / "rpa_submit_receipt.json").exists())

    def test_open_viewer_blocks_even_an_enabled_send_and_exact_draft(self):
        sender = self.configure(self.before, viewer_open=True)
        with self.assertRaisesRegex(RuntimeError, "UNKNOWN_EXTERNAL_REQUEST"):
            sender.click()
        self.button.click.assert_not_called()
        self.assertFalse((self.directory / "rpa_submit_receipt.json").exists())


if __name__ == "__main__":
    unittest.main()
