import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import jianying_ui_matting as ui

class ExportCheckpointRecoveryTests(unittest.TestCase):
    def test_vfr_candidate_accepts_export_rounding_but_rejects_wrong_duration(self):
        with tempfile.TemporaryDirectory() as tmp:
            draft=Path(tmp);folder=draft/'matting'/'clip'/'2';folder.mkdir(parents=True)
            (folder/'mask').mkdir();(folder/'maskinfo').mkdir()
            (folder/'matte_0_23300000.mp4').write_bytes(b'alpha')
            (folder/'matte_0_23300000_temp.mp4').write_bytes(b'source')
            timestamps=[round(i*1_000_000/60) for i in range(30)]
            (folder/'mocf').write_text(json.dumps({'desc':{'num':30},'data':','.join(map(str,timestamps))}))
            for t in timestamps:
                (folder/'mask'/str(t)).write_bytes(bytes(ui._PIXEL_MASK_BYTES))
                (folder/'maskinfo'/str(t)).write_text('{}')
            source={'duration':23.366667,'frames':1114,'fps':60.0}
            result=ui._changed_matting_candidate(draft,{},started_ns=0,source_info=source)
            self.assertTrue(result['alpha_video_fallback'])
            self.assertIsNone(ui._changed_matting_candidate(draft,{},started_ns=0,source_info={**source,'duration':24.0}))

    def test_missing_export_has_finite_deadline(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(ui.time,'monotonic',side_effect=[0,0,1,2]), patch.object(ui.time,'sleep'):
            with self.assertRaisesRegex(TimeoutError,'EXPORT_FILE_TIMEOUT'):
                ui._wait_for_export_file(Path(tmp)/'missing.mov',started_ns=0,timeout_seconds=2)

    def test_missing_alpha_has_finite_deadline(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(ui.time,'monotonic',side_effect=[0,0,1,2]), patch.object(ui.time,'sleep'):
            with self.assertRaisesRegex(TimeoutError,'MATTING_ARTIFACTS_UNVERIFIED'):
                ui._wait_for_matting_artifacts(Path(tmp),{},source_info={},source_sha256='x',ffprobe='ffprobe',started_ns=0,timeout_seconds=2)

    def test_resume_uses_checkpoint_without_import_or_export_clicks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);src=root/'source.mp4';src.write_bytes(b'source');out=root/'result.mov'
            checkpoint={'schema':'jianying.export-checkpoint.v1'}
            (root/'export-checkpoint.json').write_text(json.dumps(checkpoint))
            with patch.object(ui,'_complete_export_checkpoint',return_value={'resumed':True}) as complete, patch.object(ui,'_activate') as activate, patch.object(ui,'_trigger_fine_matting') as trigger:
                result=ui.run_jianying_fine_ui(src,out)
                self.assertEqual(result,{'resumed':True});complete.assert_called_once();activate.assert_not_called();trigger.assert_not_called()

    def test_checkpoint_refuses_changed_source_or_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);src=root/'source';mov=root/'export.mov';src.write_bytes(b'source');mov.write_bytes(b'mov')
            checkpoint={'schema':'jianying.export-checkpoint.v1','source_sha256':ui._sha256_file(src),'export_path':str(mov),'export_sha256':ui._sha256_file(mov)}
            src.write_bytes(b'changed')
            with self.assertRaisesRegex(RuntimeError,'CHECKPOINT_SOURCE_CHANGED'):
                ui._complete_export_checkpoint(src,root/'result.mov',checkpoint,ffmpeg='ffmpeg',ffprobe='ffprobe')
            src.write_bytes(b'source');mov.write_bytes(b'changed')
            with self.assertRaisesRegex(RuntimeError,'CHECKPOINT_MEDIA_CHANGED'):
                ui._complete_export_checkpoint(src,root/'result.mov',checkpoint,ffmpeg='ffmpeg',ffprobe='ffprobe')
