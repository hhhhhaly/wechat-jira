"""实体锚定：提取、否决、同实体合并。"""
import json
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import Base, SessionLocal, engine
from app.entities import entity_veto, extract_entities
from app.main import app
from app.models import Group, MessageContext, Requirement, WechatMessage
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


def test_extract_entities_patterns():
    out = extract_entities("TSP2026100800003 转库 514-01149-020-P11 上传后 ZPP_PRODTSK_ASS 未生成")
    assert out["工单号"] == {"TSP2026100800003"}
    assert out["物料号"] == {"514-01149-020-P11"}
    assert out["JOB名"] == {"ZPP_PRODTSK_ASS"}


def test_entity_veto_same_vs_different():
    same = "TSP2026100800003 上传后 PDA 未生成任务"
    assert entity_veto("TSP2026100800003 报错", "TSP2026100800003 又报错") is None
    veto = entity_veto("TSP2026100800003 报错", "TSP2026092900005 报错")
    assert veto and "TSP2026100800003" in veto and "TSP2026092900005" in veto


def _seed_same_text_pair_in_g1(problem):
    db = SessionLocal()
    group = db.query(Group).filter_by(wechat_group_id="g1").first()
    if group is None:
        group = Group(wechat_group_id="g1", group_name="客户群", enabled=True)
        db.add(group); db.flush()
    ctx = db.query(MessageContext).filter_by(group_id=group.id).first()
    if ctx is None:
        ctx = MessageContext(group_id=group.id, trigger_customer_id="u1",
                             first_message_time=datetime.now(timezone.utc),
                             last_message_time=datetime.now(timezone.utc))
        db.add(ctx); db.flush()
    db.add(WechatMessage(source_message_id=f"m-{problem[:6]}", group_id=group.id, sender_id="u1",
                         sender_name="客户A", sender_role="customer", content=problem,
                         message_type="text", message_time=datetime.now(timezone.utc),
                         content_hash=problem[:10]))
    db.flush()
    req = Requirement(context_id=ctx.id, problem_description=problem, factory="工厂A",
                      department="", user_name="客户A", status="confirmed",
                      requirement_date=datetime.now(timezone.utc),
                      source_message_ids=json.dumps([f"m-{problem[:6]}"]))
    db.add(req)
    db.commit()
    rid = req.id
    db.close()
    return rid


def test_batch_same_entity_blocks_but_different_entity_allows(monkeypatch):
    """同工单号 → 拦截；不同工单号（同类型不同实体）→ 各自建单。"""
    db = SessionLocal()
    group = Group(wechat_group_id="g1", group_name="客户群", enabled=True)
    db.add(group); db.flush()
    ctx = MessageContext(group_id=group.id, trigger_customer_id="u1",
                         first_message_time=datetime.now(timezone.utc),
                         last_message_time=datetime.now(timezone.utc))
    db.add(ctx); db.flush()

    def make(problem):
        mid = f"wx{abs(hash(problem)) % 10**8}"
        db.add(WechatMessage(source_message_id=mid, group_id=group.id, sender_id="u1",
                             sender_name="客户A", sender_role="customer", content=problem,
                             message_type="text", message_time=datetime.now(timezone.utc),
                             content_hash=mid))
        db.flush()
        req = Requirement(context_id=ctx.id, problem_description=problem, factory="工厂A",
                          department="", user_name="客户A", status="confirmed",
                          requirement_date=datetime.now(timezone.utc),
                          source_message_ids=json.dumps([mid]))
        db.add(req); db.flush()
        return req.id

    same_a = make("TSP2026100800003 转库上传后PDA未生成任务，需要排查原因")
    same_b = make("TSP2026100800003 上传成功了但是PDA上一直没有任务，麻烦看看")
    diff = make("TSP2026092900005 转库上传后PDA未生成任务，需要排查原因")
    db.commit(); db.close()

    bridge = FakeJiraBridge()
    monkeypatch.setattr(jira_client, "JiraBridgeClient", lambda settings: bridge)
    client = TestClient(app)
    body = client.post("/api/requirements/jira/batch",
                       json={"requirement_ids": [same_a, same_b, diff]}).json()

    actions = {r["requirement_id"]: r["action"] for r in body["results"]}
    assert actions[same_a] == "synced"
    assert actions[same_b] == "duplicate"          # 同工单号 → 强制查重拦截
    assert actions[diff] == "synced"               # 不同工单号 → 独立需求，各自建单
    assert body["duplicates_skipped"] == 1 and len(bridge.created) == 2
