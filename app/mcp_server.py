"""MCP server: 建单前查重（跨全部需求库的向量相似度检索）。

协议层零依赖（stdlib JSON-RPC over stdio），复用项目已有的
SQLAlchemy 模型与 embedding 栈，与 FastAPI 主服务共用同一个
SQLite 库（已开 WAL，可安全并发读写）。

启动（供 Claude Desktop / Cursor / Codex 等客户端拉起）:
    .venv/bin/python -m app.mcp_server

暴露的工具:
    check_before_create        建单前查重决策（核心入口）
    find_similar_requirements  向量+关键词混合相似度检索
    search_requirements        关键词搜索
    get_requirement            单条需求详情（含 Jira 关联）
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
from datetime import datetime
from pathlib import Path

# 项目根目录：MCP 客户端(Claude Desktop 等)启动本进程时 cwd 往往不是项目根，
# 而 .env 和默认的 sqlite:///./wechat_requirements.db 都是相对路径。
# chdir 延迟到 main() 执行——本模块被 FastAPI 等导入时不能有副作用。
PROJECT_ROOT = Path(__file__).resolve().parent.parent

from sqlalchemy import select  # noqa: E402

from .config import get_settings  # noqa: E402
from .db import SessionLocal  # noqa: E402
from .embeddings import cosine_similarity
from .entities import entity_veto, shared_entity_values  # noqa: E402
from .models import Group, MessageContext, Requirement, RequirementJiraLink  # noqa: E402
from .requirement_categories import infer_requirement_category, jira_issue_type_for_category  # noqa: E402
from .services import (
    _next_ticket_number,  # noqa: E402
    _cached_vectors,
    _normalize_requirement_text,
    _semantic_tokens,
    _vector_for_texts,
)

# stdout 是协议通道，日志只能走 stderr
logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                    format="%(asctime)s [mcp] %(levelname)s %(message)s")
logger = logging.getLogger("mcp_server")

SERVER_INFO = {"name": "requirement-dedup", "version": "1.0.0"}

# ----------------------------------------------------------------------
# 工具定义（发给客户端的“菜单”）
# ----------------------------------------------------------------------
TOOLS = [
    {
        "name": "check_before_create",
        "description": (
            "创建新需求单/Jira 工单前必须先调用本工具查重。"
            "基于向量相似度+业务编号+关键词对历史需求库做混合匹配，"
            "返回是否建议建单（should_create）、最相似的历史需求及其 Jira 编号。"
            "should_create=false 时严禁重复建单，应关联到 existing_requirement_id。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "problem_description": {
                    "type": "string",
                    "description": "新需求的问题描述（越完整越准）",
                },
                "user_name": {
                    "type": "string",
                    "description": "（可选）反馈人姓名，同一客户反馈会小幅加权",
                },
                "group_id": {
                    "type": "integer",
                    "description": "（可选）限定监控群：各群为独立部署，查重只在群内进行",
                },
                "top_k": {
                    "type": "integer",
                    "description": "返回最相似的前几条，默认 5",
                },
            },
            "required": ["problem_description"],
        },
    },
    {
        "name": "create_requirement",
        "description": (
            "创建新需求单。服务端会在同一事务内强制执行向量+关键词查重（硬约束，"
            "调用方无法跳过）：与历史需求相似度达到 review 阈值即拒绝创建并返回"
            "已存在的需求 ID 和 Jira 编号，此时必须关联原单，严禁重试建单。"
            "只有查重通过才会真正写入数据库。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "problem_description": {"type": "string", "description": "清晰完整的问题描述"},
                "user_name": {"type": "string", "description": "反馈人姓名，默认 MCP"},
                "factory": {"type": "string", "description": "工厂，默认取系统配置"},
                "department": {"type": "string", "description": "归属部门，可为空"},
                "requirement_type": {
                    "type": "string", "enum": ["requirement_candidate", "consultation"],
                    "description": "需求候选 or 咨询，默认 requirement_candidate",
                },
                "urgency": {"type": "string", "enum": ["low", "medium", "high"], "description": "默认 medium"},
            },
            "required": ["problem_description"],
        },
    },
    {
        "name": "find_similar_requirements",
        "description": "对历史需求库做向量+关键词混合相似度检索，返回带分数的排名列表。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "problem_description": {"type": "string", "description": "要检索的问题描述"},
                "top_k": {"type": "integer", "description": "默认 5"},
                "min_score": {"type": "number", "description": "相似度下限(0~1)，默认 0.3"},
            },
            "required": ["problem_description"],
        },
    },
    {
        "name": "search_requirements",
        "description": "按关键词模糊搜索历史需求。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "搜索关键词"},
                "limit": {"type": "integer", "description": "默认 10"},
            },
            "required": ["keyword"],
        },
    },
    {
        "name": "get_requirement",
        "description": "按 ID 获取单条需求详情（含 Jira 关联状态）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "requirement_id": {"type": "integer", "description": "需求 ID"},
            },
            "required": ["requirement_id"],
        },
    },
]


# ----------------------------------------------------------------------
# 业务实现
# ----------------------------------------------------------------------
def _load_active_rows(db, group_id=None):
    """有效需求（含被关联到旧单的复发反馈，命中后由 _root_of 解析回根单）。

    group_id 给定时只查该群的需求——各群是独立部署/项目，查重按群隔离，
    跨群的同名问题应各自建单。
    """
    stmt = (
        select(Requirement, RequirementJiraLink)
        .outerjoin(RequirementJiraLink, RequirementJiraLink.requirement_id == Requirement.id)
        .join(MessageContext, MessageContext.id == Requirement.context_id)
        .where(Requirement.status.notin_(["merged", "duplicate"]))
    )
    if group_id is not None:
        stmt = stmt.where(MessageContext.group_id == group_id)
    return db.execute(stmt.order_by(Requirement.id.desc())).all()


def _root_of(db, requirement: Requirement) -> tuple[Requirement, RequirementJiraLink | None]:
    """沿 related_requirement_id 找到规范根单（防环、限深）。"""
    seen = {requirement.id}
    current = requirement
    for _ in range(10):
        if current.related_requirement_id is None or current.related_requirement_id in seen:
            break
        seen.add(current.related_requirement_id)
        nxt = db.get(Requirement, current.related_requirement_id)
        if nxt is None:
            break
        current = nxt
    link = db.scalar(
        select(RequirementJiraLink).where(RequirementJiraLink.requirement_id == current.id)
    )
    return current, link


def _score_row(problem: str, user_name: str | None, row: Requirement,
               new_vector, old_vector, review_threshold: float) -> tuple[float, list[str]]:
    """与 services._find_semantic_candidate 相同的混合评分，去掉群聊限定。"""
    # 实体锚定：同类型业务实体不同 → 不同需求，直接否决合并
    row_veto = entity_veto(problem, row.problem_description)
    if row_veto:
        return 0.0, [f"实体锚定：{row_veto}，判定为不同需求"]

    new_tokens = _semantic_tokens(problem)
    old_tokens = _semantic_tokens(row.problem_description)
    shared = new_tokens & old_tokens
    identifiers = [t for t in shared if re.fullmatch(r"[a-z0-9-]*\d{3,}", t)]
    identifiers.extend(shared_entity_values(problem, row.problem_description))
    score, reasons = 0.0, []
    if identifiers:
        score += 0.75
        reasons.append(f"相同业务编号 {identifiers[0]}")
    shared_topics = [t for t in shared if t not in identifiers]
    if len(shared_topics) >= 2:
        score += 0.65
        reasons.append("相同业务模块和故障")
    elif shared_topics:
        score += 0.15
        reasons.append(f"共同主题 {shared_topics[0]}")

    normalized = _normalize_requirement_text(problem)
    old_normalized = _normalize_requirement_text(row.problem_description)
    if normalized and old_normalized and (normalized in old_normalized or old_normalized in normalized):
        score = max(score, 0.9)
        reasons.append("问题描述为补充或重复反馈")

    if user_name and row.user_name == user_name:
        score += 0.1
        reasons.append("同一客户")

    vector_score = 0.0
    if new_vector is not None and old_vector:
        vector_score = cosine_similarity(new_vector, old_vector)
        if user_name and row.user_name == user_name:
            vector_score = min(1.0, vector_score + 0.08)
        if vector_score >= review_threshold:
            reasons.append(f"向量相似度 {cosine_similarity(new_vector, old_vector):.2f}")
    return min(1.0, max(score, vector_score)), reasons


def _item(row, score: float, reasons: list[str], db=None) -> dict:
    requirement, _link = row
    # 命中的可能是“指向旧单的复发反馈”：对外返回规范根单，跟进才不会找错单
    root, link = _root_of(db, requirement) if db is not None else (requirement, _link)
    return {
        "id": root.id,
        "ticket_number": root.ticket_number,
        "score": round(score, 4),
        "reasons": reasons,
        "matched_requirement_id": requirement.id,
        "is_recurrence": requirement.related_requirement_id is not None,
        "problem_description": requirement.problem_description,
        "canonical_problem_description": root.problem_description if root.id != requirement.id else None,
        "status": requirement.status,
        "requirement_type": requirement.requirement_type,
        "category": requirement.category,
        "user_name": requirement.user_name,
        "factory": requirement.factory,
        "jira_key": link.jira_key if link else None,
        "jira_status": link.jira_status if link else None,
        "created_at": requirement.created_at.isoformat() if requirement.created_at else None,
    }


def _ranked_matches(db, problem: str, user_name: str | None, top_k: int,
                    min_score: float, group_id=None) -> dict:
    settings = get_settings()
    rows = _load_active_rows(db, group_id=group_id)
    requirements = [r for r, _ in rows]
    if not requirements:
        return {"matches": [], "embedding_available": False, "scanned": 0}

    new_vectors = _vector_for_texts([problem])
    new_vector = new_vectors[0] if new_vectors else None
    old_vectors = _cached_vectors(db, requirements) if new_vector else {}
    try:
        db.commit()  # 持久化本次新缓存的向量
    except Exception:
        db.rollback()

    scored = []
    for row in rows:
        requirement = row[0]
        score, reasons = _score_row(problem, user_name, requirement,
                                    new_vector, old_vectors.get(requirement.id),
                                    settings.embedding_review_threshold)
        if score >= min_score:
            scored.append((score, reasons, row))
    scored.sort(key=lambda x: x[0], reverse=True)
    return {
        "matches": [_item(row, score, reasons, db=db) for score, reasons, row in scored[:top_k]],
        "embedding_available": new_vector is not None,
        "scanned": len(rows),
    }


def tool_check_before_create(args: dict) -> dict:
    problem = (args.get("problem_description") or "").strip()
    if not problem:
        raise ValueError("problem_description 不能为空")
    user_name = args.get("user_name") or None
    top_k = min(int(args.get("top_k") or 5), 20)

    settings = get_settings()
    with SessionLocal() as db:
        result = _ranked_matches(db, problem, user_name, top_k, 0.0,
                                 group_id=args.get("group_id"))
    matches = result["matches"]

    verdict = {
        "should_create": True,
        "confidence": "none",
        "best_score": 0.0,
        "existing_requirement_id": None,
        "existing_jira_key": None,
        "reasons": [],
        "thresholds": {
            "merge": settings.embedding_merge_threshold,
            "review": settings.embedding_review_threshold,
        },
        "embedding_available": result["embedding_available"],
        "scanned": result["scanned"],
        "top_matches": matches,
    }
    if matches:
        best = matches[0]
        verdict.update(best_score=best["score"], reasons=best["reasons"])
        if best["score"] >= settings.embedding_merge_threshold:
            verdict.update(should_create=False, confidence="high",
                           existing_requirement_id=best["id"],
                           existing_jira_key=best["jira_key"])
        elif best["score"] >= settings.embedding_review_threshold:
            # 高度疑似重复：默认也建议不建单，转人工确认关联
            verdict.update(should_create=False, confidence="review",
                           existing_requirement_id=best["id"],
                           existing_jira_key=best["jira_key"])
    return verdict


def tool_create_requirement(args: dict) -> dict:
    """建单写入工具。查重是服务端硬约束：同一事务内先查，命中即拒绝写入。"""
    problem = (args.get("problem_description") or "").strip()
    if not problem:
        raise ValueError("problem_description 不能为空")
    user_name = (args.get("user_name") or "MCP").strip()[:255]
    factory = (args.get("factory") or get_settings().default_factory).strip()[:255]
    department = (args.get("department") or "").strip()[:255]
    requirement_type = args.get("requirement_type") or "requirement_candidate"
    if requirement_type not in {"requirement_candidate", "consultation"}:
        raise ValueError("requirement_type 只能是 requirement_candidate 或 consultation")
    urgency = args.get("urgency") or "medium"
    if urgency not in {"low", "medium", "high"}:
        raise ValueError("urgency 只能是 low/medium/high")

    settings = get_settings()
    now = datetime.now().astimezone().replace(tzinfo=None)
    with SessionLocal() as db:
        # ---- 硬约束：同一事务内强制查重（AI 无法绕过） ----
        ranked = _ranked_matches(db, problem, user_name, top_k=1, min_score=0.0)
        matches = ranked["matches"]
        if matches and matches[0]["score"] >= settings.embedding_review_threshold:
            best = matches[0]
            db.rollback()
            return {
                "created": False,
                "reason": "duplicate",
                "message": (
                    f"查重命中（分数 {best['score']:.2f} ≥ review 阈值 "
                    f"{settings.embedding_review_threshold}），已拒绝创建。"
                    "请关联 existing_requirement_id 跟进，严禁重试建单。"
                ),
                "existing_requirement_id": best["id"],
                "existing_jira_key": best["jira_key"],
                "score": best["score"],
                "reasons": best["reasons"],
                "existing_problem_description": best["problem_description"],
            }

        # ---- 查重通过，落库 ----
        group = db.scalar(select(Group).where(Group.wechat_group_id == "mcp_direct"))
        if group is None:
            group = Group(wechat_group_id="mcp_direct", group_name="MCP 直接建单", enabled=False)
            db.add(group)
            db.flush()
        context = MessageContext(
            group_id=group.id,
            trigger_customer_id=f"mcp:{user_name}"[:255],
            first_message_time=now,
            last_message_time=now,
            summary=f"MCP create_requirement 创建：{problem[:200]}",
        )
        db.add(context)
        db.flush()
        category = infer_requirement_category(problem)
        requirement = Requirement(
            ticket_number=_next_ticket_number(db),
            context_id=context.id,
            problem_description=problem,
            factory=factory,
            department=department,
            user_name=user_name,
            requirement_date=now,
            confidence=0.9,
            requirement_type=requirement_type,
            category=category,
            jira_issue_type=jira_issue_type_for_category(category),
            urgency=urgency,
            trigger_text=problem,
            source_message_ids="[]",
            status="detected",
            decision_note="由 MCP create_requirement 工具创建（服务端强制查重通过）",
        )
        db.add(requirement)
        db.flush()
        # 预热向量缓存：让下一次查重立即可用（embedding 不可用时自动跳过）
        _cached_vectors(db, [requirement])
        try:
            db.commit()
        except Exception:
            db.rollback()
            raise
        return {
            "created": True,
            "requirement_id": requirement.id,
            "problem_description": problem,
            "category": category,
            "jira_issue_type": jira_issue_type_for_category(category),
            "status": requirement.status,
            "dedup_checked": True,
            "embedding_available": ranked["embedding_available"],
            "scanned": ranked["scanned"],
        }


def tool_find_similar(args: dict) -> dict:
    problem = (args.get("problem_description") or "").strip()
    if not problem:
        raise ValueError("problem_description 不能为空")
    top_k = min(int(args.get("top_k") or 5), 50)
    min_score = float(args.get("min_score") if args.get("min_score") is not None else 0.3)
    with SessionLocal() as db:
        return _ranked_matches(db, problem, args.get("user_name"), top_k, min_score,
                               group_id=args.get("group_id"))


def tool_search(args: dict) -> dict:
    keyword = f"%{(args.get('keyword') or '').strip()}%"
    if keyword == "%%":
        raise ValueError("keyword 不能为空")
    limit = min(int(args.get("limit") or 10), 100)
    with SessionLocal() as db:
        rows = _load_active_rows(db)
        hits = [row for row in rows
                if keyword.strip("%") in row[0].problem_description]
        return {"results": [_item(row, 0.0, ["关键词匹配"]) for row in hits[:limit]],
                "total": len(hits)}


def tool_get_requirement(args: dict) -> dict:
    rid = int(args["requirement_id"])
    with SessionLocal() as db:
        row = db.execute(
            select(Requirement, RequirementJiraLink)
            .outerjoin(RequirementJiraLink, RequirementJiraLink.requirement_id == Requirement.id)
            .where(Requirement.id == rid)
        ).first()
    if not row:
        raise ValueError(f"需求 {rid} 不存在")
    return _item(row, 0.0, [], db=db)


TOOL_IMPLS = {
    "check_before_create": tool_check_before_create,
    "create_requirement": tool_create_requirement,
    "find_similar_requirements": tool_find_similar,
    "search_requirements": tool_search,
    "get_requirement": tool_get_requirement,
}


# ----------------------------------------------------------------------
# MCP 协议层（JSON-RPC 2.0 over stdio）
# ----------------------------------------------------------------------
def handle(msg: dict):
    method, msg_id = msg.get("method"), msg.get("id")

    if method == "notifications/initialized":
        return None

    if method == "initialize":
        requested = (msg.get("params") or {}).get("protocolVersion", "2024-11-05")
        version = requested if requested in ("2024-11-05", "2025-03-26", "2025-06-18") else "2024-11-05"
        return {"jsonrpc": "2.0", "id": msg_id, "result": {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
        }}

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        name = (msg.get("params") or {}).get("name", "")
        impl = TOOL_IMPLS.get(name)
        if impl is None:
            return {"jsonrpc": "2.0", "id": msg_id,
                    "result": {"content": [{"type": "text", "text": f"未知工具: {name}"}], "isError": True}}
        try:
            out = impl(msg["params"].get("arguments") or {})
            return {"jsonrpc": "2.0", "id": msg_id,
                    "result": {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, default=str)}]}}
        except Exception as exc:  # noqa: BLE001
            logger.exception("工具 %s 执行失败", name)
            return {"jsonrpc": "2.0", "id": msg_id,
                    "result": {"content": [{"type": "text", "text": f"工具执行失败: {exc}"}], "isError": True}}

    if method in ("resources/list", "prompts/list"):
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    return {"jsonrpc": "2.0", "id": msg_id,
            "error": {"code": -32601, "message": f"未知方法: {method}"}}


def main() -> None:
    # 先固定工作目录再使用 app 模块（详见 PROJECT_ROOT 注释）
    os.chdir(PROJECT_ROOT)
    logger.info("MCP requirement-dedup server 启动，db=%s", get_settings().database_url)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            resp = handle(json.loads(line))
        except json.JSONDecodeError as exc:
            resp = {"jsonrpc": "2.0", "id": None,
                    "error": {"code": -32700, "message": f"JSON 解析失败: {exc}"}}
        if resp is not None:
            print(json.dumps(resp, ensure_ascii=False, default=str), flush=True)


if __name__ == "__main__":
    main()
