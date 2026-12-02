#!/usr/bin/env bash
# WeChat 4.1+ init wrapper for wechat-cli
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
PY="${PYTHON:-/opt/homebrew/bin/python3}"
if [[ ! -x "$PY" ]]; then
  PY="$(command -v python3)"
fi

echo "WeChat 4.1+ → wechat-cli 适配初始化"
echo "========================================"
echo "1) 微信需已 ad-hoc 重签名（get-task-allow）"
echo "2) 首次捕获时要在微信里：退出登录 → 重新登录"
echo "3) 可选：WECHAT_DB_DIR=/path/to/db_storage ./init41.sh"
echo

# Official WeChat updates restore Hardened Runtime and drop get-task-allow
if ! codesign -d --entitlements :- /Applications/WeChat.app 2>/dev/null | grep -q 'get-task-allow'; then
  echo "[!] 检测到微信缺少 get-task-allow（可能被官方更新还原签名）"
  echo "    请先执行: $ROOT/resign-wechat.sh"
  echo "    然后打开微信登录，再重新跑本脚本"
  exit 2
fi

ARGS=("$@")
if [[ -n "${WECHAT_DB_DIR:-}" ]]; then
  ARGS=(--db-dir "$WECHAT_DB_DIR" "${ARGS[@]}")
fi

if [[ "$(id -u)" -ne 0 ]]; then
  exec sudo env "PATH=$PATH" "SUDO_USER=${SUDO_USER:-$USER}" "$PY" "$ROOT/wechat41_init.py" "${ARGS[@]}"
fi

exec "$PY" "$ROOT/wechat41_init.py" "${ARGS[@]}"
