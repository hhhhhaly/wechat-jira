import hashlib
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import zstandard

import app.attachment_sync as attachment_sync
import app.services as services
from app.db import Base, SessionLocal, engine
from app.models import (
    Group,
    GroupMember,
    MessageContext,
    Requirement,
    WechatAttachment,
    WechatMessage,
    RequirementAttachmentLink,
)


def setup_function():
    assert str(engine.url).endswith("test_wechat_requirements.db")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


def _xml(card_type: int, filename: str | None = None, title: str = "Danfeng Zhao分享的文件") -> str:
    des = f"<des><![CDATA[{filename}]]></des>" if filename else "<des />"
    return (
        "customer@openim:\n<?xml version=\"1.0\"?>\n<msg><appmsg>"
        f"<title><![CDATA[{title}]]></title>{des}<type>{card_type}</type>"
        "</appmsg></msg>"
    )


def _make_wxkey_db(tmp_path: Path, rows: list[tuple[int, int, bytes, int]]):
    root = tmp_path / "decrypted" / "message"
    root.mkdir(parents=True)
    db_path = root / "message_0.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """create table Msg_3747866436b8afd38f8d43f1405a798a(
               local_id integer primary key,
               local_type integer,
               real_sender_id integer,
               create_time integer,
               message_content blob,
               sort_seq integer
           )"""
    )
    conn.execute("create table Name2Id(rowid integer primary key, user_name text)")
    conn.execute("insert into Name2Id(rowid, user_name) values (9, 'customer@openim')")
    conn.executemany(
        "insert into Msg_3747866436b8afd38f8d43f1405a798a"
        "(local_id, local_type, real_sender_id, create_time, message_content, sort_seq)"
        " values (?, ?, 9, 1788429660, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()
    return db_path


@pytest.fixture()
def environment(tmp_path, monkeypatch):
    def configure(local_root: Path | None = None):
        monkeypatch.setattr(
            attachment_sync,
            "get_settings",
            lambda: type(
                "Settings",
                (),
                {
                    "wxkey_decrypted_dir": str(tmp_path / "decrypted"),
                    "attachment_storage_dir": str(tmp_path / "attachment-storage"),
                    "wechat_local_cache_scan": True,
                    "manual_attachment_dir": str(tmp_path / "manual-attachments"),
                    "extra_attachment_scan_dirs": "",
                },
            )(),
        )
        monkeypatch.setattr(attachment_sync, "_default_wechat_file_root", lambda: local_root)

    return configure


def test_group_file_message_creates_pending_wecom_attachment(tmp_path, environment):
    environment(None)
    xml = _xml(33, "企业微信截图_17899815723246.png")
    blob = zstandard.ZstdCompressor().compress(xml.encode("utf-8"))
    _make_wxkey_db(tmp_path, [(101, 141733920817, blob, 101000)])

    db = SessionLocal()
    group = Group(wechat_group_id="g-files", group_name="文件群", enabled=True)
    db.add(group)
    db.flush()
    db.add(GroupMember(group_id=group.id, wechat_member_id="customer@openim", display_name="客户甲", role="customer"))
    db.commit()

    result = attachment_sync.sync_group_file_messages(db)
    assert result["ok"] is True
    assert result["file_messages"] == 1
    assert result["imported"] == 1
    assert result["pending_remote"] == 1

    message = db.scalar(attachment_sync.select(WechatMessage))
    attachment = db.scalar(attachment_sync.select(WechatAttachment))
    assert message.source_message_id == "wechat4:g-files:101000"
    assert message.message_type == "file"
    assert message.content == "[文件] 企业微信截图_17899815723246.png"
    assert message.raw_local_type == 141733920817
    assert message.raw_content.startswith("<?xml")
    assert attachment.file_name == "企业微信截图_17899815723246.png"
    assert attachment.attachment_type == "image"
    assert attachment.processing_status == "pending"
    assert attachment.source_ref == "wechat4:g-files:101"
    assert attachment.local_path is None
    db.close()


def test_exact_local_cache_upgrades_pending_attachment_without_duplicate(tmp_path, environment):
    local_root = tmp_path / "wechat"
    environment(local_root)
    xml = _xml(33, "report.xlsx")
    blob = zstandard.ZstdCompressor().compress(xml.encode("utf-8"))
    _make_wxkey_db(tmp_path, [(102, 49, blob, 102000)])

    db = SessionLocal()
    group = Group(wechat_group_id="g-files", group_name="文件群", enabled=True)
    db.add(group)
    db.flush()
    db.add(GroupMember(group_id=group.id, wechat_member_id="customer@openim", display_name="客户甲", role="customer"))
    db.commit()

    first = attachment_sync.sync_group_file_messages(db)
    assert first["pending_remote"] == 1

    source = local_root / "msg" / "file" / "2026-10" / "report.xlsx"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"Workbook bytes" * 100)
    # Rebuild the index on each synchronization call.
    second = attachment_sync.sync_group_file_messages(db)

    assert second["file_messages"] == 1
    assert second["imported"] == 0
    assert second["matched_local"] == 1
    assert second["pending_remote"] == 0
    assert db.scalar(attachment_sync.select(WechatAttachment.id)) is not None
    attachment = db.get(WechatAttachment, db.scalar(attachment_sync.select(WechatAttachment.id)))
    assert attachment.processing_status == "ready"
    assert attachment.is_original is True
    assert Path(attachment.local_path).read_bytes() == source.read_bytes()
    assert attachment.sha256 == hashlib.sha256(source.read_bytes()).hexdigest()
    db.close()


def test_only_explicit_customer_file_cards_are_imported(tmp_path, environment):
    environment(None)
    rows = [
        (103, 141733920817, zstandard.ZstdCompressor().compress(_xml(33, "internal.xlsx").encode()), 103000),
        (
            104,
            141733920817,
            zstandard.ZstdCompressor().compress(
                _xml(57, title="这是文字卡片，不是文件").encode()
            ),
            104000,
        ),
    ]
    _make_wxkey_db(tmp_path, rows)

    db = SessionLocal()
    group = Group(wechat_group_id="g-files", group_name="文件群", enabled=True)
    db.add(group)
    db.flush()
    db.add(GroupMember(group_id=group.id, wechat_member_id="customer@openim", display_name="同事", role="internal"))
    db.commit()

    result = attachment_sync.sync_group_file_messages(db)
    assert result["file_messages"] == 0
    assert result["imported"] == 0
    assert result["skipped"] == 2
    assert db.scalar(attachment_sync.select(WechatMessage)) is None
    db.close()


def test_new_attachments_become_requirement_candidates(tmp_path, environment):
    environment(None)
    xml = _xml(33, "error.png")
    blob = zstandard.ZstdCompressor().compress(xml.encode("utf-8"))
    _make_wxkey_db(tmp_path, [(105, 141733920817, blob, 105000)])

    db = SessionLocal()
    group = Group(wechat_group_id="g-files", group_name="文件群", enabled=True)
    db.add(group)
    db.flush()
    db.add(GroupMember(group_id=group.id, wechat_member_id="customer@openim", display_name="客户甲", role="customer"))
    moment = datetime(2026, 9, 3, 10)
    context = MessageContext(group_id=group.id, trigger_customer_id="customer@openim", first_message_time=moment, last_message_time=moment)
    text = WechatMessage(source_message_id="text", group_id=group.id, sender_id="customer@openim", sender_name="客户甲", sender_role="customer", content="导出失败，见截图", message_type="text", message_time=moment, content_hash="text")
    db.add_all([context, text])
    db.flush()
    db.add(Requirement(context_id=context.id, problem_description="导出失败，见截图", factory="工厂A", department="", user_name="客户甲", requirement_date=moment, confidence=0.8, source_message_ids='["text"]'))
    db.commit()

    attachment_sync.sync_group_file_messages(db)
    from app.models import RequirementAttachmentLink

    link = db.scalar(attachment_sync.select(RequirementAttachmentLink))
    assert link is not None
    assert link.state == "candidate"
    assert "2 分钟" in link.reason
    db.close()


def test_decode_file_card_keeps_wecom_retrieval_metadata():
    xml = """<?xml version="1.0"?>
    <msg><appmsg>
      <title><![CDATA[Dan Liu分享的文件]]></title>
      <des><![CDATA[evidence.png]]></des>
      <type>33</type>
      <appattach>
        <totallen>3191</totallen>
        <attachid>attach-id</attachid>
        <cdnthumburl>cdn-thumb</cdnthumburl>
        <cdnbigfileurl>cdn-big-file</cdnbigfileurl>
        <tpthumburl><![CDATA[https://wwfile.work.weixin.qq.com/download?f=token]]></tpthumburl>
        <tpthumbaeskey><![CDATA[d8be85c4e0da3f8b0279fd9338fe6898]]></tpthumbaeskey>
        <tpthumblength><![CDATA[3191]]></tpthumblength>
        <tpthumbmd5><![CDATA[2e633107e33d19bc996cc80be4fd53d5]]></tpthumbmd5>
        <fileext><![CDATA[png]]></fileext>
      </appattach>
    </appmsg></msg>"""
    _, _, filename, meta = attachment_sync._decode_file_card(xml)
    assert filename == "evidence.png"
    assert meta["thumbnail_url"] == "https://wwfile.work.weixin.qq.com/download?f=token"
    assert meta["cdn_big_file_url"] == "cdn-big-file"
    assert meta["thumbnail_md5"] == "2e633107e33d19bc996cc80be4fd53d5"


def test_wecom_card_uses_local_v2_thumbnail(tmp_path, environment, monkeypatch):
    from app.wxkey_media import _group_media_dirs

    local_root = tmp_path / "wechat"
    image_dir = local_root / "msg" / "attach" / "group-hash" / "Img"
    image_dir.mkdir(parents=True)
    thumb_dat = image_dir / "preview_t.dat"
    thumb_dat.write_bytes(b"v2 container")
    import os
    os.utime(thumb_dat, (1788429660, 1788429660))
    environment(local_root)

    def fake_media_dirs(roots, group_hash, create_time):
        return [image_dir]

    def fake_decrypt(data, path, key, xor):
        return b"\x89PNG\r\n\x1a\n" + b"thumbnail bytes"

    monkeypatch.setattr("app.wxkey_media._group_media_dirs", fake_media_dirs)
    monkeypatch.setattr("app.wxkey_media._decrypt_dat_v2", fake_decrypt)
    monkeypatch.setattr("app.wxkey_media._image_key_config", lambda: ("account-image-key", 0x41))

    xml = """<?xml version="1.0"?>
    <msg><appmsg>
      <title><![CDATA[Dan Liu分享的文件]]></title>
      <des><![CDATA[evidence.png]]></des>
      <type>33</type>
      <appattach><totallen>0</totallen></appattach>
    </appmsg></msg>"""
    blob = zstandard.ZstdCompressor().compress(xml.encode())
    _make_wxkey_db(tmp_path, [(106, 141733920817, blob, 106000)])

    db = SessionLocal()
    group = Group(wechat_group_id="g-files", group_name="文件群", enabled=True)
    db.add(group)
    db.flush()
    db.add(GroupMember(group_id=group.id, wechat_member_id="customer@openim", display_name="客户甲", role="customer"))
    db.commit()

    result = attachment_sync.sync_group_file_messages(db)
    attachment = db.get(WechatAttachment, db.scalar(attachment_sync.select(WechatAttachment.id)))
    assert result["preview_captured"] == 1
    assert result["pending_remote"] == 0
    assert attachment.processing_status == "thumbnail_ready"
    assert attachment.is_original is False
    assert attachment.thumbnail_path == attachment.local_path
    assert Path(attachment.local_path).read_bytes().startswith(b"\x89PNG")
    db.close()


def test_manual_image_ocr_matches_requirement_and_card(tmp_path, environment, monkeypatch):
    manual_dir = tmp_path / "manual-attachments"
    manual_dir.mkdir(parents=True)
    environment(tmp_path / "wechat")
    saved = manual_dir / "微信图片_2026-12-01_144314_655.png"
    saved.write_bytes(b"ocr image")
    material = "441-00005-002-P05"

    from datetime import datetime as _dt

    db = SessionLocal()
    group = Group(wechat_group_id="g-ocr", group_name="OCR群", enabled=True)
    db.add(group); db.flush()
    context = MessageContext(group_id=group.id, trigger_customer_id="customer", first_message_time=_dt(2026,12,1,7), last_message_time=_dt(2026,12,1,7))
    requirement = Requirement(context_id=context.id, problem_description=f"请排查物料{material}下发失败", factory="工厂", department="", user_name="客户", requirement_date=_dt(2026,12,1,7), source_message_ids="[]")
    db.add(context); db.flush()
    requirement.context_id = context.id
    db.add(requirement); db.flush()
    message = WechatMessage(source_message_id="wechat4:g-ocr:1", group_id=group.id, sender_id="customer", sender_name="客户", sender_role="customer", content="[文件] card.png", message_type="file", message_time=_dt(2026,12,1,7,1), content_hash="h")
    db.add(message); db.flush()
    attachment = WechatAttachment(message_id=message.id, attachment_type="image", source_ref="wechat4:g-ocr:1", file_name="card.png", mime_type="image/png", processing_status="pending")
    db.add(attachment); db.commit()

    monkeypatch.setattr("app.ocr.ocr_image", lambda path: (f"工单 {material} 下发失败", ["2026-12-01"]))
    result = attachment_sync.match_manual_images_by_ocr(db)
    assert result["linked"] == 1
    assert attachment.processing_status == "ready"
    assert material in attachment.ocr_text
    link = db.scalar(attachment_sync.select(RequirementAttachmentLink))
    assert link.state == "confirmed"
    assert material in link.reason
    db.close()


def test_deduplicate_ingest_messages_prefers_file_card_and_remaps_sources():
    db=SessionLocal()
    group=Group(wechat_group_id="g-dedup", group_name="重复群", enabled=True)
    db.add(group); db.flush()
    keep=WechatMessage(
        source_message_id="wechat4:g-dedup:100", group_id=group.id,
        sender_id="customer", sender_name="客户", sender_role="customer",
        content="[文件] card.png", message_type="file",
        message_time=datetime(2026,12,1,7), content_hash="keep",
    )
    duplicate=WechatMessage(
        source_message_id="wxkey:g-dedup:100", group_id=group.id,
        sender_id="customer", sender_name="客户", sender_role="customer",
        content="Dan Liu分享的文件", message_type="text",
        message_time=datetime(2026,12,1,7), content_hash="dup",
    )
    db.add_all([keep,duplicate]); db.flush()
    context=MessageContext(group_id=group.id,trigger_customer_id="customer",first_message_time=datetime(2026,12,1,7),last_message_time=datetime(2026,12,1,7))
    db.add(context); db.flush()
    requirement=Requirement(context_id=context.id,problem_description="文件证据",factory="工厂",department="",user_name="客户",requirement_date=datetime(2026,12,1,7),source_message_ids='["wxkey:g-dedup:100"]')
    db.add(requirement); db.flush()
    db.add(WechatAttachment(message_id=keep.id,attachment_type="image",file_name="card.png",source_ref="wechat4:g-dedup:100",processing_status="pending"))
    db.commit()

    result=services.deduplicate_ingest_messages(db)
    db.commit()
    assert result["removed"] == 1
    assert db.get(WechatMessage,keep.id) is not None
    assert db.get(WechatMessage,duplicate.id) is None
    assert json.loads(db.get(Requirement,requirement.id).source_message_ids) == ["wechat4:g-dedup:100"]
    db.close()


def test_wecom_card_title_is_not_ingested_as_text():
    from app.wechat_connector import WeChatConnector
    assert WeChatConnector._card_text_content({"content":"<title><![CDATA[Dan Liu分享的文件]]></title>"}) == ""
