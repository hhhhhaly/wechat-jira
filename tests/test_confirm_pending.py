"""待人工确认的处置闭环：归并 / 确认独立。"""
import json
from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import get_settings
from app.db import Base, SessionLocal, engine
from app.main import app
from app.models import Group, MessageContext, Requirement, WechatMessage


def setup_function():
    assert str(engine.url).endswith("test_wechat_requirements.db")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    get_settings.cache_clear()


def _seed_pending_pair():
    """规范单 + 指向它的待确认单。"""
    db = SessionLocal()
    group = Group(wechat_group_id="g1", group_name="客户群", enabled=True)
    db.add(group)
    db.flush()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    ctx = MessageContext(group_id=group.id, trigger_customer_id="u1",
                         first_message_time=now, last_message_time=now)
    db.add(ctx)
    db.flush()

    def make(problem, status, related=None):
        mid = f"m{related or len(problem)}"
        db.add(WechatMessage(source_message_id=mid, group_id=group.id, sender_id="u1",
                             sender_name="客户A", sender_role="customer", content=problem,
                             message_type="text", message_time=now, content_hash=mid))
        db.flush()
        req = Requirement(context_id=ctx.id, problem_description=problem, factory="工厂A",
                          department="MFG", user_name="客户A", status=status,
                          requirement_date=now, source_message_ids=json.dumps([mid]),
                          related_requirement_id=related)
        db.add(req)
        db.flush()
        return req.id

    keep = make("工单发料时系统报错，提示没有匹配到预留行", "confirmed")
    drop = make("工单发料报错，预留行匹配不上，请协助处理", "pending_review", related=keep)
    db.commit()
    db.close()
    return keep, drop


def test_confirm_merge_migrates_and_deletes_pending():
    keep, drop = _seed_pending_pair()
    client = TestClient(app)
    resp = client.post(f"/api/requirements/{drop}/confirm-pending",
                       json={"decision": "merge"})
    assert resp.status_code == 200
    out = resp.json()
    assert out["action"] == "merged" and out["merged_into"] == keep

    db = SessionLocal()
    assert db.get(Requirement, drop) is None  # 待确认单已删除
    canonical = db.get(Requirement, keep)
    assert canonical.merge_count == 1
    assert "人工确认归并" in canonical.merge_reason
    assert "待确认：" not in canonical.problem_description  # 标记已清理
    # 2026-11 起：人工归并不再拼接描述，被并入表述保存在 merge_reason 审计中
    assert "并入相似描述" in canonical.merge_reason
    assert "预留行匹配不上" in canonical.merge_reason
    db.close()


def test_confirm_standalone_promotes_to_confirmed():
    keep, drop = _seed_pending_pair()
    client = TestClient(app)
    resp = client.post(f"/api/requirements/{drop}/confirm-pending",
                       json={"decision": "standalone"})
    assert resp.status_code == 200
    out = resp.json()
    assert out["action"] == "standalone"

    db = SessionLocal()
    row = db.get(Requirement, drop)
    assert row.status == "confirmed"
    assert row.related_requirement_id is None      # 独立确认后清空关联（离开问题族）
    assert "独立需求" in row.decision_note
    assert str(keep) in row.decision_note          # 原疑似关联记录在案
    assert db.get(Requirement, keep) is not None   # 原单不受影响
    db.close()


def test_confirm_rejects_invalid_decision():
    keep, drop = _seed_pending_pair()
    client = TestClient(app)
    resp = client.post(f"/api/requirements/{drop}/confirm-pending",
                       json={"decision": "nonsense"})
    assert resp.status_code == 400
    # 非 pending 状态不可处置
    resp = client.post(f"/api/requirements/{keep}/confirm-pending",
                       json={"decision": "merge"})
    assert resp.status_code == 200
    assert resp.json()["changed"] is False


def test_merge_survives_jira_retirement_failure(monkeypatch):
    """Jira 暂停/掉线时撤销重复工单失败，本地归并必须照常完成。"""
    from app.jira_client import JiraBridgeClient, JiraBridgeError
    from app.models import RequirementJiraLink

    keep, drop = _seed_pending_pair()
    db = SessionLocal()
    db.add(RequirementJiraLink(requirement_id=keep, project_key="OAS",
                               sync_token="WECHAT-REQ-KEEP", jira_key="OAS-1",
                               status="synced"))
    db.add(RequirementJiraLink(requirement_id=drop, project_key="OAS",
                               sync_token="WECHAT-REQ-DROP", jira_key="OAS-2",
                               status="synced"))
    db.commit()
    db.close()

    def boom(self, key):
        raise JiraBridgeError("试用期 Jira 建单已暂停（OBSIDIAN_JIRA_PAUSE=true）")

    monkeypatch.setattr(JiraBridgeClient, "delete_issue", boom)

    client = TestClient(app)
    resp = client.post(f"/api/requirements/{drop}/confirm-pending",
                       json={"decision": "merge"})
    assert resp.status_code == 200
    assert resp.json()["action"] == "merged"
    db = SessionLocal()
    assert db.get(Requirement, drop) is None
    remaining = db.scalar(select(RequirementJiraLink).where(
        RequirementJiraLink.requirement_id == drop))
    assert remaining is None
    assert db.get(Requirement, keep) is not None
    db.close()


def test_merge_skips_retirement_without_jira_key(monkeypatch):
    """drop 单没有 jira_key（从未建单成功）时不应触碰 Jira 桥接。"""
    from app.jira_client import JiraBridgeClient
    from app.models import RequirementJiraLink

    keep, drop = _seed_pending_pair()
    db = SessionLocal()
    db.add(RequirementJiraLink(requirement_id=keep, project_key="OAS",
                               sync_token="WECHAT-REQ-KEEP", jira_key=None,
                               status="failed"))
    db.add(RequirementJiraLink(requirement_id=drop, project_key="OAS",
                               sync_token="WECHAT-REQ-DROP", jira_key=None,
                               status="failed"))
    db.commit()
    db.close()

    def forbidden(self, key):
        raise AssertionError("无 jira_key 时不应调用 delete_issue")

    monkeypatch.setattr(JiraBridgeClient, "delete_issue", forbidden)

    client = TestClient(app)
    resp = client.post(f"/api/requirements/{drop}/confirm-pending",
                       json={"decision": "merge"})
    assert resp.status_code == 200
    assert resp.json()["action"] == "merged"
    db = SessionLocal()
    assert db.get(Requirement, drop) is None
    db.close()
