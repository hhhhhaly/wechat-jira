from datetime import datetime, timezone
import zipfile

from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import Base, SessionLocal, engine
from app.main import app
from app.models import Group, WechatAttachment, WechatMessage


def setup_function():
    assert str(engine.url).endswith("test_wechat_requirements.db")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    get_settings.cache_clear()


def test_bridge_leases_and_verifies_xlsx(tmp_path, monkeypatch):
    monkeypatch.setenv("MULTIMODAL_ENABLED", "true")
    monkeypatch.setenv("DESKTOP_BRIDGE_TOKEN", "bridge-test-token")
    monkeypatch.setenv("DESKTOP_BRIDGE_INBOX_DIR", str(tmp_path / "inbox"))
    monkeypatch.setenv("ATTACHMENT_STORAGE_DIR", str(tmp_path / "attachments"))
    get_settings.cache_clear()
    with SessionLocal() as db:
        group = Group(wechat_group_id="g1", group_name="多群测试", enabled=True)
        db.add(group)
        db.flush()
        message = WechatMessage(
            source_message_id="m1", group_id=group.id, sender_id="u1", sender_name="客户",
            sender_role="customer", content="请看表格", message_type="file",
            message_time=datetime.now(timezone.utc), content_hash="h1",
        )
        db.add(message)
        db.flush()
        attachment = WechatAttachment(message_id=message.id, attachment_type="file", file_name="库存.xlsx")
        db.add(attachment)
        db.commit()
        attachment_id = attachment.id

    token_header = {"X-Desktop-Bridge-Token": "bridge-test-token"}
    with TestClient(app) as client:
        queued = client.post(f"/api/attachments/{attachment_id}/retrieve")
        assert queued.status_code == 200
        task = client.get("/api/desktop-bridge/jobs/next", headers=token_header)
        assert task.status_code == 200
        body = task.json()
        assert body["wechat_group_id"] == "g1"
        assert body["group_name"] == "多群测试"
        inbox = tmp_path / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        staged = inbox / "job_1_abc_库存.xlsx"
        with zipfile.ZipFile(staged, "w") as archive:
            archive.writestr("xl/workbook.xml", "<workbook/>")
        complete = client.post(
            f"/api/desktop-bridge/jobs/{body['job_id']}/complete",
            headers=token_header,
            json={"lease_token": body["lease_token"], "staged_name": staged.name},
        )
        assert complete.status_code == 200
        assert complete.json()["status"] == "ready"

