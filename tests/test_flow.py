from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import Base, SessionLocal, engine
from app.jira_client import jira_sync_needed
from app.main import app
from app.models import Requirement


def setup_function():
    assert str(engine.url).endswith("test_wechat_requirements.db")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    get_settings.cache_clear()


def test_ingest_customer_message_creates_requirement():
    client = TestClient(app)
    group = client.post("/api/groups", json={"wechat_group_id": "g1", "group_name": "客户群", "enabled": True}).json()
    client.post(f"/api/groups/{group['id']}/members", json={"wechat_member_id": "u1", "display_name": "客户A", "role": "customer"})
    response = client.post("/api/messages", json={"source_message_id": "m1", "group_id": "g1", "group_name": "客户群", "sender_id": "u1", "sender_name": "客户A", "content": "希望增加批量导出功能", "message_time": datetime.now(timezone.utc).isoformat()})
    assert response.status_code == 200
    requirements = client.get("/api/requirements").json()
    assert len(requirements) == 1
    assert requirements[0]["factory"] == "工厂A"
    assert requirements[0]["department"] == ""
    assert requirements[0]["user_name"] == "客户A"


def test_internal_message_is_saved_but_does_not_trigger():
    client = TestClient(app)
    group = client.post("/api/groups", json={"wechat_group_id": "g1", "group_name": "客户群", "enabled": True}).json()
    client.post(f"/api/groups/{group['id']}/members", json={"wechat_member_id": "u2", "display_name": "同事", "role": "internal"})
    response = client.post("/api/messages", json={"source_message_id": "m2", "group_id": "g1", "group_name": "客户群", "sender_id": "u2", "sender_name": "同事", "content": "我来确认一下", "message_time": datetime.now(timezone.utc).isoformat()})
    assert response.status_code == 200
    assert len(client.get("/api/messages").json()) == 1
    assert client.get("/api/requirements").json() == []


def test_incremental_requirement_keeps_customer_message_time_and_deduplicates():
    client = TestClient(app)
    group = client.post("/api/groups", json={"wechat_group_id": "g1", "group_name": "客户群", "enabled": True}).json()
    client.post(f"/api/groups/{group['id']}/members", json={"wechat_member_id": "u1", "display_name": "客户A", "role": "customer"})
    first_time = datetime(2026, 9, 3, 1, 10, tzinfo=timezone.utc)
    second_time = datetime(2026, 9, 3, 1, 12, tzinfo=timezone.utc)
    client.post("/api/messages", json={"source_message_id": "m1", "group_id": "g1", "group_name": "客户群", "sender_id": "u1", "sender_name": "客户A", "content": "无法导出报错", "message_time": first_time.isoformat()})
    client.post("/api/messages", json={"source_message_id": "m2", "group_id": "g1", "group_name": "客户群", "sender_id": "u1", "sender_name": "客户A", "content": "无法导出报错，页面提示权限不足", "message_time": second_time.isoformat()})
    requirements = client.get("/api/requirements").json()
    assert len(requirements) == 1
    assert requirements[0]["requirement_date"].startswith("2026-09-03T09:10:00")


def test_same_topic_merges_but_distinct_topics_split_and_ack_is_ignored():
    client = TestClient(app)
    group = client.post("/api/groups", json={"wechat_group_id": "g1", "group_name": "客户群", "enabled": True}).json()
    client.post(f"/api/groups/{group['id']}/members", json={"wechat_member_id": "u1", "display_name": "客户A", "role": "customer"})
    base = datetime(2026, 9, 3, 1, 10, tzinfo=timezone.utc)
    messages = [
        ("m1", "页面一直转圈，无法导出", 0),
        ("m2", "导出时还是一直转圈，今天都这样", 2),
        ("m3", "拣货标签没有 SN，帮忙看下", 3),
        ("m4", "好的", 4),
    ]
    for source_id, content, minutes in messages:
        response = client.post("/api/messages", json={"source_message_id": source_id, "group_id": "g1", "group_name": "客户群", "sender_id": "u1", "sender_name": "客户A", "content": content, "message_time": (base.replace(minute=base.minute + minutes)).isoformat()})
        assert response.status_code == 200
    requirements = client.get("/api/requirements").json()
    assert len(requirements) == 2
    assert any("转圈" in item["problem_description"] and len(item["source_message_ids"]) >= 2 for item in requirements)
    assert any("SN" in item["problem_description"] for item in requirements)
    assert all(item["requirement_type"] == "requirement_candidate" for item in requirements)


def test_how_to_operate_is_consultation_and_jira_sync_candidate():
    client = TestClient(app)
    group = client.post("/api/groups", json={"wechat_group_id": "g1", "group_name": "客户群", "enabled": True}).json()
    client.post(f"/api/groups/{group['id']}/members", json={"wechat_member_id": "u1", "display_name": "客户A", "role": "customer"})
    response = client.post("/api/messages", json={"source_message_id": "m1", "group_id": "g1", "group_name": "客户群", "sender_id": "u1", "sender_name": "客户A", "content": "这个功能怎么操作和设置？", "message_time": datetime.now(timezone.utc).isoformat()})
    assert response.status_code == 200
    requirements = client.get("/api/requirements").json()
    assert len(requirements) == 1
    assert requirements[0]["requirement_type"] == "consultation"
    with SessionLocal() as db:
        requirement = db.get(Requirement, requirements[0]["id"])
        assert requirement is not None
        assert jira_sync_needed(db, requirement)


def test_mention_role_gate_and_internal_context():
    client = TestClient(app)
    group = client.post("/api/groups", json={"wechat_group_id": "g1", "group_name": "客户群", "enabled": True}).json()
    client.post(f"/api/groups/{group['id']}/members", json={"wechat_member_id": "customer", "display_name": "客户A", "role": "customer"})
    client.post(f"/api/groups/{group['id']}/members", json={"wechat_member_id": "internal", "display_name": "内部B", "role": "internal"})
    client.post(f"/api/groups/{group['id']}/members", json={"wechat_member_id": "other", "display_name": "其他C", "role": "other"})
    base = datetime(2026, 9, 3, 1, 10, tzinfo=timezone.utc)
    def send(source_id, sender_id, sender_name, content, offset):
        return client.post("/api/messages", json={"source_message_id": source_id, "group_id": "g1", "group_name": "客户群", "sender_id": sender_id, "sender_name": sender_name, "content": content, "message_time": (base.replace(minute=base.minute + offset)).isoformat()})
    # 门禁放宽后：客户消息无论艾特谁都进入评估，真实问题第一条就应建单
    assert send("m-other", "customer", "客户A", "@其他C 库存分配报错", 0).status_code == 200
    requirements = client.get("/api/requirements").json()
    assert len(requirements) == 1
    assert send("m-customer", "customer", "客户A", "@客户A 库存分配报错", 1).status_code == 200
    assert send("m-internal", "customer", "客户A", "@其他C @内部B 库存分配报错", 2).status_code == 200
    assert send("m-reply", "internal", "内部B", "已经确认是 WMS 分配规则问题", 3).status_code == 200
    requirements = client.get("/api/requirements").json()
    assert requirements[0]["internal_reply_ids"] == ["m-reply"]
    messages = client.get("/api/messages?include_attachments=false").json()
    by_id = {item["source_message_id"]: item for item in messages}
    assert by_id["m-other"]["evaluation_reason"] == "艾特非内部成员，仍进入语义评估"
    assert by_id["m-reply"]["evaluation_reason"].startswith("已作为 需求单 #")


def test_unknown_mention_is_still_evaluated():
    client = TestClient(app)
    group = client.post("/api/groups", json={"wechat_group_id": "g1", "group_name": "客户群", "enabled": True}).json()
    client.post(f"/api/groups/{group['id']}/members", json={"wechat_member_id": "customer", "display_name": "客户A", "role": "customer"})
    response = client.post("/api/messages", json={"source_message_id": "m-unknown", "group_id": "g1", "group_name": "客户群", "sender_id": "customer", "sender_name": "客户A", "content": "@不存在的人 库存分配报错", "message_time": datetime.now(timezone.utc).isoformat()})
    assert response.status_code == 200
    # 门禁放宽：艾特未识别不再拦截，真实问题应被捕捉
    assert len(client.get("/api/requirements").json()) == 1
    message = client.get("/api/messages?include_attachments=false").json()[0]
    assert message["mention_status"] == "unrecognized"
    assert "艾特对象未识别，仍进入语义评估" in message["evaluation_reason"]


def test_same_business_number_merges_across_days_and_resolved_issue_recurs():
    client = TestClient(app)
    group = client.post("/api/groups", json={"wechat_group_id": "g1", "group_name": "客户群", "enabled": True}).json()
    client.post(f"/api/groups/{group['id']}/members", json={"wechat_member_id": "u1", "display_name": "客户A", "role": "customer"})
    base = datetime(2026, 9, 1, 1, 10, tzinfo=timezone.utc)
    def send(source_id, content, moment):
        return client.post("/api/messages", json={"source_message_id": source_id, "group_id": "g1", "group_name": "客户群", "sender_id": "u1", "sender_name": "客户A", "content": content, "message_time": moment.isoformat()})
    send("m1", "订单 6000222157 已完成但是库存没有扣减，帮忙看下", base)
    send("m2", "6000222157 库存还是没有扣减，麻烦继续看下", base + timedelta(days=5))
    requirements = client.get("/api/requirements").json()
    assert len(requirements) == 1
    assert set(requirements[0]["source_message_ids"]) == {"m1", "m2"}
    assert requirements[0]["merge_count"] >= 1
    with SessionLocal() as db:
        requirement = db.get(Requirement, requirements[0]["id"])
        requirement.status = "resolved"
        db.commit()
    send("m3", "6000222157 今天又出现库存不扣减，帮忙处理", base + timedelta(days=8))
    requirements = client.get("/api/requirements").json()
    assert len(requirements) == 2
    recurrence = next(item for item in requirements if item["id"] != requirements[-1]["id"] or item["related_requirement_id"] is not None)
    assert any(item["related_requirement_id"] is not None for item in requirements)


def test_auto_merge_does_not_concatenate_descriptions():
    """回归（生产库 18/32 条含 " | " 实证）：合并保留单一 canonical 描述，不再拼接。"""
    client = TestClient(app)
    group = client.post("/api/groups", json={"wechat_group_id": "g1", "group_name": "客户群", "enabled": True}).json()
    client.post(f"/api/groups/{group['id']}/members", json={"wechat_member_id": "u1", "display_name": "客户A", "role": "customer"})
    base = datetime(2026, 9, 3, 1, 10, tzinfo=timezone.utc)
    client.post("/api/messages", json={"source_message_id": "m1", "group_id": "g1", "group_name": "客户群", "sender_id": "u1", "sender_name": "客户A", "content": "TSP20260001 导出失败", "message_time": base.isoformat()})
    client.post("/api/messages", json={"source_message_id": "m2", "group_id": "g1", "group_name": "客户群", "sender_id": "u1", "sender_name": "客户A", "content": "TSP20260001 导出失败，页面提示权限不足", "message_time": (base + timedelta(minutes=2)).isoformat()})
    requirements = client.get("/api/requirements").json()
    assert len(requirements) == 1
    assert " | " not in requirements[0]["problem_description"]
    assert "权限不足" in requirements[0]["problem_description"]
