#!/bin/zsh
set -u
STUDIO_ROOT="$(cd -- "$(dirname -- "$0")" && pwd)"
STUDIO_PYTHON="$STUDIO_ROOT/factory/backend/.venv/bin/python"
WORKBENCH_URL="http://127.0.0.1:3100/cutout"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"

fail() {
  print -u2 -r -- "$1"
  if [[ -t 0 ]]; then
    read -r "?按回车关闭此窗口…"
  fi
  exit "${2:-1}"
}

[[ $# -eq 0 ]] || fail "此双击入口固定启动真实执行模式，不接受参数。"
[[ -f "$STUDIO_ROOT/studio.py" ]] || fail "未找到 studio.py。"
[[ -x "$STUDIO_PYTHON" ]] || fail "未找到虚拟环境 Python：$STUDIO_PYTHON。请先运行 ./setup-local.sh 安装依赖。"

for port in 3100 8100 8865; do
  if lsof -nP -iTCP:"$port" -sTCP:LISTEN -t >/dev/null 2>&1; then
    fail "端口 $port 已占用，未重复启动。若工作台已在运行，请直接打开 $WORKBENCH_URL。"
  fi
done

if ! "$STUDIO_PYTHON" -B "$STUDIO_ROOT/studio.py" check; then
  fail "工作台依赖检查未通过；请查看上方提示并完成配置。" $?
fi

print -r -- "正在启动 AI Video Factory 工作台（真实执行模式）…"
print -r -- "就绪后自动打开：$WORKBENCH_URL"
print -r -- "请保留此终端窗口；停止工作台请在此按 Control+C。"

open_when_ready() {
  local attempt
  for attempt in {1..90}; do
    if "$STUDIO_PYTHON" -B "$STUDIO_ROOT/studio.py" verify >/dev/null 2>&1 && \
       curl --noproxy '*' --connect-timeout 1 --max-time 2 --fail --silent --output /dev/null "$WORKBENCH_URL"; then
      open "$WORKBENCH_URL" >/dev/null 2>&1 || print -u2 -r -- "请手动访问：$WORKBENCH_URL"
      return
    fi
    sleep 1
  done
}

open_when_ready &
BROWSER_WAITER=$!
cleanup_waiter() {
  kill "$BROWSER_WAITER" 2>/dev/null || true
  wait "$BROWSER_WAITER" 2>/dev/null || true
}
trap cleanup_waiter EXIT

"$STUDIO_PYTHON" -B "$STUDIO_ROOT/studio.py" start
result=$?
cleanup_waiter
if [[ $result -ne 0 ]]; then
  fail "工作台已退出（退出码 $result），请查看上方日志。" "$result"
fi
