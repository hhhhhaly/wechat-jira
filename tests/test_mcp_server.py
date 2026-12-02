"""MCP 建单前查重服务：协议握手 + 工具行为。"""
import json
from datetime import datetime, timezone

from app.db import Base, SessionLocal, engine
from app import mcp_server
from app.models import Group, MessageContext, Requirement, RequirementJiraLink
from app.config import get_settings


def setup_function():
    assert str(engine.url).endswith("test_wechat_requirements.db")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    get_settings.cache_clear()


def _seed_requirement(problem="客户反馈发料时系统报错，提示没有匹配到预留行"):
    db = SessionLocal()
    group = Group(wechat_group_id="g1", group_name="客户群", enabled=True)
    db.add(group)
    db.flush()
    ctx = MessageContext(group_id=group.id, trigger_customer_id="u1",
                         first_message_time=datetime.now(timezone.utc),
                         last_message_time=datetime.now(timezone.utc))
    db.add(ctx)
    db.flush()
    req = Requirement(
        context_id=ctx.id, problem_description=problem, factory="工厂A",
        department="", user_name="客户A", status="confirmed",
        requirement_date=datetime.now(timezone.utc),
        source_message_ids="[1]",
    )
    db.add(req)
    db.flush()
    db.add(RequirementJiraLink(requirement_id=req.id, project_key="OAS",
                               jira_key="OAS-999", jira_status="In Progress",
                               sync_token=f"t{req.id}"))
    db.commit()
    rid = req.id
    db.close()
    return rid


def _call(name, args):
    resp = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": name, "arguments": args}})
    assert resp["result"]["content"][0]["type"] == "text"
    return json.loads(resp["result"]["content"][0]["text"])


def test_initialize_and_tools_list():
    resp = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                              "params": {"protocolVersion": "2024-11-05",
                                         "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}})
    assert resp["result"]["protocolVersion"] == "2024-11-05"
    assert "tools" in resp["result"]["capabilities"]

    listing = mcp_server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {t["name"] for t in listing["result"]["tools"]}
    assert {"check_before_create", "create_requirement", "find_similar_requirements",
            "search_requirements", "get_requirement"} <= names


def test_check_before_create_blocks_exact_duplicate():
    rid = _seed_requirement()
    out = _call("check_before_create",
                {"problem_description": "客户反馈发料时系统报错，提示没有匹配到预留行"})
    assert out["should_create"] is False
    assert out["existing_requirement_id"] == rid
    assert out["existing_jira_key"] == "OAS-999"
    assert out["best_score"] >= get_settings().embedding_merge_threshold


def test_check_before_create_allows_unrelated_problem():
    _seed_requirement()
    out = _call("check_before_create",
                {"problem_description": "希望新增一个看板页面展示月度能耗趋势"})
    assert out["should_create"] is True
    assert out["confidence"] == "none"


def test_search_and_get_requirement():
    rid = _seed_requirement()
    hits = _call("search_requirements", {"keyword": "预留行"})
    assert hits["total"] == 1 and hits["results"][0]["id"] == rid

    detail = _call("get_requirement", {"requirement_id": rid})
    assert detail["jira_key"] == "OAS-999"
    assert detail["problem_description"].startswith("客户反馈发料")


def test_create_requirement_hard_blocks_duplicate():
    """硬约束：即使调用方不先 check_before_create，create 也在服务端强制查重。"""
    rid = _seed_requirement()
    before = _count_requirements()
    out = _call("create_requirement",
                {"problem_description": "客户反馈发料时系统报错，提示没有匹配到预留行",
                 "user_name": "客户A"})
    assert out["created"] is False
    assert out["reason"] == "duplicate"
    assert out["existing_requirement_id"] == rid
    assert "严禁重试建单" in out["message"]
    assert _count_requirements() == before  # 数据库没有写入


def test_create_requirement_creates_new_after_pass():
    _seed_requirement()
    out = _call("create_requirement",
                {"problem_description": "希望新增月度能耗趋势看板页面",
                 "user_name": "新客户"})
    assert out["created"] is True
    assert out["dedup_checked"] is True
    detail = _call("get_requirement", {"requirement_id": out["requirement_id"]})
    assert detail["status"] == "detected"
    assert detail["user_name"] == "新客户"
    assert detail["requirement_type"] == "requirement_candidate"


def _count_requirements():
    db = SessionLocal()
    try:
        return len(db.query(Requirement).all())
    finally:
        db.close()


def test_linked_recurrence_resolves_to_canonical_root():
    """被关联到旧单的复发反馈必须参与查重，且返回规范根单（真实库曾因此漏拦）。"""
    canonical_id = _seed_requirement("客户反馈工单发料时系统报错，提示没有匹配到预留行")
    db = SessionLocal()
    ctx = db.query(MessageContext).first()
    recurrence = Requirement(
        context_id=ctx.id, problem_description="工单发料报错：没有匹配到预留行（复发反馈）",
        factory="工厂A", department="", user_name="客户B", status="confirmed",
        requirement_date=datetime.now(timezone.utc), source_message_ids="[]",
        related_requirement_id=canonical_id,
    )
    db.add(recurrence)
    db.commit()
    db.close()

    out = _call("check_before_create",
                {"problem_description": "工单发料报错：没有匹配到预留行（复发反馈）"})
    assert out["should_create"] is False
    assert out["existing_requirement_id"] == canonical_id  # 根单，不是复发行
    top = out["top_matches"][0]
    assert top["is_recurrence"] is True
    assert top["matched_requirement_id"] != canonical_id
