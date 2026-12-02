"""操作问题（user_error）自动判定与 Jira 单删除。"""
import json
from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import get_settings
from app.db import Base, SessionLocal, engine
from app.main import app
from app.models import Group, Requirement, RequirementJiraLink, UserErrorCase, WechatMessage
import app.jira_client as jira_client


class FakeJiraBridge:
    def __init__(self):
        self.created, self.deleted = [], []

    def find_issue_by_marker(self, project_key, marker):
        return None

    def create_issue(self, project_key, summary, description, issue_type, **kwargs):
        key = f"OAS-{900 + len(self.created)}"
        self.created.append(key)
        return {"key": key, "url": f"https://jira.example/{key}"}

    def update_issue(self, jira_key, description, **kwargs):
        pass


class FakeDeleteBridge(FakeJiraBridge):
    def delete_issue(self, issue_key):
        self.deleted.append(issue_key)
        return {"ok": True}


def setup_function():
    assert str(engine.url).endswith("test_wechat_requirements.db")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    get_settings.cache_clear()


def _seed_with_ticket(client):
    client.post("/api/groups", json={"wechat_group_id": "g1", "group_name": "客户群", "enabled": True})
    client.post("/api/groups/1/members", json={"wechat_member_id": "u1", "display_name": "客户A", "role": "customer"})
    client.post("/api/groups/1/members", json={"wechat_member_id": "u2", "display_name": "支持", "role": "internal"})
    import uuid
    mid = f"m1-{uuid.uuid4().hex[:8]}"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db = SessionLocal()
    from app.models import MessageContext
    db.add(MessageContext(group_id=1, trigger_customer_id="u1",
                          first_message_time=now, last_message_time=now))
    db.flush()
    db.add(WechatMessage(source_message_id=mid, group_id=1, sender_id="u1",
                         sender_name="客户A", sender_role="customer",
                         content="带SN的，要求输入制造编码，我填写的SN号，但还是不行",
                         message_type="text", message_time=now, content_hash=mid))
    db.flush()
    db.add(Requirement(context_id=1, problem_description="客户在带SN的作业场景中填了SN号导致报错",
                       factory="工厂A", department="", user_name="客户A", status="confirmed",
                       requirement_date=now, source_message_ids='["m1"]'))
    db.commit()
    rid = db.query(Requirement).first().id
    db.close()
    return rid


def _add_jira_link(rid):
    db = SessionLocal()
    db.add(RequirementJiraLink(requirement_id=rid, project_key="OAS", jira_key="OAS-703",
                               jira_status="Waiting for support", sync_token=f"t{rid}", status="synced"))
    db.commit()
    db.close()


def test_internal_reply_keyword_auto_marks_user_error(monkeypatch):
    """内部回复命中操作问题关键词 → 自动改类型 + 删除已建 Jira 单 + 记案例。"""
    client = TestClient(app)
    rid = _seed_with_ticket(client)
    _add_jira_link(rid)

    deleted_keys = []
    monkeypatch.setattr(jira_client, "delete_issue_via_bridge",
                        lambda key, settings=None: (deleted_keys.append(key) or (True, "")))

    now = datetime.now(timezone.utc).isoformat()
    client.post("/api/messages", json={"source_message_id": "m2", "group_id": "g1", "group_name": "客户群",
        "sender_id": "u2", "sender_name": "支持", "sender_role": "internal",
        "content": "查过了，是物料主数据没维护好，教客户重新操作一下就行", "message_time": now})

    db = SessionLocal()
    req = db.get(Requirement, rid)
    assert req.requirement_type == "user_error"
    assert db.scalar(select(RequirementJiraLink).where(RequirementJiraLink.requirement_id == rid)) is None
    assert db.query(UserErrorCase).count() == 1
    case = db.query(UserErrorCase).first()
    assert case.source == "auto" and "主数据没维护" in case.internal_evidence
    db.close()
    assert deleted_keys == ["OAS-703"]

    # 不再出现在可同步范围（批量接口会跳过）
    body = client.post("/api/requirements/jira/batch", json={"requirement_ids": [rid]}).json()
    assert body["results"][0]["action"] == "skipped"


def test_manual_mark_endpoint_deletes_jira(monkeypatch):
    client = TestClient(app)
    rid = _seed_with_ticket(client)
    _add_jira_link(rid)
    deleted_keys = []
    monkeypatch.setattr(jira_client, "delete_issue_via_bridge",
                        lambda key, settings=None: (deleted_keys.append(key) or (True, "")))

    resp = client.post(f"/api/requirements/{rid}/mark-user-error", json={"evidence": "人工确认为客户填错字段"})
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["ok"] is True and out["jira_deleted"] is True

    db = SessionLocal()
    assert db.get(Requirement, rid).requirement_type == "user_error"
    assert db.query(UserErrorCase).first().source == "manual"
    db.close()
    assert deleted_keys == ["OAS-703"]


def test_extractor_prompt_injects_user_error_cases(monkeypatch):
    """案例库注入抽取器提示词：LLM 见过先例才能自动识别操作问题。"""
    import asyncio
    from app.llm import RequirementExtractor
    from app.config import get_settings

    captured = {}

    async def fake_request(self, prompt):
        captured["prompt"] = prompt
        return {"is_requirement": False, "requirements": []}

    monkeypatch.setattr(RequirementExtractor, "_request_remote_json", fake_request)
    extractor = RequirementExtractor(get_settings())
    cases = [{"message": "带SN的，要求输入制造编码，我填写的SN号",
              "conclusion": "物料主数据没维护好"}]
    asyncio.run(extractor._remote(
        [{"role": "user", "content": "测试"}], "", "", user_error_cases=cases))

    section = captured["prompt"].get("user_error_examples")
    assert section is not None
    assert section["examples"] == cases
    assert "user_error" in section["note"]
    assert "user_error" in captured["prompt"]["output_schema"]["requirements"][0]["requirement_type"]


def test_item_type_accepts_user_error():
    from app.services import _item_type
    assert _item_type({"requirement_type": "user_error"}) == "user_error"


def test_restore_from_user_error():
    """误标可撤销：恢复为需求候选，重新可参与建单。"""
    client = TestClient(app)
    rid = _seed_with_ticket(client)
    # 先标记
    deleted_keys = []
    import app.jira_client as jc
    monkeypatch_del = lambda key, settings=None: (deleted_keys.append(key) or (True, ""))
    import pytest
    mp = pytest.MonkeyPatch()
    mp.setattr(jc, "delete_issue_via_bridge", monkeypatch_del)
    try:
        client.post(f"/api/requirements/{rid}/mark-user-error", json={})
    finally:
        mp.undo()
    db = SessionLocal()
    assert db.get(Requirement, rid).requirement_type == "user_error"
    db.close()

    # 恢复
    resp = client.post(f"/api/requirements/{rid}/restore")
    assert resp.status_code == 200
    db = SessionLocal()
    row = db.get(Requirement, rid)
    assert row.requirement_type == "requirement_candidate"
    assert "恢复为需求候选" in row.decision_note
    db.close()

    # 重复恢复 → 409
    assert client.post(f"/api/requirements/{rid}/restore").status_code == 409
