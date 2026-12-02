#!/bin/zsh
set -euo pipefail
cd "$(dirname "$0")"

ROOT="$(pwd)"
WXKEY="$ROOT/tools/wxkey-hook"
KEYS="$ROOT/storage/wxkey/keys.json"
OUT="$ROOT/storage/wxkey/decrypted"

if [[ ! -x ".venv/bin/python" ]]; then
  echo "缺少 .venv/bin/python；请先创建 Python 3.12 项目虚拟环境。"
  exit 1
fi

if [[ ! -x "$WXKEY/wxkey.py" || ! -f "$KEYS" || ! -d "$OUT" ]]; then
  echo "wxkey 解密数据尚未准备好。请先运行："
  echo "  $ROOT/setup_wxkey_mac.command"
  exit 1
fi

# Decrypted databases are refreshed automatically by the wxkey connector.
# 防休眠：采集器运行期间阻止系统休眠（-d 防显示睡眠 -i 防系统空闲休眠 -s 接电源防休眠）
caffeinate -dis >/dev/null 2>&1 &
exec .venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
