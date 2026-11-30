import unittest

from app.integrations.contracts import CollectorResult


class CollectorPresenceContractTests(unittest.TestCase):
    def result(self, **fields):
        return CollectorResult(task_id="task", project_id="project", country="墨西哥", keyword="product",
            product_id="product", product_images=[], source_document="manual", source_row=1, context_id="context",
            decision="rejected", decision_reason="factory_subtitle_requirement", legacy_csv_path="output/candidates.csv",
            legacy_result_reference={}, **fields)

    def test_ai_presence_receipt_survives_serialized_readback(self):
        evidence = {"protocol": "factory-presence-v1", "coverage": "sampled_frames", "provider_response_id": "response",
            "response_sha256": "a" * 64, "detections": {"subtitle": {"detected": True, "confidence": .98, "reason": "Text over the video"}}}
        value = self.result(likes=50, views=1000, overlay_detected=False, watermark_detected=None,
            subtitle_detected=True, presence_evidence=evidence)
        restored = CollectorResult.model_validate_json(value.model_dump_json())
        self.assertEqual(restored.presence_evidence, evidence)
        self.assertIs(restored.overlay_detected, False)
        self.assertIsNone(restored.watermark_detected)
        self.assertIs(restored.subtitle_detected, True)
        self.assertEqual(restored.like_view_ratio, 5.0)

    def test_old_result_does_not_gain_fake_detection_evidence(self):
        restored = self.result().model_dump(mode="json")
        self.assertIsNone(restored["presence_evidence"])
        self.assertIsNone(restored["overlay_detected"])
        self.assertIsNone(restored["watermark_detected"])
        self.assertIsNone(restored["subtitle_detected"])
