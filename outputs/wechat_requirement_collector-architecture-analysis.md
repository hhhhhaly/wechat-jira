# 微信客户需求采集器 · 架构分析文档

> 生成方式：github-architecture-analyzer（基于仓库证据还原，不虚构）
> 快照：branch `main` · commit `df699d8`（初始提交）· 2026-11-05
> 说明：上一轮会话存在未提交改动（见 `SESSION_HANDOFF.md`）；本会话 `git` 命令因 xcode-select 不可用，快照取自 `.git/HEAD` / `packed-refs`。

---

## 1. Executive Summary

| Item | Finding |
|---|---|
| 产品类型 | 本地单人全栈工具（后端 + 内嵌 HTML 控制台 + 微信本机数据采集） |
| 主要目的 | 监听指定微信群，把客户消息识别为需求单，去重后经 Obsidian 稿件同步到 Jira |
| 技术栈 | Python 3.12 · FastAPI · SQLAlchemy 2.0 · SQLite(WAL) · httpx · fastembed(本地 BGE 中文向量) |
| 架构风格 | 单体分层 + 后台轮询线程 + 本地外部桥接（wxkey 解密库 / LLM 中转 / JIRA-main / Obsidian） |
| 部署单元 | 1 个 uvicorn 进程（Mac：`start_mac.sh`）+ 外部 JIRA-main(8311) + 微信客户端 |
| 置信度 | **高**（源码、配置、测试、生产库只读统计均交叉验证；运行时行为未在本会话重启验证） |

---

## 2. Repository Map

```text
wechat_requirement_collector/
├── app/                    # 全部业务代码（单体）
│   ├── main.py             # FastAPI 入口 + 内嵌前端 + 启动恢复
│   ├── services.py         # 消息摄取 / 需求识别 / 去重合并（核心域）
│   ├── llm.py              # LLM 抽取 / 讨论路由 / 部门与状态判断
│   ├── wechat_connector.py # 连接器门面（按平台选择实现）
│   ├── mac_wxkey_connector.py   # Mac 微信解密库轮询
│   ├── mac_wechat_connector.py  # chatlog HTTP 适配（备用）
│   ├── embeddings.py / entities.py / ticket_status_service.py ...
│   ├── jira_client.py      # JIRA-main 桥接客户端
│   └── obsidian_service.py # Obsidian 工单稿 + 后台 Worker
├── desktop_bridge/         # Windows 附件 UI 自动化组件（Mac 不适用）
├── tools/wxkey-hook/       # 微信 key 提取 / 解密工具（子 git 仓库）
├── tests/                  # 82 个测试（pytest）
├── storage/                # 附件归档 / 手工附件 / 别名 / OCR 缓存
└── wechat_requirements.db  # SQLite 真相库（WAL）
```

| Path | Responsibility |
|---|---|
| `app/main.py` | API 路由（约 50 个）、内嵌整页 HTML 控制台、startup 恢复监听线程 |
| `app/services.py` | 消息入库、上下文构建、LLM 评估编排、语义去重、持久合并、工单号分配 |
| `app/llm.py` | 需求抽取 Prompt、讨论路由 Prompt、部门推断、Jira 状态推断；本地规则降级 |
| `app/wechat_connector.py` | 平台门面：darwin→`WxKeyConnector`，Windows→`WeChatConnector`（`app/wechat_connector.py:1797-1802`） |
| `app/mac_wxkey_connector.py` | 轮询解密后的微信 SQLite（3s），回填、附件同步通知 |
| `app/entities.py` | 4 类业务实体（工单号/物料号/JOB名/库位）提取与"同类型不同实体→否决合并" |
| `app/embeddings.py` | API / 本地 fastembed 双通道向量，余弦相似度 |
| `app/jira_client.py` | 经本机 JIRA-main(8311) 建/改/删工单，凭证不进入采集器 |
| `app/obsidian_service.py` | 需求→Markdown 工单稿→人工确认→Jira 的中转工作流 |
| `app/db.py` | SQLite WAL、30s busy timeout、加列式轻量迁移、固定单号回填 |

---

## 3. High-Level Architecture（系统上下文）

```mermaid
flowchart TB
  subgraph Local["本机 (Mac)"]
    WX["微信 4.x 客户端\n(本地加密 SQLite)"]
    APP["采集器 FastAPI\n(单进程 · 8000)"]
    DB[("SQLite\nwechat_requirements.db\nWAL")]
    STORE[("storage/\n附件·别名·OCR缓存")]
    JIRA["JIRA-main 桥接\n(8311)"]
    OBS["Obsidian Vault\nTickets/*.md"]
  end
  User["IT 支持人员\n(浏览器访问控制台)"] --> APP
  WX -->|"tools/wxkey-hook 解密\nstorage/wxkey/decrypted"| APP
  APP --> DB
  APP --> STORE
  APP -->|"HTTP 127.0.0.1:8311"| JIRA
  APP -->|"Markdown 原子写"| OBS
  JIRA --> EXTJ["公司 Jira"]
  APP -->|"Responses / chat-completions"| LLM["LLM 中转站"]
  APP -->|"embeddings API 或\n本地 fastembed BGE"| EMB["向量服务"]
```

### 边界说明

- **采集**：非官方 API，只读本机微信解密库；`WECHAT_LOCAL_CACHE_SCAN=false` 时跳过缓存目录扫描，附件靠手工别名（`app/config.py:31-36`）。
- **进程**：只有采集器一个自有进程；JIRA-main 是外部既有服务；desktop_bridge 为 Windows 专用，Mac 显示"附件未同步"属正常。
- **凭证边界**：Jira 凭证只存在于 JIRA-main；采集器 `.env` 只有 LLM/路径/阈值配置。

---

## 4. Module Breakdown

```mermaid
graph LR
  MAIN[main.py<br/>API+UI] --> SVC[services.py<br/>摄取/识别/去重]
  MAIN --> WXFAC[wechat_connector.py<br/>平台门面]
  MAIN --> OBS[obsidian_service.py]
  MAIN --> JIRA[jira_client.py]
  WXFAC -->|darwin| WXKEY[mac_wxkey_connector.py]
  WXFAC -->|win| WCA[WeChatConnector]
  SVC --> LLM[llm.py]
  SVC --> ENT[entities.py]
  SVC --> EMB[embeddings.py]
  SVC --> DBX[(SQLite)]
  WXKEY --> SVC
  OBS --> JIRA
```

| Module | Main files | Responsibility | Depends on |
|---|---|---|---|
| 接入/门面 | `app/wechat_connector.py` | 平台选择、群同步、启动/停止、水位 | services, config |
| Mac 采集 | `app/mac_wxkey_connector.py` | 解密库轮询(3s)、30/60 天回填、附件通知 | services, db, wxkey 工具 |
| 摄取域 | `app/services.py` | ingest → 角色门控 → 上下文 → 识别 → 去重 → 编号 | llm, entities, embeddings |
| LLM 域 | `app/llm.py` | 抽取/路由/部门/状态 4 类 Prompt + 本地规则降级 | config, httpx |
| 去重子域 | `services.py` + `entities.py` + `embeddings.py` | 候选评分、实体否决、向量缓存、持久合并 | db |
| 同步域 | `jira_client.py` + `obsidian_service.py` | 工单稿中转、幂等建单、状态回写 | httpx, fs |
| 前端/API | `app/main.py` | 内嵌 HTML 控制台 + REST API + 线程恢复 | services 全家 |

---

## 5. Core Runtime Flow（需求识别主链路）

```mermaid
sequenceDiagram
  participant WX as 微信解密库
  participant C as WxKeyConnector(3s轮询)
  participant I as ingest_message
  participant R as 讨论路由
  participant E as RequirementExtractor
  participant D as 去重/合并
  participant DB as SQLite
  participant O as Obsidian/Jira

  WX->>C: 新消息(sort_seq 水位)
  C->>I: MessageIn(角色/提及/时间)
  I->>DB: wechat_messages 落库(幂等 source_message_id)
  alt 内部人员
    I->>DB: 内部上下文/状态线索/部门修正
  else 客户
    I->>R: NOISE≥0.7忽略 / 补充≥0.75并入 / 其余新建
    R->>E: 上下文窗口(≤100条,≤10天)
    E->>D: requirements[] (LLM或本地规则)
    D->>DB: 同上下文去重 + 语义候选 + 实体否决
    D->>DB: deduplicate_requirements(72h)
    D->>DB: 幸存者分配固定单号
    D->>O: Obsidian 稿→Jira(可选)
  end
```

| Step | What happens | Evidence |
|---|---|---|
| 1 | 轮询解密库、按 sort_seq 水位去重、保存摄取状态 | `app/mac_wxkey_connector.py:336,364,394,481` |
| 2 | `ingest_message`：角色门控、提及判定、幂等落库 | `app/services.py:1774-1827` |
| 3 | 讨论路由：确定性预判(顾问提问→证据) + LLM 路由 | `app/services.py:1390-1527`、`app/llm.py:104` |
| 4 | MessageContext：同群同客户最新 open 上下文，窗口≤100条 | `app/services.py:1548-1578` |
| 5 | LLM 抽取：多条短消息→结构化需求列表 | `app/llm.py:155,349` |
| 6 | 去重：上下文内重复 + `_find_semantic_candidate` + 实体否决 | `app/services.py:629-710,1594-1622` |
| 7 | 持久合并 `deduplicate_requirements`（同客户/同群/72h） | `app/services.py:1008-1140` |
| 8 | 幸存需求分配固定单号，附件候选复核，Obsidian/Jira | `app/services.py:1717-1740`、`app/obsidian_service.py` |

---

## 6. 去重/合并决策流（当前焦点）

```mermaid
flowchart TD
  N["新抽取需求 problem"] --> CTX{"同上下文+同客户<br/>包含式重复?"}
  CTX -->|是| M["并入既有需求<br/>描述 old | new 拼接"]
  CTX -->|否| SEM["_find_semantic_candidate"]
  SEM --> VEO{"实体否决?<br/>同类型不同实体"}
  VEO -->|是| NEW["独立建单"]
  VEO -->|否| SCORE{"评分"}
  SCORE --> K1["相同业务编号 +0.75"]
  SCORE --> K2["≥2 个共同关键词 +0.65<br/>+同客户 0.1 = 0.75"]
  SCORE --> K3["向量 cosine + 0.08 同客户加分"]
  SCORE --> MAX["score = max(关键词分, 向量分)"]
  MAX --> A{"score ≥ 0.75<br/>硬编码自动合并"}
  A -->|是| M2["自动并入 open 需求"]
  A -->|"0.55–0.75"| G["灰区: 实体/同客户佐证<br/>→ pending_review"]
  A -->|否| NEW2["独立建单"]
  M2 --> DED["deduplicate_requirements<br/>72h · ≥2共同词 或 向量≥0.82<br/>或来源重叠/包含"]
  NEW2 --> DED
```

> 生产库实证（2026-11-05 只读查询）：`requirements` 共 32 条，其中 **27 条 merge_count>1（84%，最高 59）**，**18 条描述含 " | " 拼接（56%）**；多条 merge_reason 显示 0.68/0.73/0.77/0.79 的向量相似度也触发了自动合并。

---

## 7. Data, State, and External Interfaces

| Area | Description | Evidence |
|---|---|---|
| 数据模型 | 群/成员/消息/附件/上下文/需求/向量缓存/Jira/Obsidian/状态更新/路由日志 | `app/models.py` |
| 需求主表 | `requirements.problem_description` 单字段承载合并后全文；`source_message_ids` JSON 数组；`merge_count`/`merge_reason`/`decision_note` 审计 | `app/models.py:141-180` |
| 幂等 | 消息按 `source_message_id` 唯一；Jira 按 `WECHAT-REQ-<id>` marker 查重 | `services.py:1802`、`jira_client.py:82` |
| 状态 | SQLite 单一真相；群级 `GroupIngestionState` 水位；内存线程状态仅运行期 | `app/db.py`、`models.py` |
| API | `/api/messages`、`/api/requirements`、微信启停/回填、附件、Jira/Obsidian、调试端点 | `app/main.py:340-1000+` |
| LLM | Responses 或 chat-completions 风格；失败冷却 300s 降级本地规则 | `app/llm.py:66-103,161-179` |
| 向量 | API 优先，本地 fastembed BGE-small-zh 离线兜底；按 (model,text-hash) 缓存 | `app/embeddings.py:52-142` |
| Jira | 仅调用本机 JIRA-main，不持有凭证 | `app/jira_client.py:58` |

```mermaid
erDiagram
  wechat_groups ||--o{ wechat_messages : contains
  wechat_groups ||--o{ group_members : has
  wechat_messages ||--o{ wechat_attachments : carries
  wechat_groups ||--o{ message_contexts : opens
  message_contexts ||--o{ requirements : yields
  requirements ||--o| requirement_jira_links : syncs
  requirements ||--o| requirement_obsidian_links : stages
  requirements ||--o{ requirement_embeddings : vectors
  requirements ||--o{ requirement_status_updates : tracks
  wechat_attachments ||--o{ requirement_attachment_links : evidences
```

---

## 8. AI / LLM Workflow

| 节点/Prompt | Responsibility | Input | Output | Evidence |
|---|---|---|---|---|
| `route_discussion` | 新消息→NOISE/补充/新问题/某需求 | 消息+近8条+10个open需求+5个示例 | target/role/confidence | `llm.py:104-153` |
| `extract` | 碎片消息→结构化需求列表 | ≤100条窗口+上轮summary | requirements[] JSON | `llm.py:155-180,349-560` |
| `_local` 降级 | 无LLM时的关键词规则 | 同上 | 单条粗粒度需求 | `llm.py:181-332` |
| `classify_requirement_department` | 部门归属 | 讨论+摘要 | 部门+置信度 | `llm.py:563+` |
| `extract_ticket_status` | Jira 状态转移 | 消息+工单 | 状态+置信度 | `llm.py:620+` |

**Prompt 内在张力（与误并直接相关）**：同一 Prompt 同时要求 `split_distinct_requirements: true`（`llm.py:356`）和三条强合并规则（`llm.py:363-366`：同客户同话题30分钟合并、勿重复识别、碎片消息必须合并成一整段），实际输出偏向合并侧。

---

## 9. Design Principles and Tradeoffs

| Principle | Where | Why it matters | Tradeoff |
|---|---|---|---|
| 平台适配器 | `wechat_connector.py` 末尾按 `sys.platform` 换实现 | Mac/Windows 复用同一域层 | 连接器门面文件过大（1802行） |
| LLM + 本地规则双轨 | `llm.py` 冷却降级 | 中转站故障不阻塞采集 | 降级规则更粗，识别质量下降 |
| 单一 SQLite 真相 | 全部状态进库，映射/归档落盘 | 重启不丢、可审计 | `problem_description` 单字段膨胀，接口多 MB |
| 幂等水位/唯一键 | source_message_id、Jira marker、群状态 | 重复轮询/重启安全 | 合并删除需求时需连带处理外部对象 |
| 实体锚定否决 | `entities.py` 4 类实体 | 不同单号/料号不合并 | 覆盖面窄，多数业务话题无实体可锚 |
| 固定单号 | 幸存者才编号、永不改变 | 对外稳定 | 合并错误会永久占用语义 |
| 人机协同 | Obsidian draft/ready、pending_review | 防误建单 | 灰区佐证过弱时仍自动合并 |

---

## 10. How to Extend This Project

| Goal | Where to start | Files to inspect/change |
|---|---|---|
| 调整识别/合并准确率 | 评分与阈值、Prompt | `services.py:629-710,1594-1680`、`llm.py:349-560` |
| 增加业务实体类型 | 扩展锚定词表 | `app/entities.py` |
| 换向量模型/阈值 | 配置 + 缓存自动失效 | `app/embeddings.py`、`.env` |
| 新微信接入方式 | 门面处新增实现 | `app/wechat_connector.py:1797` |
| 补识别回归测试 | 以真实误并案例做 golden set | `tests/test_flow.py`、`tests/test_embeddings.py` |
| 前端独立化 | 从 main.py 抽出 HTML/JS | `app/main.py:135-330` |

---

## 11. Risks, Gaps, and Unknowns

| Type | Note | Evidence / missing evidence |
|---|---|---|
| **已观察·核心风险** | 语义合并过激：同客户 cosine 0.68–0.79 即自动并入 | 生产库 merge_reason；`services.py:699,702,1613`（0.75 硬编码门 + 0.08 同客户加分进入 max） |
| **已观察** | 合并即文本拼接，产生"老 | 新"长描述滚雪球 | `services.py:1629`；库内 18/32 条含 " \| "，最长 2146 字符 / 48 次合并 |
| **已观察** | ≥2 个共同领域词（25 词手挑词表）即 0.75 自动合并 | `services.py:540-555,680-691` |
| **已观察** | 文档与行为冲突：README 声称 ≥0.82 才自动归并 | `README.md` 向量语义查重节 vs 生产库 0.68 已合并 |
| **推断** | 上下文无主题维度，同客户跨话题共享一个窗口 | `services.py:1548-1573` |
| **推断** | LLM Prompt 合并规则压过拆分规则 | `llm.py:356-366` + 库内合并占比 |
| 未知 | 测试当前真实通过率：venv Python 符号链接断裂、本会话未运行 pytest | `.pytest_cache/v/cache/lastfailed` 记录 4 个历史失败 |
| 未知 | LLM 中转站当前可用性/模型名 | `.env` 不回显密钥，未做运行时探测 |
| 风险 | `/api/requirements?include_attachments=true` 多 MB，30s 轮询 | `SESSION_HANDOFF.md` 已知问题1 |
| 风险 | `main.py` 1942 行内嵌前端，改动穿透 UI/路由/域 | 行数统计、`main.py` 结构 |

---

## 12. Evidence Index

| Evidence | Why it matters |
|---|---|
| `app/services.py:629-710` | `_find_semantic_candidate` 评分公式：编号+0.75 / 2词+0.65 / 同客户+0.1 / 向量+0.08 后取 max |
| `app/services.py:1613-1629` | 硬编码 0.75 自动合并 + 描述拼接 |
| `app/services.py:1008-1140` | 持久合并：同客户同群 72h，≥2 共同词或向量≥0.82 即删行合并 |
| `app/llm.py:349-420` | 抽取 Prompt 的拆分/合并冲突规则 |
| `app/entities.py` | 仅 4 类实体参与否决 |
| `app/config.py:63-67` | `embedding_merge_threshold=0.82`、`review=0.68` 未被 0.75 硬门引用 |
| 生产库只读统计 | 32 条需求、27 条 merge_count>1、18 条含 " \| "、多条 0.68–0.79 相似度合并 |
| `tests/`（82 个） | 覆盖合并/路由/同步，但未覆盖上述生产误并形态 |
