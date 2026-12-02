#!/bin/zsh
set -euo pipefail
cd "$(dirname "$0")"
export TERM="${TERM:-xterm-256color}"

BASE="$HOME/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"
DB=$(find "$BASE" -path '*/db_storage/message/message_0.db' -print 2>/dev/null | head -1)
if [[ -z "$DB" ]]; then
  DB="$BASE/wxid_bjx0h5f6dz1w12_4947/db_storage/message/message_0.db"
fi

if ! head -c 1 "$DB" >/dev/null 2>&1; then
  echo "Chatlog 还不能读取微信数据库。"
  echo "请在 系统设置 → 隐私与安全性 → 完全磁盘访问权限 中开启 Terminal，然后完全退出并重开 Terminal。"
  open 'x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles' || true
  exit 1
fi

if csrutil status 2>&1 | grep -qi 'enabled'; then
  echo "微信数据库可以读取了，但 SIP 仍是开启状态。"
  echo "Chatlog 自动获取密钥通常需要关闭 SIP；我不会替你修改 SIP。"
  echo "如果你已有 Data Key，请改用 CHATLOG_DATA_KEY / CHATLOG_DATA_DIR 手动启动。"
  exit 1
fi

exec tools/chatlog
