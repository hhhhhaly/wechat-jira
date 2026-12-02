#!/usr/bin/env python3
"""WeChat 4.1+ key init adapter for wechat-cli.

Old wechat-cli memory scanners look for raw SQLCipher keys. WeChat 4.1+
only keeps a 32-byte passphrase in memory; real keys are derived with
PBKDF2-HMAC-SHA512 (256000 rounds) per database salt.

This tool:
  1) Captures passphrase via LLDB breakpoint on CCKeyDerivationPBKDF
     (requires re-login once), or reuses a cached passphrase
  2) Derives + HMAC-verifies keys for each .db under db_storage
  3) Writes ~/.wechat-cli/all_keys.json and config.json so wechat-cli works

Algorithm reference: TANGandXUE/wcdb-key-tool (MIT)
"""

from __future__ import annotations

import argparse
import hashlib
import hmac as hmac_mod
import json
import os
import platform
import pwd
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PAGE_SZ = 4096
KEY_SZ = 32
SALT_SZ = 16
DEFAULT_TIMEOUT = 180

HOME = Path(os.path.expanduser("~"))
# When run under sudo, prefer the invoking user's home.
if os.geteuid() == 0 and os.environ.get("SUDO_USER"):
    HOME = Path(pwd.getpwnam(os.environ["SUDO_USER"]).pw_dir)

WECHAT_CLI_DIR = HOME / ".wechat-cli"
PASSPHRASE_FILE = HOME / ".wcdb-key-tool" / "wechat-passphrase.json"
DEFAULT_DB_DIR = (
    HOME
    / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"
)


def log(msg: str = "") -> None:
    print(msg, flush=True)


def verify_enc_key(enc_key: bytes, page1: bytes) -> bool:
    """SQLCipher4 page-1 HMAC-SHA512 check."""
    if len(page1) < PAGE_SZ:
        return False
    salt = page1[:SALT_SZ]
    mac_salt = bytes(b ^ 0x3A for b in salt)
    mac_key = hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, 2, dklen=KEY_SZ)
    hmac_data = page1[SALT_SZ : PAGE_SZ - 80 + 16]  # [16:4032]
    stored = page1[PAGE_SZ - 64 : PAGE_SZ]
    hm = hmac_mod.new(mac_key, hmac_data, hashlib.sha512)
    hm.update(struct.pack("<I", 1))
    return hm.digest() == stored


def collect_db_files(db_dir: Path) -> tuple[list, dict[str, list[str]]]:
    db_files: list = []
    salt_to_dbs: dict[str, list[str]] = {}
    for root, _dirs, files in os.walk(db_dir):
        for name in files:
            if not name.endswith(".db") or name.endswith(("-wal", "-shm")):
                continue
            path = Path(root) / name
            size = path.stat().st_size
            if size < PAGE_SZ:
                continue
            page1 = path.read_bytes()[:PAGE_SZ]
            rel = str(path.relative_to(db_dir)).replace("\\", "/")
            salt = page1[:SALT_SZ].hex()
            db_files.append((rel, path, size, salt, page1))
            salt_to_dbs.setdefault(salt, []).append(rel)
    return db_files, salt_to_dbs


def list_accounts() -> list[Path]:
    if not DEFAULT_DB_DIR.exists():
        return []
    accounts = []
    for child in sorted(DEFAULT_DB_DIR.iterdir()):
        db = child / "db_storage"
        if db.is_dir():
            accounts.append(db)
    return accounts


def choose_db_dir(explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if not p.is_dir():
            raise SystemExit(f"db_dir 不存在: {p}")
        return p

    accounts = list_accounts()
    if not accounts:
        raise SystemExit("未找到微信 db_storage，请用 --db-dir 指定")

    if len(accounts) == 1:
        return accounts[0]

    log("检测到多个微信数据目录:")
    for i, p in enumerate(accounts, 1):
        log(f"  {i}. {p}")
    log("  0. 取消")
    while True:
        choice = input(f"请选择 [0-{len(accounts)}]: ").strip()
        if choice == "0":
            raise SystemExit(0)
        if choice.isdigit() and 1 <= int(choice) <= len(accounts):
            return accounts[int(choice) - 1]
        log("无效选择")


def load_passphrase() -> str | None:
    try:
        return json.loads(PASSPHRASE_FILE.read_text()).get("passphrase")
    except (FileNotFoundError, json.JSONDecodeError, KeyError):
        return None


def save_passphrase(passphrase: str) -> None:
    PASSPHRASE_FILE.parent.mkdir(parents=True, exist_ok=True)
    PASSPHRASE_FILE.write_text(json.dumps({"passphrase": passphrase}, indent=2))
    os.chmod(PASSPHRASE_FILE, 0o600)
    _chown_to_sudo_user(PASSPHRASE_FILE)
    _chown_to_sudo_user(PASSPHRASE_FILE.parent)
    log(f"[+] passphrase 已缓存: {PASSPHRASE_FILE}")


def _chown_to_sudo_user(path: Path) -> None:
    user = os.environ.get("SUDO_USER")
    if not user or os.geteuid() != 0:
        return
    try:
        pw = pwd.getpwnam(user)
        os.chown(path, pw.pw_uid, pw.pw_gid)
    except OSError:
        pass


def _parse_passphrase(out: str) -> str | None:
    by: list[str] = []
    for line in out.splitlines():
        m = re.match(r"\s*0x[0-9a-f]+:\s+((?:0x[0-9a-f]{2}\s*)+)$", line)
        if m:
            by += re.findall(r"0x([0-9a-f]{2})", m.group(1))
    return "".join(by[:32]) if len(by) >= 32 else None


WECHAT_APP = Path("/Applications/WeChat.app")
LLDB_LOG = Path("/tmp/wechat41_lldb.log")


def find_wechat_pid() -> int | None:
    r = subprocess.run(["pgrep", "-x", "WeChat"], capture_output=True, text=True)
    pids = [int(p) for p in r.stdout.split() if p.strip().isdigit()]
    return pids[0] if pids else None


def check_wechat_debugable() -> list[str]:
    """Return human-readable blockers if WeChat cannot be LLDB-attached."""
    issues: list[str] = []
    if not WECHAT_APP.exists():
        return [f"未找到 {WECHAT_APP}"]

    dv = subprocess.run(
        ["codesign", "-dv", "--verbose=2", str(WECHAT_APP)],
        capture_output=True,
        text=True,
    )
    info = (dv.stderr or "") + (dv.stdout or "")
    entitlements = subprocess.run(
        ["codesign", "-d", "--entitlements", ":-", str(WECHAT_APP)],
        capture_output=True,
        text=True,
    )
    ent = (entitlements.stdout or "") + (entitlements.stderr or "")

    if "flags=0x10000(runtime)" in info or "flags=0x10000" in info:
        issues.append("微信仍带 Hardened Runtime（官方签名），调试器通常挂不上")
    if "Signature=adhoc" not in info and "flags=0x2(adhoc)" not in info:
        # Official Apple signing likely restored (App Store update / reinstall)
        if "Authority=Apple" in info or "TeamIdentifier=5A4RE8SF68" in info:
            issues.append("微信已恢复为官方签名（常见于自动更新），需要重新 ad-hoc 签名")
    if "get-task-allow" not in ent:
        issues.append("缺少 com.apple.security.get-task-allow，无法稳定 attach")
    return issues


def ensure_debugable_or_exit() -> None:
    issues = check_wechat_debugable()
    if not issues:
        log("[+] 微信签名检查通过（adhoc + get-task-allow）")
        return
    root = Path(__file__).resolve().parent
    log("[!] 微信当前不可调试，原因：")
    for i in issues:
        log(f"    - {i}")
    log()
    log("请先重签名（终端需「完全磁盘访问」），然后重新打开微信并登录：")
    log(f"    {root / 'resign-wechat.sh'}")
    log("再运行：")
    log(f"    {root / 'init41.sh'} --recapture")
    raise SystemExit(2)


def cleanup_lldb() -> None:
    for pat in (
        ["pkill", "-9", "-x", "lldb"],
        ["pkill", "-9", "-f", "LLDB.framework.*debugserver"],
    ):
        subprocess.run(pat, capture_output=True, timeout=5)


def capture_passphrase_lldb(timeout: int = DEFAULT_TIMEOUT) -> str:
    if not shutil.which("lldb"):
        raise RuntimeError("未找到 lldb，请先: xcode-select --install")

    ensure_debugable_or_exit()

    pid = find_wechat_pid()
    if not pid:
        raise RuntimeError("未找到 WeChat 进程，请先打开并保持微信在运行")

    is_arm = platform.machine() in ("arm64", "aarch64")
    pw_reg, len_reg = ("x1", "x2") if is_arm else ("rsi", "rdx")

    # Hit on passwordLen==32 (primary). Also log nearby hits for diagnosis.
    script = f"""\
settings set target.preload-symbols false
settings set plugin.process.gdb-remote.packet-timeout 30
process attach -p {pid}
breakpoint set -n CCKeyDerivationPBKDF -c '${len_reg} == 32'
breakpoint set -n CCKeyDerivationPBKDF -c '${len_reg} == 64'
breakpoint command add 1
memory read --size 1 --count 32 --format x ${pw_reg}
detach
quit
DONE
breakpoint command add 2
expr -- (void)printf("[hit64] len=%llu\\n", (unsigned long long)${len_reg})
continue
DONE
breakpoint list
process continue
"""
    fd, sp = tempfile.mkstemp(suffix=".lldb", prefix="wxcap_")
    with os.fdopen(fd, "w") as f:
        f.write(script)

    log()
    log("=" * 60)
    log(" 需要捕获 passphrase（微信 4.1+）")
    log("=" * 60)
    log("请在微信里：退出登录 → 重新登录（不要只是关闭窗口）")
    log(f"等待最多 {timeout} 秒… WeChat PID={pid}")
    log(f"LLDB 日志: {LLDB_LOG}")
    log()

    proc = subprocess.Popen(
        ["bash", "-c", f"( cat {sp}; sleep {timeout} ) | TERM=dumb lldb"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    buf = ""
    attach_ok = False
    deadline = time.time() + timeout
    try:
        while time.time() < deadline:
            r, _, _ = select.select([proc.stdout], [], [], 3.0)
            if not r:
                continue
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    break
                continue
            buf += line
            low = line.lower()
            if "successfully attached" in low or "process " in low and "stopped" in low:
                attach_ok = True
            if "error:" in low and ("attach" in low or "not permitted" in low or "unable to attach" in low):
                log(f"[!] LLDB: {line.rstrip()}")
            if _parse_passphrase(buf):
                break
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            os.unlink(sp)
        except OSError:
            pass
        cleanup_lldb()
        try:
            LLDB_LOG.write_text(buf)
        except OSError:
            pass

    ph = _parse_passphrase(buf)
    if ph:
        return ph

    hints = []
    if not attach_ok and (
        "error" in buf.lower() and "attach" in buf.lower()
        or "not permitted" in buf.lower()
        or "cannot attach" in buf.lower()
    ):
        hints.append("LLDB attach 失败（签名/权限问题）→ 先跑 resign-wechat.sh，再打开微信")
    elif not attach_ok:
        hints.append("未确认 attach 成功，请查看 /tmp/wechat41_lldb.log")
    else:
        hints.append("已 attach 但未命中 CCKeyDerivationPBKDF(len=32)：请确认期间完成了退出登录并重新登录")
        hints.append("若已重登仍失败，把 /tmp/wechat41_lldb.log 发出来继续排查")

    raise RuntimeError("未捕获到 passphrase。\n  - " + "\n  - ".join(hints))


def derive_keys(passphrase: bytes, db_files: list, salt_to_dbs: dict[str, list[str]]) -> dict[str, str]:
    key_map: dict[str, str] = {}
    total = len(salt_to_dbs)
    for i, salt_hex in enumerate(salt_to_dbs):
        salt = bytes.fromhex(salt_hex)
        enc_key = hashlib.pbkdf2_hmac("sha512", passphrase, salt, 256000, dklen=KEY_SZ)
        for _rel, _path, _sz, s, page1 in db_files:
            if s == salt_hex and verify_enc_key(enc_key, page1):
                key_map[salt_hex] = enc_key.hex()
                break
        if (i + 1) % 5 == 0 or i == total - 1:
            log(f"  PBKDF2: {i + 1}/{total}（已验证 {len(key_map)}）")
    return key_map


def build_all_keys(db_files: list, key_map: dict[str, str], db_dir: Path) -> dict:
    """Format compatible with wcdb-key-tool / modern wechat decryptors."""
    result: dict = {}
    for rel, _path, sz, salt_hex, _page1 in db_files:
        if salt_hex not in key_map:
            continue
        enc = key_map[salt_hex]
        result[rel] = {
            "enc_key": enc,
            "key": enc,  # some readers use "key"
            "salt": salt_hex,
            "size_mb": round(sz / 1024 / 1024, 1),
        }
    result["_db_dir"] = str(db_dir)
    return result


def install_for_wechat_cli(all_keys: dict, db_dir: Path) -> None:
    WECHAT_CLI_DIR.mkdir(parents=True, exist_ok=True)
    keys_path = WECHAT_CLI_DIR / "all_keys.json"
    cfg_path = WECHAT_CLI_DIR / "config.json"

    # Drop metadata-only keys for readers that iterate entries as DBs
    keys_path.write_text(json.dumps(all_keys, indent=2, ensure_ascii=False) + "\n")
    cfg_path.write_text(json.dumps({"db_dir": str(db_dir)}, indent=2) + "\n")
    os.chmod(keys_path, 0o600)
    os.chmod(cfg_path, 0o644)
    for p in (WECHAT_CLI_DIR, keys_path, cfg_path):
        _chown_to_sudo_user(p)

    n = sum(1 for k in all_keys if not k.startswith("_"))
    log()
    log(f"[+] 已写入 {n} 个密钥 → {keys_path}")
    log(f"[+] 配置 → {cfg_path}")
    log()
    log("现在可以（无需 sudo）:")
    log('  wechat-cli sessions')
    log('  wechat-cli history "联系人"')


def main() -> None:
    parser = argparse.ArgumentParser(description="微信 4.1+ → wechat-cli 密钥适配初始化")
    parser.add_argument("--db-dir", help="db_storage 目录（默认交互选择）")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    parser.add_argument(
        "--recapture",
        action="store_true",
        help="忽略已缓存 passphrase，强制重新 LLDB 捕获",
    )
    args = parser.parse_args()

    if os.geteuid() != 0:
        log("[!] 建议用 sudo 运行（LLDB attach / task_for_pid 需要）")
        log(f"    sudo {sys.executable} {Path(__file__).resolve()} ...")

    db_dir = choose_db_dir(args.db_dir)
    log(f"[*] db_dir: {db_dir}")

    db_files, salt_to_dbs = collect_db_files(db_dir)
    if not db_files:
        raise SystemExit(f"未找到加密数据库: {db_dir}")
    log(f"[*] 找到 {len(db_files)} 个 .db，{len(salt_to_dbs)} 个不同 salt")

    passphrase_hex = None if args.recapture else load_passphrase()
    key_map: dict[str, str] = {}

    if passphrase_hex:
        log("[*] 使用已缓存 passphrase 派生…")
        key_map = derive_keys(bytes.fromhex(passphrase_hex), db_files, salt_to_dbs)
        if not key_map:
            log("[!] 缓存 passphrase 无效，将重新捕获")
            passphrase_hex = None

    if not key_map:
        passphrase_hex = capture_passphrase_lldb(timeout=args.timeout)
        log(f"[+] 捕获成功: {passphrase_hex[:8]}…")
        save_passphrase(passphrase_hex)
        log("[*] PBKDF2 派生中（可能需要几十秒）…")
        key_map = derive_keys(bytes.fromhex(passphrase_hex), db_files, salt_to_dbs)

    if not key_map:
        raise SystemExit("派生后 0 个密钥通过 HMAC 校验，请确认选对了账号目录")

    all_keys = build_all_keys(db_files, key_map, db_dir)
    # also keep a copy in project cwd for debugging
    out_local = Path.cwd() / "all_keys.json"
    out_local.write_text(json.dumps(all_keys, indent=2, ensure_ascii=False) + "\n")
    if os.geteuid() == 0:
        _chown_to_sudo_user(out_local)

    install_for_wechat_cli(all_keys, db_dir)
    log(f"[+] 本地副本: {out_local}")
    log(f"[+] 完成: {len(key_map)}/{len(salt_to_dbs)} salts 匹配")


if __name__ == "__main__":
    main()
