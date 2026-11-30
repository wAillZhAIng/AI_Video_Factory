"""Lossless synthetic masks exercise continuous alpha and source-bound target QC.

Fixtures are deliberately synthetic; they are regression tests, not visual acceptance.
"""
import asyncio
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from app.integrations.process_runner import BASE_ENV_KEYS
from app.integrations.quality_adapter import CutoutQualityAdapter, QUALITY_VERSION

QUALITY_PYTHON = Path('/Users/xiaoyao/ComfyUI/.venv/bin/python')
FIXTURE_SCRIPT = r'''
import cv2, numpy as np, sys
from pathlib import Path
root = Path(sys.argv[1])
for kind in ('opaque', 'translucent', 'local_translucent', 'soft_edge', 'missing_hand', 'target', 'residual', 'short_target', 'multi_target', 'target_motion', 'single_translucent'):
    writer = cv2.VideoWriter(str(root / (kind + '.mkv')), cv2.VideoWriter_fourcc(*'FFV1'), 30, (96, 96))
    assert writer.isOpened(), kind
    for index in range(59 if kind == 'short_target' else 60):
        frame = np.zeros((96, 96), np.uint8)
        frame[20:76, 20:68] = 255
        if kind in ('target', 'short_target'):
            frame[40:56, 68:86] = 255
        elif kind == 'multi_target':
            frame[:] = 0
            frame[15:45, 12:35] = 255
            frame[50:80, 60:83] = 255
        elif kind == 'target_motion':
            frame[:] = 0
            x = 10 if index < 30 else 55
            frame[20:76, x:x+24] = 255
        elif kind == 'translucent':
            frame[frame != 0] = 153
        elif kind == 'single_translucent' and index == 20:
            frame[36:60, 34:54] = 153
        elif kind == 'local_translucent' and 20 <= index < 30:
            frame[36:60, 34:54] = 153
        elif kind == 'soft_edge':
            frame = cv2.GaussianBlur(frame, (5,5), .7)
        elif kind == 'residual':
            frame[5:15, 5:15] = 255
        writer.write(cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR))
    writer.release()

# A high-resolution soft edge should receive the same core margin as its
# downsampled geometry analysis.  This catches regressions where full-size
# opacity checks erode only three physical pixels and misclassify feathering.
writer = cv2.VideoWriter(str(root / 'soft_edge_hd.mkv'), cv2.VideoWriter_fourcc(*'FFV1'), 30, (960, 960))
assert writer.isOpened(), 'soft_edge_hd'
for _ in range(60):
    frame = np.zeros((960, 960), np.uint8)
    frame[180:780, 240:720] = 255
    frame = cv2.GaussianBlur(frame, (13, 13), 2)
    writer.write(cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR))
writer.release()
'''


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipUnless(QUALITY_PYTHON.is_file(), 'existing OpenCV environment unavailable')
class AlphaOpacityQualityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixtures = tempfile.TemporaryDirectory()
        subprocess.run([str(QUALITY_PYTHON), '-B', '-c', FIXTURE_SCRIPT, cls.fixtures.name], check=True,
                       capture_output=True, timeout=30,
                       env={key: os.environ[key] for key in BASE_ENV_KEYS if key in os.environ})

    @classmethod
    def tearDownClass(cls):
        cls.fixtures.cleanup()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.storage = Path(self.temp.name)
        self.adapter = CutoutQualityAdapter(SimpleNamespace(storage_root=self.storage, quality_python=QUALITY_PYTHON))

    def tearDown(self):
        self.temp.cleanup()

    def asset(self, kind):
        alpha = Path(self.fixtures.name) / (kind + '.mkv')
        return {'id': 'synthetic-alpha', 'task_id': 'synthetic-unit-test-only',
                'legacy_reference': {'alpha_path': str(alpha), 'alpha_sha256': file_hash(alpha)}}

    def analyze(self, asset, directory='run'):
        return asyncio.run(self.adapter.analyze(asset, self.storage / directory))

    def add_target(self, asset, target='target'):
        # Source content is irrelevant to this isolated contract-binding test;
        # source/mask timeline is verified against Alpha and the actual source media.
        source = self.storage / 'source.mkv'
        source.write_bytes((Path(self.fixtures.name) / 'opaque.mkv').read_bytes())
        mask = self.storage / 'independent-target.mkv'
        mask.write_bytes((Path(self.fixtures.name) / (target + '.mkv')).read_bytes())
        source_sha = file_hash(source)
        asset['legacy_reference'].update(source_sha256=source_sha, foreground_contract={
            'version': 'foreground-contract-v1', 'status': 'READY', 'independent': True,
            'provider': 'SAM3', 'source_video_path': str(source), 'source_sha256': source_sha,
            'mask_video_path': str(mask), 'mask_video_sha256': file_hash(mask),
            'source_width': 96, 'source_height': 96, 'source_frame_count': 60, 'source_fps': 30,
            'fixture_only': True})
        return asset

    def test_uniform_point_six_alpha_is_never_accepted_as_opaque_person(self):
        result = self.analyze(self.asset('translucent'))
        self.assertEqual(result['status'], 'FAIL', result)
        metrics = result['metrics']
        self.assertEqual(result['version'], QUALITY_VERSION)
        self.assertEqual(metrics['opacity_checked_frame_count'], 60)
        self.assertAlmostEqual(metrics['core_mean_opacity_min'], .6, places=5)
        self.assertEqual(metrics['core_under_0_95_ratio_max'], 1)
        self.assertEqual(metrics['issue_frame_ratios']['ALPHA_TRANSPARENCY'], 1)
        segment = next(item for item in result['issue_segments'] if item['issue'] == 'ALPHA_TRANSPARENCY')
        self.assertEqual((segment['start_frame'], segment['end_frame_exclusive']), (0, 60))
        self.assertIn('1/255', metrics['analysis_alpha_precision'])
        self.assertEqual(metrics['foreground_contract_status'], 'UNKNOWN_NO_INDEPENDENT_TARGET')
        self.assertEqual(metrics['semantic_body_completeness'], 'UNKNOWN')

    def test_local_transparency_produces_exact_real_frame_interval(self):
        result = self.analyze(self.asset('local_translucent'))
        self.assertEqual(result['status'], 'FAIL', result)
        segment = next(item for item in result['issue_segments'] if item['issue'] == 'ALPHA_TRANSPARENCY')
        self.assertEqual((segment['start_frame'], segment['end_frame_exclusive']), (20, 30))
        self.assertGreater(result['metrics']['core_under_0_95_ratio_max'], .1)
        self.assertEqual(len(result['metrics']['frame_metrics']), 60)

    def test_single_frame_transparency_does_not_hide_under_minimum_duration(self):
        result = self.analyze(self.asset('single_translucent'))
        self.assertEqual(result['status'], 'FAIL', result)
        segment = next(item for item in result['issue_segments'] if item['issue'] == 'ALPHA_TRANSPARENCY')
        self.assertEqual((segment['start_frame'], segment['end_frame_exclusive']), (20, 21))

    def test_narrow_soft_edge_is_excluded_without_dropping_translucent_core(self):
        result = self.analyze(self.asset('soft_edge'))
        self.assertEqual(result['status'], 'PASS', result)
        self.assertGreaterEqual(result['metrics']['core_mean_opacity_min'], .98)
        self.assertEqual(result['metrics']['issue_frame_ratios']['ALPHA_TRANSPARENCY'], 0)

    def test_full_resolution_opacity_core_scales_with_geometry_analysis(self):
        result = self.analyze(self.asset('soft_edge_hd'))
        self.assertEqual(result['status'], 'PASS', result)
        self.assertEqual(result['metrics']['issue_frame_ratios']['ALPHA_TRANSPARENCY'], 0)

    def test_independent_mask_catches_entire_missing_hand_binary_geometry_cannot_see(self):
        asset = self.asset('missing_hand')
        plain = self.analyze(asset, 'without-target')
        self.assertEqual(plain['status'], 'PASS', plain)
        result = self.analyze(self.add_target(asset), 'with-target')
        self.assertEqual(result['status'], 'FAIL', result)
        self.assertIn('TARGET_FOREGROUND_MISSING', {item['issue'] for item in result['issue_segments']})
        self.assertGreater(result['metrics']['target_core_missing_ratio_max'], .02)
        self.assertEqual(result['metrics']['foreground_contract_status'], 'SOURCE_BOUND_INDEPENDENT_TARGET_CHECKED')
        self.assertNotEqual(result['fingerprint'], plain['fingerprint'])

    def test_independent_support_catches_background_residual(self):
        asset = self.add_target(self.asset('residual'), 'opaque')
        result = self.analyze(asset)
        self.assertEqual(result['status'], 'FAIL', result)
        self.assertIn('BACKGROUND_RESIDUAL', {item['issue'] for item in result['issue_segments']})
        self.assertGreater(result['metrics']['outside_target_alpha_mass_ratio_max'], .02)

    def test_source_mismatch_and_changed_target_fail_closed_without_valid_cache(self):
        asset = self.add_target(self.asset('missing_hand'))
        result = self.analyze(asset, 'good-binding')
        self.assertEqual(result['status'], 'FAIL')
        contract = asset['legacy_reference']['foreground_contract']
        contract['source_sha256'] = '0' * 64
        mismatch = self.analyze(asset, 'bad-source')
        self.assertEqual(mismatch['status'], 'UNKNOWN')
        self.assertEqual(mismatch['error_code'], 'QUALITY_FOREGROUND_SOURCE_MISMATCH')
        contract['source_sha256'] = asset['legacy_reference']['source_sha256']
        Path(contract['mask_video_path']).write_bytes(b'changed reference')
        changed = self.analyze(asset, 'good-binding')
        self.assertEqual(changed['status'], 'UNKNOWN')
        self.assertEqual(changed['error_code'], 'QUALITY_FOREGROUND_MASK_VIDEO_CHANGED')
        self.assertFalse(changed['cache_hit'])

    def test_short_target_timeline_fails_closed(self):
        result = self.analyze(self.add_target(self.asset('missing_hand'), 'short_target'))
        self.assertEqual(result['status'], 'UNKNOWN', result)
        self.assertEqual(result['error_code'], 'QUALITY_FOREGROUND_TIMELINE_MISMATCH')

    def test_legitimate_multiple_targets_are_not_classified_as_missing_body(self):
        plain = self.analyze(self.asset('multi_target'), 'plain-multi')
        self.assertEqual(plain['status'], 'FAIL', plain)
        result = self.analyze(self.add_target(self.asset('multi_target'), 'multi_target'), 'bound-multi')
        self.assertEqual(result['status'], 'PASS', result)
        row = result['metrics']['frame_metrics'][0]
        self.assertIn('BODY_MISSING', row['raw_geometry_flags'])
        self.assertIn('BODY_MISSING', row['reference_explained_flags'])

    def test_true_motion_is_explained_only_when_source_bound_target_matches(self):
        plain = self.analyze(self.asset('target_motion'), 'plain-jump')
        self.assertEqual(plain['status'], 'FAIL', plain)
        result = self.analyze(self.add_target(self.asset('target_motion'), 'target_motion'), 'bound-jump')
        self.assertEqual(result['status'], 'PASS', result)
        self.assertIn('BBOX_JUMP', result['metrics']['frame_metrics'][30]['reference_explained_flags'])
        wrong = self.analyze(self.add_target(self.asset('target_motion'), 'opaque'), 'wrong-target')
        self.assertEqual(wrong['status'], 'FAIL', wrong)
        self.assertIn('TARGET_FOREGROUND_MISSING', {item['issue'] for item in wrong['issue_segments']})

    def test_declared_source_must_also_be_real_matching_video(self):
        asset = self.add_target(self.asset('opaque'), 'opaque')
        contract = asset['legacy_reference']['foreground_contract']
        source = Path(contract['source_video_path'])
        source.write_bytes(b'not decodable media')
        changed_hash = file_hash(source)
        asset['legacy_reference']['source_sha256'] = changed_hash
        contract['source_sha256'] = changed_hash
        result = self.analyze(asset)
        self.assertEqual(result['status'], 'UNKNOWN')
        self.assertEqual(result['error_code'], 'QUALITY_FOREGROUND_SOURCE_MEDIA_MISMATCH')

    def test_opacity_thresholds_reject_unbounded_or_empty_core_settings(self):
        for value in ({'opacity_core_erosion_px': 1000}, {'min_opacity_core_pixels': 0},
                      {'max_core_transparency_ratio': 1.1}, {'opacity_support_threshold': 250}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                CutoutQualityAdapter(self.adapter.settings, thresholds=value)

    def test_untrusted_contract_not_treated_as_independent_reference(self):
        asset = self.add_target(self.asset('opaque'), 'opaque')
        asset['legacy_reference']['foreground_contract']['independent'] = False
        result = self.analyze(asset)
        self.assertEqual(result['status'], 'UNKNOWN')
        self.assertEqual(result['error_code'], 'QUALITY_FOREGROUND_CONTRACT_INVALID')


if __name__ == '__main__':
    unittest.main()
