"""Canonical SQLite-backed evidence excludes only its own historic UNKNOWN."""
from types import SimpleNamespace
from app.integrations.production_service import ProductionService, _serial_unknown_run_blocks, _resolved_adoption_run
from test_runtime_adoption_canonical import CanonicalRuntimeAdoptionTests

class ProductionAdoptionUnknownTests(CanonicalRuntimeAdoptionTests):
    def test_exact_original_unknown_is_narrowly_excluded_after_verified_adoption(self):
        run=self.state['runs'][0]
        self.assertTrue(_resolved_adoption_run(self.state,run,self.root))
        self.assertFalse(_serial_unknown_run_blocks(self.state,'next',self.root))
        self.state['runs'].append({'id':'foreign','task_id':'task-1','stage':'background',
            'provider':'BackgroundRPAAdapter','status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST'})
        self.assertTrue(_serial_unknown_run_blocks(self.state,'next',self.root))
        self.state['runs'].pop();self.state['reviews'][0]['status']='rejected'
        self.assertTrue(_serial_unknown_run_blocks(self.state,'next',self.root))

    def test_current_fifo_accepts_only_its_real_replayed_resolution(self):
        service=ProductionService.__new__(ProductionService);service.settings=SimpleNamespace(storage_root=self.root)
        self.task['context']['person_serial_queues'][0].update(cursor=0,status='ACTIVE')
        service._serial_guard(self.state,['task-1'],verify_media=False)
        self.state['runs'].append({'id':'foreign','task_id':'task-1','stage':'background',
            'provider':'BackgroundRPAAdapter','status':'waiting_review','error_code':'UNKNOWN_EXTERNAL_REQUEST'})
        with self.assertRaises(Exception):service._serial_guard(self.state,['task-1'],verify_media=False)
