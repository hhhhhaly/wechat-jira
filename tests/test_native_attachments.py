"""原生图片元数据入库、自动捕获和需求级附件接口回归。"""
import hashlib
import io
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import get_settings
from app.db import Base, SessionLocal, engine
from app.main import app
from app.models import (
    Group, GroupMember, MessageContext, Requirement,
    RequirementAttachmentLink, WechatAttachment, WechatMessage,
)
from app.wxkey_media import (
    capture_native_images, hardlink_index, parse_image_message,
)
from app.requirement_files import store_requirement_file


def setup_function():
    assert str(engine.url).endswith("test_wechat_requirements.db")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    get_settings.cache_clear()


def _png() -> bytes:
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (20, 10), "red").save(out, format="PNG")
    return out.getvalue()


def _xml() -> str:
    return """<?xml version="1.0"?>
<msg><img aeskey="00000000000000000000000000000001"
 cdnthumburl="abc" cdnthumbwidth="10" cdnthumbheight="5"
 length="81" md5="000000000000000000000000000000aa" /></msg>"""


def test_parse_native_image_extracts_matching_metadata():
    import zstandard
    raw = zstandard.ZstdCompressor().compress(_xml().encode())
    parsed = parse_image_message(raw)
    assert parsed["md5"] == "0" * 30 + "aa"
    assert parsed["file_size"] == 81
    assert parsed["width"] == 10
    assert parsed["height"] == 5


def _prepare_source_db(tmp_path: Path, group_id: str, now: int | None = None):
    msg_root = tmp_path / "message"
    msg_root.mkdir()
    table = "Msg_" + hashlib.md5(group_id.encode()).hexdigest()
    now = now or int(time.time())
    con = sqlite3.connect(msg_root / "message_0.db")
    con.execute("create table Name2Id(rowid integer primary key, user_name text)")
    con.execute("insert into Name2Id values (1, 'sender-1')")
    cols = """(local_id integer, server_id integer, local_type integer,
               sort_seq integer, real_sender_id integer, create_time integer,
               message_content blob, packed_info_data blob)"""
    con.execute(f"create table {table} {cols}")
    import zstandard
    packed = bytes.fromhex("080110031a222220" + "bb" * 32 + "5800")
    con.execute(
        f"insert into {table} values (1, 99, 3, {now}, 1, {now}, ?, ?)",
        (zstandard.ZstdCompressor().compress(_xml().encode()), packed),
    )
    con.commit(); con.close()

    hard_root = tmp_path / "hardlink"; hard_root.mkdir()
    con = sqlite3.connect(hard_root / "hardlink.db")
    con.execute("create table image_hardlink_info_v4(md5 text, type integer, file_name text, file_size integer, modify_time integer, dir1 integer, dir2 integer, extra_buffer blob)")
    con.execute("insert into image_hardlink_info_v4 values (?, 2, 'image.dat', 96, ?, 1, 2, x'')", ('b' * 32, now))
    con.commit(); con.close()


def test_capture_native_image_creates_ready_attachment_and_candidate(tmp_path, monkeypatch):
    now = int(time.time())
    _prepare_source_db(tmp_path, "g-native", now)
    monkeypatch.setattr("app.wxkey_media._wxkey_root", lambda: tmp_path)
    monkeypatch.setattr("app.wxkey_media.media_roots", lambda: [tmp_path / "media"])
    monkeypatch.setattr("app.wxkey_media._HL_CACHE", {})
    settings = get_settings()
    monkeypatch.setattr(settings, "attachment_storage_dir", str(tmp_path / "attachments"))

    # 构造 hardlink 索引与可解密 dat
    root = tmp_path / "media"; (root / "msg" / "file" / "1" / "2").mkdir(parents=True)
    key = bytes.fromhex("0" * 31 + "1")
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    png = _png()
    pad = (-len(png)) % 16
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    (root / "msg" / "file" / "1" / "2" / "image.dat").write_bytes(
        enc.update(png + b"\x00" * pad) + enc.finalize()
    )
    hardlink = {
        "bb" * 32: {"relpath": "1/2/image.dat", "size": len(png) + pad,
                   "modify_time": now}
    }
    monkeypatch.setattr("app.wxkey_media.hardlink_index", lambda: hardlink)

    with SessionLocal() as db:
        now_dt = datetime.fromtimestamp(now, tz=timezone.utc).replace(tzinfo=None)
        db.add(Group(wechat_group_id="g-native", group_name="客户群", enabled=True))
        db.flush()
        db.add(GroupMember(group_id=1, wechat_member_id="sender-1",
                           display_name="客户A", role="customer", enabled=True))
        now_dt = datetime.fromtimestamp(now, tz=timezone.utc).replace(tzinfo=None)
        context = MessageContext(group_id=1, trigger_customer_id="sender-1",
                                 first_message_time=now_dt,
                                 last_message_time=now_dt)
        db.add(context); db.flush()
        db.add(WechatMessage(
            source_message_id="m-text", group_id=1, sender_id="sender-1",
            sender_name="客户A", sender_role="customer", content="导出异常",
            message_type="text", message_time=now_dt, content_hash="h",
        ))
        db.flush()
        db.add(Requirement(
            context_id=1, problem_description="客户发送截图说明导出异常",
            factory="工厂A", department="IT", user_name="客户A",
            requirement_date=now_dt,
            source_message_ids='["m-text"]', ticket_number=1,
        ))
        db.commit()

        stats = capture_native_images(db, days=60)
        assert stats["captured"] == 1
        attachment = db.scalar(select(WechatAttachment))
        assert attachment.processing_status == "ready"
        assert attachment.source_md5 == "0" * 30 + "aa"
        assert attachment.file_size == len(png)
        assert attachment.width == 20 and attachment.height == 10
        link = db.scalar(select(RequirementAttachmentLink))
        assert link and link.state == "candidate"
        assert Path(attachment.local_path).read_bytes() == png


def test_requirement_file_upload_matches_native_metadata(tmp_path, monkeypatch):
    from app.requirement_files import store_requirement_file

    settings = get_settings()
    monkeypatch.setattr(settings, "attachment_storage_dir", str(tmp_path / "attachments"))
    png = _png()
    md5 = hashlib.md5(png).hexdigest()

    with SessionLocal() as db:
        db.add(Group(wechat_group_id="g-up", group_name="客户群", enabled=True))
        db.flush()
        context = MessageContext(group_id=1, trigger_customer_id="sender-1",
                                 first_message_time=datetime(2026, 1, 1),
                                 last_message_time=datetime(2026, 1, 1))
        db.add(context); db.flush()
        requirement = Requirement(
            context_id=1, problem_description="请看截图", factory="工厂A",
            department="IT", user_name="客户A",
            requirement_date=datetime(2026, 1, 1),
            source_message_ids="[]", ticket_number=1,
        )
        db.add(requirement); db.flush()
        message = WechatMessage(
            source_message_id="m-native", group_id=1, sender_id="sender-1",
            sender_name="客户A", sender_role="customer", content="[图片]",
            message_type="image", message_time=datetime(2026, 1, 1, 0, 1),
            content_hash="h", requirement_evaluation=False,
        )
        db.add(message); db.flush()
        db.add(WechatAttachment(
            message_id=message.id, attachment_type="image",
            source_ref="native-1", file_name="native.png",
            mime_type="image/png", source_md5=md5, file_size=len(png),
            width=20, height=10, processing_status="pending_capture",
        ))
        db.commit()

        result = store_requirement_file(
            db, requirement=requirement, original_name="evidence.png",
            data=png,
        )
        assert result["match_status"] == "confirmed"
        assert result["confidence"] >= 0.99
        attachment = db.get(WechatAttachment, result["attachment_id"])
        assert attachment.processing_status == "ready"
        assert attachment.sha256 == hashlib.sha256(png).hexdigest()
        assert Path(attachment.local_path).read_bytes() == png
        link = db.scalar(select(RequirementAttachmentLink))
        assert link.state == "confirmed"


def test_requirement_upload_endpoint_saves_unmatched_file(tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "attachment_storage_dir", str(tmp_path / "attachments"))
    client = TestClient(app)
    client.post("/api/groups", json={"wechat_group_id": "g1", "group_name": "客户群", "enabled": True})
    with SessionLocal() as db:
        context = MessageContext(group_id=1, trigger_customer_id="u1",
                                 first_message_time=datetime(2026, 1, 1),
                                 last_message_time=datetime(2026, 1, 1))
        db.add(context); db.flush()
        db.add(Requirement(
            context_id=1, problem_description="独立问题", factory="工厂A",
            department="IT", user_name="客户A",
            requirement_date=datetime(2026, 1, 1),
            source_message_ids="[]", ticket_number=1,
        ))
        db.commit()

    response = client.post(
        "/api/requirements/1/attachments/upload",
        files={"file": ("note.txt", b"hello evidence", "text/plain")},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["match_status"] == "manual_saved"
    with SessionLocal() as db:
        attachment = db.get(WechatAttachment, body["attachment_id"])
        assert attachment.file_size == len(b"hello evidence")
        assert Path(attachment.local_path).read_bytes() == b"hello evidence"
        link = db.scalar(select(RequirementAttachmentLink))
        assert link.state == "confirmed"


def test_requirement_file_upload_matches_wecom_file_card(tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "attachment_storage_dir", str(tmp_path / "attachments"))
    png = _png()

    with SessionLocal() as db:
        db.add(Group(wechat_group_id="g-wecom", group_name="客户群", enabled=True))
        db.flush()
        context = MessageContext(group_id=1, trigger_customer_id="u-wecom",
                                 first_message_time=datetime(2026, 1, 1),
                                 last_message_time=datetime(2026, 1, 1))
        db.add(context); db.flush()
        db.add(Requirement(
            context_id=1, problem_description="请看企业微信截图", factory="工厂A",
            department="IT", user_name="客户A", requirement_date=datetime(2026, 1, 1),
            source_message_ids="[]", ticket_number=1,
        ))
        message = WechatMessage(
            source_message_id="m-wecom", group_id=1, sender_id="u-wecom",
            sender_name="客户A", sender_role="customer", content="[文件] evidence.png",
            message_type="file", message_time=datetime(2026, 1, 1, 0, 1),
            content_hash="h", requirement_evaluation=False,
        )
        db.add(message); db.flush()
        db.add(WechatAttachment(
            message_id=message.id, attachment_type="image", source_ref="wecom-1",
            file_name="evidence.png", mime_type="image/png",
            processing_status="pending", width=20, height=10,
            file_size=None,
        ))
        db.commit()

        result = store_requirement_file(
            db, requirement=db.get(Requirement, 1),
            original_name="evidence.png", data=png,
        )
        assert result["match_status"] == "confirmed"
        assert result["confidence"] >= 0.94
        attachment = db.get(WechatAttachment, result["attachment_id"])
        assert attachment.source_ref == "wecom-1"
        assert attachment.processing_status == "ready"
        assert Path(attachment.local_path).read_bytes() == png


def test_capture_native_image_skips_internal_sender(tmp_path, monkeypatch):
    """内部成员的聊天截图不是需求证据：不建消息、不建 pending_capture 元数据。"""
    now = int(time.time())
    _prepare_source_db(tmp_path, "g-native-internal", now)
    monkeypatch.setattr("app.wxkey_media._wxkey_root", lambda: tmp_path)
    monkeypatch.setattr("app.wxkey_media.media_roots", lambda: [tmp_path / "media"])
    monkeypatch.setattr("app.wxkey_media._HL_CACHE", {})
    settings = get_settings()
    monkeypatch.setattr(settings, "attachment_storage_dir", str(tmp_path / "attachments"))

    with SessionLocal() as db:
        db.add(Group(wechat_group_id="g-native-internal", group_name="客户群", enabled=True))
        db.flush()
        db.add(GroupMember(group_id=1, wechat_member_id="sender-1",
                           display_name="内部同事", role="internal", enabled=True))
        db.commit()

        stats = capture_native_images(db, days=60)

    assert stats["scanned"] >= 1
    assert stats["skipped_internal"] >= 1
    with SessionLocal() as db:
        assert db.scalar(select(WechatMessage)) is None
        assert db.scalar(select(WechatAttachment)) is None


def test_manual_saved_image_matches_native_capture_by_md5(tmp_path, monkeypatch):
    """手动另存图 MD5 对齐 pending_capture 原生附件 → ready 并归档。"""
    from pathlib import Path as _Path

    from app.attachment_sync import match_manual_saves_to_native_captures
    from app.models import Group, GroupMember, WechatAttachment, WechatMessage

    settings = get_settings()
    manual_dir = tmp_path / "manual"
    manual_dir.mkdir()
    monkeypatch.setattr(settings, "manual_attachment_dir", str(manual_dir))
    monkeypatch.setattr(settings, "attachment_storage_dir", str(tmp_path / "attachments"))
    png = _png()
    saved = manual_dir / "微信图片_20261125100000_001_66.png"
    saved.write_bytes(png)
    import hashlib as _hl

    md5 = _hl.md5(png).hexdigest()

    with SessionLocal() as db:
        db.add(Group(wechat_group_id="g-manual", group_name="霍曼群", enabled=True))
        db.flush()
        now = datetime.fromtimestamp(time.time(), tz=timezone.utc).replace(tzinfo=None)
        db.add(WechatMessage(
            source_message_id="wxkey-img:g-manual:1", group_id=1, sender_id="customer-1",
            sender_name="客户A", sender_role="customer", content="[图片]",
            message_type="image", message_time=now, content_hash="h1",
        ))
        db.flush()
        db.add(WechatAttachment(
            message_id=1, attachment_type="image", source_ref="wxkey-img:g-manual:1",
            file_name="native_abc.jpg", processing_status="pending_capture",
            source_md5=md5, width=20, height=10,
        ))
        db.commit()

        result = match_manual_saves_to_native_captures(db)
        assert result["matched"] == 1
        attachment = db.scalar(select(WechatAttachment))
        assert attachment.processing_status == "ready"
        assert attachment.is_original is True
        assert attachment.local_path and _Path(attachment.local_path).read_bytes() == png
        assert attachment.width == 20 and attachment.height == 10
        # 幂等：再跑一次不再重复计数
        assert match_manual_saves_to_native_captures(db)["matched"] == 0
