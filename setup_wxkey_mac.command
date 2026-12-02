#!/bin/zsh
set -euo pipefail
cd "$(dirname "$0")"

ROOT="$(pwd)"
ADAPTER="$ROOT/tools/wechat-cli-adapter"
WXKEY="$ROOT/tools/wxkey-hook"
RAW_KEYS="$ROOT/storage/wxkey/all_keys.raw.json"
KEYS="$ROOT/storage/wxkey/keys.json"
OUT="$ROOT/storage/wxkey/decrypted"
export TERM="${TERM:-xterm-256color}"

if [[ "$(uname -m)" != "arm64" ]]; then
  echo "该流程只支持 Apple Silicon macOS。"
  exit 1
fi

if csrutil status 2>&1 | grep -qi 'enabled'; then
  echo "SIP 仍开启。此流程需要你先手动临时关闭 SIP。"
  exit 1
fi

if [[ ! -x "$ROOT/.venv/bin/python" ]]; then
  echo "缺少项目虚拟环境：$ROOT/.venv/bin/python"
  exit 1
fi

echo "=== macOS WeChat 4.1.x 密钥适配流程 ==="
echo "1) 会对 /Applications/WeChat.app 本体做 ad-hoc 重签名；"
echo "2) 会要求 sudo 密码；"
echo "3) 会在微信里退出登录并重新登录；"
echo "4) 密钥只保存在本机。"
echo
read "reply?确认继续？输入 yes 后回车："
if [[ "$reply" != "yes" ]]; then
  exit 1
fi

echo "\n[1/6] 重签名微信本体（需要 sudo）..."
bash "$ADAPTER/resign-wechat.sh"

echo "\n[2/6] 启动微信..."
open /Applications/WeChat.app || true
echo "请在微信中登录成功后，回到这个终端按回车。"
read "?登录完成后按回车："

echo "\n[3/6] 捕获 4.1.x passphrase（需要 sudo）..."
echo "脚本提示后，请在微信里退出登录并重新登录。"
sudo "$ROOT/.venv/bin/python" "$ADAPTER/wechat41_init.py" --recapture

if [[ ! -f "$ROOT/all_keys.json" ]]; then
  echo "未找到 $ROOT/all_keys.json，密钥提取失败。"
  exit 1
fi

echo "\n[4/6] 整理密钥..."
mkdir -p "$ROOT/storage/wxkey" "$OUT"
cp "$ROOT/all_keys.json" "$RAW_KEYS"
"$ROOT/.venv/bin/python" - <<'PY'
import json
from pathlib import Path
root = Path.cwd()
raw = json.loads((root / "all_keys.json").read_text())
keys = {k: v for k, v in raw.items() if not k.startswith("_") and isinstance(v, dict) and v.get("enc_key")}
out = root / "storage/wxkey/keys.json"
out.write_text(json.dumps(keys, indent=2, ensure_ascii=False) + "\n")
print(f"已写入 {len(keys)} 个数据库密钥: {out}")
if not keys:
    raise SystemExit(1)
PY

echo "\n[5/6] 解密数据库..."
"$ROOT/.venv/bin/python" "$WXKEY/wxkey.py" decrypt \
  --keys-file "$KEYS" \
  --out-dir "$OUT"

echo "\n[6/6] 完成。"
echo "启动采集器："
echo "  cd \"$ROOT\""
echo "  ./start_mac.sh"
