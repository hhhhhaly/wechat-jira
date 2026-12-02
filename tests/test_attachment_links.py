from datetime import datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import Base, SessionLocal, engine
from app.main import app
from app.models import Group, MessageContext, Requirement, WechatAttachment, WechatMessage
from app.services import rebuild_requirement_attachment_candidates


def setup_function():
    assert str(engine.url).endswith("test_wechat_requirements.db")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


def test_attachment_links_are_narrow_and_manually_decidable():
    db = SessionLocal()
    moment = datetime(2026, 9, 3, 10, 0)
    group = Group(wechat_group_id="g-attachments", group_name="附件群", enabled=True)
    db.add(group)
    db.flush()
    context = MessageContext(
        group_id=group.id,
        trigger_customer_id="customer-1",
        first_message_time=moment,
        last_message_time=moment,
    )
    source = WechatMessage(
        source_message_id="source", group_id=group.id, sender_id="customer-1",
        sender_name="客户甲", sender_role="customer", content="导出失败，见截图",
        message_type="text", message_time=moment, content_hash="source",
    )
    nearby = WechatMessage(
        source_message_id="nearby", group_id=group.id, sender_id="customer-1",
        sender_name="客户甲", sender_role="customer", content="补充附件",
        message_type="file", message_time=moment + timedelta(minutes=3), content_hash="nearby",
    )
    other_customer = WechatMessage(
        source_message_id="other", group_id=group.id, sender_id="customer-2",
        sender_name="客户乙", sender_role="customer", content="我的文件",
        message_type="file", message_time=moment + timedelta(minutes=1), content_hash="other",
    )
    db.add_all([context, source, nearby, other_customer])
    db.flush()
    direct_attachment = WechatAttachment(message_id=source.id, attachment_type="image", file_name="error.png", ocr_text="导出报错")
    nearby_attachment = WechatAttachment(message_id=nearby.id, attachment_type="file", file_name="details.xlsx")
    unrelated_attachment = WechatAttachment(message_id=other_customer.id, attachment_type="file", file_name="other.xlsx")
    requirement = Requirement(
        context_id=context.id, problem_description="导出失败，见截图", factory="工厂A",
        department="MFG", user_name="客户甲", requirement_date=moment,
        confidence=0.8, source_message_ids='["source"]',
    )
    db.add_all([direct_attachment, nearby_attachment, unrelated_attachment, requirement])
    db.flush()

    counts = rebuild_requirement_attachment_candidates(db, requirement)
    db.commit()
    assert counts == {"confirmed": 1, "candidates": 1}

    client = TestClient(app)
    response = client.get("/api/requirements")
    assert response.status_code == 200
    body = response.json()[0]
    assert [item["id"] for item in body["attachments"]] == [direct_attachment.id]
    assert [item["id"] for item in body["attachment_candidates"]] == [nearby_attachment.id]
    assert unrelated_attachment.id not in {
        item["id"] for item in body["attachments"] + body["attachment_candidates"]
    }

    response = client.patch(
        f"/api/requirements/{requirement.id}/attachment-links/{nearby_attachment.id}",
        json={"state": "rejected", "reason": "与导出问题无关"},
    )
    assert response.status_code == 200
    assert response.json()["decision_source"] == "manual"
    body = client.get("/api/requirements").json()[0]
    assert body["attachment_candidates"] == []
    db.close()


def test_confirming_attachment_clears_sibling_candidates():
    """确认关联后，同一附件在其他需求上的规则候选应一并清理（问题族去重）。"""
    db = SessionLocal()
    moment = datetime(2026, 11, 18, 9, 0)
    group = Group(wechat_group_id="g-family", group_name="问题族群", enabled=True)
    db.add(group)
    db.flush()
    context = MessageContext(
        group_id=group.id,
        trigger_customer_id="customer-1",
        first_message_time=moment,
        last_message_time=moment,
    )
    image_message = WechatMessage(
        source_message_id="img-msg", group_id=group.id, sender_id="customer-1",
        sender_name="客户甲", sender_role="customer", content="[图片]",
        message_type="image", message_time=moment, content_hash="img",
    )
    db.add_all([context, image_message])
    db.flush()
    attachment = WechatAttachment(
        message_id=image_message.id, attachment_type="image",
        file_name="shot.png", processing_status="pending",
    )
    root_req = Requirement(
        context_id=context.id, problem_description="JOB下不去", factory="工厂A",
        department="IT", user_name="客户甲", requirement_date=moment,
        confidence=0.8, source_message_ids='["img-msg"]',
    )
    child_req = Requirement(
        context_id=context.id, problem_description="JOB下不去-补库后仍异常", factory="工厂A",
        department="IT", user_name="客户甲", requirement_date=moment,
        confidence=0.8, source_message_ids='["img-msg"]',
    )
    db.add_all([attachment, root_req, child_req])
    db.flush()
    from app.models import RequirementAttachmentLink
    db.add(RequirementAttachmentLink(
        requirement_id=root_req.id, attachment_id=attachment.id,
        state="candidate", confidence=0.8, reason="同族上下文",
        decision_source="rule",
    ))
    db.add(RequirementAttachmentLink(
        requirement_id=child_req.id, attachment_id=attachment.id,
        state="candidate", confidence=0.8, reason="同族上下文",
        decision_source="rule",
    ))
    db.commit()

    client = TestClient(app)
    response = client.patch(
        f"/api/requirements/{child_req.id}/attachment-links/{attachment.id}",
        json={"state": "confirmed"},
    )
    assert response.status_code == 200

    links = {
        row.requirement_id: row.state
        for row in db.scalars(
            select(RequirementAttachmentLink).where(
                RequirementAttachmentLink.attachment_id == attachment.id
            )
        ).all()
    }
    assert links[child_req.id] == "confirmed"
    assert links[root_req.id] == "rejected"
    db.close()
