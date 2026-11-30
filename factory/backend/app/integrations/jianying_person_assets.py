"""Read-only verification for Factory person assets exported by Jianying.

This module is intentionally narrow: it validates the exact RGB/Alpha pair
already produced by the embedded Jianying Fine queue.  It never imports,
uploads, transforms, composes, or invokes a cutout implementation.  Keeping
the verification here prevents production admission from depending on the
retired manual-composition service.
"""
from __future__ import annotations

import json

from fastapi import HTTPException

from app.integrations.asset_registry import file_hash


JIANYING_PERSON_SOURCES = frozenset({"VideoFusionPersonImport", "VideoFusionStudio"})
RETIRED_MANUAL_PERSON_SOURCES = frozenset({
    "FactoryTransform", "FactoryManualUpload", "FactoryManualCompose",
})


def is_retired_manual_asset(asset: dict | None) -> bool:
    """Return whether an asset belongs to a retired manual render route.

    A VideoFusion/Jianying receipt is deliberately not considered manual just
    because old historical records reused a ``legacy_reference`` container.
    """
    if not asset or asset.get("type") not in {"person", "compose", "final"}:
        return False
    if asset.get("source_system") in JIANYING_PERSON_SOURCES:
        return False
    reference = asset.get("legacy_reference", {})
    return (reference.get("execution_scope") != "TECHNICAL_VALIDATION"
            and (asset.get("source_system") in RETIRED_MANUAL_PERSON_SOURCES
                 or reference.get("manual_compose") is True
                 or reference.get("manual_upload") is True
                 or bool(reference.get("transform_version_id"))))


def verified_jianying_person_pair(repository, registry, task: dict, person_id: str):
    """Return a verified ``(person, rgb, alpha, media)`` pair.

    The registry's existing pair verifier is retained as the single source of
    truth for lossless RGB/Alpha, manifest hashes, timing, and immutable
    handoff proof.  This wrapper first limits it to a Jianying-produced asset,
    making it impossible for the old manual upload/transform route to regain
    execution through production admission.
    """
    person = repository.read_asset(person_id)
    if (not person or person.get("task_id") != task.get("id")
            or person.get("type") != "person"
            or person.get("registry_status") != "registered"
            or person.get("status", "").lower() in {"rejected", "failed", "media_deleted"}
            or person.get("source_system") not in JIANYING_PERSON_SOURCES):
        raise HTTPException(409, "JIANYING_PERSON_ASSET_REQUIRED")

    reference = person.get("legacy_reference", {})
    try:
        manifest_path = registry.read_path(reference["manifest_path"])
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        workflow = manifest.get("workflow_source")
        if person["source_system"] == "VideoFusionPersonImport":
            if workflow != "jianying_export_import" or reference.get("jianying_export_import") is not True:
                raise ValueError("JIANYING_EXPORT_IMPORT_EVIDENCE_REQUIRED")
        elif workflow != "videofusion_studio":
            raise ValueError("JIANYING_HANDOFF_EVIDENCE_REQUIRED")
        rgb, _ = registry.content(person_id)
        if file_hash(rgb) != person.get("sha256"):
            raise ValueError("JIANYING_RGB_HASH_CHANGED")
        verified = (reference.get("full_decode_verified") is True
                    and isinstance(person.get("probe_metadata", {}).get("frame_count"), int)
                    and isinstance(reference.get("alpha_metadata", {}).get("frame_count"), int))
        media = (registry._verified_media(rgb, person["probe_metadata"])
                 if verified else None)
        if media is None:
            raise ValueError("JIANYING_PERSON_FULL_DECODE_REQUIRED")
        evidence = registry._person_pair(
            task,
            {"path": str(rgb), "source_system": person["source_system"], "legacy_reference": reference},
            rgb,
            media,
            person["sha256"],
            verified_asset=person,
        )
        alpha = registry.read_path(evidence["legacy_reference"]["alpha_path"])
        return {**person, "legacy_reference": evidence["legacy_reference"]}, rgb, alpha, media
    except HTTPException:
        raise
    except (KeyError, OSError, ValueError, TypeError) as exc:
        raise HTTPException(409, "JIANYING_PERSON_EVIDENCE_INVALID") from exc
