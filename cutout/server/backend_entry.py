"""Jianying-only frozen/source backend entry point."""
from __future__ import annotations

import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def dispatch(argv=None):
    """Run the HTTP service or expose its static Jianying-only contract."""
    args = list(sys.argv[1:] if argv is None else argv)
    from server.main import _jianying_engine_contract, main, service_roots
    if args == ["--health"]:
        print(json.dumps({"ok": True, **service_roots(), "engine": _jianying_engine_contract()},
                         ensure_ascii=False, sort_keys=True))
        return 0
    if argv is not None:
        sys.argv = [sys.argv[0], *args]
    main()
    return 0


if __name__ == "__main__":
    raise SystemExit(dispatch())
