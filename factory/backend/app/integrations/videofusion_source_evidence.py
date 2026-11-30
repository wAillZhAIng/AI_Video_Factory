"""Shared source-provenance checks for VideoFusion approval and production."""

import hashlib
import json
import re

OPERATOR_DECISION = "operator_adopted"
OPERATOR_REASON = "videofusion_operator_source_adoption"
FACTORY_OPERATOR_ADOPTION_KEY = "factory_operator_source_adoption"
FACTORY_OPERATOR_SOURCE_TYPE = "factory_operator_adoption"
FACTORY_OPERATOR_REASON = "asset_workflow_manual_start"
_ADOPTION_FIELDS = ("authorization", "screening", "context_id", "video_id", "handoff_id", "source_sha256", "reference_images")


def _matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def source_admission_kind(entry):
    screening, authorization = entry.get("screening"), entry.get("authorization")
    if not isinstance(screening, dict) or not isinstance(authorization, dict):
        return None
    reference = authorization.get("authorization_reference")
    if not isinstance(reference, str) or not reference.strip() or len(reference) > 4096:
        return None
    if (screening.get("decision") == "accepted"
            and authorization.get("source_type") in ("creator_original", "creator_authorized_url", "tiktok_data_portability")
            and authorization.get("watermark_attestation") in ("creator_original_clean", "owner_export_clean")):
        return "collector"
    if (screening.get("decision") == OPERATOR_DECISION
            and authorization.get("source_type") == "operator_selected_local"
            and authorization.get("watermark_attestation") == "not_independently_verified"):
        return "operator"
    if (screening.get("decision") == OPERATOR_DECISION and screening.get("decision_reason") == FACTORY_OPERATOR_REASON
            and authorization.get("source_type") == FACTORY_OPERATOR_SOURCE_TYPE
            and authorization.get("watermark_attestation") == "not_independently_verified"
            and _matches(reference, r"adoption-[A-Za-z0-9-]+")
            and all(isinstance(authorization.get(key), str) and authorization[key] for key in ("task_id", "source_asset_id"))
            and _matches(authorization.get("adoption_fingerprint"), r"[a-f0-9]{64}")):
        return "factory-operator"
    if (screening.get("decision") == "manual_review"
            and authorization.get("source_type") == "factory_watermark_review"
            and authorization.get("watermark_attestation") == "human_full_video_watermark_free"
            and all(isinstance(authorization.get(key), str) and authorization[key] for key in ("task_id", "source_asset_id"))
            and isinstance(authorization.get("review_fingerprint"), str)
            and re.fullmatch(r"[0-9a-f]{64}", authorization["review_fingerprint"])):
        return "factory-watermark"
    return None


def factory_operator_adoption_fingerprint(marker):
    """Hash the source selection and its provenance, excluding the hash field itself."""
    content = dict(marker)
    content["authorization"] = {key: value for key, value in marker["authorization"].items()
                                if key != "adoption_fingerprint"}
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def factory_operator_source_adopted(task, source, packet=None):
    """Require the exact existing Factory source explicitly adopted from the asset library."""
    context = task.get("context") or {}
    task_context = context.get("task_context") or {}
    marker = context.get(FACTORY_OPERATOR_ADOPTION_KEY)
    if not isinstance(marker, dict) or set(marker) != set(_ADOPTION_FIELDS) or source_admission_kind(marker) != "factory-operator":
        return False
    authorization = marker["authorization"]
    if (task.get("execution_mode") != "integration" or task_context.get("task_id") != task["id"]
            or source.get("task_id") != task["id"] or source.get("type") != "source"
            or source.get("registry_status") != "registered"
            or (source.get("legacy_reference") or {}).get("execution_scope") == "TECHNICAL_VALIDATION"
            or authorization["task_id"] != task["id"] or authorization["source_asset_id"] != source["id"]
            or not _matches(marker["context_id"], r"[a-f0-9]{16,64}")
            or marker["context_id"] != task_context.get("context_id")
            or marker["context_id"] != source.get("legacy_context_id")
            or not _matches(marker["video_id"], r"[0-9]{1,30}")
            or marker["video_id"] != task_context.get("video_id") or marker["video_id"] != source.get("legacy_video_id")
            or not _matches(marker["source_sha256"], r"[a-f0-9]{64}") or marker["source_sha256"] != source.get("sha256")):
        return False
    refs = marker["reference_images"]
    if (not isinstance(refs, list) or not 1 <= len(refs) <= 6
            or any(not isinstance(ref, dict) or set(ref) != {"path", "sha256"}
                   or not isinstance(ref["path"], str) or not ref["path"]
                   or not _matches(ref["sha256"], r"[a-f0-9]{64}") for ref in refs)
            or [ref["path"] for ref in refs] != task_context.get("product_images")):
        return False
    handoff_id = hashlib.sha256("|".join(marker[key] for key in ("context_id", "video_id", "source_sha256")).encode()).hexdigest()
    if marker["handoff_id"] != handoff_id or authorization["adoption_fingerprint"] != factory_operator_adoption_fingerprint(marker):
        return False
    return packet is None or (all(packet.get(key) == marker[key] for key in _ADOPTION_FIELDS)
                              and packet.get("source_asset_id", source["id"]) == source["id"]
                              and packet.get("bound_source_sha256", source["sha256"]) == source["sha256"]
                              and all(key not in packet or packet[key] == task_context.get(key)
                                      for key in ("country", "keyword", "source_document", "source_row", "video_url")))


def factory_watermark_source_approved(state, task, source, packet):
    if source_admission_kind(packet) != "factory-watermark":
        return False
    from app.integrations.videofusion_source_queue import VideoFusionSourceQueue

    authorization = packet["authorization"]
    if (authorization["task_id"] != task["id"] or authorization["source_asset_id"] != source["id"]
            or packet.get("source_sha256") != source.get("sha256")):
        return False
    record = VideoFusionSourceQueue._approval(state, task, source, authorization["authorization_reference"])
    return bool(record and record.get("fingerprint") == authorization["review_fingerprint"])


def operator_source_adopted(task, source):
    if factory_operator_source_adopted(task, source):
        return True
    context = task.get("context") or {}
    result = task.get("collector_result") or {}
    proof = context.get("videofusion_source_admission") or {}
    return (result.get("decision") == OPERATOR_DECISION and result.get("decision_reason") == OPERATOR_REASON
            and proof.get("kind") == "operator" and source_admission_kind(proof) == "operator"
            and source.get("task_id") == task["id"] and source.get("type") == "source"
            and source.get("source_system") == "VideoFusionStudio"
            and source.get("registry_status") == "registered"
            and proof.get("source_sha256") == source.get("sha256")
            and proof.get("context_id") == source.get("legacy_context_id")
            and proof.get("video_id") == source.get("legacy_video_id")
            and source.get("legacy_reference", {}).get("videofusion_source_admission") == proof)
