# 微信客户需求采集器（第一版）

这是一个本地微信客户需求采集器：连接本机已经登录的微信 4.x，读取并监听用户选定的微信群，将文字消息永久写入 SQLite，按手动标记的客户成员触发需求识别，并同步到本机的 JIRA-main 服务。

> 当前个人微信接入使用 `wechatauto-replica` 读取本机微信 4.x 数据。它不是微信官方 API，只建议在自己的电脑和账号上使用；当前应用仅启用只读的群与文字消息能力，不自动发送微信消息。

## 快速开始（PowerShell）

```powershell
cd .\outputs\wechat_requirement_collector
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python -m uvicorn app.main:app --reload
```

打开 `http://127.0.0.1:8000/` 进入群选择与监听页面，`http://127.0.0.1:8000/docs` 查看 API。

本版本桥接层只处理文字消息。图片、语音、文件、链接/卡片、OCR 和附件下载均已关闭。
数据库中若存在旧版本留下的附件记录，仅作为兼容历史数据保留，不会进入文字识别、不会自动排队，也不会在首页文字视图中展示。

如果升级前已经采集过历史数据，可调用 `POST /api/requirements/rebuild` 按当前文字规则重建需求；该操作不会删除原始消息。

## 微信实时监听

1. 在电脑微信完成扫码并保持登录；
2. 打开首页，点击“同步微信群”；
3. 勾选需要监听的群；
4. 点击“设置客户”，把群成员标为客户或内部人员；
5. 点击“开始监听（含历史补抓）”。系统会先补抓最近 30 天内、且发送者已标记为“客户”的文本消息，再从最新位置继续实时监听；员工和未分类成员会在连接器入口被直接忽略，重复启动不会重复写入。

也可以单独点击“补抓近30天历史”。历史补抓的时间范围和条数也可通过 `POST /api/wechat/backfill` 调整。项目重启后，如果之前已经选过监听群，会自动执行一次历史补抓并恢复实时监听。

## 配置

`.env` 只放在本机，禁止提交真实密钥。程序支持公司中转站的 Responses 风格接口：

```env
LLM_BASE_URL=https://api.aicodemirror.ai/api/codex/backend-api/codex
LLM_API_KEY=
LLM_API_STYLE=responses
LLM_MODEL=
```

只要配置了 `LLM_BASE_URL`，程序就会调用中转站；`LLM_API_KEY` 为空时不会发送 Authorization 请求头，适用于由地址或本机环境完成鉴权的中转站。`LLM_MODEL` 为空时由中转站选择默认模型。中转站调用失败后，程序会暂时回退到本地规则，避免每条消息都等待超时。

### Jira 状态自动识别

支持的状态枚举如下：

| 中文显示 | Jira 状态 |
| --- | --- |
| 新增 | New |
| 待处理 | Waiting for support |
| 处理中 | In progress |
| 已完成 | Resolved |
| 已取消 | Cancelled |
| 待用户审批上传 | Awaiting user approval for transporting |
| 待再现问题 | Waiting for issue recur |
| 待客户回复 | Waiting for customer response |
| 待传P | Waiting for transporting to P |
| 待用户测试 | Waiting for customer test |
| 已经传P | Already transported to P |

消息入库后先做状态线索门控，再用 LLM 结合工单标题与近期上下文判断是否为真实状态转移；模型不可用时只接受显式状态表达。识别结果会写入 `requirement_status_updates` 队列，后台线程按消息 ID 幂等更新 Jira，并把 Jira 状态、证据和判断理由回写到 Obsidian front-matter。低于 `TICKET_STATUS_CONFIDENCE_THRESHOLD` 的判断不会更新 Jira。

查询状态枚举：`GET /api/ticket-statuses`；查询识别队列：`GET /api/ticket-status-updates`；手动重试队列：`POST /api/ticket-status-updates/process`。

### Obsidian 中转与 JIRA 同步

开启后，采集结果不会直接建 Jira，而是先生成 Obsidian Markdown 工单稿：

1. 采集器在 `OBSIDIAN_TICKET_DIR` 下生成 `REQ-<需求ID>.md`；
2. 笔记标题格式固定为 `问题描述/工厂/部门/用户`，问题描述默认截取 50 字以内；“用户”优先使用群成员表中的显示名，避免把 OpenIM ID 写入标题；
3. 可在 Obsidian 中直接修改标题四段；确认后把 front-matter 的 `jira_status` 改为 `ready`；
4. 后台轮询会导入标题修改、创建/更新 Jira，并把笔记状态改写为 `synced`、回填 JIRA 号码。

信息完整且非待确认的笔记会直接生成为 `ready`；`pending_review` 或存在待补信息的笔记会保持 `draft`，避免误建单。Jira 建单仍通过本机 `JIRA-main` 完成，凭证不进入采集器。

```env
OBSIDIAN_ENABLED=true
OBSIDIAN_VAULT_DIR=/Users/milu/Downloads/obisidian-ticket/orbis-wechat
OBSIDIAN_TICKET_DIR=Tickets
OBSIDIAN_POLL_SECONDS=5
OBSIDIAN_AUTO_SYNC=true
OBSIDIAN_TITLE_PROBLEM_MAX_CHARS=50
```

### JIRA 同步

采集器不保存 Jira 的账号或 API Token，而是调用 `JIRA-main` 的本地后端。先启动 JIRA-main 后端到 `8311`，并在 `JIRA-main/.env` 中配置 `JIRA_URL`、`JIRA_EMAIL` 和 `JIRA_API_TOKEN`。该后端需要提供 `POST /api/issues` 与 `PUT /api/issues/{issue_key}`；后者用于在 Jira 建单后回填真实 JIRA 号码。采集器的 `.env` 使用：

```env
JIRA_BRIDGE_URL=http://127.0.0.1:8311
JIRA_PROJECT_KEY=OAS
JIRA_ISSUE_TYPE=New Feature
```

首页的“同步未建 JIRA 的需求”会为新增或已变更的需求建单。每个需求在本地只有一条 `requirement_jira_links` 映射；重试会先按 `WECHAT-REQ-<需求ID>` 标识查找已有工单，避免重复建单。Jira 描述保存以下字段：`JIRA号码`、`问题描述`、`工厂`、`部门`、`用户`、`需求提出日期`。

### 向量语义查重

需求识别后、建单前，系统会先判断这条需求是否已经提出过：

1. 先计算**向量相似度**（OpenAI 兼容 `/v1/embeddings` 接口），能识别换一种说法的重复需求，例如“无法导出”和“导出功能用不了”；
2. 同时保留原有的强规则：相同业务编号（单号/SN/料号）、描述包含关系、同一客户等；
3. 综合分数 ≥ `EMBEDDING_MERGE_THRESHOLD`（默认 0.82）且原需求未关闭时，自动**归并到已有需求**（来源消息合并；描述只保留更完整的一条，不再拼接长文本，被并入表述记入 `merge_reason` 审计）；
4. `EMBEDDING_REVIEW_THRESHOLD`（默认 0.68）～ 0.82 之间进入 `pending_review`，标注“待确认是否与需求 #X 相关”，由人工决定；
5. 已解决需求的同类问题再次出现时，会新建单并自动关联原 Ticket；
6. **防误并规则**：同一客户不再给向量相似度加分；≥2 个共同领域词只能进入待确认、不能自动合并；持久去重前先做业务实体否决（不同单号/料号/JOB/库位不合并）；候选默认只在 `SEMANTIC_DEDUP_WINDOW_HOURS`（默认 72 小时）窗口内比较，相同业务编号的复发不受窗口限制。

向量按需求文本缓存在 `requirement_embeddings` 表；描述或模型变化后自动重新计算。未配置 `EMBEDDING_MODEL` 或向量服务不可用时，自动退回关键词查重，采集链路不会被阻塞。

```env
EMBEDDING_BASE_URL=
EMBEDDING_API_KEY=
EMBEDDING_MODEL=text-embedding-3-small
EMBEDDING_MERGE_THRESHOLD=0.82
EMBEDDING_REVIEW_THRESHOLD=0.68
SEMANTIC_DEDUP_WINDOW_HOURS=72
```

## 核心流程

1. `POST /api/groups` 创建群并设置 `enabled=true`；
2. `POST /api/groups/{group_id}/members` 添加成员，`role=customer` 或 `internal`；
3. `POST /api/messages` 接收文字消息。所有消息永久落库，只有 customer 消息进入需求识别；
4. 同群消息在最多 10 天、100 条的边界内形成上下文，内部回复也会保留并参与上下文；
5. 识别结果写入 `requirements`，同一客户的不同主题会拆分，多客户会分别生成记录。

## 接入探测

用下面请求模拟一条微信适配器消息：

```json
{
  "source_message_id": "demo-001",
  "group_id": "group-demo",
  "group_name": "测试客户群",
  "sender_id": "customer-001",
  "sender_name": "客户A",
  "content": "导出功能现在只能一条条操作，希望可以批量导出。",
  "message_time": "2026-09-02T14:30:00+08:00"
}
```

这不代表已经连接微信客户端；它用于先验证数据库、上下文和需求识别链路。
# 微信客户需求采集器

## 启动服务

在 VS Code 的第一个 PowerShell 终端运行：

```powershell
cd C:\Users\张鲁玉\Desktop\ORBIS\wechat_requirement_collector
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

如果提示端口已占用，不要再启动第二个服务；先访问 <http://127.0.0.1:8000/health> 确认已有服务。

## 启动桌面桥接

桥接程序必须在“个人微信已经登录”的同一个 Windows 桌面会话中运行。它只读取本机微信数据库中的文字消息，不发送消息、不修改聊天内容，也不处理附件。

先在 `.env` 设置仅本机使用的随机令牌：

```text
DESKTOP_BRIDGE_TOKEN=请替换为随机长字符串
```

然后在 VS Code 的第二个 PowerShell 终端运行：

```powershell
cd C:\Users\张鲁玉\Desktop\ORBIS\wechat_requirement_collector
.\.venv\Scripts\python.exe -m desktop_bridge
```

桥接启动后会调用当前启用的文字监听群；监听群由网页中勾选的群动态决定，不写死任何群名。

## MCP 建单前查重服务

`app/mcp_server.py` 把需求库的「向量相似度查重」能力通过 MCP 协议暴露出去。
任何支持 MCP 的 AI 客户端（Claude Desktop、Cursor、Codex 等）接入后，
**在建新单之前可以先查重，命中同一问题就复用已有需求/Jira 单，避免重复建单**。

### 启动方式

```bash
.venv/bin/python -m app.mcp_server
```

与 FastAPI 主服务共用同一个 SQLite 库（已开启 WAL 模式，支持并发读写），
Embedding 复用 `.env` 中的现有配置（本地 BGE 模型或 OpenAI 兼容接口）。

### 提供的工具

| 工具 | 用途 |
|---|---|
| `check_before_create` | **建单前必调**：返回 `should_create` 决策、最相似的历史需求 ID 和 Jira 编号 |
| `create_requirement` | **写入工具（硬约束）**：服务端在同一事务内强制查重，命中疑似重复即拒绝写入并返回原单；查重通过才真正建单。绕过查重直接写入是不可能的 |
| `find_similar_requirements` | 向量 + 关键词混合相似度检索（带分数排名） |
| `search_requirements` | 关键词模糊搜索 |
| `get_requirement` | 按 ID 查需求详情（含 Jira 关联状态） |

查重评分与群聊内去重逻辑一致：向量余弦相似度为主信号，叠加业务编号匹配、
相同业务模块、同一客户等加权。阈值沿用 `.env` 配置
（默认 `EMBEDDING_MERGE_THRESHOLD=0.82` 高度重复、
`EMBEDDING_REVIEW_THRESHOLD=0.68` 疑似重复）。

### 客户端接入示例（Claude Desktop）

`~/Library/Application Support/Claude/claude_desktop_config.json`：

```json
{
  "mcpServers": {
    "requirement-dedup": {
      "command": "/Users/milu/Downloads/wechat_requirement_collector/.venv/bin/python",
      "args": ["-m", "app.mcp_server"],
      "cwd": "/Users/milu/Downloads/wechat_requirement_collector"
    }
  }
}
```

> 服务启动时会自动把工作目录切到项目根，`DATABASE_URL`、`.env` 都按项目路径解析，
> 从任意目录拉起都不会读错库。

### 给 AI 的使用约定

> 创建需求单 / Jira 工单前，必须先调用 `check_before_create`：
> - `should_create=false` → 禁止新建，把新反馈关联到 `existing_requirement_id`
>   （若已有 `existing_jira_key`，直接在原单下跟进）；
> - `should_create=true` → 可以新建。

### 通过 MCP 建单（推荐闭环）

建单请直接调用 `create_requirement`（而不是只靠 `check_before_create` 自觉判断）：
查重逻辑内嵌在写入事务里，属于**服务端硬约束**——相似度达到 review 阈值时直接拒绝写入，
返回 `created=false` + `existing_requirement_id`，此时应关联原单跟进，严禁重试建单。
建单成功返回 `created=true` + 新需求 `requirement_id`，并自动预热向量缓存供后续查重使用。

## 勾选批量建单（服务端强制查重）

需求列表每条前面有勾选框，「识别出的需求」卡片顶部新增：

- **全选可同步**：一键勾选所有可建单的行（噪音/确认语/待确认自动排除）
- **批量同步选中（强制查重）**：按勾选顺序建 Jira Ticket

**查重是服务端硬约束**（`POST /api/requirements/jira/batch`）：每条需求建单前，
对"已拿到 Jira 单号"的需求做向量+关键词混合查重——包括本批次先建成功的。
相似度达到 review 阈值（默认 0.68）即跳过建单，自动标记 `related_requirement_id`
关联原单，并在归并理由里写明命中详情。效果：**同一问题无论被系统识别出几条，
批量同步后只会存在一张 Jira Ticket**。

弹窗会汇总：成功 N、查重跳过 N（含 `#需求ID → JIRA-XXX（相似度）` 明细）、
其他跳过 N、失败 N。勾选状态在页面 5 秒自动刷新时保留。

## 捕捉完整性与连续单号

- **门禁放宽**：客户消息无论艾特谁都进入语义评估（原先艾特其他客户/艾特未识别会被硬拦，曾漏 17 条真实反馈）；噪音/确认语由 LLM 分类兜底
- **定向补漏**：`POST /api/requirements/backfill-missed` 只回放被旧门禁拦下的客户消息，不删除现有需求和 Jira 关联
- **连续单号**：界面显示按需求时间生成的连续单号（1..N），数据库自增 ID 仅作内部引用，去重合并产生的 ID 空洞不再暴露
- **历史消息补抓窗口**：默认 60 天（`HISTORY_BACKFILL_DAYS`，界面按钮「手动补抓近60天」）
