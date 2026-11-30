import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

spec=importlib.util.spec_from_file_location('web_launcher',Path(__file__).resolve().parents[2]/'scripts/factory_launcher.py')
l=importlib.util.module_from_spec(spec);spec.loader.exec_module(l)

class WebWatchdogTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve();self.config={'backend_port':8000,'frontend_port':3000}
        self.receipt,_,_=l.watchdog_paths(self.root,self.config);self.receipt.parent.mkdir(parents=True)
        self.desired={'root':str(self.root),'config_key':l.watchdog_config_key(self.config),'enabled_roles':['backend','frontend']}
        self.receipt.write_text(json.dumps(self.desired))
        self.owned=self.receipt.parent/'owned-8000-3000.json'
        self.state={'root':str(self.root),'services':[{'role':role,'managed':True,'listener':{'pid':pid,'start':'old'},'parent':{'pid':pid,'start':'old'}} for role,pid in [('backend',1),('frontend',2)]]}
        self.owned.write_text(json.dumps(self.state));self.log=Mock()
    def once(self):return l.web_watchdog_once(self.root,self.config,self.log)
    def test_healthy_services_do_not_spawn(self):
        with patch.object(l,'listeners',return_value=[1]),patch.object(l,'process_info',return_value={}),patch.object(l,'belongs',return_value=True),patch.object(l.subprocess,'run') as run:
            self.assertEqual(self.once(),0);run.assert_not_called()
    def test_exited_service_uses_original_launcher_once(self):
        with patch.object(l,'listeners',side_effect=[[],[2]]),patch.object(l,'process_info',side_effect=lambda pid:{} if pid==2 else None),patch.object(l,'process_exited',return_value=True),patch.object(l,'belongs',return_value=True),patch.object(l,'executable',return_value='/test/python'),patch.object(l.subprocess,'run',return_value=Mock(returncode=0)) as run:
            self.assertEqual(self.once(),0);args=run.call_args.args[0];self.assertEqual(args[2],'start');self.assertIn('--no-browser',args);run.assert_called_once()
    def test_process_still_initializing_is_not_duplicated(self):
        with patch.object(l,'listeners',return_value=[]),patch.object(l,'process_info',return_value={'pid':1}),patch.object(l.subprocess,'run') as run:
            self.assertEqual(self.once(),0);run.assert_not_called()
    def test_foreign_listener_is_preserved(self):
        with patch.object(l,'listeners',return_value=[88]),patch.object(l,'process_info',return_value={}),patch.object(l,'belongs',return_value=False),patch.object(l.subprocess,'run') as run:
            self.assertEqual(self.once(),1);run.assert_not_called()
    def test_config_change_requires_explicit_start(self):
        self.config['backend_port']=8001
        # Same receipt filename stays tied to its original port pair.
        p,_,_=l.watchdog_paths(self.root,self.config);p.write_text(json.dumps(self.desired))
        with patch.object(l,'listeners') as read:
            self.assertEqual(self.once(),1);read.assert_not_called()
    def test_manual_full_stop_disables_recovery(self):
        l.suspend_web_watchdog(self.root,self.config)
        with patch.object(l,'listeners') as read:
            self.assertEqual(self.once(),0);read.assert_not_called()
    def test_manual_frontend_stop_preserves_backend_intent(self):
        l.suspend_web_watchdog(self.root,self.config,frontend_only=True)
        self.assertEqual(json.loads(self.receipt.read_text())['enabled_roles'],['backend'])
    def test_stop_receipt_is_respected(self):
        self.state['stopped_at']='manual';self.owned.write_text(json.dumps(self.state))
        with patch.object(l,'listeners') as read:
            self.assertEqual(self.once(),0);read.assert_not_called()
    def test_concurrent_start_stop_lock_prevents_spawn(self):
        lock=l.acquire_command_lock(self.receipt.parent/'command-8000-3000.lock',self.root)
        try:
            with patch.object(l,'listeners',return_value=[]),patch.object(l,'process_info',return_value=None),patch.object(l,'process_exited',return_value=True),patch.object(l.subprocess,'run') as run:
                self.assertEqual(self.once(),0);run.assert_not_called()
        finally:
            l.release_command_lock(lock)
    def test_unmanaged_service_is_not_adopted(self):
        for row in self.state['services']:row['managed']=False
        self.owned.write_text(json.dumps(self.state))
        with patch.object(l,'listeners') as read:
            self.assertEqual(self.once(),0);read.assert_not_called()
    def test_no_registration_does_not_start_services(self):
        self.receipt.unlink()
        with patch.object(l,'listeners') as read:
            self.assertEqual(self.once(),0);read.assert_not_called()
    def test_startup_history_policy_uses_existing_snapshot(self):
        from app.integrations.production_service import ProductionService
        p=ProductionService.__new__(ProductionService);p.policy=Mock(side_effect=AssertionError('no full database reread'))
        state={'settings':{'production_policy':{'auto_resume':True}}}
        for n in range(199):
            self.assertFalse(p._unstarted_ai_quality_claim(state,{'status':'PAUSED'},{'id':str(n),'context':{}},{}))
        p.policy.assert_not_called()
    def test_disabled_snapshot_policy_keeps_auto_recovery_disabled(self):
        from app.integrations.production_service import ProductionService
        p=ProductionService.__new__(ProductionService)
        self.assertFalse(p._unstarted_ai_quality_claim({'settings':{'production_policy':{'auto_resume':False}}},{},{'id':'unit','context':{}},{}))

    def test_launchd_child_path_preserves_media_and_configured_node(self):
        with patch.object(l.sys,'platform','darwin'),patch.object(l.Path,'home',return_value=Path('/unit/user')):
            value=l.child_runtime_path('/unit/runtime/node','/usr/bin:/bin')
            self.assertEqual(value,'/unit/runtime:/unit/user/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin')
    def test_missing_service_check_returns_failure(self):
        import io
        (self.root/'frontend/node_modules/next/dist/bin').mkdir(parents=True)
        (self.root/'frontend/node_modules/next/dist/bin/next').touch()
        with patch.object(l.sys,'argv',['factory_launcher.py','check','--root',str(self.root)]),patch.object(l,'runtime_paths',return_value=(self.root/'unit.db',self.root/'storage')),patch.object(l,'executable',return_value='/unit/runtime'),patch.object(l,'command',return_value='unit'),patch.object(l,'listeners',return_value=[]),patch.object(l.shutil,'which',return_value=None),patch.object(l.sys,'stdout',io.StringIO()):
            self.assertEqual(l.main(),1)
