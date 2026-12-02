# 微信客户需求采集器 · 架构快照（2026-11-06）

> 生成方式：github-architecture-analyzer · 基于当前检出代码与生产库只读验证
> 前序文档：[架构分析（11-05 晨）](./wechat_requirement_collector-architecture-analysis.md) · [体检报告（11-05）](./wechat_requirement_collector-architecture-review.md)
> 本快照聚焦 11-05 下午至 11-06 的**合并决策重构、全量重建、日期完整性、排序双模式**等变更后的现状

---

## 1. Executive Summary

| Item | Finding |
|---|---|
| 产品形态 | 本地单人全栈工具：FastAPI 单体 + 内嵌控制台 + 微信本机解密库采集 + Jira/Obsidian 同步 |
| 技术栈 | Python 3.12.16（自包含 `.tools/python312` + `.venv`）· SQLAlchemy 2.1 · SQLite WAL · DeepSeek + 本地 BGE 向量 |
| 识别链路现状 | 讨论路由（确定性预判收紧 + LLM）→ 主题窗口 → LLM 抽取（先切分后合并）→ 三重防线去重（0.82 配置门 + 实体否决 + 佐证要求） |
| 生产数据 | 73 条需求，**严格时间序 #1–#73**；拼接污染 0；pending_review 17；附件链接 138 |
| 测试 | **91 passed / 0 failed**（含合并决策、日期完整性、批次编号回归） |
| 置信度 | 高（全部结论带 `文件:行号` 证据；生产库只读核验 2026-11-06） |

---

## 2. 变更总览（11-05 下午 → 11-06）

| 变更 | 位置 | 效果 |
|---|---|---|
| **合并决策重构** | `services.py:629-710`（评分）、`:1150`（持久合并 min 日期）、`:1613+`（配置门） | 同客户向量加分移除；自动合并门 0.75→`EMBEDDING_MERGE_THRESHOLD`(0.82)；≥2 共同词降级 pending_review；合并不再拼接描述 |
| **实体否决全覆盖** | `services.py`（候选评分 + 持久去重两处） | 不同工单号/料号/JOB/库位永不合并 |
| **72h 语义窗口** | `_find_semantic_candidate`、`deduplicate_requirements` + `SEMANTIC_DEDUP_WINDOW_HOURS` | 无实体佐证的候选只在窗口内比较；业务编号复发豁免窗口 |
| **确定性路由预判收紧** | `services.py:1413-1460` | 单 open 需求才允许指代式回答直接并入；多线程需话题佐证；取消“最新需求”兜底 |
| **LLM Prompt 先切分后合并** | `llm.py:361-366` | 删除三条强合并规则；不同实体/故障必须拆分输出 |
| **全量重建 + 韧性** | `services.py:1236-1300` | 871 消息回放、236 次 LLM 全 success、0 失败；单条评估失败跳过并记录；StaleDataError 成对回滚 |
| **存量数据重生** | 全库 | 32 条（84% 过度合并）→ **73 条干净拆分**；#4 超级需求（48 次合并/2146 字符）拆为带 TSP/VBELN/库存号锚点的独立单 |
| **日期完整性三修** | `main.py:1598`（max）、`services.py`（repair 只提前 + drop 变量修正） | “首次提出晚于最近活动”倒挂清零 |
| **序号严格化** | 全库 + `scripts/renumber_by_date.py` | #1–#73 严格按 (requirement_date, id)；同批次重复编号 bug 修复（autoflush 盲区） |
| **排序双模式** | `main.py:636`（`group_by_family` 默认 true）+ 前端 toggle | 默认优先问题族聚簇（人工核对归并）；一键切严格时间序；localStorage 记忆 |

---

## 3. 当前 Context / Container

```mermaid
flowchart TB
  subgraph Local["本机 (Mac)"]
    WX["微信 4.x\n本地加密库"] -->|"wxkey-hook 解密"| DEC[("storage/wxkey/decrypted")]
    APP["采集器 FastAPI\n(8000, --reload)"]
    DB[("SQLite WAL\n73 需求 · 857 消息")]
    MAN[("storage/manual_attachments\n84 文件 · aliases.json")]
    JIRA["JIRA-main (8311)"] --> EXTJ["公司 Jira"]
    OBS["Obsidian Vault"]
    LLM["DeepSeek API"]
    EMB["fastembed BGE\n(.cache 本地)"]
  end
  User["IT 支持\n(控制台)"] --> APP
  DEC -->|"3s 轮询·水位"| APP
  MAN -->|"别名/OCR 匹配"| APP
  APP --> DB
  APP -->|草稿→确认| OBS --> JIRA
  APP --> LLM
  APP --> EMB
```

## 4. 需求识别与去重决策流（重构后）

```mermaid
flowchart TD
  M["新客户消息"] --> PRE{"确定性路由预判"}
  PRE -->|"顾问提问+单线程+无新问题词"| EVID["并入该需求(证据)"]
  PRE -->|"多线程"| TOPIC{"话题佐证?"}
  TOPIC -->|"无"| NEW
  PRE -->|"其余"| R["LLM 讨论路由"]
  R -->|"NOISE≥0.7"| SKIP["忽略"]
  R -->|"补充≥0.75"| ATT["并入目标需求"]
  R -->|"其余"| CTX["主题窗口 ≤100条/≤10天"]
  CTX --> E["LLM 抽取（先切分后合并）"]
  E --> DUP{"同上下文包含式重复?"}
  DUP -->|是| MERGE["并入(不拼接,保canonical)"]
  DUP -->|否| SEM["_find_semantic_candidate"]
  SEM --> VETO{"实体否决?"}
  VETO -->|是| NEW["独立建单"]
  VETO -->|否| GATE{"score ≥ 0.82\n(配置阈值)"}
  GATE -->|是| MERGE
  GATE -->|"0.68–0.82"| REV["pending_review 灰区"]
  GATE -->|否| NEW
  MERGE --> DED["deduplicate_requirements\n72h窗口·实体否决·重叠需佐证"]
  NEW --> DED
  DED --> NUM["幸存者固定单号(逐条flush)"]
```

**与 11-05 晨版的关键差异**：0.75 硬门→0.82 配置门；同客户不再给向量加分；2 词规则降级；实体否决进入持久去重；来源重叠需叠加佐证；合并只保 canonical 描述。

---

## 5. 生产库现状（2026-11-06 只读核验）

| 指标 | 重建前 | 现在 |
|---|---|---|
| 需求数 | 32 | **73** |
| 拼接污染描述 | 18 | **0** |
| merge_count>1 | 27（最高 59） | 71（均为单一议题的后续跟进） |
| pending_review | — | 17（灰区人工确认） |
| 附件链接 | 26 | **138**（confirmed/candidate/rejected 三态） |
| 序号 | 1–32（含倒挂） | **#1–#73 严格时间序，0 倒挂** |
| 日期完整性 | #43 首次提出晚于最近活动 | **0 行倒挂** |

---

## 6. 已知边界与残留风险

| 类型 | 说明 | 证据 |
|---|---|---|
| 边界 | 序号≈时间序但**非数学永续**：合并吸收更早讨论会把日期提前（min 语义），极端时可能再次插队；Jira 建单后单号冻结 | `services.py:1150` min 语义 |
| 边界 | 本地降级抽取器（LLM 不可用）对单条多话题消息返回整段文本，拆分质量依赖 LLM | `llm.py:295-302` |
| 风险 | `GET /api/requirements` 内部做路径压缩写库 + 全量附件载荷（多 MB、30s 轮询） | `main.py:695-703` |
| 风险 | `decision_note`/`merge_reason` 中 "#N" 混用内部 ID 与工单号两种语义，重排引用改写为近似 | 去重改写逻辑 |
| 缺口 | golden eval 集与 MessageContext 话题维度未建（每次调 Prompt/阈值无回归门禁） | 体检报告改进卡 3 |
| 缺口 | `first_reported_at` 与 `requirement_date` 双字段并存，合并/修复只同步前者之一，存在漂移可能 | 显示用 `first_reported_at‖requirement_date` |
| 环境 | `.venv` 自包含（`.tools/python312`）；JIRA-main 需另行启动（8311） | `start_mac.sh` |

---

## 7. Evidence Index（新增部分）

| 证据 | 位置 |
|---|---|
| 自动合并配置门 | `app/services.py:1613-1626`（merge_cut = settings.embedding_merge_threshold） |
| 同客户向量加分移除 | `app/services.py:693-699` |
| 持久去重实体否决 + drop 变量修正 | `app/services.py:1104-1110,1145-1153` |
| 时间窗 + 业务编号豁免 | `app/services.py:645-657`、`_shared_business_ids` |
| 路由预判单线程启发 | `app/services.py:1413-1460` |
| Prompt 拆分规则 | `app/llm.py:361-366` |
| 重建韧性（逐消息 try/except + message_errors） | `app/services.py:1286-1300` |
| 排序双模式 | `app/main.py:636,683-700` + 前端 `groupByFamily` localStorage |
| 批次编号 flush 修复 | `app/services.py:1813-1818` |
| 回归测试 | `tests/test_embeddings.py`（5 新增）、`tests/test_flow.py::test_auto_merge_does_not_concatenate_descriptions`、`tests/test_backfill_and_numbering.py`（2 新增） |
