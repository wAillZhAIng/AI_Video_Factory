"""SQLite UI projection removes current quality frame evidence before decoding."""
import hashlib
import json
import threading
import time
import unittest
from unittest.mock import patch
from sqlalchemy import create_engine
from tests import test_asset_registry_routes as asset_fixture
from app.repository import StateRepository
from app.domain import now


class ProductionUiProjectionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = asset_fixture.AssetRegistryRouteTests(); self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.repo = self.fixture.app.state.repository
        self.task_id = 'unit-assets-task'; self.marker = 'HEAVY_UI_EVIDENCE_SENTINEL'
        self.evidence = [{'frame': 0, 'payload': self.marker * 25000}]
        def add(state):
            task = next(t for t in state['tasks'] if t['id'] == self.task_id)
            task['context'].update(production={'current_person_asset_id': 'unit-person',
                'results': {'quality': {'status': 'FAIL', 'metrics': {
                    'frame_metrics': self.evidence, 'geometry_status': 'FAIL', 'hole_ratio_max': .2}}}})
            run = next(r for r in state['runs'] if r['id'] == 'unit-person-run')
            run['resource_info'] = {'queue': {'provider': 'VideoFusionStudio', 'status': 'READY'}}
            state['quality_assessments'].append({'id': 'unit-ui-quality', 'task_id': self.task_id,
                'asset_id': 'unit-person', 'processing_run_id': 'unit-person-run', 'status': 'FAIL',
                'quality_score': 72, 'metrics': {'frame_metrics': self.evidence,
                    'geometry_status': 'FAIL', 'semantic_status': 'UNKNOWN', 'hole_ratio_max': .2},
                'issue_segments': [{'issue': 'HOLES', 'start': 0, 'end': .5}],
                'fingerprint': 'unit-quality', 'created_at': now()})
        self.repo.mutate(add)

    def expected(self):
        state = self.repo.state(scope='production')
        for task in state['tasks']:
            task['context'].get('production', {}).get('results', {}).get('quality', {}).get('metrics', {}).pop('frame_metrics', None)
        for quality in state['quality_assessments']: quality['metrics'].pop('frame_metrics', None)
        return state

    def test_ui_preserves_all_entities_identity_review_status_and_aggregates(self):
        database = self.fixture.root/'factory.db'
        before = hashlib.sha256(database.read_bytes()).hexdigest()
        actual = self.repo.read_production_ui_state()
        self.assertEqual(actual, self.expected()); self.assertNotIn(self.marker, json.dumps(actual))
        self.assertEqual(before, hashlib.sha256(database.read_bytes()).hexdigest())
        task = next(t for t in actual['tasks'] if t['id'] == self.task_id)
        self.assertEqual(task['context']['production']['current_person_asset_id'], 'unit-person')
        run = next(r for r in actual['runs'] if r['id'] == 'unit-person-run')
        self.assertEqual(run['resource_info']['queue']['provider'], 'VideoFusionStudio')
        self.assertEqual(actual['quality_assessments'][0]['issue_segments'][0]['issue'], 'HOLES')

    def test_heavy_evidence_never_reaches_python_json_deserializer(self):
        seen = []
        def guarded(raw):
            self.assertNotIn(self.marker, raw, 'raw evidence reached Python before projection')
            seen.append(len(raw)); return json.loads(raw)
        projected = StateRepository.__new__(StateRepository); projected.__dict__.update(self.repo.__dict__)
        projected.engine = create_engine(self.repo.engine.url, connect_args={'check_same_thread': False}, json_deserializer=guarded)
        self.addCleanup(projected.engine.dispose)
        self.assertEqual(projected.read_production_ui_state(), self.expected()); self.assertTrue(seen)

    def test_raw_history_controller_and_original_production_keep_quality_evidence(self):
        for scope in ('raw', 'history', 'technical', 'production'):
            state = self.repo.state(scope=scope)
            task = next(t for t in state['tasks'] if t['id'] == self.task_id)
            self.assertEqual(task['context']['production']['results']['quality']['metrics']['frame_metrics'], self.evidence)
            run = next(r for r in state['runs'] if r['id'] == 'unit-person-run')
            self.assertEqual(run['resource_info']['queue']['provider'], 'VideoFusionStudio')
            self.assertEqual(state['quality_assessments'][0]['metrics']['frame_metrics'], self.evidence)

    def test_production_route_and_asset_list_do_not_read_whole_raw_state(self):
        expected = self.expected(); assets = self.repo.read_assets(scope='production')
        with patch.object(self.repo, 'state', side_effect=AssertionError('must not load whole state')):
            result = self.fixture.client.get('/api/state?scope=production')
            self.assertEqual(result.status_code, 200, result.text[:200]); self.assertEqual(result.json(), expected)
            result = self.fixture.client.get('/api/assets?scope=production')
            self.assertEqual(result.status_code, 200, result.text[:200])
            self.assertEqual(result.json(), [a for a in assets if a['status'] != 'MEDIA_DELETED'])
        self.assertIn(self.marker, self.fixture.client.get('/api/state?scope=raw').text)

    def test_ui_and_asset_list_do_not_wait_for_whole_state_lock(self):
        held, release = threading.Event(), threading.Event()
        def holder():
            with self.repo.lock: held.set(); release.wait(5)
        thread = threading.Thread(target=holder); thread.start(); self.assertTrue(held.wait(1))
        try:
            started = time.monotonic(); state = self.repo.read_production_ui_state()
            assets = self.repo.read_assets(scope='production')
            self.assertLess(time.monotonic()-started, 1)
            self.assertTrue(state['tasks']); self.assertTrue(assets)
        finally: release.set(); thread.join(1)

