#!/bin/zsh
set -euo pipefail
cd "$(dirname "$0")"
export TERM="${TERM:-xterm-256color}"

BASE="$HOME/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"
DB=$(find "$BASE" -path '*/db_storage/message/message_0.db' -print 2>/dev/null | head -1)
if [[ -z "$DB" ]]; then
  DB="$BASE/wxid_bjx0h5f6dz1w12_4947/db_storage/message/message_0.db"
fi

echo "检查微信数据库可读性..."
echo "$DB"
if [[ ! -e "$DB" ]]; then
  echo "结果：数据库不存在或目录不可见。"
elif ! head -c 1 "$DB" >/dev/null 2>&1; then
  echo "结果：不可读。需要给 Terminal 开启完全磁盘访问权限，然后完全退出并重开 Terminal。"
  open 'x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles' || true
  exit 1
else
  echo "结果：数据库可读。"
fi

echo "\n检查 SIP..."
CSR=$(csrutil status 2>&1 || true)
echo "$CSR"
if echo "$CSR" | grep -qi 'enabled'; then
  echo "结果：SIP 已开启。Chatlog 自动获取微信密钥通常无法继续。"
  echo "我不会替你关闭 SIP。除非你已有 DATA KEY，否则无法继续自动同步。"
fi

echo "\n检查 Chatlog / 采集器..."
[[ -x tools/chatlog ]] && echo "Chatlog: OK" || echo "Chatlog: 缺少 tools/chatlog"
curl -fsS --noproxy '*' http://127.0.0.1:8000/health >/dev/null 2>&1 && echo "采集器: OK" || echo "采集器: 未运行"
curl -fsS --noproxy '*' http://127.0.0.1:5030/health >/dev/null 2>&1 && echo "Chatlog HTTP: OK" || echo "Chatlog HTTP: 未运行"
