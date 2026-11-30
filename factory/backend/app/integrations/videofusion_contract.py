"""Immutable contracts for the embedded Jianying-to-Factory handoff.

The contract deliberately distinguishes an actual automated alpha-quality
receipt from a human review.  Callers must never translate the former into a
synthetic ``review.approve`` record.
"""
from __future__ import annotations

import math
import re


AUTOMATIC_PACKET_SCHEMA = "videofusion.person-automatic.v1"
AUTOMATIC_REVIEW_SCHEMA = "videofusion.person-automatic-review.v1"
AUTOMATIC_POLICY_ID = "jianying-fine-export-v1"
AUTOMATIC_POLICY_SCHEMA = "factory.videofusion-policy.v2"
AUTOMATIC_PRODUCTION_SCHEMA = "factory.videofusion-automatic-production.v1"
AUTOMATIC_COMPOSITION_POLICY = "AUTOMATIC_AFTER_VERIFIED_ALPHA_GATE"
AUTOMATIC_CUTOUT_REVIEW = "AUTOMATIC_ALPHA_PASSED"
ALPHA_QUALITY_SCHEMA = "videofusion.alpha-quality-gate.v1"


def hex64(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def automatic_alpha_quality_valid(quality, *, source_sha256, result_sha256):
    """Validate the non-human alpha-quality receipt embedded in an export."""
    if not isinstance(quality, dict):
        return False
    if (quality.get("schema") != ALPHA_QUALITY_SCHEMA or quality.get("status") != "passed"
            or quality.get("passed") is not True
            or quality.get("source_sha256") != source_sha256
            or quality.get("result_sha256") != result_sha256
            or quality.get("person_rgba_sha256") != result_sha256):
        return False
    frames = quality.get("frames")
    transparent = quality.get("transparent_frames")
    opaque = quality.get("opaque_frames")
    coverage = quality.get("mean_foreground_coverage")
    if (type(frames) is not int or frames <= 0
            or type(transparent) is not int or type(opaque) is not int
            or transparent < 0 or opaque < 0 or transparent > frames or opaque > frames
            or type(coverage) not in {float, int} or isinstance(coverage, bool)):
        return False
    try:
        return math.isfinite(float(coverage)) and 0.0 < float(coverage) <= 1.0
    except (TypeError, ValueError, OverflowError):
        return False


def automatic_handoff_evidence_valid(proof, *, source_sha256, rgb_sha256, alpha_sha256):
    """Validate the immutable automatic handoff stored beside a person asset.

    Composition validates the same receipt after the asset has already been
    registered.  Keeping this check here prevents the compose path from
    accidentally treating the automatic envelope as a human-review envelope.
    """
    if not isinstance(proof, dict):
        return False
    if (proof.get("schema") != AUTOMATIC_PACKET_SCHEMA
            or proof.get("packet_schema") != AUTOMATIC_PACKET_SCHEMA
            or proof.get("policy_id") != AUTOMATIC_POLICY_ID
            or proof.get("decision_type") != "AUTOMATIC_EXPORT_POLICY"
            or proof.get("human_review") != "NOT_REQUIRED"
            or proof.get("source_handoff_id") != proof.get("handoff_id")
            or proof.get("source_sha256") != source_sha256
            or proof.get("bound_source_sha256") != source_sha256
            or proof.get("registered_rgb_sha256") != rgb_sha256
            or proof.get("registered_alpha_sha256") != alpha_sha256
            or not all(hex64(proof.get(key)) for key in (
                "handoff_id", "approval_version_id", "packet_sha256",
                "source_entry_sha256", "rgba_sha256",
            ))):
        return False
    quality = proof.get("alpha_quality")
    return bool(
        automatic_alpha_quality_valid(quality, source_sha256=source_sha256,
                                     result_sha256=proof["rgba_sha256"])
        and quality.get("person_rgb_sha256") == rgb_sha256
        and quality.get("person_alpha_sha256") == alpha_sha256
    )


def automatic_packet_review_valid(packet):
    """Check the fields Studio must produce before Factory may auto-queue."""
    review = packet.get("video_fusion_review")
    handoff_id = packet.get("handoff_id")
    approval_version_id = packet.get("approval_version_id")
    source_sha256 = packet.get("source_sha256")
    rgba_sha256 = packet.get("person_rgba_sha256")
    source_entry_sha256 = packet.get("source_entry_sha256")
    if (packet.get("schema") != AUTOMATIC_PACKET_SCHEMA
            or packet.get("decision_type") != "AUTOMATIC_EXPORT_POLICY"
            or packet.get("policy_id") != AUTOMATIC_POLICY_ID
            or packet.get("human_review") != "NOT_REQUIRED"
            or packet.get("source_handoff_id") != handoff_id
            or not all(hex64(value) for value in (handoff_id, approval_version_id, source_sha256,
                                                   rgba_sha256, source_entry_sha256))
            or not isinstance(review, dict)):
        return False
    for key, value in {
        "schema": AUTOMATIC_REVIEW_SCHEMA,
        # ``READY`` is deliberately present in both envelopes.  The outer
        # packet alone is not enough: an exporter must not be able to leave an
        # inner review at EXPORT_PENDING while presenting a handoff as ready.
        "status": "READY",
        "decision_type": "AUTOMATIC_EXPORT_POLICY",
        "policy_id": AUTOMATIC_POLICY_ID,
        "human_review": "NOT_REQUIRED",
        "handoff_status": "EXPORTED",
        "handoff_id": handoff_id,
        "source_handoff_id": handoff_id,
        "approval_version_id": approval_version_id,
        "source_sha256": source_sha256,
        "result_sha256": rgba_sha256,
        "person_rgba_sha256": rgba_sha256,
        "source_entry_sha256": source_entry_sha256,
        "video_fusion_job_id": packet.get("video_fusion_job_id"),
    }.items():
        if review.get(key) != value:
            return False
    if review.get("confirmed_person_review") is True:
        return False
    return automatic_alpha_quality_valid(review.get("alpha_quality"), source_sha256=source_sha256,
                                         result_sha256=rgba_sha256)


def automatic_proof_valid(policy, proof, person, source):
    """Recheck a persisted automatic receipt before each production boundary."""
    if not all(isinstance(value, dict) for value in (policy, proof, person, source)):
        return False
    reference = person.get("legacy_reference", {})
    if (policy.get("schema") != AUTOMATIC_POLICY_SCHEMA
            or policy.get("policy_id") != AUTOMATIC_POLICY_ID
            or policy.get("cutout_review") != AUTOMATIC_CUTOUT_REVIEW
            or policy.get("composition_review") != AUTOMATIC_COMPOSITION_POLICY
            or policy.get("person_asset_id") != person.get("id")
            or policy.get("source_asset_id") != source.get("id")
            or policy.get("source_sha256") != source.get("sha256")
            or proof.get("schema") != AUTOMATIC_PACKET_SCHEMA
            or proof.get("packet_schema") != AUTOMATIC_PACKET_SCHEMA
            or proof.get("policy_id") != AUTOMATIC_POLICY_ID
            or proof.get("decision_type") != "AUTOMATIC_EXPORT_POLICY"
            or proof.get("human_review") != "NOT_REQUIRED"
            or proof.get("source_handoff_id") != proof.get("handoff_id")
            or proof.get("handoff_id") != policy.get("handoff_id")
            or proof.get("approval_version_id") != policy.get("approval_version_id")
            or proof.get("source_asset_id") != source.get("id")
            or proof.get("source_sha256") != source.get("sha256")
            or proof.get("bound_source_sha256") != source.get("sha256")
            or proof.get("registered_rgb_sha256") != person.get("sha256")
            or proof.get("registered_alpha_sha256") != reference.get("alpha_sha256")
            or policy.get("receipt_sha256") != proof.get("packet_sha256")
            or policy.get("source_entry_sha256") != proof.get("source_entry_sha256")
            or not all(hex64(value) for value in (policy.get("handoff_id"), policy.get("approval_version_id"),
                                                   policy.get("receipt_sha256"), policy.get("source_entry_sha256")))):
        return False
    return automatic_alpha_quality_valid(proof.get("alpha_quality"), source_sha256=source.get("sha256"),
                                         result_sha256=proof.get("rgba_sha256"))
