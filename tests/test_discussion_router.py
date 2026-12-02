"""讨论路由器：补充归并 / 低置信显式建单 / 路由不可用降级。"""
import json
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import Base, SessionLocal, engine
from app.llm import RequirementExtractor
from app.main import app
from app.models import Group, MessageContext, Requirement, WechatMessage


def setup_function():
    assert str(engine.url).endswith("test_wechat_requirements.db")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    get_settings.cache_clear()


def _enable_route(monkeypatch, conf=0.75):
    get_settings.cache_clear()
    settings = get_settings()
    monkeypatch.setattr(settings, "discussion_route_enabled", True)
    monkeypatch.setattr(settings, "discussion_route_confidence", conf)
    return settings


def _seed_open_requirement(problem="工单发料时系统报错，提示没有匹配到预留行"):
    db = SessionLocal()
    from app.models import GroupMember
    group = Group(wechat_group_id="g1", group_name="客户群", enabled=True)
    db.add(group); db.flush()
    db.add(GroupMember(group_id=group.id, wechat_member_id="u1",
                       display_name="客户A", role="customer")); db.flush()
    db.add(GroupMember(group_id=group.id, wechat_member_id="u2",
                       display_name="支持", role="internal")); db.flush()
    ctx = MessageContext(group_id=group.id, trigger_customer_id="u1",
                         first_message_time=datetime.now(timezone.utc).replace(tzinfo=None),
                         last_message_time=datetime.now(timezone.utc).replace(tzinfo=None))
    db.add(ctx); db.flush()
    req = Requirement(context_id=ctx.id, problem_description=problem, factory="工厂A",
                      department="", user_name="客户A", status="confirmed",
                      requirement_date=datetime.now(timezone.utc),
                      source_message_ids="[]", ticket_number=1)
    db.add(req); db.commit()
    rid, gid = req.id, group.id
    db.close()
    return rid, gid


def _post_message(client, content, mid="m-new"):
    now = datetime.now(timezone.utc).isoformat()
    return client.post("/api/messages", json={
        "source_message_id": mid, "group_id": "g1", "group_name": "客户群",
        "sender_id": "u1", "sender_name": "客户A", "sender_role": "customer",
        "content": content, "message_time": now})


def test_router_supplement_attaches_to_existing(monkeypatch):
    rid, _gid = _seed_open_requirement()
    _enable_route(monkeypatch)

    async def fake_route(self, message_text, recent_tail, open_requirements, examples=None):
        print("ROUTE CALLED, open =", [o["id"] for o in open_requirements])
        return {"target": str(rid), "role": "supplement",
                "confidence": 0.9, "reason": "同一发料预留行问题"}

    monkeypatch.setattr(RequirementExtractor, "route_discussion", fake_route)
    client = TestClient(app)
    resp = _post_message(client, "还是那个发料预留行的报错，现在连PDA任务也下不了")
    assert resp.status_code == 200
    db = SessionLocal()
    req = db.get(Requirement, rid)
    assert "m-new" in req.source_message_ids       # 补充并入
    assert req.merge_count == 1
    assert "讨论路由：判定为该需求的补充" in req.decision_note
    assert db.query(Requirement).count() == 1       # 没有新建
    msg = db.query(WechatMessage).filter_by(source_message_id="m-new").first()
    assert "讨论路由" in msg.evaluation_reason
    db.close()


def test_router_low_confidence_creates_visible_linked_requirement(monkeypatch):
    rid, _gid = _seed_open_requirement()
    _enable_route(monkeypatch, conf=0.9)

    async def fake_route(self, message_text, recent_tail, open_requirements, examples=None):
        return {"target": str(rid), "role": "supplement",
                "confidence": 0.4, "reason": "可能是同一个但拿不准"}

    monkeypatch.setattr(RequirementExtractor, "route_discussion", fake_route)
    client = TestClient(app)
    _post_message(client, "希望批量导出功能支持按月汇总，另外导出界面也要优化")

    db = SessionLocal()
    new_reqs = db.query(Requirement).filter(Requirement.id != rid).all()
    assert len(new_reqs) == 1                       # 低置信 → 显式按新需求建单
    new_req = new_reqs[0]
    assert new_req.related_requirement_id == rid    # 可见关联（同族聚簇相邻）
    assert "讨论路由低置信" in new_req.decision_note
    db.close()


def test_router_unavailable_falls_back_to_new_requirement(monkeypatch):
    rid, _gid = _seed_open_requirement()
    _enable_route(monkeypatch)

    async def broken_route(self, message_text, recent_tail, open_requirements):
        raise RuntimeError("relay down")

    monkeypatch.setattr(RequirementExtractor, "route_discussion", broken_route)
    client = TestClient(app)
    _post_message(client, "希望批量导出功能支持按月汇总")

    db = SessionLocal()
    new_reqs = db.query(Requirement).filter(Requirement.id != rid).all()
    assert len(new_reqs) == 1
    assert "讨论路由不可用" in new_reqs[0].decision_note   # 显式降级，不留暗坑
    db.close()


def test_route_decisions_logged_and_stats(monkeypatch):
    """第三期：路由决策全量落库 + 统计接口。"""
    rid, _gid = _seed_open_requirement()
    _enable_route(monkeypatch)

    async def fake_route(self, message_text, recent_tail, open_requirements, examples=None):
        return {"target": "NEW", "role": "new_issue", "confidence": 0.85,
                "reason": "提出新的汇总功能需求"}

    monkeypatch.setattr(RequirementExtractor, "route_discussion", fake_route)
    client = TestClient(app)
    _post_message(client, "希望批量导出功能支持按月汇总")

    stats = client.get("/api/route/stats").json()
    assert stats["total"] >= 1
    assert stats["by_action"].get("new_requirement", 0) >= 1
    assert stats["recent"][-1]["action"] == "new_requirement"


def test_route_prompt_includes_historical_examples(monkeypatch):
    """高置信历史案例注入路由提示词（口径一致性）。"""
    rid, _gid = _seed_open_requirement()
    _enable_route(monkeypatch)
    client = TestClient(app)

    async def fake_route(self, message_text, recent_tail, open_requirements, examples=None):
        return {"target": str(rid), "role": "supplement", "confidence": 0.9,
                "reason": "同一预留行问题"}

    monkeypatch.setattr(RequirementExtractor, "route_discussion", fake_route)
    _post_message(client, "发料预留行的问题有更新了，帮忙再看看")

    monkeypatch.undo()  # 恢复真实 route_discussion，仅保留 _request_remote_json 假桩

    captured = {}

    async def fake_remote(self, prompt):
        captured["prompt"] = prompt
        return {"is_requirement": False, "requirements": []}

    import asyncio
    from app.llm import RequirementExtractor as RE
    orig_request = RE._request_remote_json
    RE._request_remote_json = fake_remote
    try:
        db = SessionLocal()
        cases = [{"message": "历史消息样例", "decision": str(rid), "role": "supplement",
                  "reason": "历史先例"}]
        extractor = RE(get_settings())
        asyncio.run(extractor.route_discussion(
            "新消息", [], [{"id": str(rid), "title": "t", "status": "confirmed"}],
            examples=cases))
        db.close()
        assert captured["prompt"]["historical_examples"]["examples"] == cases
    finally:
        RE._request_remote_json = orig_request


def test_internal_ask_then_customer_supply_attaches_evidence(monkeypatch):
    """顾问提问在先 → 客户无新问题信号的回复 = 提供资料/回答，并入原单。"""
    from app.models import GroupMember
    rid, gid = _seed_open_requirement()
    _enable_route(monkeypatch)
    client = TestClient(app)

    now = datetime.now(timezone.utc).isoformat()
    client.post("/api/messages", json={"source_message_id": "m-ask", "group_id": "g1",
        "group_name": "客户群", "sender_id": "u2", "sender_name": "支持",
        "sender_role": "internal", "content": "麻烦提供一下当时的测试记录和日志？",
        "message_time": now})
    resp = _post_message(client, "测试记录发你了，你看下这个数据对不对", mid="m-supply")

    assert resp.status_code == 200
    db = SessionLocal()
    req = db.get(Requirement, rid)
    assert "m-supply" in req.source_message_ids       # 作为证据并入
    assert "判定为向顾问提供的资料" in req.decision_note
    assert db.query(Requirement).filter(Requirement.id != rid).count() == 0  # 未新建
    db.close()


def test_new_issue_marker_overrides_ask_signal(monkeypatch):
    """顾问提问在先，但客户消息带新问题信号（报错）→ 仍按新需求处理。"""
    from app.models import GroupMember
    rid, gid = _seed_open_requirement()
    _enable_route(monkeypatch)
    client = TestClient(app)

    now = datetime.now(timezone.utc).isoformat()
    client.post("/api/messages", json={"source_message_id": "m-ask2", "group_id": "g1",
        "group_name": "客户群", "sender_id": "u2", "sender_name": "支持",
        "sender_role": "internal", "content": "刚才那个问题麻烦提供下数据？",
        "message_time": now})

    async def fake_route(self, message_text, recent_tail, open_requirements, examples=None):
        return {"target": "NEW", "role": "new_issue", "confidence": 0.9, "reason": "新问题"}

    monkeypatch.setattr(RequirementExtractor, "route_discussion", fake_route)
    resp = _post_message(client, "另外发现一个新报错，导出功能完全无法使用", mid="m-newerr")
    assert resp.status_code == 200

    db = SessionLocal()
    new_reqs = db.query(Requirement).filter(Requirement.id != rid).all()
    assert len(new_reqs) == 1                          # 新信号优先 → 独立建单
    assert new_reqs[0].related_requirement_id is None
    db.close()


def test_mark_evidence_endpoint_merges_into_latest():
    client = TestClient(app)
    rid, _gid = _seed_open_requirement()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db = SessionLocal()
    ctx = db.query(MessageContext).first()
    ev = Requirement(context_id=ctx.id, problem_description="这是客户发来的测试记录和数据",
                     factory="工厂A", department="", user_name="客户A", status="confirmed",
                     requirement_date=now, source_message_ids='["mev1"]')
    db.add(ev); db.commit()
    ev_id = ev.id
    db.close()

    resp = client.post(f"/api/requirements/{ev_id}/mark-evidence")
    assert resp.status_code == 200
    out = resp.json()
    assert out["merged_into"] == rid

    db = SessionLocal()
    assert db.get(Requirement, ev_id) is None          # 资料行已并入删除
    canonical = db.get(Requirement, rid)
    assert "mev1" in canonical.source_message_ids      # 来源消息迁移
    assert "资料/回答" in canonical.decision_note
    db.close()
