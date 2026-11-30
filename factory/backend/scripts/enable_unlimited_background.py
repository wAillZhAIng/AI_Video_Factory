"""Persist the operator's standing policy for approved-person production."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.domain import now
from app.integrations.external_budget import _family_task_ids
from app.integrations.file_lock import lock_file
from app.integrations.videofusion_production_permit import FAMILIES, LIMIT_POLICY, PRODUCTION_SCOPE


def enable_unlimited_background(storage_root: Path) -> str:
    directory = storage_root / "external_budget"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    active = directory / "active.json"
    with (directory / "ledger.lock").open("a") as lock:
        lock_file(lock)
        if active.is_symlink():
            raise ValueError("拒绝修改符号链接指向的费用配置")
        if active.exists():
            current = json.loads(active.read_text(encoding="utf-8"))
            if (not isinstance(current, dict) or current.get("scope") != PRODUCTION_SCOPE
                    or current.get("status") != "APPROVED"
                    or not re.fullmatch(r"[\w-]{1,128}", str(current.get("id", "")), flags=re.ASCII)
                    or type(current.get("limits")) is not dict
                    or not set(current["limits"]).issubset(FAMILIES)):
                raise ValueError("现有设置并非专用于审核后背景生产，未修改")
            for family in FAMILIES:
                tasks = _family_task_ids(current, family)
                if tasks is not None and (not isinstance(tasks, list) or any(not isinstance(t, str) for t in tasks)):
                    raise ValueError("现有任务范围格式无效，未修改")
        else:
            current = {"id": "auth-videofusion-standing-production", "status": "APPROVED",
                "scope": PRODUCTION_SCOPE, "approved_at": now(), "unknown_request_policy": "VERIFY_BEFORE_RETRY"}
        policy = {**current, "limit_policy": LIMIT_POLICY, "limits": dict.fromkeys(FAMILIES)}
        # Omission means all task IDs in both scheduling and the worker, including repair rechecks.
        policy.pop("task_ids", None)
        policy.pop("task_ids_by_family", None)
        if policy == current:
            return current["id"]
        policy["standing_policy_updated_at"] = now()
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, prefix=".active-", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                json.dump(policy, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
                temporary.replace(active)
            finally:
                temporary.unlink(missing_ok=True)
        return policy["id"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--storage-root", type=Path, required=True)
    args = parser.parse_args()
    enable_unlimited_background(args.storage_root.resolve())
    print("已保存审核后背景生产的长期设置：无需逐条费用许可，无本地费用上限。")
