"""角色实时更正必须立即影响已识别需求和历史回放。"""
from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import get_settings
from app.db import Base, SessionLocal, engine
from app.main import app
from app.models import Group, GroupMember, MessageContext, Requirement, WechatMessage


def setup_function():
    assert str(engine.url).endswith("test_wechat_requirements.db")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    get_settings.cache_clear()


def _client():
    client = TestClient(app)
    client.post("/api/groups", json={
        "wechat_group_id": "g1", "group_name": "客户群", "enabled": True,
    })
    return client


def _seed_requirement(group_id: int, trigger_id: str, trigger_name: str,
                      source_ids: list[str], user_name: str) -> None:
    with SessionLocal() as db:
        context = MessageContext(
            group_id=group_id,
            trigger_customer_id=trigger_id,
            first_message_time=datetime(2026, 1, 1, tzinfo=timezone.utc),
            last_message_time=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        db.add(context)
        db.flush()
        db.add(Requirement(
            context_id=context.id,
            problem_description="系统导出一直转圈，希望排查",
            factory="工厂A", department="IT",
            user_name=user_name,
            requirement_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
            source_message_ids=__import__("json").dumps(source_ids, ensure_ascii=False),
            ticket_number=1,
        ))
        for index, source_id in enumerate(source_ids):
            db.add(WechatMessage(
                source_message_id=source_id,
                group_id=group_id,
                sender_id=trigger_id if index == 0 else "wxid_wang",
                sender_name=trigger_name if index == 0 else "王箫航",
                sender_role="customer",
                content="系统导出一直转圈，希望排查",
                content_hash=f"{source_id}:hash",
                message_type="text",
                message_time=datetime(2026, 1, 1, tzinfo=timezone.utc),
            ))
        db.commit()


def test_customer_to_internal_marks_direct_requirements_and_messages():
    client = _client()
    _seed_requirement(1, "u1", "客户A", ["m1"], "客户A")
    client.post("/api/groups/1/members", json={
        "wechat_member_id": "u1", "display_name": "客户A", "role": "customer", "enabled": True,
    })

    resp = client.post("/api/groups/1/members", json={
        "wechat_member_id": "u1", "display_name": "客户A", "role": "internal", "enabled": True,
    })
    assert resp.status_code == 200

    with SessionLocal() as db:
        req = db.scalar(select(Requirement))
        assert req.requirement_type == "user_error"
        assert "role_change" in req.decision_note
        assert db.scalar(select(WechatMessage)).sender_role == "internal"


def test_unknown_to_internal_sweeps_previous_requirement():
    client = _client()
    _seed_requirement(1, "u1", "客户A", ["m1"], "客户A")
    with SessionLocal() as db:
        db.add(GroupMember(
            group_id=1, wechat_member_id="u1", display_name="客户A",
            role="unknown", enabled=True,
        ))
        db.commit()

    resp = client.post("/api/groups/1/members", json={
        "wechat_member_id": "u1", "display_name": "客户A", "role": "internal", "enabled": True,
    })
    assert resp.status_code == 200
    with SessionLocal() as db:
        assert db.scalar(select(Requirement)).requirement_type == "user_error"


def test_internal_contribution_is_matched_even_when_another_customer_triggered():
    """需求触发人是客户A，但吸收了王箫航的消息：王改内部后也必须追溯。"""
    client = _client()
    _seed_requirement(1, "u1", "客户A", ["m1", "m2"], "客户A")
    client.post("/api/groups/1/members", json={
        "wechat_member_id": "wxid_wang", "display_name": "王箫航", "role": "unknown", "enabled": True,
    })

    resp = client.post("/api/groups/1/members", json={
        "wechat_member_id": "wxid_wang", "display_name": "王箫航", "role": "internal", "enabled": True,
    })
    assert resp.status_code == 200

    with SessionLocal() as db:
        req = db.scalar(select(Requirement))
        assert req.requirement_type == "user_error"
        roles = {m.sender_id: m.sender_role for m in db.scalars(select(WechatMessage)).all()}
        assert roles["wxid_wang"] == "internal"
        assert roles["u1"] == "customer"
