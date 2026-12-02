# wechat-cli-adapter 使用文档

在 macOS 微信 **4.1+** 上，让 [`@canghe_ai/wechat-cli`](https://www.npmjs.com/package/@canghe_ai/wechat-cli) 能正常读取本地聊天记录。

适用场景：`wechat-cli init` 显示「提取到 0 个密钥」/ `0 unique keys`，随后 `history` / `sessions` 找不到联系人或解不开库。

---

## 1. 问题原因（为何官方 init 会失败）

| 微信版本 | 密钥形态 | `wechat-cli init` 行为 |
|---------|---------|----------------------|
| 约 4.0.x | 进程内存里有 raw SQLCipher key | 内存扫描通常可用 |
| **4.1+** | 内存里只有 **passphrase**，需 **PBKDF2-HMAC-SHA512（256000 次）** 按每个库 salt 派生 | 旧扫描器扫不到 / 扫到也匹配不上 → **0 keys** |

另外还有两道 macOS 门槛：

1. **Hardened Runtime**：未重签名时 `task_for_pid` / LLDB attach 会被拒  
2. **App Store / 自动更新**：会把 ad-hoc 签名还原成官方签名，需重新签名

本仓库做的事：用 LLDB 在登录瞬间抓住 passphrase → 派生并 HMAC 校验 → 写入 `~/.wechat-cli/`，供现有 `wechat-cli` 使用。

密钥算法参考：[TANGandXUE/wcdb-key-tool](https://github.com/TANGandXUE/wcdb-key-tool)（MIT）。

---

## 2. 环境要求

- macOS（已在 Apple Silicon + 微信 4.1.x 验证）
- 本机已安装微信：`/Applications/WeChat.app`
- Python 3（推荐 Homebrew：`/opt/homebrew/bin/python3`）
- LLDB：`xcode-select --install`
- 已安装 `wechat-cli`（npm 全局或本地均可）
- 终端拥有 **完全磁盘访问权限**（系统设置 → 隐私与安全性）
- 能使用 `sudo`

> 仅用于提取**自己设备、自己账号**的本地数据库密钥，请勿用于未授权访问他人数据。

---

## 3. 安装 wechat-cli（若尚未安装）

```bash
# 建议使用本机原生 arm64 Node，避免 Rosetta x64 Node
npm install -g @canghe_ai/wechat-cli
```

确认命令可用：

```bash
which wechat-cli
wechat-cli --version
```

若出现 `sudo: wechat-cli: command not found`：`sudo` 的 PATH 不含你的 npm 全局目录。本适配流程**提密钥用本仓库脚本**，日常查询一般**不需要 sudo**：

```bash
wechat-cli sessions
```

---

## 4. 获取本适配器

若已有本仓库目录（例如 `~/wechat-cli-adapter`）：

```bash
cd ~/wechat-cli-adapter
chmod +x resign-wechat.sh init41.sh wechat41_init.py
```

目录说明：

| 文件 | 作用 |
|------|------|
| `resign-wechat.sh` | 给微信 ad-hoc 重签名并加上 `get-task-allow` |
| `init41.sh` | 一键提取密钥并写入 `~/.wechat-cli/` |
| `wechat41_init.py` | 实际提取 / 派生 / 校验逻辑 |
| `all_keys.json` | 本地调试副本（含密钥，勿分享、勿提交 Git） |

---

## 5. 完整操作流程（推荐按顺序）

### 步骤 A：重签名微信（首次，或微信更新之后）

1. **完全退出微信**（菜单退出，确认活动监视器里无 WeChat 进程）
2. 终端执行：

```bash
cd ~/wechat-cli-adapter
./resign-wechat.sh
```

3. 看到 `[+] OK: get-task-allow present` 即成功  
4. **重新打开微信并登录**

校验命令（可选）：

```bash
codesign -dv /Applications/WeChat.app 2>&1 | head -15
# 期望看到：Signature=adhoc   flags=...adhoc

codesign -d --entitlements :- /Applications/WeChat.app 2>/dev/null | grep get-task-allow
# 期望有输出
```

若 `codesign` 报 `Operation not permitted`：给当前终端 App 打开「完全磁盘访问权限」后重试。

### 步骤 B：提取密钥（4.1+）

```bash
cd ~/wechat-cli-adapter
./init41.sh --recapture
```

若本机有多个微信账号数据目录，脚本会提示选择；也可手动指定：

```bash
sudo /opt/homebrew/bin/python3 ./wechat41_init.py \
  --db-dir "$HOME/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/<你的账号目录>/db_storage" \
  --recapture
```

账号目录一般在：

```text
~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/
```

### 步骤 C：在提示出现后「退出登录 → 重新登录」

脚本出现类似输出时：

```text
需要捕获 passphrase（微信 4.1+）
请在微信里：退出登录 → 重新登录
等待最多 180 秒…
```

请立刻在微信中：

1. 设置 → **退出登录**（不是关窗口）  
2. 再扫码 / 密码 **重新登录**

这样才能触发数据库密钥派生，LLDB 断点才有机会命中。

### 步骤 D：确认成功

成功时应类似：

```text
[+] 捕获成功: ********…
[*] PBKDF2 派生中…
  PBKDF2: 17/17（已验证 17）
[+] 已写入 17 个密钥 → ~/.wechat-cli/all_keys.json
[+] 完成: 17/17 salts 匹配
```

然后（**无需 sudo**）：

```bash
wechat-cli sessions
wechat-cli history "联系人昵称"
wechat-cli search "关键词"
```

写入位置：

- `~/.wechat-cli/all_keys.json` — 各库密钥  
- `~/.wechat-cli/config.json` — `db_dir` 配置  
- `~/.wcdb-key-tool/wechat-passphrase.json` — passphrase 缓存（权限 600）

---

## 6. 成功标准

| 检查项 | 正常表现 |
|--------|----------|
| 重签名 | `Signature=adhoc` 且含 `get-task-allow` |
| 提取 | `已验证 N` 且 `N` 与库数量接近（理想 N/N） |
| 查询 | `wechat-cli sessions` 有列表；`history "昵称"` 能出消息 |

`init` / 提取结束若是 **`已验证 0`**，视为失败，不要继续用空的 `all_keys.json`。

---

## 7. 常见问题排查

### 7.1 `sudo wechat-cli: command not found`

`sudo` 安全 PATH 找不到 npm 全局命令。日常查询不要套 sudo；提密钥请用本仓库的 `./init41.sh`。

### 7.2 `task_for_pid failed` / 自动签名失败 / `Operation not permitted`

官方 Hardened Runtime 未去掉，或终端无完全磁盘访问。按 **步骤 A** 重签名。

### 7.3 `wechat-cli init` → `0 unique keys`（旧工具）

这是 4.1+ 的预期现象，请改用本仓库 `./init41.sh`，不要反复跑旧 `init`。

### 7.4 捕获超时：`未捕获到 passphrase`

- 确认等待期间真的做了 **退出登录 → 重新登录**  
- 确认微信进程在跑，且签名仍是 adhoc  
- 查看日志：`/tmp/wechat41_lldb.log`  
- 可加大超时：`sudo python3 ./wechat41_init.py --recapture --timeout 300`

### 7.5 捕获成功但 `已验证 0`

常见原因：

1. **抓到了错误的 `CCKeyDerivationPBKDF` 调用**（登录过程中会有多次派生）  
   → 再跑一次 `./init41.sh --recapture`，在提示后重新完整登录  
2. **选错了账号 `db_storage` 目录**  
   → 换目录再提  
3. 微信刚更新后签名被还原  
   → 先 `./resign-wechat.sh`

经验：同一轮登录里可能先命中无关 32 字节数据；**HMAC 校验为 0 就丢弃，强制 `--recapture` 直到 N/N**。

### 7.6 以前能用，突然又不行

微信 **自动更新** 常会还原官方签名。再执行：

```bash
./resign-wechat.sh
# 打开微信登录
./init41.sh --recapture   # 若 passphrase 仍有效且校验通过，可不加；不行再 recapture
```

### 7.7 重签名后微信打不开

- Finder 中右键微信 → 打开  
- 仍不行：从 App Store / 官网重装微信，再执行本流程重签名  
- ad-hoc 后 **TeamIdentifier 会变成 not set**，属预期；可能影响部分沙盒能力，一般仍可登录聊天

### 7.8 Node 是 x86_64、机器是 arm64

不直接导致「0 keys」，但建议改用 arm64 Node，避免平台包选错。可用 `node -p process.arch` 查看，期望 `arm64`。

---

## 8. 日常使用示例

```bash
wechat-cli sessions --limit 20
wechat-cli history "张三" --limit 50
wechat-cli history "某个群" --start-time "2026-07-01"
wechat-cli search "关键词" --chat "某个群"
wechat-cli contacts --query "李"
wechat-cli export "张三" --format markdown
```

---

## 9. 安全与隐私

- `all_keys.json` / `wechat-passphrase.json` **等同于数据库钥匙**，勿发到聊天、勿上传、勿提交 Git  
- 本工具只在本机用调试器短时 attach，读取密钥派生参数；不修改微信网络协议  
- 使用范围请限制为本人账号本地数据

建议在仓库中忽略密钥文件（若使用 Git）：

```gitignore
all_keys.json
**/wechat-passphrase.json
```

---

## 10. 流程速查

```text
安装 wechat-cli
    ↓
./resign-wechat.sh          # 退出微信后执行
    ↓
打开微信并登录
    ↓
./init41.sh --recapture     # 提示后：退出登录 → 再登录
    ↓
看到「已验证 N/N」
    ↓
wechat-cli sessions / history ...
```

微信一更新，从 `resign-wechat.sh` 重新走一遍即可。

---

## 11. 相关链接

- wechat-cli（npm，已 deprecated，但仍可用于查询）：https://www.npmjs.com/package/@canghe_ai/wechat-cli  
- 4.1+ 密钥思路参考：https://github.com/TANGandXUE/wcdb-key-tool  
- 同类问题讨论示例：https://github.com/jackwener/wx-cli/issues/73  
