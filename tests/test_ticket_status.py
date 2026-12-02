from datetime import datetime, timezone
import asyncio
from pathlib import Path

from sqlalchemy import select
from tempfile import TemporaryDirectory

from app.config import Settings
from app.db import Base, SessionLocal, engine
from app.jira_client import JiraBridgeError
from app.models import (
    Group,
    GroupMember,
    MessageContext,
    Requirement,
    RequirementJiraLink,
    RequirementObsidianLink,
    RequirementStatusUpdate,
    WechatMessage,
)
from app.obsidian_service import stage_requirement_for_obsidian
from app.services import _record_ticket_status_update
from app.ticket_statuses import detect_status, find_jira_keys, status_payload
from app.ticket_status_service import process_pending_ticket_status_updates


class FakeJiraBridge:
    def __init__(self):
        self.calls = []

    def update_issue(self, jira_key, description=None, summary=None, transition_name=None, comment_text=None, internal_contacts=None, issue_type=None, requirement_department=None, requirement_issue_type=None):
        self.calls.append((jira_key, description, summary, transition_name, comment_text))


def setup_function():
    assert str(engine.url).endswith("test_wechat_requirements.db")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


def test_official_status_catalog_and_safe_local_detection():
    payload = status_payload()
    assert len(payload) == 11
    assert {item["jira_name"] for item in payload} == {
        "New", "Waiting for support", "In progress", "Resolved", "Cancelled",
        "Awaiting user approval for transporting", "Waiting for issue recur",
        "Waiting for customer response", "Waiting for transporting to P",
        "Waiting for customer test", "Already transported to P",
    }
    assert find_jira_keys("请更新 OAS-496 状态") == ["OAS-496"]
    assert detect_status("OAS-496 已完成").status.key == "resolved"
    assert detect_status("还没有处理完成") is None
    assert detect_status("状态：待客户回复").status.key == "waiting_for_customer_response"
    assert detect_status("己经传P").status.key == "already_transported_to_p"


def test_customer_message_cannot_trigger_resolved_hard_rule():
    from app.llm import RequirementExtractor

    definition = next(item for item in status_payload() if item["key"] == "resolved")
    settings = Settings(_env_file=None, llm_base_url="", llm_api_key="")
    extractor = RequirementExtractor(settings)

    # A customer cannot move Resolved, even when the wording looks positive.
    result = asyncio.run(extractor.extract_ticket_status(
        content="测试通过了，这个问题已经解决。",
        requirement_summary="订单完成后库存未扣减",
        current_status="In progress",
        sender_role="customer",
    ))
    assert result is None


def test_staff_explicit_confirmation_can_trigger_resolved_hard_rule():
    from app.llm import RequirementExtractor

    settings = Settings(_env_file=None, llm_base_url="", llm_api_key="")
    extractor = RequirementExtractor(settings)
    result = asyncio.run(extractor.extract_ticket_status(
        content="问题已解决。",
        requirement_summary="订单完成后库存未扣减",
        current_status="In progress",
        sender_role="internal",
    ))
    assert result is not None
    assert result["status_key"] == "resolved"
    assert result["confidence"] >= settings.ticket_status_confidence_threshold


def test_message_creates_retryable_and_idempotent_jira_transition():
    with TemporaryDirectory() as vault:
        settings = Settings(
            llm_base_url="",
            obsidian_enabled=True,
            obsidian_vault_dir=vault,
            obsidian_ticket_dir="Tickets",
            obsidian_auto_sync=False,
        )
        db = SessionLocal()
        try:
            group = Group(wechat_group_id="g-status", group_name="状态群", enabled=True)
            db.add(group)
            db.flush()
            db.add(GroupMember(group_id=group.id, wechat_member_id="support", display_name="支持", role="internal"))
            moment = datetime(2026, 9, 22, 9, 0, tzinfo=timezone.utc).replace(tzinfo=None)
            context = MessageContext(
                group_id=group.id,
                trigger_customer_id="customer",
                first_message_time=moment,
                last_message_time=moment,
            )
            db.add(context)
            db.flush()
            requirement = Requirement(
                context_id=context.id,
                problem_description="订单完成后库存未扣减",
                factory="上海工厂",
                department="供应链部",
                user_name="客户甲",
                requirement_date=moment,
                source_message_ids='["status-source"]',
            )
            db.add(requirement)
            db.flush()
            jira_link = RequirementJiraLink(
                requirement_id=requirement.id,
                project_key="OAS",
                jira_key="OAS-496",
                jira_url="https://jira.example/browse/OAS-496",
                sync_token=f"WECHAT-REQ-{requirement.id}",
                status="synced",
                jira_status="In progress",
            )
            db.add(jira_link)
            db.flush()
            staged = stage_requirement_for_obsidian(db, requirement, settings)
            message = WechatMessage(
                source_message_id="status-update-1",
                group_id=group.id,
                sender_id="support",
                sender_name="支持",
                sender_role="internal",
                content="OAS-496 已完成",
                message_type="text",
                message_time=moment,
                content_hash="status-update-1",
            )
            db.add(message)
            db.flush()

            import asyncio
            update = asyncio.run(_record_ticket_status_update(db, group, message))

            assert update is not None
            assert update.status_key == "resolved"
            assert update.jira_status_name == "Resolved"
            assert update.state == "pending"
            assert "已识别 Jira 状态更新" in message.evaluation_reason
            assert asyncio.run(_record_ticket_status_update(db, group, message)).id == update.id

            bridge = FakeJiraBridge()
            result = process_pending_ticket_status_updates(db, settings, bridge)
            assert result["synced"] == 1
            assert bridge.calls[0][0] == "OAS-496"
            assert bridge.calls[0][3] == "Resolved"
            assert "微信状态更新" in bridge.calls[0][4]
            assert jira_link.jira_status == "Resolved"
            assert update.state == "synced"
            note = Path(staged["note_path"]).read_text(encoding="utf-8")
            assert "ticket_status: Resolved" in note
            assert "ticket_status_label: 已完成" in note

            again = process_pending_ticket_status_updates(db, settings, bridge)
            assert again["synced"] == 0
            assert len(bridge.calls) == 1
        finally:
            db.close()


def test_wechat_api_to_jira_status_queue_end_to_end(tmp_path, monkeypatch):
    """Simulate the live path without touching a real Jira instance."""
    from fastapi.testclient import TestClient

    from app.config import get_settings
    from app.main import app

    monkeypatch.setenv("LLM_BASE_URL", "")
    monkeypatch.setenv("OBSIDIAN_ENABLED", "true")
    monkeypatch.setenv("OBSIDIAN_VAULT_DIR", str(tmp_path))
    monkeypatch.setenv("OBSIDIAN_TICKET_DIR", "Tickets")
    monkeypatch.setenv("OBSIDIAN_AUTO_SYNC", "false")
    monkeypatch.setenv("TICKET_STATUS_AUTO_UPDATE", "true")
    monkeypatch.setenv("TICKET_STATUS_CONFIDENCE_THRESHOLD", "0.72")
    get_settings.cache_clear()
    settings = get_settings()
    client = TestClient(app)

    group = client.post("/api/groups", json={
        "wechat_group_id": "g-status-live",
        "group_name": "状态集成测试群",
        "enabled": True,
    }).json()
    assert group["id"]
    assert client.post(f"/api/groups/{group['id']}/members", json={
        "wechat_member_id": "customer-status", "display_name": "客户甲", "role": "customer"
    }).status_code == 200
    assert client.post(f"/api/groups/{group['id']}/members", json={
        "wechat_member_id": "support-status", "display_name": "支持同事", "role": "internal"
    }).status_code == 200

    moment = "2026-09-22T09:00:00+08:00"
    assert client.post("/api/messages", json={
        "source_message_id": "status-live-customer",
        "group_id": "g-status-live",
        "group_name": "状态集成测试群",
        "sender_id": "customer-status",
        "sender_name": "客户甲",
        "content": "无法导出报错，订单800123，请帮忙处理",
        "message_time": moment,
    }).status_code == 200

    requirements = client.get("/api/requirements").json()
    assert len(requirements) == 1
    requirement_id = requirements[0]["id"]

    db = SessionLocal()
    try:
        requirement = db.get(Requirement, requirement_id)
        assert requirement is not None
        db.add(RequirementJiraLink(
            requirement_id=requirement_id,
            project_key="OAS",
            jira_key="OAS-900",
            jira_url="https://jira.example/browse/OAS-900",
            sync_token=f"WECHAT-REQ-{requirement_id}",
            status="synced",
            jira_status="In progress",
        ))
        db.commit()
        staged = stage_requirement_for_obsidian(db, requirement, settings)
    finally:
        db.close()

    status_message = client.post("/api/messages", json={
        "source_message_id": "status-live-internal",
        "group_id": "g-status-live",
        "group_name": "状态集成测试群",
        "sender_id": "support-status",
        "sender_name": "支持同事",
        "content": "OAS-900 已完成",
        "message_time": "2026-09-22T09:08:00+08:00",
    })
    assert status_message.status_code == 200
    assert "已识别 Jira 状态更新：已完成 / Resolved" in status_message.json()["evaluation_reason"]

    negative_message = client.post("/api/messages", json={
        "source_message_id": "status-live-negative",
        "group_id": "g-status-live",
        "group_name": "状态集成测试群",
        "sender_id": "support-status",
        "sender_name": "支持同事",
        "content": "另一个问题还没解决，不要取消这个工单",
        "message_time": "2026-09-22T09:09:00+08:00",
    })
    assert negative_message.status_code == 200

    queue = client.get("/api/ticket-status-updates?state=pending").json()
    assert len(queue) == 1
    assert queue[0]["requirement_id"] == requirement_id
    assert queue[0]["jira_key"] == "OAS-900"
    assert queue[0]["status_key"] == "resolved"
    assert queue[0]["jira_status_name"] == "Resolved"
    assert queue[0]["state"] == "pending"

    bridge = FakeJiraBridge()
    db = SessionLocal()
    try:
        result = process_pending_ticket_status_updates(db, settings, bridge)
        assert result == {"synced": 1, "skipped": 0, "failed": 0, "errors": []}
    finally:
        db.close()

    assert bridge.calls[0][0] == "OAS-900"
    assert bridge.calls[0][3] == "Resolved"
    assert "微信状态更新: 已完成 / Resolved" in bridge.calls[0][4]
    assert "原话: OAS-900 已完成" in bridge.calls[0][4]

    visible = client.get("/api/requirements").json()[0]
    assert visible["jira"]["jira_key"] == "OAS-900"
    assert visible["jira"]["jira_status"] == "Resolved"
    assert visible["status_update"]["status_label"] == "已完成"
    assert visible["status_update"]["state"] == "synced"
    assert Path(staged["note_path"]).read_text(encoding="utf-8").count("ticket_status: Resolved") == 1

    # Re-processing the durable queue must not repeat the transition/comment.
    bridge2 = FakeJiraBridge()
    db = SessionLocal()
    try:
        assert process_pending_ticket_status_updates(db, settings, bridge2)["synced"] == 0
    finally:
        db.close()
    assert bridge2.calls == []


def test_discussion_backfill_infers_current_stage_and_queues_once(monkeypatch):
    from app.llm import RequirementExtractor
    from app.ticket_status_service import infer_requirement_statuses_from_discussion

    db = SessionLocal()
    try:
        group = Group(wechat_group_id="g-backfill", group_name="回填群", enabled=True)
        db.add(group); db.flush()
        moment = datetime(2026, 9, 22, 9, 0, tzinfo=timezone.utc).replace(tzinfo=None)
        context = MessageContext(
            group_id=group.id,
            trigger_customer_id="customer",
            first_message_time=moment,
            last_message_time=moment,
        )
        db.add(context); db.flush()
        requirement = Requirement(
            context_id=context.id,
            problem_description="库存未扣减",
            factory="工厂A",
            department="",
            user_name="客户甲",
            requirement_date=moment,
            source_message_ids='["m1", "m2"]',
            internal_reply_ids='["m3"]',
        )
        db.add(requirement); db.flush()
        db.add(RequirementJiraLink(
            requirement_id=requirement.id,
            project_key="OAS",
            jira_key="OAS-9001",
            sync_token=f"WECHAT-REQ-{requirement.id}",
            status="synced",
            jira_status="Waiting for support",
        ))
        messages = [
            ("m1", "customer", "这个库存没扣", moment),
            ("m2", "customer", "测试通过了，问题已经解决。", moment),
            ("m3", "internal", "问题已解决。", datetime(2026, 9, 22, 10, 0, tzinfo=timezone.utc).replace(tzinfo=None)),
        ]
        for source_id, role, content, occurred in messages:
            db.add(WechatMessage(
                source_message_id=source_id,
                group_id=group.id,
                sender_id=role,
                sender_name="内部同事" if role == "internal" else "客户甲",
                sender_role=role,
                content=content,
                message_time=occurred,
                content_hash=source_id,
            ))
        db.commit()

        async def fake_batch(self, items):
            assert items[0]["discussion"]
            return [{
                "id": items[0]["id"],
                "status_key": "resolved",
                "confidence": 0.94,
                "reason": "业务确认测试通过。",
            }]

        monkeypatch.setattr(
            RequirementExtractor,
            "classify_requirement_status_discussion_batch",
            fake_batch,
        )

        preview = infer_requirement_statuses_from_discussion(db, apply=False)
        assert preview["scanned"] == 1
        assert preview["proposals"][0]["status_key"] == "resolved"

        applied = infer_requirement_statuses_from_discussion(db, apply=True)
        assert applied["proposals"][0]["eligible"] is True
        update = db.scalar(select(RequirementStatusUpdate).where(
            RequirementStatusUpdate.requirement_id == requirement.id
        ))
        assert update is not None
        assert update.status_key == "resolved"
        assert update.state == "pending"

        again = infer_requirement_statuses_from_discussion(db, apply=True)
        assert again["proposals"] == []
    finally:
        db.close()


def test_discussion_backfill_rejects_resolved_without_staff_confirmation(monkeypatch):
    from app.llm import RequirementExtractor
    from app.ticket_status_service import infer_requirement_statuses_from_discussion

    db = SessionLocal()
    try:
        group = Group(wechat_group_id="g-hard-rule", group_name="硬规则群", enabled=True)
        db.add(group); db.flush()
        moment = datetime(2026, 9, 22, 9, 0, tzinfo=timezone.utc).replace(tzinfo=None)
        context = MessageContext(group_id=group.id, trigger_customer_id="customer", first_message_time=moment, last_message_time=moment)
        db.add(context); db.flush()
        requirement = Requirement(
            context_id=context.id, problem_description="库存未扣减", factory="工厂A", department="",
            user_name="客户甲", requirement_date=moment,
            source_message_ids='["customer-resolved"]',
        )
        db.add(requirement); db.flush()
        db.add(RequirementJiraLink(requirement_id=requirement.id, project_key="OAS", jira_key="OAS-9002",
                                   sync_token=f"WECHAT-REQ-{requirement.id}", status="synced", jira_status="In progress"))
        db.add(WechatMessage(
            source_message_id="customer-resolved", group_id=group.id, sender_id="customer",
            sender_name="客户甲", sender_role="customer", content="测试通过了，问题已经解决。",
            message_time=moment, content_hash="customer-resolved",
        ))
        db.commit()

        async def fake_batch(self, items):
            return [{"id": items[0]["id"], "status_key": "resolved", "confidence": 0.99, "reason": "客户确认解决"}]

        monkeypatch.setattr(RequirementExtractor, "classify_requirement_status_discussion_batch", fake_batch)
        result = infer_requirement_statuses_from_discussion(db, apply=False)
        assert result["proposals"] == []
        row = result["results"][0]
        assert row["eligible"] is False
        assert "缺少内部人员明确回复" in row["reason"]
    finally:
        db.close()


def test_unreachable_transition_stops_retry(monkeypatch):
    """工作流不可直达的目标状态：标记终态，不再无限重试。"""
    import app.ticket_status_service as svc

    db = SessionLocal()
    try:
        # 找到上一用例遗留的 pending 更新（或自造一条）
        from app.models import Group, MessageContext, Requirement, RequirementJiraLink
        group = Group(wechat_group_id="g-unreach", group_name="状态群", enabled=True)
        db.add(group)
        db.flush()
        ctx = MessageContext(group_id=group.id, trigger_customer_id="u1",
                             first_message_time=datetime.now(timezone.utc),
                             last_message_time=datetime.now(timezone.utc))
        db.add(ctx)
        db.flush()
        requirement = Requirement(
            context_id=ctx.id, problem_description="测试不可达转移", factory="工厂A",
            department="", user_name="客户A", status="confirmed",
            requirement_date=datetime.now(timezone.utc), source_message_ids="[]",
        )
        db.add(requirement)
        db.flush()
        link = RequirementJiraLink(
            requirement_id=requirement.id, project_key="OAS", jira_key="OAS-777",
            jira_status="Waiting for support", sync_token="t-unreach", status="synced",
        )
        db.add(link)
        db.flush()
        update = RequirementStatusUpdate(
            requirement_id=requirement.id, source_message_id="m-x:discussion",
            jira_key=link.jira_key, status_key="waiting_for_customer_test",
            jira_status_name="Waiting for customer test", status_label="待用户测试",
            confidence=0.9, evidence="e", reason="r", state="pending",
            message_time=datetime.now(timezone.utc),
        )
        db.add(update)
        db.commit()

        class UnreachableBridge(FakeJiraBridge):
            def update_issue(self, jira_key, description=None, **kwargs):
                from app.jira_client import JiraBridgeError
                raise JiraBridgeError("JIRA 服务无法更新工单（HTTP 400）：可用转移：In Progress; Resolved")

            def get_issue_detail(self, issue_key):
                return {"status": "Waiting for support"}

        class FakeSettings:
            jira_project_key = "OAS"
        bridge = UnreachableBridge()
        result = svc.process_pending_ticket_status_updates(db, FakeSettings(), bridge)
        db.refresh(update)
        assert update.state == "unreachable"
        assert "不可直达" in update.last_error

        # 第二轮：不再重试（不会再次自增 attempt / 不会再抛错）
        result2 = svc.process_pending_ticket_status_updates(db, FakeSettings(), bridge)
        db.refresh(update)
        assert update.state == "unreachable"
    finally:
        db.close()
