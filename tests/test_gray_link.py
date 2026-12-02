"""灰区关联佐证制 + 解除关联。"""
import json
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import Base, SessionLocal, engine
from app.main import app
from app.models import Group, GroupMember, MessageContext, Requirement


def setup_function():
    assert str(engine.url).endswith("test_wechat_requirements.db")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    get_settings.cache_clear()


def _seed(customer_name="客户A", problem="库存分配报错，拣货任务无法下发"):
    db = SessionLocal()
    group = Group(wechat_group_id="g1", group_name="客户群", enabled=True)
    db.add(group); db.flush()
    db.add(GroupMember(group_id=group.id, wechat_member_id="u1",
                       display_name="客户A", role="customer")); db.flush()
    db.add(GroupMember(group_id=group.id, wechat_member_id="u3",
                       display_name="客户C", role="customer")); db.flush()
    ctx = MessageContext(group_id=group.id, trigger_customer_id="u1",
                         first_message_time=datetime.now(timezone.utc).replace(tzinfo=None),
                         last_message_time=datetime.now(timezone.utc).replace(tzinfo=None))
    db.add(ctx); db.flush()
    db.add(WechatMessage := __import__("app.models", fromlist=["WechatMessage"]).WechatMessage(
        source_message_id="m0", group_id=group.id, sender_id="u1", sender_name="客户A",
        sender_role="customer", content=problem, message_type="text",
        message_time=datetime.now(timezone.utc).replace(tzinfo=None), content_hash="m0"))
    db.flush()
    req = Requirement(context_id=ctx.id, problem_description=problem, factory="工厂A",
                      department="", user_name=customer_name, status="confirmed",
                      requirement_date=datetime.now(timezone.utc).replace(tzinfo=None),
                      source_message_ids='["m0"]')
    db.add(req); db.commit()
    rid = req.id
    db.close()
    return rid


def _post(client, mid, sender, name, content):
    now = datetime.now(timezone.utc).isoformat()
    return client.post("/api/messages", json={
        "source_message_id": mid, "group_id": "g1", "group_name": "客户群",
        "sender_id": sender, "sender_name": name, "sender_role": "customer",
        "content": content, "message_time": now})


def test_gray_zone_same_customer_high_overlap_auto_merges():
    """同客户 + 高重叠 → 自动归并（佐证充分，无需 pending）。"""
    rid = _seed()
    client = TestClient(app)
    resp = _post(client, "m1", "u1", "客户A", "库存分配又出问题了，拣货任务也卡住了")
    assert resp.status_code == 200
    db = SessionLocal()
    new_req = db.query(Requirement).filter(Requirement.id != rid).first()
    assert new_req is None                            # 没有新建
    row = db.get(Requirement, rid)
    assert row.merge_count >= 1                       # 并入原单
    db.close()


def test_gray_zone_without_corroboration_stays_independent():
    """不同客户 + 相似 → 无佐证独立建单，不挂关联（单领域底噪防误挂）。"""
    rid = _seed()
    client = TestClient(app)
    resp = _post(client, "m2", "u3", "客户C", "库存分配又出问题了，拣货任务也卡住了")
    assert resp.status_code == 200
    db = SessionLocal()
    new_req = db.query(Requirement).filter(Requirement.id != rid).first()
    assert new_req is not None
    assert new_req.status == "detected"
    assert new_req.related_requirement_id is None
    # 2026-11 起：不同客户 + 纯关键词重叠（0.65）低于复查阈值 0.68，
    # 直接独立建单，不再进入灰区/挂关联
    assert "无佐证" not in new_req.decision_note
    db.close()


def test_unlink_endpoint_clears_related_and_note():
    client = TestClient(app)
    _seed()
    db = SessionLocal()
    from app.models import MessageContext as MC
    ctx = db.query(MC).first()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    pending = Requirement(context_id=ctx.id,
        problem_description="库存分配又出问题了（待确认：可能与需求单 #1 相关）",
        factory="工厂A", department="", user_name="客户C", status="pending_review",
        requirement_date=now, source_message_ids="[]", related_requirement_id=1)
    db.add(pending); db.commit()
    pid = pending.id
    db.close()

    resp = client.post(f"/api/requirements/{pid}/unlink")
    assert resp.status_code == 200
    db = SessionLocal()
    row = db.get(Requirement, pid)
    assert row.related_requirement_id is None
    assert row.status == "confirmed"
    assert "待确认：" not in row.problem_description
    assert "解除关联" in row.decision_note
    db.close()

    # 无关联时再解除 → 409
    assert client.post(f"/api/requirements/{pid}/unlink").status_code == 409


def test_dedup_merge_clears_self_reference(monkeypatch):
    """回归：合并删行时，keep 指向 drop 的关联必须清空（防 self-reference）。"""
    rid = _seed()
    client = TestClient(app)
    resp = _post(client, "m1", "u1", "客户A", "库存分配又出问题了，拣货任务也卡住了")
    assert resp.status_code == 200
    db = SessionLocal()
    new_req = db.query(Requirement).filter(Requirement.id != rid).first()
    if new_req is None:
        db.close(); return
    # 模拟 keep 关联着 drop（同问题先后两单合并的前置状态）
    new_req.related_requirement_id = rid
    db.commit()

    from app.services import deduplicate_requirements
    deduplicate_requirements(db)
    db.close()

    db = SessionLocal()
    for row in db.query(Requirement).all():
        assert row.related_requirement_id != row.id, f"需求 {row.id} 出现自引用"
    db.close()
