"""门禁放宽后的捕捉完整性、定向补漏、连续单号。"""
import json
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import get_settings
from app.db import Base, SessionLocal, engine
from app.main import app
from app.models import Group, Requirement, WechatMessage
from app.services import backfill_missed_messages


def setup_function():
    assert str(engine.url).endswith("test_wechat_requirements.db")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    get_settings.cache_clear()


def _group_with_members(client):
    client.post("/api/groups", json={"wechat_group_id": "g1", "group_name": "客户群", "enabled": True})
    client.post("/api/groups/1/members", json={"wechat_member_id": "u1", "display_name": "客户A", "role": "customer"})
    client.post("/api/groups/1/members", json={"wechat_member_id": "u2", "display_name": "客户B", "role": "customer"})


def _send(client, sid, name, text, t):
    return client.post("/api/messages", json={
        "source_message_id": f"m{t}", "group_id": "g1", "group_name": "客户群",
        "sender_id": sid, "sender_name": name, "sender_role": "customer",
        "content": text,
        "message_time": (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=t)).isoformat()})


def test_customer_mentioning_another_customer_is_evaluated():
    """旧门禁会拦掉这种消息（14 条漏判来源），现在必须进入评估。"""
    client = TestClient(app)
    _group_with_members(client)
    resp = _send(client, "u1", "客户A", "@客户B 看一下，系统发料报错没有匹配到预留行", 1)
    assert resp.status_code == 200
    db = SessionLocal()
    msg = db.scalar(select(WechatMessage).where(WechatMessage.source_message_id == "m1"))
    assert msg.requirement_evaluation is True
    assert "仍进入语义评估" in msg.evaluation_reason
    db.close()


def test_backfill_recovers_message_blocked_by_old_gate():
    client = TestClient(app)
    _group_with_members(client)
    _send(client, "u1", "客户A", "@客户B 系统导出功能一直转圈，希望排查", 1)

    # 模拟旧门禁的结果：评估被关掉、需求被删
    db = SessionLocal()
    db.query(Requirement).delete()
    msg = db.scalar(select(WechatMessage).where(WechatMessage.source_message_id == "m1"))
    msg.requirement_evaluation = False
    msg.evaluation_reason = "仅艾特客户、其他或未分类成员"
    db.commit()
    db.close()

    result = client.post("/api/requirements/backfill-missed").json()
    assert result["replayed"] == 1

    db = SessionLocal()
    msg = db.scalar(select(WechatMessage).where(WechatMessage.source_message_id == "m1"))
    assert msg.requirement_evaluation is True
    assert "补漏回放" in msg.evaluation_reason
    reqs = db.query(Requirement).all()
    assert len(reqs) >= 1
    assert any("导出" in r.problem_description for r in reqs)
    db.close()


def test_ticket_numbers_are_dense():
    client = TestClient(app)
    _group_with_members(client)
    # 直接种三条不同需求，避免抽取/去重行为影响编号断言
    from app.models import MessageContext, Requirement
    db = SessionLocal()
    group = db.query(Group).first()
    for i in (1, 2, 3):
        ctx = MessageContext(group_id=group.id, trigger_customer_id=f"u{i}",
                             first_message_time=datetime(2026, 1, i, tzinfo=timezone.utc),
                             last_message_time=datetime(2026, 1, i, tzinfo=timezone.utc))
        db.add(ctx)
        db.flush()
        db.add(Requirement(
            context_id=ctx.id, problem_description=f"独立问题{i}：完全不同的业务点",
            factory="工厂A", department="", user_name=f"客户{i}",
            requirement_date=datetime(2026, 1, i, tzinfo=timezone.utc),
            source_message_ids="[]", status="confirmed",
        ))
    db.commit()
    db.close()
    rows = client.get("/api/requirements?include_attachments=false").json()
    assert len(rows) == 3
    assert sorted(r["ticket_number"] for r in rows) == [1, 2, 3]
    # 最新时间的需求单号最大
    newest = max(rows, key=lambda r: r["requirement_date"])
    assert newest["ticket_number"] == 3


def test_backfill_includes_trigger_when_context_starts_later():
    """回归：补漏消息早于上下文起点时，窗口为空导致二次漏判。"""
    from app.models import MessageContext
    from datetime import timedelta

    client = TestClient(app)
    _group_with_members(client)
    _send(client, "u1", "客户A", "库存分配报错，请排查", 1)

    db = SessionLocal()
    msg = db.scalar(select(WechatMessage).where(WechatMessage.source_message_id == "m1"))
    msg.requirement_evaluation = False
    msg.evaluation_reason = "补漏回放：原门禁拦截，已重新评估"
    # 制造"起点晚于消息"的脏上下文（历史上重放产生过）
    ctx = db.query(MessageContext).first()
    ctx.first_message_time = msg.message_time + timedelta(days=30)
    db.commit()
    db.close()

    result = client.post("/api/requirements/backfill-missed").json()
    assert result["replayed"] == 1

    from app.models import LlmCall
    db = SessionLocal()
    call = db.query(LlmCall).order_by(LlmCall.id.desc()).first()
    assert call.request_message_count >= 1  # 窗口必须包含触发消息
    db.close()



def test_same_batch_requirements_get_distinct_ticket_numbers(monkeypatch):
    """回归（重建实测 9 个重复号）：同一条消息拆出的多条需求编号必须唯一。

    同时覆盖两个修复点：
    1. _next_ticket_number 在 autoflush=False 下看不到同批次脏值，批次内重号；
    2. 同一消息拆出的多个话题共享 source_message_ids，来源重叠单独不得合并。
    （本地降级抽取器对单条消息总是返回整段文本，故此处 mock LLM 拆分。）
    """
    from app.llm import Extraction, RequirementExtractor

    client = TestClient(app)
    _group_with_members(client)

    async def fake_extract(self, messages, previous_summary="", trigger_source_message_id="", user_error_cases=None, confirmed_cases=None):
        return Extraction(True, [
            {"problem_description": "库存分配总是有问题，需要排查原因", "factories": ["工厂A"],
             "department": "", "customer_sender_id": "u1", "source_message_ids": ["m-batch"],
             "requirement_type": "requirement_candidate", "category": "troubleshooting",
             "urgency": "medium", "missing_information": [], "trigger_text": "库存分配总是有问题", "confidence": 0.9},
            {"problem_description": "导出功能一直报错，需要修复", "factories": ["工厂A"],
             "department": "", "customer_sender_id": "u1", "source_message_ids": ["m-batch"],
             "requirement_type": "requirement_candidate", "category": "troubleshooting",
             "urgency": "medium", "missing_information": [], "trigger_text": "导出功能也一直报错", "confidence": 0.9},
        ], summary="两个独立问题")

    monkeypatch.setattr(RequirementExtractor, "extract", fake_extract)
    resp = client.post("/api/messages", json={
        "source_message_id": "m-batch", "group_id": "g1", "group_name": "客户群",
        "sender_id": "u1", "sender_name": "客户A",
        "content": "库存分配总是有问题，另外导出功能也一直报错",
        "message_time": datetime.now(timezone.utc).isoformat()})
    assert resp.status_code == 200
    rows = client.get("/api/requirements?include_attachments=false").json()
    assert len(rows) == 2
    numbers = sorted(r["ticket_number"] for r in rows)
    assert numbers[0] != numbers[1]
    assert None not in numbers


def test_repair_never_moves_requirement_date_forward():
    """回归（需求单 #43 实证）：修复日期只许提前、无匹配时取最早候选。"""
    client = TestClient(app)
    _group_with_members(client)
    from app.models import MessageContext, Requirement, WechatMessage
    db = SessionLocal()
    group = db.query(Group).first()
    ctx = MessageContext(group_id=group.id, trigger_customer_id="u1",
                         first_message_time=datetime(2026, 10, 26, tzinfo=timezone.utc),
                         last_message_time=datetime(2026, 11, 5, tzinfo=timezone.utc))
    db.add(ctx); db.flush()
    from app.models import MessageContext
    for mid, moment in (("old-1", datetime(2026, 10, 26, 8, tzinfo=timezone.utc)),
                        ("new-1", datetime(2026, 11, 5, 8, 19, tzinfo=timezone.utc))):
        db.add(WechatMessage(
            source_message_id=mid, group_id=group.id, sender_id="u1",
            sender_name="客户A", sender_role="customer", message_type="text",
            content=f"交单报错问题 {mid}", message_time=moment,
            content_hash=mid))
    db.add(Requirement(
        context_id=ctx.id, problem_description="排查交单报错问题",
        factory="工厂A", department="", user_name="客户A",
        # 被旧 bug 推晚的日期
        requirement_date=datetime(2026, 11, 5, 8, 19, tzinfo=timezone.utc),
        first_reported_at=datetime(2026, 11, 5, 8, 19, tzinfo=timezone.utc),
        source_message_ids='["old-1", "new-1"]', status="detected"))
    db.commit(); db.close()

    from app.services import repair_requirement_dates
    db = SessionLocal()
    updated = repair_requirement_dates(db)
    db.commit(); db.close()

    db = SessionLocal()
    row = db.query(Requirement).first()
    assert row.requirement_date == datetime(2026, 10, 26, 8, 0)
    # 单一真值不变量
    assert row.first_reported_at.replace(tzinfo=None) == row.requirement_date.replace(tzinfo=None)
    db.close()


def test_durable_merge_carries_earlier_date(monkeypatch):
    """回归：持久合并吸收更早需求时，保留行日期取更早者。

    同时覆盖两个修复点：
    1. 被吸收行的更早 requirement_date 必须带回保留行（drop 变量修正）；
    2. first_reported_at 单一真值：恒等于 requirement_date。
    """
    from app.models import MessageContext
    from app.services import deduplicate_requirements

    with SessionLocal() as db:
        group = Group(wechat_group_id="gd", group_name="客户群", enabled=True)
        db.add(group); db.flush()
        ctx = MessageContext(group_id=group.id, trigger_customer_id="u1",
                             first_message_time=datetime(2026, 11, 3, tzinfo=timezone.utc),
                             last_message_time=datetime(2026, 11, 5, tzinfo=timezone.utc))
        db.add(ctx); db.flush()
        older = Requirement(context_id=ctx.id, problem_description="交单报错频繁出现",
            factory="工厂A", department="", user_name="客户A",
            requirement_date=datetime(2026, 11, 3, tzinfo=timezone.utc),
            first_reported_at=datetime(2026, 11, 3, tzinfo=timezone.utc),
            source_message_ids='["m-old"]')
        newer = Requirement(context_id=ctx.id,
            problem_description="客户希望安排一次会议沟通排查交单报错频繁出现的问题",
            factory="工厂A", department="", user_name="客户A",
            requirement_date=datetime(2026, 11, 5, tzinfo=timezone.utc),
            first_reported_at=datetime(2026, 11, 5, tzinfo=timezone.utc),
            source_message_ids='["m-new"]')
        db.add_all([older, newer]); db.commit()

        removed = deduplicate_requirements(db)
        assert removed == 1
        rows = db.query(Requirement).all()
        assert len(rows) == 1
        assert rows[0].requirement_date.replace(tzinfo=None) == datetime(2026, 11, 3, 0, 0)
        # 单一真值不变量：first_reported_at 恒等于 requirement_date
        assert rows[0].first_reported_at.replace(tzinfo=None) == rows[0].requirement_date.replace(tzinfo=None)
        db.close()


