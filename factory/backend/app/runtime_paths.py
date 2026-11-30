"""Native executable paths; overrides remain the responsibility of Settings."""
import os
import sys
from pathlib import Path
from shutil import which


def venv_python(root: Path) -> Path:
    return Path(root) / (".venv/Scripts/python.exe" if sys.platform == "win32" else ".venv/bin/python")


def relocated_collector(root: Path, python: Path | None, sibling: Path) -> tuple[Path, Path | None]:
    """Recover a migrated macOS checkout, never replace a valid/custom profile."""
    root, sibling = Path(root), Path(sibling)
    old_home = root.parts[:2] == ("/", "Users") and len(root.parts) == 4
    expected = ("src/config.py", "src/browser.py", "src/pipeline.py", "config.yaml")
    if (root.exists() or not old_home or root.name != "TikTok_Auto" or root == sibling
            or not all((sibling / name).is_file() for name in expected)
            or not (sibling / "chrome-profile").is_dir()
            or not venv_python(sibling).is_file() or not os.access(venv_python(sibling), os.X_OK)):
        return root, python
    if python is not None:
        python = Path(python)
        if not python.exists() and python.is_relative_to(root):
            replacement = sibling / python.relative_to(root)
            if replacement.is_file() and os.access(replacement, os.X_OK):
                python = replacement
    return sibling, python


def chrome_executable() -> Path:
    if sys.platform == "darwin":
        return Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if sys.platform == "win32":
        candidates = [Path(os.environ.get(name, fallback)) / "Google/Chrome/Application/chrome.exe"
            for name, fallback in (("ProgramFiles", "C:/Program Files"),
                                   ("ProgramFiles(x86)", "C:/Program Files (x86)"),
                                   ("LOCALAPPDATA", str(Path.home() / "AppData/Local")))]
        return next((path for path in candidates if path.is_file()), candidates[0])
    return Path(which("google-chrome") or which("chromium") or "google-chrome")
