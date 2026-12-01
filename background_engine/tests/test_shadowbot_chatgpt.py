import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from shadowbot_chatgpt import INSERT_TEXT, MARK_CONTROL, NEW_IMAGE, check_conversation, download_image, fixed_chat_url, generate, main, paste_instruction


@unittest.skipUnless(shutil.which("node"), "requires existing Node for JavaScript contract test")
class ShadowbotJavascriptTests(unittest.TestCase):
    def evaluate(self, code, argument, fixture):
        script = fixture + "\nconst fn=(" + code + "); console.log(fn(null," + json.dumps(json.dumps(argument)) + "));"
        result = subprocess.run([shutil.which("node"), "-e", script], text=True, capture_output=True, check=True)
        return json.loads(result.stdout)

    def test_browser_control_uses_second_sdk_argument(self):
        fixture = """
        const node={offsetWidth:10,offsetHeight:10,getAttribute:()=>null,innerText:'',setAttribute:()=>{}};
        global.document={querySelectorAll:()=>[node]};
        """
        result = self.evaluate(MARK_CONTROL, {"editor": True, "labels": [], "marker": "composer"}, fixture)
        self.assertEqual(result, {"count": 1})

    def test_browser_image_uses_second_sdk_argument_and_excludes_existing(self):
        fixture = """
        const image=src=>({naturalWidth:1024,naturalHeight:1536,currentSrc:src,setAttribute:()=>{}});
        const turn={getAttribute:()=> 'new-turn',querySelectorAll:()=>[image('old'),image('new')]};
        global.document={querySelectorAll:()=>[turn]};
        """
        result = self.evaluate(NEW_IMAGE, {"sources": ["old"], "turn_keys": ["old-turn"]}, fixture)
        self.assertEqual(result, {"count": 1, "src": "new", "turn_key": "new-turn"})

    def test_existing_turn_image_is_excluded_even_if_its_blob_url_changes(self):
        fixture = """
        const turn={getAttribute:()=> 'old-turn',querySelectorAll:()=>{throw new Error('old image inspected');}};
        global.document={querySelectorAll:()=>[turn]};
        """
        result = self.evaluate(NEW_IMAGE, {"sources": ["old-blob"], "turn_keys": ["old-turn"]}, fixture)
        self.assertEqual(result, {"count": 0, "src": None, "turn_key": None})

    def test_only_latest_turn_is_checked_not_late_loading_historical_images(self):
        fixture = """
        const image={naturalWidth:1024,naturalHeight:1536,currentSrc:'new',setAttribute:()=>{}};
        const old={getAttribute:()=> 'old',querySelectorAll:()=>{throw new Error('historical image inspected');}};
        const latest={getAttribute:()=> 'new-turn',querySelectorAll:selector=>{
            if(selector!=='[data-testid="generated-image-preview"] img') throw new Error('incorrect selector');
            return [image];
        }};
        global.document={querySelectorAll:()=>[old,latest]};
        """
        result = self.evaluate(NEW_IMAGE, {"sources": [], "turn_keys": ["old"]}, fixture)
        self.assertEqual(result, {"count": 1, "src": "new", "turn_key": "new-turn"})

    def evaluate_insert(self, instruction, fixture):
        script = fixture + "\nconst fn=(" + INSERT_TEXT + ");\n"
        script += "const text=fn(null," + json.dumps(instruction) + "); console.log(JSON.stringify({text,calls}));"
        result = subprocess.run([shutil.which("node"), "-e", script], text=True, capture_output=True, check=True)
        return json.loads(result.stdout)

    def test_contenteditable_inserts_entire_multiline_prompt_once_without_keys(self):
        instruction = "请生成单张背景图。\nA bright Mexican living room.\nNegative: no people, no text.\n"
        fixture = """
        const calls=[];
        const editor={isContentEditable:true,innerText:'old draft',
            focus:()=>calls.push(['focus']),
            dispatchEvent:()=>{throw new Error('contenteditable must not dispatch keyboard events');}};
        const range={selectNodeContents:node=>{
            if(node!==editor) throw new Error('wrong editor selected');
            calls.push(['selectNodeContents']);
        }};
        global.KeyboardEvent=class {constructor(){throw new Error('keyboard events are forbidden');}};
        global.window={getSelection:()=>({
            removeAllRanges:()=>calls.push(['removeAllRanges']),
            addRange:value=>{
                if(value!==range) throw new Error('wrong selection range');
                calls.push(['addRange']);
            }
        })};
        global.document={querySelector:selector=>{
            if(selector!=='[data-video-auto-control="composer"]') throw new Error('wrong selector');
            return editor;
        }, createRange:()=>range, execCommand:(command,showUI,text)=>{
            if(command!=='insertText'||showUI!==false) throw new Error('only insertText allowed');
            calls.push([command,showUI,text]);
            editor.innerText=text;
            return true;
        }};
        """
        result = self.evaluate_insert(instruction, fixture)
        self.assertEqual(result["text"], instruction)
        self.assertEqual(result["calls"], [["focus"], ["selectNodeContents"], ["removeAllRanges"],
                                          ["addRange"], ["insertText", False, instruction]])

    def test_textarea_uses_native_value_setter_and_input_event_without_keys(self):
        instruction = "第一段必须保留。\nFull scene prompt, not just the prefix.\nNegative prompt: no product.\n"
        fixture = """
        const calls=[];
        global.HTMLTextAreaElement=class {
            get value(){return this.nativeValue;}
            set value(text){this.nativeValue=text;calls.push(['native_value_set',text]);}
        };
        global.HTMLInputElement=class {};
        global.KeyboardEvent=class {constructor(){throw new Error('keyboard events are forbidden');}};
        global.InputEvent=class {
            constructor(type,options){
                this.type=type;Object.assign(this,options);
                calls.push(['InputEvent',type,options]);
            }
        };
        const editor=new HTMLTextAreaElement();
        editor.tagName='TEXTAREA';editor.isContentEditable=false;
        editor.focus=()=>calls.push(['focus']);
        Object.defineProperty(editor,'value',{
            get(){return this.nativeValue;},
            set(){throw new Error('must use native prototype setter');}
        });
        editor.dispatchEvent=event=>{
            if(event.type!=='input') throw new Error('only input event allowed');
            calls.push(['dispatchEvent',event.type,event.bubbles,event.inputType,event.data]);
            return true;
        };
        global.window={getSelection:()=>{throw new Error('textarea must not use selection range');}};
        global.document={querySelector:()=>editor,
            execCommand:()=>{throw new Error('textarea must use native value setter');}};
        """
        result = self.evaluate_insert(instruction, fixture)
        self.assertEqual(result["text"], instruction)
        self.assertEqual(result["calls"], [["focus"], ["native_value_set", instruction],
            ["InputEvent", "input", {"bubbles": True, "inputType": "insertText", "data": instruction}],
            ["dispatchEvent", "input", True, "insertText", instruction]])


class ShadowbotInputTests(unittest.TestCase):
    def test_chatgpt_paragraph_spacing_keeps_all_prompt_text(self):
        page = Mock()
        page.execute_javascript.return_value = "第一段\n\nFull scene prompt\n\n避免以下内容：\n\nno people, no text"
        with patch("shadowbot_chatgpt.control"):
            paste_instruction(page, "第一段\nFull scene prompt\n避免以下内容：\nno people, no text")

    def test_missing_scene_is_not_accepted_as_paragraph_spacing(self):
        page = Mock()
        page.execute_javascript.return_value = "第一段\n\n避免以下内容：\n\nno people, no text"
        with patch("shadowbot_chatgpt.control"), self.assertRaisesRegex(RuntimeError, "paste_verification_failed"):
            paste_instruction(page, "第一段\nFull scene prompt\n避免以下内容：\nno people, no text")

    def test_rich_text_verified_before_send_without_sdk_value_check(self):
        page, composer = Mock(), Mock()
        page.execute_javascript.return_value = "full prompt\n"
        with patch("shadowbot_chatgpt.control", return_value=composer):
            paste_instruction(page, "full prompt")
        page.execute_javascript.assert_called_once_with(INSERT_TEXT, argument="full prompt")
        composer.input.assert_not_called()
        composer.clipboard_input.assert_not_called()

    def test_empty_input_stops_before_send(self):
        page, composer = Mock(), Mock()
        page.execute_javascript.return_value = ""
        with patch("shadowbot_chatgpt.control", return_value=composer), \
                self.assertRaisesRegex(RuntimeError, "paste_verification_failed"):
            paste_instruction(page, "full prompt")
        composer.input.assert_not_called()
        composer.click.assert_not_called()

    def test_mismatched_input_stops_without_clicking_send(self):
        page, composer = Mock(), Mock()
        page.execute_javascript.return_value = "wrong prompt"
        with patch("shadowbot_chatgpt.control", return_value=composer), \
                self.assertRaisesRegex(RuntimeError, "paste_verification_failed"):
            paste_instruction(page, "full prompt")
        composer.click.assert_not_called()


class ShadowbotDownloadTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.browser = self.root / "Downloads"
        self.browser.mkdir()
        self.job = self.root / "job"
        self.job.mkdir()
        self.request = {"action": "download_probe", "identity": "ab" * 32,
                        "execution_id": "cd" * 16, "chatgpt_url": "https://chatgpt.com/c/00000000-0000-0000-0000-000000000001",
                        "browser_download_dir": str(self.browser), "download_dir": str(self.job),
                        "response_path": str(self.job / "rpa_response.json"), "download_timeout_s": 6}
        self.page = Mock()
        self.page.execute_javascript.return_value = json.dumps({"text": "", "editors": [], "buttons": []})
        self.page.get_url.return_value = self.request["chatgpt_url"]
        self.button = Mock()
        self.now = 0.0

    def receive(self, after_click=None, after_sleep=None):
        self.button.click.side_effect = after_click

        def sleep(delay):
            self.now += delay
            if after_sleep:
                after_sleep(self.now)

        with patch("shadowbot_chatgpt.control", return_value=self.button), \
                patch("shadowbot_chatgpt.time.monotonic", side_effect=lambda: self.now), \
                patch("shadowbot_chatgpt.time.time", return_value=123), \
                patch("shadowbot_chatgpt.time.sleep", side_effect=sleep), \
                patch("urllib.request.urlopen", side_effect=AssertionError("download requested a URL")):
            return download_image(self.page, self.request)

    def test_click_once_copies_unique_stable_png_and_records_download_provenance(self):
        old = self.browser / "old.png"
        old.write_bytes(b"existing unrelated image")
        source = self.browser / "new.png"
        pixels = b"generated image fixture"
        result = self.receive(after_click=lambda: source.write_bytes(pixels))
        target = self.job / "chatgpt_background.png"
        self.assertEqual(Path(result["image"]), target.resolve())
        self.assertEqual(target.read_bytes(), pixels)
        self.assertEqual(source.read_bytes(), pixels)
        self.assertEqual(result["image_sha256"], hashlib.sha256(pixels).hexdigest())
        self.assertEqual(Path(result["browser_download_path"]), source.resolve())
        self.assertEqual(result["conversation_url"], self.request["chatgpt_url"])
        self.assertGreaterEqual(self.now, 2)
        state = json.loads((self.job / "rpa_ui_state.json").read_text())
        self.assertEqual(state["status"], "download_started")
        self.assertEqual(state["identity"], self.request["identity"])
        self.assertEqual(state["execution_id"], self.request["execution_id"])
        self.assertEqual(state["conversation_url"], self.request["chatgpt_url"])
        self.assertIn("old.png", state["download_baseline"])
        self.assertNotIn("new.png", state["download_baseline"])
        self.button.click.assert_called_once_with()
        self.button.download.assert_not_called()

    def test_changed_existing_jpeg_preserves_real_extension(self):
        source = self.browser / "existing.JPEG"
        source.write_bytes(b"old")
        result = self.receive(after_click=lambda: source.write_bytes(b"new complete jpeg fixture"))
        self.assertEqual(Path(result["image"]).name, "chatgpt_background.jpeg")
        self.assertEqual(Path(result["image"]).read_bytes(), b"new complete jpeg fixture")
        self.assertFalse((self.job / "chatgpt_background.png").exists())
        self.button.click.assert_called_once_with()

    def test_size_changes_reset_two_second_stability_timer(self):
        source = self.browser / "new.webp"
        changed = []

        def update(now):
            if not changed:
                source.write_bytes(b"complete webp fixture")
                changed.append(now)

        result = self.receive(after_click=lambda: source.write_bytes(b"partial"), after_sleep=update)
        self.assertEqual(Path(result["image"]).read_bytes(), b"complete webp fixture")
        self.assertGreaterEqual(self.now - changed[0], 2)
        self.button.click.assert_called_once_with()

    def test_multiple_new_images_hold_without_copy_or_second_click(self):
        def create():
            (self.browser / "first.png").write_bytes(b"first")
            (self.browser / "second.jpg").write_bytes(b"second")

        with self.assertRaisesRegex(RuntimeError, "download_multiple_candidates"):
            self.receive(after_click=create)
        self.assertEqual(list(self.job.glob("chatgpt_background*")), [])
        self.button.click.assert_called_once_with()

    def test_partial_and_unsupported_files_do_not_count_as_complete_images(self):
        def create():
            (self.browser / "new.png.crdownload").write_bytes(b"partial")
            (self.browser / "other.gif").write_bytes(b"unrelated gif")

        with self.assertRaisesRegex(RuntimeError, "download_timeout"):
            self.receive(after_click=create)
        self.assertEqual(list(self.job.glob("chatgpt_background*")), [])
        self.button.click.assert_called_once_with()

    def test_corresponding_crdownload_prevents_accepting_unfinished_png(self):
        def create():
            (self.browser / "new.png").write_bytes(b"incomplete image")
            (self.browser / "new.png.crdownload").write_bytes(b"still downloading")

        with self.assertRaisesRegex(RuntimeError, "download_timeout"):
            self.receive(after_click=create)
        self.assertEqual(list(self.job.glob("chatgpt_background*")), [])
        self.button.click.assert_called_once_with()

    def test_no_image_timeout_preserves_checkpoint_and_does_not_click_twice(self):
        with self.assertRaisesRegex(RuntimeError, "download_timeout"):
            self.receive()
        state = json.loads((self.job / "rpa_ui_state.json").read_text())
        self.assertEqual(state["status"], "download_started")
        self.button.click.assert_called_once_with()

    def test_existing_target_is_never_overwritten_or_renamed_to_sequence(self):
        target = self.job / "chatgpt_background.png"
        target.write_bytes(b"user-owned file")
        with self.assertRaisesRegex(RuntimeError, "download_destination_exists"):
            self.receive(after_click=lambda: (self.browser / "new.png").write_bytes(b"new image"))
        self.assertEqual(target.read_bytes(), b"user-owned file")
        self.assertEqual([p.name for p in self.job.glob("chatgpt_background*")], ["chatgpt_background.png"])
        self.button.click.assert_called_once_with()

    def test_missing_browser_directory_stops_before_click(self):
        self.request["browser_download_dir"] = str(self.root / "missing")
        with self.assertRaisesRegex(RuntimeError, "browser_download_dir_missing"):
            self.receive()
        self.button.click.assert_not_called()

    def test_default_browser_directory_is_home_downloads_without_setting_changes(self):
        self.request.pop("browser_download_dir")
        with patch("shadowbot_chatgpt.Path.home", return_value=self.root):
            result = self.receive(after_click=lambda: (self.browser / "new.jpg").write_bytes(b"image"))
        self.assertEqual(Path(result["image"]).name, "chatgpt_background.jpg")
        self.button.click.assert_called_once_with()

    def test_download_probe_uses_existing_page_without_generation_or_navigation(self):
        path = self.job / "request.json"
        path.write_text(json.dumps(self.request), encoding="utf-8")
        sdk = Mock()
        sdk.web.get.return_value = self.page
        result = {"image": str(self.job / "chatgpt_background.png"), "image_sha256": "12" * 32,
                  "browser_download_path": str(self.browser / "new.png"), "conversation_url": self.request["chatgpt_url"]}
        with patch.dict("sys.modules", {"xbot": sdk}), \
                patch("shadowbot_chatgpt.generate", side_effect=AssertionError("download probe generated a new image")), \
                patch("shadowbot_chatgpt.paste_instruction", side_effect=AssertionError("download probe pasted a prompt")), \
                patch("shadowbot_chatgpt.download_image", return_value=result) as download:
            main({"request_path": str(path)})
        download.assert_called_once_with(self.page, self.request)
        self.page.navigate.assert_not_called()
        sdk.web.get.assert_called_once_with(url=self.request["chatgpt_url"], mode="chrome", use_wildcard=False,
                                            open_page=False, load_timeout=30, silent_running=True)
        response = json.loads(Path(self.request["response_path"]).read_text())
        self.assertEqual(response["status"], "completed")
        self.assertEqual(response["execution_id"], self.request["execution_id"])
        self.assertEqual(response["image_sha256"], result["image_sha256"])

class FixedChatTests(unittest.TestCase):
    url = "https://chatgpt.com/c/00000000-0000-0000-0000-000000000001"

    def test_only_fixed_conversation_url_is_allowed(self):
        self.assertEqual(fixed_chat_url(self.url + "/"), self.url)
        for value in ("https://chatgpt.com/", "https://chatgpt.com", "https://chatgpt.com/c/unknown",
                      "https://example.com/c/00000000-0000-0000-0000-000000000001",
                      self.url + "?new=true", self.url + "#draft", self.url.replace("https:", "http:")):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "fixed_chat_required"):
                fixed_chat_url(value)

    def test_redirect_to_other_conversation_stops_before_input(self):
        page = Mock()
        page.get_url.return_value = self.url.replace("000000000001", "000000000002")
        with self.assertRaisesRegex(RuntimeError, "fixed_chat_mismatch"):
            check_conversation(page, {"chatgpt_url": self.url})
        page.find_by_css.assert_not_called()

    def test_probe_binds_exact_existing_chat_without_generation(self):
        with tempfile.TemporaryDirectory() as temp:
            request_path = Path(temp) / "request.json"
            response_path = Path(temp) / "response.json"
            request = {"action": "probe", "chatgpt_url": self.url, "response_path": str(response_path),
                       "identity": "ab" * 32, "execution_id": "cd" * 16}
            request_path.write_text(json.dumps(request))
            page, sdk = Mock(), Mock()
            page.get_url.return_value = self.url
            page.execute_javascript.return_value = json.dumps({"url": self.url, "title": "生成背景图片"})
            sdk.web.get.return_value = page
            with patch.dict("sys.modules", {"xbot": sdk}), patch("shadowbot_chatgpt.generate") as generate:
                main({"request_path": str(request_path)})
            sdk.web.get.assert_called_once_with(url=self.url, mode="chrome", use_wildcard=False,
                open_page=True, page_url=self.url, load_timeout=30, silent_running=True)
            generate.assert_not_called()
            self.assertEqual(json.loads(response_path.read_text())["snapshot"]["title"], "生成背景图片")

    def test_input_probe_can_use_existing_chat_with_historical_images_without_sending(self):
        with tempfile.TemporaryDirectory() as temp:
            page = Mock()
            page.get_url.return_value = self.url
            snapshot = {"text": "", "editors": [{"input_text": ""}], "buttons": [],
                        "images": [{"src": "historical-image"}], "turn_keys": ["historical-turn"]}
            page.execute_javascript.return_value = json.dumps(snapshot)
            request = {"action": "input_probe", "chatgpt_url": self.url, "download_dir": temp,
                       "identity": "ab" * 32, "instruction": "new scene"}
            with patch("shadowbot_chatgpt.paste_instruction") as paste, patch("shadowbot_chatgpt.control") as control:
                result = generate(page, request)
            self.assertTrue(result["input_verified"])
            paste.assert_called_once_with(page, "new scene")
            control.assert_not_called()

    def test_existing_draft_is_preserved_before_input_or_send(self):
        with tempfile.TemporaryDirectory() as temp:
            page = Mock()
            page.get_url.return_value = self.url
            page.execute_javascript.return_value = json.dumps({"text": "", "editors": [{"input_text": "user draft"}],
                "buttons": [], "images": [], "turn_keys": ["old-turn"]})
            request = {"chatgpt_url": self.url, "download_dir": temp, "identity": "ab" * 32, "instruction": "new scene"}
            with patch("shadowbot_chatgpt.paste_instruction") as paste, \
                    self.assertRaisesRegex(RuntimeError, "existing_draft_preserved"):
                generate(page, request)
            paste.assert_not_called()

    def test_generation_sends_once_and_selects_only_verified_new_turn(self):
        with tempfile.TemporaryDirectory() as temp:
            page = Mock()
            page.get_url.return_value = self.url
            snapshot = {"text": "", "editors": [{"input_text": ""}], "buttons": [],
                        "images": [{"src": "old-image"}], "turn_keys": ["old-turn"]}
            def javascript(code, **kwargs):
                if code == NEW_IMAGE:
                    self.assertEqual(json.loads(kwargs["argument"]), {"sources": ["old-image"], "turn_keys": ["old-turn"]})
                    return json.dumps({"count": 1, "src": "new-image", "turn_key": "new-turn"})
                return json.dumps(snapshot)
            page.execute_javascript.side_effect = javascript
            request = {"chatgpt_url": self.url, "download_dir": temp, "identity": "ab" * 32,
                       "instruction": "new scene", "timeout_s": 100}
            send = Mock()
            now = iter(range(0, 100, 2))
            with patch("shadowbot_chatgpt.paste_instruction"), \
                    patch("shadowbot_chatgpt.control", return_value=send), \
                    patch("shadowbot_chatgpt.time.monotonic", side_effect=lambda: next(now)), \
                    patch("shadowbot_chatgpt.time.sleep"), patch("shadowbot_chatgpt.download_image", return_value={"image": "new.png"}) as download:
                result = generate(page, request)
            send.click.assert_called_once_with()
            page.find_by_css.assert_called_once_with('[data-video-auto-image="background"]')
            download.assert_called_once_with(page, request)
            self.assertEqual(result["image"], "new.png")


if __name__ == "__main__":
    unittest.main()
