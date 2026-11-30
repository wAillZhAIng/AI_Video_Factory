import hashlib
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / 'scripts'


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bootstrap, comfy = load('factory_bootstrap'), load('comfyui_launcher')


class MacStartupRecoveryTests(unittest.TestCase):
    def test_media_tools_offline_ready_does_not_install(self):
        with patch.object(bootstrap.shutil, 'which', side_effect=lambda name: '/tools/' + name), patch.object(bootstrap.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertEqual(bootstrap.ensure_media_tools()['ffprobe'], '/tools/ffprobe')
            self.assertEqual(run.call_count, 2)
            self.assertTrue(all(call.args[0][-1] == '-version' for call in run.call_args_list))

    def test_missing_media_tools_install_and_recheck_both(self):
        present = [False]
        def which(name):
            return '/tools/brew' if name == 'brew' else '/tools/' + name if present[0] else None
        def run(args, **kwargs):
            if args[1:3] == ['install', 'ffmpeg']: present[0] = True
            return subprocess.CompletedProcess(args, 0)
        with patch.object(bootstrap.shutil, 'which', side_effect=which), patch.object(bootstrap.subprocess, 'run', side_effect=run) as calls:
            self.assertEqual(bootstrap.ensure_media_tools()['ffprobe'], '/tools/ffprobe')
            self.assertEqual(calls.call_args_list[0].args[0], ['/tools/brew', 'install', 'ffmpeg'])
            self.assertEqual(calls.call_count, 3)

    def test_media_tools_missing_without_brew_has_recoverable_message(self):
        with patch.object(bootstrap.shutil, 'which', return_value=None), patch.object(bootstrap.subprocess, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, '无需重新导入'):
                bootstrap.ensure_media_tools()
            run.assert_not_called()

    def test_verified_environment_is_offline_idempotent(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); env = root / 'backend/.venv'; env.mkdir(parents=True)
            requirements = root / 'backend/requirements.txt'; requirements.write_text('unit==1\n')
            (env / '.factory-requirements.sha256').write_text(hashlib.sha256(requirements.read_bytes()).hexdigest())
            with patch.object(bootstrap, 'usable', return_value=True), patch.object(bootstrap.subprocess, 'run') as run:
                self.assertEqual(bootstrap.ensure_backend(root), env / 'bin/python')
                run.assert_not_called()

    def test_broken_environment_is_preserved_and_rebuilt_with_managed_python(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); env = root / 'backend/.venv'; env.mkdir(parents=True)
            (env / 'keep.txt').write_text('old environment, never deleted')
            (root / 'backend/requirements.txt').write_text('unit==1\n')
            def create(args, **kwargs):
                if args[1] == 'venv': env.mkdir()
            with patch.object(bootstrap, 'usable', side_effect=[False, False, True]), patch.object(bootstrap.shutil, 'which', return_value='/unit/uv'), patch.object(bootstrap.subprocess, 'run', side_effect=create) as run:
                bootstrap.ensure_backend(root)
                self.assertIn('--managed-python', run.call_args_list[0].args[0])
                self.assertIn('--relocatable', run.call_args_list[0].args[0])
                backups = list((root / 'backend').glob('.venv.backup-*'))
                self.assertEqual(len(backups), 1)
                self.assertEqual((backups[0] / 'keep.txt').read_text(), 'old environment, never deleted')
                self.assertTrue((env / '.factory-requirements.sha256').exists())

    def test_failed_dependency_install_never_marks_environment_ready(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); env = root / 'backend/.venv'; env.mkdir(parents=True)
            (root / 'backend/requirements.txt').write_text('unit==1\n')
            with patch.object(bootstrap, 'usable', return_value=True), patch.object(bootstrap.shutil, 'which', return_value='/unit/uv'), patch.object(bootstrap.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, 'unit')):
                with self.assertRaises(subprocess.CalledProcessError): bootstrap.ensure_backend(root)
                self.assertFalse((env / '.factory-requirements.sha256').exists())

    def test_healthy_comfyui_is_reused_without_spawn(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(comfy, 'ready', return_value=True), patch.object(comfy.subprocess, 'Popen') as spawn:
            self.assertEqual(comfy.start_comfyui(Path(folder), {}, lambda _:None, False), 'http://127.0.0.1:8188')
            spawn.assert_not_called()

    def test_conflicting_comfyui_port_is_not_killed_or_replaced(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); install = root / 'ComfyUI'; (install / '.venv/bin').mkdir(parents=True)
            (install / '.venv/bin/python').touch(); (install / 'main.py').touch()
            with patch.object(comfy, 'ready', return_value=False), patch.object(comfy.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, stdout='123\n')), patch.object(comfy.subprocess, 'Popen') as spawn:
                with self.assertRaisesRegex(RuntimeError, '端口.*已占用'):
                    comfy.start_comfyui(root, {'comfyui_root':str(install)}, lambda _:None, False)
                spawn.assert_not_called()

    def test_initializing_comfyui_is_reused_after_previous_timeout(self):
        import json
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve(); install = root / 'ComfyUI'; (install / '.venv/bin').mkdir(parents=True)
            (install / '.venv/bin/python').touch(); (install / 'main.py').touch()
            logs = root / 'logs/launcher'; logs.mkdir(parents=True)
            (logs / 'comfyui-owned-8188.json').write_text(json.dumps({'root':str(install),'pid':123,'start':'unit-start','log':str(logs/'unit.log')}))
            with patch.object(comfy, 'ready', side_effect=[False,True]), patch.object(comfy, 'process_start', return_value='unit-start'), patch.object(comfy.subprocess, 'run', return_value=subprocess.CompletedProcess([],0,stdout='')), patch.object(comfy.subprocess, 'Popen') as spawn:
                comfy.start_comfyui(root, {'comfyui_root':str(install)}, lambda _:None, False)
                spawn.assert_not_called()


if __name__ == '__main__': unittest.main()
