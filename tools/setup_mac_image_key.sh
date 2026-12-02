#!/bin/zsh
set -euo pipefail
ROOT="/Users/milu/Downloads/wechat_requirement_collector"
CHATLOG="$ROOT/tools/chatlog"
RESIGN_SCRIPT="$ROOT/tools/wxkey-hook/resign_wechat.sh"
DEBUG_APP="$HOME/WeChat-resign.app"
KEY_OUT="$ROOT/storage/wxkey/image_key.json"

echo "=== 微信本地图片密钥一次性配置 ==="
if [[ ! -x "$CHATLOG" ]]; then
  echo "错误：找不到 $CHATLOG"
  exit 1
fi

if [[ ! -d "$DEBUG_APP" ]]; then
  echo "[1/4] 生成可调试微信副本（不会修改 /Applications/WeChat.app）"
  WE_CHAT_SRC="/Applications/WeChat.app" bash "$RESIGN_SCRIPT"
fi

echo "[2/4] 退出当前微信并启动可调试副本"
osascript -e 'tell application "WeChat" to quit' >/dev/null 2>&1 || true
sleep 3
pkill -x WeChat 2>/dev/null || true
sleep 2
open "$DEBUG_APP"

pid=""
for i in {1..60}; do
  pid=$(/bin/ps -axo pid,args | awk -v app="$DEBUG_APP/Contents/MacOS/WeChat" '$0 ~ app {print $1; exit}')
  [[ -n "$pid" ]] && break
  sleep 1
done
if [[ -z "$pid" ]]; then
  echo "错误：未找到可调试微信进程"
  exit 1
fi
echo "可调试微信 PID: $pid"
sleep 10

echo "[3/4] 提取本地图片密钥（密钥不会打印）"
ok=0
for i in {1..20}; do
  "$CHATLOG" key -p "$pid" >/tmp/chatlog_key_last.log 2>&1 || true
  "$ROOT/.venv/bin/python" - <<PY
import json, pathlib, sys
config_path = pathlib.Path.home() / ".chatlog" / "chatlog.json"
try:
    config = json.loads(config_path.read_text())
except Exception:
    sys.exit(1)
rows = config.get("history") or []
for row in rows:
    key = row.get("img_key") or ""
    if len(key) >= 16:
        out = pathlib.Path("$KEY_OUT")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({
            "aes_key_hex": key,
            "source": "chatlog",
            "wechat_pid": int("$pid"),
        }, indent=2), encoding="utf-8")
        out.chmod(0o600)
        sys.exit(0)
sys.exit(1)
PY
  if [[ $? -eq 0 ]]; then ok=1; break; fi
  sleep 3
done

if [[ "$ok" -ne 1 ]]; then
  echo "错误：未能提取图片密钥。请确认可调试微信已登录并至少收过一张图片。"
  echo "日志：/tmp/chatlog_key_last.log"
  exit 1
fi
chmod 600 "$KEY_OUT" 2>/dev/null || true

echo "[4/4] 完成。采集器会自动读取密钥并补抓 pending_capture 图片。"
echo "密钥文件：$KEY_OUT"
