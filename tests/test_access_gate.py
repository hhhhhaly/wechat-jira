"""内部试用访问门禁：角色、只读限制、反馈放行。"""
import os
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import Base, engine
from app.main import app


def setup_function():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    get_settings.cache_clear()


def _enable_codes(monkeypatch, op="ops-test", trial="trial-test"):
    s = get_settings()
    monkeypatch.setattr(s, "access_operator_code", op)
    monkeypatch.setattr(s, "access_trial_code", trial)
    return op, trial


def _seed_group_and_member(client):
    client.post("/api/groups", json={"wechat_group_id": "g1", "group_name": "客户群", "enabled": True})
    client.post("/api/groups/1/members", json={"wechat_member_id": "u1", "display_name": "客户A", "role": "customer", "enabled": True})


def test_gate_disabled_when_codes_empty(monkeypatch):
    _enable_codes(monkeypatch, op="", trial="")
    client = TestClient(app)
    r = client.post("/api/messages", json={"source_message_id": "m1", "group_id": "g1", "group_name": "客户群", "sender_id": "u1", "sender_name": "客户A", "content": "希望增加导出功能", "message_time": "2026-11-12T08:00:00+00:00"})
    assert r.status_code == 200


def test_trial_role_full_operational_access(monkeypatch):
    """试用角色与操作员同权：全功能操作（合并确认/标记/附件匹配等）。"""
    _enable_codes(monkeypatch)
    client = TestClient(app)
    _seed_group_and_member(client)
    assert client.get("/api/requirements").status_code == 401
    r = client.post("/api/access/login", data={"code": "trial-test"}, follow_redirects=False)
    assert r.status_code == 303  # 登录成功 → 重定向看板
    assert client.get("/api/access/me").json()["role"] == "trial"
    assert client.get("/api/requirements").status_code == 200
    # 全功能操作（与操作员一致）
    r = client.post("/api/messages", json={"source_message_id": "m1", "group_id": "g1", "group_name": "客户群", "sender_id": "u1", "sender_name": "客户A", "content": "希望增加导出功能", "message_time": "2026-11-12T08:00:00+00:00"})
    assert r.status_code == 200
    assert client.post("/api/manual-import/aliases", json={"mappings": []}).status_code == 200
    # 反馈可用
    r = client.post("/api/requirements/999/feedback", json={"tag": "合并错误", "note": "测试"})
    assert r.status_code == 404


def test_operator_role_full_access(monkeypatch):
    _enable_codes(monkeypatch)
    client = TestClient(app)
    _seed_group_and_member(client)
    client.post("/api/access/login", data={"code": "ops-test"})
    r = client.post("/api/messages", json={"source_message_id": "m1", "group_id": "g1", "group_name": "客户群", "sender_id": "u1", "sender_name": "客户A", "content": "希望增加导出功能", "message_time": "2026-11-12T08:00:00+00:00"})
    assert r.status_code == 200


def test_login_page_redirects_anonymous(monkeypatch):
    _enable_codes(monkeypatch)
    client = TestClient(app)
    _seed_group_and_member(client)
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/login"
    login = client.get("/login")
    assert login.status_code == 200
    assert "微信需求采集器" in login.text
    assert 'action="/api/access/login"' in login.text
