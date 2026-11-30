"""Independently check the live Shadowbot evidence for registered backgrounds."""

import argparse
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path


STUDIO_ROOT = Path(__file__).resolve().parents[1]
ORDINALS = range(1, 21)
PNG_HEADER = b"\x89PNG\r\n\x1a\n"


class EvidenceError(ValueError):
    pass


def require(condition, code):
    if not condition:
        raise EvidenceError(code)


def read_record(path, directory):
    require(not path.is_symlink() and path.resolve().parent == directory, "unexpected-record-location")
    with path.open(encoding="utf-8") as stream:
        data = json.load(stream)
    require(isinstance(data, dict), "invalid-record")
    return data


def image_hash(path, directory):
    require(not path.is_symlink() and path.resolve().parent == directory, "unexpected-image-location")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        header = stream.read(len(PNG_HEADER))
        require(header == PNG_HEADER, "invalid-png")
        digest.update(header)
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_background(row, rpa, task_id, task_context):
    reference = json.loads(row["legacy_reference"])
    execution = reference["execution_id"]
    directory_id = reference["identity"]
    require(re.fullmatch(r"[a-f0-9]{32}", execution)
            and re.fullmatch(r"[a-f0-9]{64}", directory_id), "invalid-asset-provenance")
    require(reference["context_id"] == task_context["context_id"]
            and reference["video_id"] == task_context["video_id"]
            and reference["prompt_id"] == row["prompt_id"], "asset-context-mismatch")
    directory = rpa / "backgrounds" / task_id / directory_id / f'BG{row["ordinal"]:02d}'
    require(directory.resolve() == directory, "unexpected-job-location")
    request_path = directory / "background_image_request.json"
    request = read_record(request_path, directory)
    state = read_record(directory / "background_image.json", directory)
    checkpoint = read_record(directory / "rpa_presubmit_checkpoint.json", directory)
    receipt = read_record(directory / "rpa_submit_receipt.json", directory)
    generated = read_record(directory / "rpa_generated_image.json", directory)
    response = read_record(directory / "rpa_response.json", directory)
    queue = rpa / "rpa_queue"
    ticket = read_record(queue / (execution + ".json"), queue)
    claim = read_record(queue / (execution + ".claim.json"), queue)

    instruction = request["instruction"]
    identity = hashlib.sha256(json.dumps({"instruction": instruction, "app_id": state["app_id"]},
                                         ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    require(instruction == state["instruction"]
            and instruction.endswith("场景要求：\n" + row["prompt"] + "\n避免以下内容：\n" + row["negative_prompt"]),
            "prompt-mismatch")
    require(all(record.get("identity") == identity and record.get("execution_id") == execution
                for record in (request, state, checkpoint, receipt, generated, response, ticket, claim)),
            "execution-mismatch")
    require(request["action"] == "generate"
            and request["response_path"] == str(directory / "rpa_response.json")
            and request["download_dir"] == str(directory)
            and state["request_path"] == ticket["request_path"] == claim["request_path"] == str(request_path)
            and claim["status"] == "claimed", "missing-live-queue-claim")
    conversation = request["chatgpt_url"].rstrip("/")
    require(conversation.startswith("https://chatgpt.com/c/")
            and all(record["conversation_url"].rstrip("/") == conversation
                    for record in (state, receipt, generated, response))
            and checkpoint["url"].rstrip("/") == conversation, "conversation-mismatch")

    prompt_turn = receipt["prompt_turn_key"]
    image_turn = generated["turn_key"]
    baseline = checkpoint["turn_keys"]
    require(checkpoint["status"] == "verified_not_submitted" and checkpoint["instruction_count"] == 0
            and isinstance(baseline, list) and bool(baseline) and receipt["baseline_turn_keys"] == baseline
            and receipt["status"] == "acknowledged"
            and prompt_turn and prompt_turn == generated["prompt_turn_key"] and prompt_turn not in baseline,
            "submission-unverified")
    require(generated["prompt_matches"] is True
            and generated["prompt_count"] == generated["count"] == generated["candidate_count"] == 1
            and image_turn and image_turn not in baseline
            and image_turn == response["generated_turn_key"] and generated["src"] == response["generated_src"]
            and response["status"] == state["status"] == "completed", "generated-image-unverified")

    raw_image = Path(response["image"])
    normalized = directory / "background.png"
    require(raw_image != normalized and image_hash(raw_image, directory) == response["image_sha256"],
            "original-image-hash-mismatch")
    require(str(normalized) == state["image"] == row["storage_path"]
            and image_hash(normalized, directory) == state["image_sha256"] == row["sha256"],
            "registered-image-hash-mismatch")


def inspect(database, rpa, task_id):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        task = connection.execute("SELECT status, current_stage, context FROM tasks WHERE id = ?", (task_id,)).fetchone()
        require(task is not None, "task-not-found")
        task_context = json.loads(task["context"])["task_context"]
        backgrounds = connection.execute("""
            SELECT p.id AS prompt_id, p.ordinal, p.prompt, p.negative_prompt, a.storage_path, a.sha256, a.legacy_reference
            FROM background_assets AS b
            JOIN prompts AS p ON b.prompt_id = p.id AND p.task_id = b.task_id
            JOIN video_assets AS a ON b.asset_id = a.id AND a.task_id = b.task_id
            WHERE b.task_id = ? AND p.status = 'READY' AND a.type = 'background'
              AND a.status = 'READY' AND a.registry_status = 'registered'
            ORDER BY a.created_at DESC, a.id DESC
            """, (task_id,)).fetchall()
    latest = {}
    for row in backgrounds:
        latest.setdefault(row["ordinal"], row)
    verified = []
    errors = {}
    for ordinal in ORDINALS:
        row = latest.get(ordinal)
        if row is None:
            continue
        try:
            verify_background(row, rpa, task_id, task_context)
        except EvidenceError as error:
            errors[f"BG{ordinal:02d}"] = str(error)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            errors[f"BG{ordinal:02d}"] = "evidence-missing-or-invalid"
        else:
            verified.append(f"BG{ordinal:02d}")
    return {"task": task_id, "status": task["status"], "stage": task["current_stage"],
            "registered": sum(ordinal in latest for ordinal in ORDINALS),
            "verified": len(verified), "expected": len(ORDINALS), "verified_ordinals": verified, "errors": errors}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task_id")
    parser.add_argument("--runtime", type=Path, default=STUDIO_ROOT / ".runtime")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", args.task_id):
        parser.error("invalid task ID")
    runtime = args.runtime.resolve()
    try:
        result = inspect(runtime / "factory.sqlite", (runtime / "storage" / "rpa").resolve(), args.task_id)
    except EvidenceError as error:
        print(json.dumps({"error": str(error)}))
        return 2
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError, AttributeError):
        print(json.dumps({"error": "runtime-database-unavailable-or-invalid"}))
        return 2
    print(json.dumps(result))
    return int(bool(result["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
