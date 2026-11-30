import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from app.integrations import factory_shadowbot_chatgpt as handler


class FactoryRPAPresubmitRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.directory = self.root / "storage/rpa/backgrounds/real-task/BG01"
        self.queue = self.root / "storage/rpa/rpa_queue"
        self.directory.mkdir(parents=True)
        self.queue.mkdir()
        instruction, app_id = "完整提示词\nnew room", "existing-app"
        identity = hashlib.sha256(json.dumps({"instruction": instruction, "app_id": app_id}, ensure_ascii=False,
                                           sort_keys=True).encode()).hexdigest()
        self.request = {"action": "generate", "identity": identity, "execution_id": "a" * 32,
            "instruction": instruction, "chatgpt_url": "https://chatgpt.com/c/12345678-1234-1234-1234-123456789abc",
            "download_dir": str(self.directory), "response_path": str(self.directory / "rpa_response.json")}
        self.path = self.directory / "background_image_request.json"
        self.path.write_text(json.dumps(self.request))
        (self.directory / "background_image.json").write_text(json.dumps({"identity": identity, "execution_id": "a" * 32,
            "app_id": app_id, "instruction": instruction, "status": "failed"}))
        self.response = {"identity": identity, "execution_id": "a" * 32, "status": "failed",
            "conversation_url": self.request["chatgpt_url"],
            "error": handler.PRE_SUBMIT_LOAD_ERROR + "\n at ChromiumBrowserService.IsLoadCompleted"}
        self.write_response(self.response)
        self.ticket = {"identity": identity, "execution_id": "a" * 32, "request_path": str(self.path)}
        for suffix in (".json", ".claim.json"):
            (self.queue / ("a" * 32 + suffix)).write_text(json.dumps(self.ticket))
        self.legacy = handler.legacy_consumer()
        self.legacy.next_request = Mock(return_value="")
        for replacement in (patch.object(handler, "FACTORY_ROOT", self.root),
                            patch.object(handler, "legacy_consumer", return_value=self.legacy)):
            replacement.start()
            self.addCleanup(replacement.stop)

    def write_response(self, value):
        Path(self.request["response_path"]).write_text(json.dumps(value))

    def page(self, *, draft="", instructions=0, turns=3, disabled=False, url=None, captcha=False):
        snapshot = {"url": url or self.request["chatgpt_url"], "text": "verify you are human" if captcha else "",
            "editors": [{"tag":"DIV","id":"","role":"textbox","editable":"true","label":"询问 ChatGPT","input_text": draft, "disabled": disabled}], "buttons": [], "images": [], "turn_keys": ["old"]}
        evidence = {"url": snapshot["url"], "turn_count": turns, "instruction_count": instructions}
        page = Mock()
        page.get_url.return_value = snapshot["url"]
        page.execute_javascript.side_effect = lambda script, argument=None: json.dumps(
            evidence if script == handler.CHECK_UNSUBMITTED else {"count": 0} if script == self.legacy.NEW_IMAGE else [] if script == handler.PROBE_VISIBLE_ALERTS else snapshot)
        return page

    def run_existing(self, page, *, recovery=True, request=None):
        web = SimpleNamespace(get=Mock(return_value=page))
        with patch.dict(sys.modules, {"xbot": SimpleNamespace(web=web)}):
            result = handler.run_existing_conversation(self.legacy, self.path, request or self.request, recovery=recovery)
        return result, web

    def test_exact_presubmit_failure_reuses_identity_and_only_one_recovery_claim(self):
        request_bytes, claim_bytes = self.path.read_bytes(), (self.queue / ("a" * 32 + ".claim.json")).read_bytes()
        self.assertTrue(handler.presubmit_recovery(self.path, self.request))
        self.assertEqual(handler.next_request(self.queue), str(self.path))
        self.assertEqual(handler.next_request(self.queue), "")
        claim = json.loads(next(self.queue.glob("*.presubmit-recovery-*.claim.json")).read_text())
        self.assertEqual(claim["action"], "resume_before_submit")
        self.assertEqual(claim["identity"], self.request["identity"])
        self.assertEqual(claim["execution_id"], self.request["execution_id"])
        self.assertTrue(claim["budget_reservation_reused"])
        self.assertEqual(self.path.read_bytes(), request_bytes)
        self.assertEqual((self.queue / ("a" * 32 + ".claim.json")).read_bytes(), claim_bytes)

    def test_any_submission_image_or_unknown_response_disallows_recovery(self):
        for name in ("rpa_ui_state.json", "rpa_generated_image.json", "background.png", "chatgpt_background.webp"):
            p = self.directory / name
            p.write_text("evidence")
            self.assertFalse(handler.presubmit_recovery(self.path, self.request), name)
            p.unlink()
        for key, value in (("identity", "b" * 64), ("execution_id", "b" * 32), ("status", "completed"),
                           ("error", "UNKNOWN_EXTERNAL_REQUEST"), ("error", handler.PRE_SUBMIT_LOAD_ERROR + "other"),
                           ("conversation_url", "https://chatgpt.com/")):
            self.write_response({**self.response, key: value})
            self.assertFalse(handler.presubmit_recovery(self.path, self.request), key)
        self.write_response(self.response)
        (self.queue / ("a" * 32 + ".claim.json")).write_text(json.dumps({**self.ticket, "identity": "b" * 64}))
        self.assertFalse(handler.presubmit_recovery(self.path, self.request))

    def test_unknown_prior_response_never_falls_back_to_generation(self):
        self.write_response({**self.response, "error": "unclassified failure"})
        with patch.object(handler, "run_existing_conversation") as run:
            with self.assertRaisesRegex(RuntimeError, "UNKNOWN_EXTERNAL_REQUEST"):
                handler.main({"request_path": str(self.path)})
        run.assert_not_called()

    def test_download_only_never_enters_presubmit_generation(self):
        self.assertTrue(handler.presubmit_recovery(self.path, self.request))
        response_bytes = Path(self.request["response_path"]).read_bytes()
        with patch.object(handler, "run_existing_conversation") as run:
            with self.assertRaisesRegex(RuntimeError, "UNKNOWN_EXTERNAL_REQUEST"):
                handler.main({"request_path": str(self.path), "download_only": True})
        run.assert_not_called()
        self.assertEqual(Path(self.request["response_path"]).read_bytes(), response_bytes)
        self.assertFalse((self.directory / "rpa_ui_state.json").exists())

    def test_existing_page_dom_gate_then_legacy_generation_without_navigation(self):
        page = self.page()
        self.legacy.generate = Mock(side_effect=lambda p, r: (p.navigate(r["chatgpt_url"], load_timeout=45)
            or {"image": "test-result", "conversation_url": r["chatgpt_url"]}))
        old_response = Path(self.request["response_path"]).read_bytes()
        result, web = self.run_existing(page)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["budget_reservation_reused"])
        self.assertEqual(result["execution_id"], self.request["execution_id"])
        web.get.assert_called_once_with(url=self.request["chatgpt_url"], mode="chrome", use_wildcard=False,
                                       open_page=False, load_timeout=0, silent_running=True)
        page.navigate.assert_not_called()
        self.legacy.generate.assert_called_once()
        self.assertEqual(next(self.directory.glob("rpa_response_presubmit_*.json")).read_bytes(), old_response)
        checkpoint = json.loads((self.directory / "rpa_presubmit_checkpoint.json").read_text())
        self.assertEqual(checkpoint["status"], "verified_not_submitted")
        self.assertEqual(checkpoint["instruction_count"], 0)

    def test_draft_existing_prompt_missing_history_captcha_and_disabled_editor_block_submission(self):
        self.legacy.generate = Mock()
        for kwargs in ({"draft": "private draft"}, {"instructions": 1}, {"turns": 0}, {"captcha": True},
                       {"disabled": True}, {"url": "https://chatgpt.com/c/87654321-1234-1234-1234-123456789abc"}):
            with self.subTest(kwargs=kwargs):
                result, _ = self.run_existing(self.page(**kwargs))
                self.assertEqual(result["status"], "failed")
                self.assertNotIn("private draft", json.dumps(result))
        self.legacy.generate.assert_not_called()

    def test_probe_uses_existing_page_without_navigation_or_generation(self):
        self.legacy.generate = Mock()
        result, _ = self.run_existing(self.page(), recovery=False, request={**self.request, "action": "probe"})
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["snapshot"]["editors"][0]["input_text"], "")
        self.legacy.generate.assert_not_called()

    def probe_snapshot(self, *, editor='pending-conversation-input', text='', buttons=None, draft='', url=None):
        return {'url':url or self.request['chatgpt_url'],'text':text,'buttons':buttons or [],
                'editors':[{'tag':'DIV','id':'' if editor=='composer' else editor,'role':'textbox','editable':'true','label':'询问 ChatGPT','input_text':draft,'disabled':False}],'images':[],'turn_keys':[]}

    def run_probe_snapshots(self, snapshots, *, lookup_error=None):
        page=self.page();sequence=list(snapshots);last=sequence[-1];current=[None]
        def read(script,argument=None):
            if script == handler.PROBE_VISIBLE_ALERTS: return json.dumps((current[0] or {}).get('page_alerts',[]))
            current[0]=sequence.pop(0) if sequence else last
            return json.dumps(current[0])
        page.execute_javascript=Mock(side_effect=read)
        web=SimpleNamespace(get=Mock(side_effect=[lookup_error,page] if lookup_error else [page]))
        clock=[0.0]
        def sleep(seconds): clock[0]+=seconds
        with patch.dict(sys.modules,{'xbot':SimpleNamespace(web=web)}), \
             patch.object(handler.time,'monotonic',side_effect=lambda:clock[0]), \
             patch.object(handler.time,'sleep',side_effect=sleep):
            result=handler.run_existing_conversation(self.legacy,self.path,{**self.request,'action':'probe'},recovery=False)
        return result,web,page,clock[0]

    def test_probe_waits_on_one_attached_tab_for_real_composer_without_dom_mutation(self):
        self.legacy.generate=Mock()
        loading=self.probe_snapshot();ready=self.probe_snapshot(editor='composer')
        result,web,page,elapsed=self.run_probe_snapshots([loading,loading,ready])
        self.assertEqual(result['status'],'completed');self.assertEqual(result['snapshot']['editors'][0]['label'],'询问 ChatGPT')
        self.assertEqual(elapsed,4);self.assertEqual(web.get.call_count,1)
        self.assertTrue(all(call.args[0] in {self.legacy.SNAPSHOT,handler.PROBE_VISIBLE_ALERTS} for call in page.execute_javascript.call_args_list))
        self.legacy.generate.assert_not_called();page.navigate.assert_not_called()

    def test_probe_timeout_returns_last_loading_snapshot_without_opening_again(self):
        missing=RuntimeError('Message:未找到匹配的网页\nCode:108,StackTrace:')
        result,web,page,elapsed=self.run_probe_snapshots([self.probe_snapshot()],lookup_error=missing)
        self.assertEqual(result['status'],'completed');self.assertEqual(result['snapshot']['editors'][0]['id'],'pending-conversation-input')
        self.assertEqual(elapsed,50);self.assertEqual(web.get.call_count,2)
        self.assertTrue(all(call.args[0] in {self.legacy.SNAPSHOT,handler.PROBE_VISIBLE_ALERTS} for call in page.execute_javascript.call_args_list))

    def test_probe_stops_on_login_draft_error_and_captcha_preserving_final_snapshot(self):
        cases=[(self.probe_snapshot(buttons=[{'text':'Log in'}]),'completed'),
               (self.probe_snapshot(draft='private draft'),'completed'),
               ({**self.probe_snapshot(),'page_alerts':['something went wrong']},'completed'),
               (self.probe_snapshot(text='verify you are human'),'failed')]
        for snapshot,status in cases:
            with self.subTest(status=status,text=snapshot['text']):
                result,web,page,elapsed=self.run_probe_snapshots([snapshot])
                self.assertEqual(result['status'],status);self.assertEqual(result['snapshot'],{**snapshot,'page_alerts':snapshot.get('page_alerts',[])})
                self.assertEqual(elapsed,0);self.assertEqual(web.get.call_count,1)
                self.assertEqual(page.execute_javascript.call_count,2)

    def test_unrelated_editor_is_never_a_generation_composer(self):
        page=self.page();snapshot=self.probe_snapshot(editor='search-box')
        page.execute_javascript.side_effect=lambda script,argument=None: json.dumps(
            {'url':self.request['chatgpt_url'],'turn_count':1,'instruction_count':0} if script==handler.CHECK_UNSUBMITTED else [] if script==handler.PROBE_VISIBLE_ALERTS else snapshot)
        self.legacy.generate=Mock()
        result,_=self.run_existing(page,recovery=False)
        self.assertEqual(result['status'],'failed');self.assertIn('COMPOSER_NOT_READY',result['error'])
        self.legacy.generate.assert_not_called()

    def test_alert_or_login_after_probe_blocks_business_before_input(self):
        for alert,buttons in [('verify you are human',[]),('try again later',[]),('',[{'text':'登录'}])]:
            with self.subTest(alert=alert,buttons=buttons):
                page=self.page();snapshot=self.probe_snapshot(editor='composer',buttons=buttons)
                page.execute_javascript.side_effect=lambda script,argument=None: json.dumps([alert] if script==handler.PROBE_VISIBLE_ALERTS else snapshot)
                self.legacy.generate=Mock()
                result,_=self.run_existing(page,recovery=False)
                self.assertEqual(result['status'],'failed');self.legacy.generate.assert_not_called()

    def test_security_change_before_paste_or_send_never_transmits(self):
        page=self.page();snapshot=self.probe_snapshot(editor='composer')
        page.execute_javascript.side_effect=lambda script,argument=None: json.dumps(['verify you are human'] if script==handler.PROBE_VISIBLE_ALERTS else snapshot)
        wrapped=handler.ExistingConversation(page,self.legacy,self.request)
        with self.assertRaisesRegex(RuntimeError,'verification_required'):
            wrapped.execute_javascript(self.legacy.INSERT_TEXT,argument=self.request['instruction'])
        self.assertTrue(all(c.args[0]!=self.legacy.INSERT_TEXT for c in page.execute_javascript.call_args_list))
        button=Mock()
        with self.assertRaisesRegex(RuntimeError,'verification_required'):
            handler.ConfirmedSend(page,button,self.legacy,self.request).click()
        button.click.assert_not_called()

    def test_probe_stops_if_fixed_url_changes_during_wait(self):
        changed=self.probe_snapshot(url='https://chatgpt.com/c/87654321-1234-1234-1234-123456789abc')
        result,web,page,elapsed=self.run_probe_snapshots([self.probe_snapshot(),changed])
        self.assertEqual(result['status'],'failed');self.assertIn('fixed_chat_mismatch',result['error'])
        self.assertEqual(result['snapshot']['url'],changed['url']);self.assertEqual(elapsed,2)
        self.assertEqual(web.get.call_count,1)

    def test_probe_preserves_latest_snapshot_when_alert_read_fails(self):
        page=self.page();snapshot=self.probe_snapshot()
        def read(script,argument=None):
            if script==handler.PROBE_VISIBLE_ALERTS: raise RuntimeError('alert unavailable')
            return json.dumps(snapshot)
        page.execute_javascript.side_effect=read
        result,web=self.run_existing(page,recovery=False,request={**self.request,'action':'probe'})
        self.assertEqual(result['status'],'failed');self.assertEqual(result['snapshot'],snapshot)
        self.assertEqual(web.get.call_count,1)

    def test_probe_alerts_stop_wait_without_generation(self):
        for alert in ('verify you are human','try again later','请先登录'):
            with self.subTest(alert=alert):
                snapshot={**self.probe_snapshot(),'page_alerts':[alert]}
                result,web,page,elapsed=self.run_probe_snapshots([snapshot])
                self.assertEqual(result['status'],'completed');self.assertEqual(elapsed,0)
                self.assertEqual(result['snapshot']['page_alerts'],[alert]);self.assertEqual(web.get.call_count,1)

    def test_missing_fixed_page_opens_same_conversation_for_unpaid_probe(self):
        page = self.page()
        missing = RuntimeError("Message:未找到匹配的网页\nCode:108,StackTrace: browser lookup")
        web = SimpleNamespace(get=Mock(side_effect=[missing, page]))
        self.legacy.generate = Mock()
        with patch.dict(sys.modules, {"xbot": SimpleNamespace(web=web)}):
            result = handler.run_existing_conversation(self.legacy, self.path,
                {**self.request, "action": "probe"}, recovery=False)
        self.assertEqual(result["status"], "completed")
        fixed_url = self.request["chatgpt_url"]
        self.assertEqual(web.get.call_args_list, [
            call(url=fixed_url, mode="chrome", use_wildcard=False, open_page=False,
                 load_timeout=0, silent_running=True),
            call(url=fixed_url, mode="chrome", use_wildcard=False, open_page=True,
                 page_url=fixed_url, load_timeout=0, silent_running=True)])
        self.legacy.generate.assert_not_called()
        page.navigate.assert_not_called()

        page.find_by_css.assert_called_once_with("main", timeout=30)

    def test_system_page_debugger_only_reopens_configured_unpaid_probe(self):
        page = self.page()
        exact = RuntimeError(handler.SYSTEM_PAGE_DEBUGGER_ERROR + ' browser stack')
        web = SimpleNamespace(get=Mock(side_effect=[exact, page]))
        self.legacy.generate = Mock()
        with patch.dict(sys.modules, {'xbot': SimpleNamespace(web=web)}), \
                patch.object(handler, '_configured_probe_conversation', return_value=True):
            result = handler.run_existing_conversation(self.legacy, self.path,
                {**self.request, 'action':'probe'}, recovery=False)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(web.get.call_count, 2)
        self.assertTrue(web.get.call_args.kwargs['open_page'])
        self.assertEqual(web.get.call_args.kwargs['page_url'], self.request['chatgpt_url'])
        self.legacy.generate.assert_not_called()

    def test_system_page_does_not_open_for_business_recovery_bad_url_or_other_error(self):
        cases = [({**self.request, 'action':'generate'}, False, True, handler.SYSTEM_PAGE_DEBUGGER_ERROR),
                 ({**self.request, 'action':'probe'}, True, True, handler.SYSTEM_PAGE_DEBUGGER_ERROR),
                 ({**self.request, 'action':'probe'}, False, False, handler.SYSTEM_PAGE_DEBUGGER_ERROR),
                 ({**self.request, 'action':'probe'}, False, True, 'Message:权限失败\nCode:1,StackTrace:')]
        for request, recovery, configured, error in cases:
            with self.subTest(request=request['action'], recovery=recovery, configured=configured):
                web = SimpleNamespace(get=Mock(side_effect=RuntimeError(error)))
                with patch.dict(sys.modules, {'xbot': SimpleNamespace(web=web)}), \
                        patch.object(handler, '_configured_probe_conversation', return_value=configured):
                    result = handler.run_existing_conversation(self.legacy, self.path, request, recovery=recovery)
                self.assertEqual(result['status'], 'failed')
                self.assertEqual(web.get.call_count, 1)

    def test_configured_probe_conversation_rejects_changed_missing_or_duplicate_config(self):
        directory = self.root / 'legacy'; directory.mkdir()
        consumer = directory / 'shadowbot_chatgpt.py'; consumer.write_text('placeholder')
        config = directory / 'config.yaml'
        with patch.object(handler, 'LEGACY_CONSUMER', consumer):
            self.assertFalse(handler._configured_probe_conversation(self.request['chatgpt_url']))
            config.write_text('rpa_chatgpt_url: '+self.request['chatgpt_url']+'\n')
            self.assertTrue(handler._configured_probe_conversation(self.request['chatgpt_url']))
            self.assertFalse(handler._configured_probe_conversation('https://example.com/c/123'))
            config.write_text(config.read_text()+'rpa_chatgpt_url: '+self.request['chatgpt_url']+'\n')
            self.assertFalse(handler._configured_probe_conversation(self.request['chatgpt_url']))

    def test_other_sdk_errors_do_not_open_another_page(self):
        self.legacy.generate = Mock()
        for message in ("Message:网页加载失败\nCode:1,StackTrace: browser loading",
                        "Message:权限不足\nCode:107,StackTrace: browser lookup",
                        "Message:未找到匹配的网页\nCode:1108,StackTrace: browser lookup",
                        "UNKNOWN_EXTERNAL_REQUEST"):
            with self.subTest(message=message):
                web = SimpleNamespace(get=Mock(side_effect=RuntimeError(message)))
                with patch.dict(sys.modules, {"xbot": SimpleNamespace(web=web)}):
                    result = handler.run_existing_conversation(self.legacy, self.path,
                        {**self.request, "action": "probe"}, recovery=False)
                self.assertEqual(result["status"], "failed")
                self.assertEqual(web.get.call_count, 1)
        self.legacy.generate.assert_not_called()

    def test_reopened_page_draft_or_verification_still_blocks_generation(self):
        self.legacy.generate = Mock()
        for kwargs in ({"draft": "private draft"}, {"captcha": True}):
            with self.subTest(kwargs=kwargs):
                page = self.page(**kwargs)
                web = SimpleNamespace(get=Mock(side_effect=[
                    RuntimeError("Message:未找到匹配的网页\nCode:108,StackTrace: browser lookup"), page]))
                with patch.dict(sys.modules, {"xbot": SimpleNamespace(web=web)}):
                    result = handler.run_existing_conversation(self.legacy, self.path,
                        self.request, recovery=False)
                self.assertEqual(web.get.call_count, 2)
                self.assertEqual(result["status"], "failed")
                self.assertNotIn("private draft", json.dumps(result))
                page.navigate.assert_not_called()
        self.legacy.generate.assert_not_called()

    def test_loading_failure_returns_receipt_without_killing_desktop_loop(self):
        web = SimpleNamespace(get=Mock(side_effect=RuntimeError(self.response["error"])))
        self.legacy.generate = Mock()
        with patch.dict(sys.modules, {"xbot": SimpleNamespace(web=web)}):
            result = handler.run_existing_conversation(self.legacy, self.path, self.request, recovery=True)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(json.loads(Path(self.request["response_path"]).read_text()), result)
        self.legacy.generate.assert_not_called()

    @unittest.skipUnless(shutil.which("node"), "Node needed for actual DOM gate")
    def test_actual_dom_gate_normalizes_multiline_instruction_without_mutation(self):
        script = """const check=FUNCTION;let turns=[];
        global.location={href:'https://chatgpt.com/c/fixed'};
        global.document={querySelectorAll(s){if(s!=='[data-turn-key]')throw Error(s);return turns;}};
        const read=()=>JSON.parse(check(null,JSON.stringify({instruction:'完整提示词\\nnew room'})));
        turns=[{textContent:'different room',getAttribute:()=> 'turn-old'}];const absent=read();
        turns.push({textContent:'完整提示词   new room',getAttribute:()=> 'turn-new'});const present=read();
        process.stdout.write(JSON.stringify({absent,present}));""".replace("FUNCTION", handler.CHECK_UNSUBMITTED)
        result = subprocess.run([shutil.which("node"), "-e", script], capture_output=True, text=True, timeout=10, check=True)
        cases = json.loads(result.stdout)
        self.assertEqual(cases["absent"]["instruction_count"], 0)
        self.assertEqual(cases["present"]["instruction_count"], 1)
        self.assertEqual(cases["present"]["prompt_turn_key"], "turn-new")

    @unittest.skipUnless(shutil.which("node"), "Node needed for actual conversation DOM")
    def test_in_memory_consumer_reads_turns_outside_main_without_changing_legacy_file(self):
        before = handler.LEGACY_CONSUMER.read_bytes()
        self.assertEqual(hashlib.sha256(before).hexdigest(), handler.LEGACY_SHA256)
        script = """const snapshot=SNAPSHOT_FUNCTION,newImage=NEW_IMAGE_FUNCTION;
        global.location={href:'https://chatgpt.com/c/fixed'};
        global.document={title:'Existing conversation',body:{innerText:'Conversation outside main'},
            querySelector(s){if(s==='main')return {innerText:'',querySelectorAll:()=>[]};throw Error(s);},
            querySelectorAll(s){
                if(s==='main [data-turn-key]'||s==='main img')return [];
                if(s==='[data-turn-key]')return turns;
                if(s==='[data-turn-key] img')return turns.flatMap(t=>t.images);
                if(s==='[data-video-auto-control]')return [];
                if(s==='[data-video-auto-image]')return turns.flatMap(t=>t.images).filter(e=>e.attributes['data-video-auto-image']);
                if(s==='textarea,[contenteditable=true]'||s==='button,[role=switch]')return [];
                throw Error(s);
            }};
        const image=src=>({currentSrc:src,alt:'Generated background',naturalWidth:1024,naturalHeight:1536,
            attributes:{},setAttribute(k,v){this.attributes[k]=v;},removeAttribute(k){delete this.attributes[k];}});
        const turn=(key,images)=>({images,getAttribute(k){if(k==='data-turn-key')return key;return null;},
            querySelectorAll(s){if(s==='[data-testid="generated-image-preview"] img')return this.images;throw Error(s);}});
        const oldImage=image('https://example.invalid/old.png'),newResult=image('https://example.invalid/new.png');
        let turns=[turn('turn-old',[oldImage])];
        const initial=JSON.parse(snapshot());
        const baseline=JSON.stringify({sources:initial.images.map(i=>i.src),turn_keys:initial.turn_keys});
        const unchanged=JSON.parse(newImage(null,baseline));
        turns.push(turn('turn-new',[newResult]));
        const final=JSON.parse(snapshot()),added=JSON.parse(newImage(null,baseline));
        process.stdout.write(JSON.stringify({initial,unchanged,final,added,
            marked:newResult.attributes['data-video-auto-image']}));"""
        script = script.replace("SNAPSHOT_FUNCTION", self.legacy.SNAPSHOT).replace("NEW_IMAGE_FUNCTION", self.legacy.NEW_IMAGE)
        result = subprocess.run([shutil.which("node"), "-e", script], capture_output=True, text=True, timeout=10, check=True)
        cases = json.loads(result.stdout)
        self.assertEqual(cases["initial"]["turn_keys"], ["turn-old"])
        self.assertEqual([image["src"] for image in cases["initial"]["images"]], ["https://example.invalid/old.png"])
        self.assertEqual(cases["initial"]["text"], "Conversation outside main")
        self.assertEqual(cases["unchanged"]["count"], 0)
        self.assertEqual(cases["final"]["turn_keys"], ["turn-old", "turn-new"])
        self.assertEqual(cases["added"], {"count": 1, "src": "https://example.invalid/new.png", "turn_key": "turn-new"})
        self.assertEqual(cases["marked"], "background")
        self.assertEqual(handler.LEGACY_CONSUMER.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
