#!/usr/bin/env bash
# Ad-hoc resign WeChat with get-task-allow (required for LLDB / key capture)
set -euo pipefail

APP="/Applications/WeChat.app"
ENT="$(mktemp -t wechat_ent).plist"

cleanup() { rm -f "$ENT"; }
trap cleanup EXIT

if [[ ! -d "$APP" ]]; then
  echo "未找到 $APP"
  exit 1
fi

echo "[*] 导出当前 entitlements…"
codesign -d --entitlements :- "$APP" 2>/dev/null > "$ENT"
/usr/libexec/PlistBuddy -c "Add :com.apple.security.get-task-allow bool true" "$ENT" 2>/dev/null \
  || /usr/libexec/PlistBuddy -c "Set :com.apple.security.get-task-allow true" "$ENT"

echo "[*] 退出微信…"
killall WeChat 2>/dev/null || true
killall WeChatAppEx 2>/dev/null || true
sleep 2

echo "[*] 重新签名 $APP （需要 sudo + 终端「完全磁盘访问」）…"
if [[ "$(id -u)" -ne 0 ]]; then
  sudo codesign --force --deep --sign - --entitlements "$ENT" "$APP"
else
  codesign --force --deep --sign - --entitlements "$ENT" "$APP"
fi

echo "[*] 校验…"
codesign -dv "$APP" 2>&1 | head -20
if codesign -d --entitlements :- "$APP" 2>/dev/null | grep -q 'get-task-allow'; then
  echo "[+] OK: get-task-allow present"
  echo
  echo "下一步："
  echo "  1. 打开微信并登录"
  echo "  2. cd ~/wechat-cli-adapter && ./init41.sh --recapture"
  echo "  3. 提示后：退出登录 → 重新登录"
else
  echo "[!] 失败：给终端开「完全磁盘访问」，确保微信已完全退出后重试"
  exit 1
fi
