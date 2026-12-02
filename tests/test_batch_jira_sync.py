"""勾选批量建单：服务端强制查重（按群隔离），重复不重复建 Jira。"""
import json
from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import get_settings
from app.db import Base, SessionLocal, engine
from app.main import app
from app.models import Group, MessageContext, Requirement, RequirementJiraLink, WechatMessage
import app.jira_client as jira_client


class FakeJiraBridge:
    def __init__(self):
        self.created = []

    def find_issue_by_marker(self, project_key, marker):
        return None

    def create_issue(self, project_key, summary, description, issue_type, **kwargs):
        key = f"OAS-{900 + len(self.created)}"
        self.created.append(key)
        return {"key": key, "url": f"https://jira.example/{key}"}

    def update_issue(self, jira_key, description, **kwargs):
        pass


def setup_function():
    assert str(engine.url).endswith("test_wechat_requirements.db")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    get_settings.cache_clear()


def _seed():
    """g1 群里三条需求：A 与 B 同文（同群重复），C 独立。"""
    db = SessionLocal()
    group = Group(wechat_group_id="g1", group_name="客户群", enabled=True)
    db.add(group)
    db.flush()
    ctx = MessageContext(group_id=group.id, trigger_customer_id="u1",
                         first_message_time=datetime.now(timezone.utc),
                         last_message_time=datetime.now(timezone.utc))
    db.add(ctx)
    db.flush()
    counter = [0]

    def make(problem):
        counter[0] += 1
        mid = f"m{counter[0]}"
        db.add(WechatMessage(
            source_message_id=mid, group_id=group.id, sender_id="u1",
            sender_name="客户A", sender_role="customer", content=problem,
            message_type="text", message_time=datetime.now(timezone.utc),
            content_hash=mid,
        ))
        db.flush()
        req = Requirement(
            context_id=ctx.id, problem_description=problem, factory="工厂A",
            department="", user_name="客户A", status="confirmed",
            requirement_date=datetime.now(timezone.utc),
            source_message_ids=json.dumps([mid]),
        )
        db.add(req)
        db.flush()
        return req.id

    a = make("工单发料时系统报错，提示没有匹配到预留行")
    b = make("工单发料时系统报错，提示没有匹配到预留行")
    c = make("希望导出界面支持按月汇总")
    db.commit()
    db.close()
    return a, b, c


def test_batch_sync_skips_same_group_duplicate(monkeypatch):
    a, b, c = _seed()
    bridge = FakeJiraBridge()
    monkeypatch.setattr(jira_client, "JiraBridgeClient", lambda settings: bridge)
    client = TestClient(app)
    body = client.post("/api/requirements/jira/batch",
                       json={"requirement_ids": [a, b, c]}).json()
    assert body["synced"] == 2 and body["duplicates_skipped"] == 1
    assert len(bridge.created) == 2
    dup = next(r for r in body["results"] if r["requirement_id"] == b)
    assert dup["existing_requirement_id"] == a
    assert dup["score"] >= get_settings().embedding_review_threshold
    db = SessionLocal()
    row_b = db.get(Requirement, b)
    assert row_b.related_requirement_id == a
    assert db.scalar(select(RequirementJiraLink).where(RequirementJiraLink.requirement_id == b)) is None
    db.close()


def test_cross_group_same_problem_creates_separate_tickets(monkeypatch):
    """独立部署：不同群报同一问题，各自建单（不被跨群查重误拦）。"""
    a, _b, _c = _seed()
    db = SessionLocal()
    g2 = Group(wechat_group_id="g2", group_name="南昌WMS群", enabled=True)
    db.add(g2)
    db.flush()
    ctx2 = MessageContext(group_id=g2.id, trigger_customer_id="u9",
                          first_message_time=datetime.now(timezone.utc),
                          last_message_time=datetime.now(timezone.utc))
    db.add(ctx2)
    db.flush()
    req_a = db.get(Requirement, a)
    req_a.context_id = ctx2.id  # A 挪到 g2（独立部署）
    # 来源消息必须随需求同群（真实流程二者天然一致）
    source_ids = json.loads(req_a.source_message_ids or "[]")
    for msg in db.query(WechatMessage).filter(WechatMessage.source_message_id.in_(source_ids)).all():
        msg.group_id = g2.id
    db.commit()
    rid_a = a
    rid_b = db.query(Requirement).filter(Requirement.id != a).first().id
    db.close()

    bridge = FakeJiraBridge()
    monkeypatch.setattr(jira_client, "JiraBridgeClient", lambda settings: bridge)
    client = TestClient(app)
    body = client.post("/api/requirements/jira/batch",
                       json={"requirement_ids": [rid_a, rid_b]}).json()
    # A 在 g2、B 在 g1：即使同文，也各自建单
    assert body["synced"] == 2 and body["duplicates_skipped"] == 0
    assert len(bridge.created) == 2


def test_batch_sync_rejects_empty_selection():
    client = TestClient(app)
    assert client.post("/api/requirements/jira/batch", json={"requirement_ids": []}).status_code == 400

