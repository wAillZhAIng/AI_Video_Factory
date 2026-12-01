#!/bin/sh
set -eu
cd "$(dirname "$0")"
python="${STUDIO_PYTHON:-python3}"
"$python" -c 'import sys; assert sys.version_info >= (3, 12), "需要 Python 3.12 或更高版本"'
for component in factory/backend collector cutout background_engine; do
  if [ ! -x "$component/.venv/bin/python" ]; then "$python" -m venv "$component/.venv"; fi
  if [ -f "$component/requirements.txt" ]; then
    "$component/.venv/bin/python" -m pip --version >/dev/null 2>&1 || "$component/.venv/bin/python" -m ensurepip --upgrade
    "$component/.venv/bin/python" -m pip install -r "$component/requirements.txt"
  fi
done
# Optional local face-swap engine (Python 3.12 recommended for onnxruntime/MLX wheels).
face_python="${STUDIO_FACESWAP_PYTHON:-}"
if [ -z "$face_python" ]; then
  for candidate in python3.12 python3.13 "$python"; do
    if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import sys; assert sys.version_info >= (3, 12)' 2>/dev/null; then
      face_python="$candidate"; break
    fi
  done
fi
if [ -n "$face_python" ] && [ -f faceswap/requirements.txt ]; then
  if [ ! -x faceswap/.venv/bin/python ]; then "$face_python" -m venv faceswap/.venv; fi
  faceswap/.venv/bin/python -m pip install -r faceswap/requirements.txt
  if [ ! -e faceswap/config.yaml ] && [ -f faceswap/config.example.yaml ]; then cp faceswap/config.example.yaml faceswap/config.yaml; fi
  faceswap/.venv/bin/python faceswap/models.py
fi
(cd factory/frontend && npm ci)
for component in collector background_engine; do
  if [ ! -e "$component/config.yaml" ] && [ -f "$component/config.example.yaml" ]; then
    cp "$component/config.example.yaml" "$component/config.yaml"
  fi
done
for env_dir in . collector background_engine factory/backend factory/frontend; do
  if [ ! -e "$env_dir/.env" ] && [ -f "$env_dir/.env.example" ]; then
    cp "$env_dir/.env.example" "$env_dir/.env"
  fi
done
mkdir -p "$HOME/.config/videoautomation-studio"
pwd > "$HOME/.config/videoautomation-studio/root"
echo "本地依赖安装与模板初始化完成！请按 README.md 填写 .env 与 config.yaml 中的 API Key / 影刀 / 对话链接后运行 ./start-macos.command 或 python3 studio.py start"
