import asyncio
import hashlib
import html
import mimetypes
import re
import secrets
import shutil
import threading
import sys
import time
import zipfile
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from sqlalchemy import select

from .db import SessionLocal, commit_with_retry
from .config import get_settings
from .models import Group, GroupIngestionState, GroupMember, Requirement, WechatAttachment, WechatMessage
from .schemas import MessageIn
from .services import clean_requirement_text, deduplicate_requirements, ingest_message, repair_requirement_dates


class WeChatConnector:
    """Read-only bridge from WeChat 4.x local data to the application database."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._db: Any = None
        self._media: Any = None
        self._ocr: Any = None
        self._listener: Any = None
        self._poll_thread: threading.Thread | None = None
        self._poll_stop = threading.Event()
        self._watermarks: dict[str, int] = {}
        self._running = False
        self._last_error = ""
        self._last_message_at: str | None = None
        self._last_backfill_at: str | None = None
        self._last_backfill_count = 0
        self._watched_groups: dict[str, str] = {}
        self._members: dict[str, dict[str, str]] = {}
        self._member_name_sources: dict[str, dict[str, str]] = {}
        self._member_roles: dict[str, dict[str, str]] = {}
        self._active_attachment_retrievals: set[int] = set()
        self._ui_status_checked_at = 0.0
        self._ui_status_available = False
        self._ui_status_error = "尚未检查"

    @staticmethod
    def _library():
        from wechatauto import WeChatDB
        from wechatauto.db import Listener
        from wechatauto.media import MediaDownloader

        return WeChatDB, Listener, MediaDownloader

    def connect(self):
        with self._lock:
            if self._db is None:
                WeChatDB, _, _ = self._library()
                self._db = WeChatDB()
            return self._db

    def status(self) -> dict[str, Any]:
        account = None
        try:
            # Original-image retrieval uses the connector lock while driving
            # WeChat UI and may take tens of seconds. Status polling must stay
            # responsive during that background work, so reuse the already
            # connected database object without waiting on the lock.
            wechat_db = self._db
            if wechat_db is None:
                wechat_db = self.connect()
            account = wechat_db.get_self_info()
        except Exception as exc:
            self._last_error = str(exc)
        ui_available, ui_error = self._ui_window_status()
        return {
            "connected": account is not None,
            "ui_automation_available": ui_available,
            "ui_automation_error": ui_error,
            "running": self._running,
            "account_name": (account or {}).get("nick_name", ""),
            "watched_group_count": len(self._watched_groups),
            "watched_groups": list(self._watched_groups.values()),
            "last_message_at": self._last_message_at,
            "last_backfill_at": self._last_backfill_at,
            "last_backfill_count": self._last_backfill_count,
            "last_error": self._last_error,
        }

    def _ui_window_status(self) -> tuple[bool, str]:
        """Report whether this process can drive the user's WeChat desktop.

        Reading WeChat's local database does not imply that this process can
        see the interactive desktop. Cache this short probe because the
        dashboard polls status every few seconds.
        """
        now = time.monotonic()
        if now - self._ui_status_checked_at < 10:
            return self._ui_status_available, self._ui_status_error
        self._ui_status_checked_at = now
        try:
            from wechatauto.uia_driver import WeChatUIA

            available = WeChatUIA(timeout=2).ensure_window(wake=False)
            if not available:
                # WeChat 4.1.x often exposes a self-drawn MMUI surface with no
                # UIA tree. The bundled coordinate+OCR driver can still attach
                # to the visible top-level window in that case.
                gui = self._new_ocr_gui()
                available = bool(gui and gui.is_alive())
            self._ui_status_available = bool(available)
            self._ui_status_error = "" if available else "当前服务无法访问个人微信主窗口"
        except Exception as exc:
            self._ui_status_available = False
            self._ui_status_error = str(exc)
        return self._ui_status_available, self._ui_status_error

    @staticmethod
    def _proto_varint(data: bytes, offset: int) -> tuple[int, int]:
        """Read one protobuf varint without requiring the generated schema."""
        value = 0
        shift = 0
        while offset < len(data):
            byte = data[offset]
            offset += 1
            value |= (byte & 0x7F) << shift
            if byte < 0x80:
                return value, offset
            shift += 7
            if shift > 63:
                break
        raise ValueError("invalid protobuf varint")

    @classmethod
    def _proto_fields(cls, data: bytes):
        """Yield ``(field_number, wire_type, value)`` for a protobuf blob."""
        offset = 0
        while offset < len(data):
            key, offset = cls._proto_varint(data, offset)
            field_number, wire_type = key >> 3, key & 0x07
            if wire_type == 0:
                value, offset = cls._proto_varint(data, offset)
            elif wire_type == 1:
                value, offset = data[offset:offset + 8], offset + 8
            elif wire_type == 2:
                size, offset = cls._proto_varint(data, offset)
                value, offset = data[offset:offset + size], offset + size
            elif wire_type == 5:
                value, offset = data[offset:offset + 4], offset + 4
            else:
                # Groups are not expected in the room-member record. Stop
                # safely rather than risking an unbounded parse of a corrupt
                # or newer blob format.
                return
            yield field_number, wire_type, value

    @classmethod
    def _group_nickname_map(cls, wechat_db: Any, group_id: str) -> dict[str, str]:
        """Read per-group aliases from WeChat's chat_room.ext_buffer.

        WeChat 4.x does not expose the room alias in ``contact`` or
        ``chatroom_member``. The alias is stored in a small protobuf blob on
        the ``chat_room`` row: repeated field-1 records contain member wxid in
        field 1 and, when the member has set a group nickname, that nickname
        in field 2. This is read-only and falls back to an empty map on older
        or incompatible database versions.
        """
        result: dict[str, str] = {}
        conn = None
        try:
            conn = wechat_db._contact_conn()
            if conn is None:
                return result
            row = conn.execute(
                "SELECT ext_buffer FROM chat_room WHERE username=? LIMIT 1",
                (group_id,),
            ).fetchone()
            blob = row["ext_buffer"] if row else None
            if not isinstance(blob, (bytes, bytearray)):
                return result
            for field, wire, member_blob in cls._proto_fields(bytes(blob)):
                if field != 1 or wire != 2 or not isinstance(member_blob, bytes):
                    continue
                values: dict[int, bytes | int] = {}
                for child_field, child_wire, child_value in cls._proto_fields(member_blob):
                    if child_wire == 2 and isinstance(child_value, bytes):
                        values[child_field] = child_value
                member_id = values.get(1)
                nickname = values.get(2)
                if not isinstance(member_id, bytes) or not isinstance(nickname, bytes):
                    continue
                member_id = member_id.decode("utf-8", "replace").strip()
                nickname = nickname.decode("utf-8", "replace").strip()
                if member_id and nickname:
                    result[member_id] = nickname
        except Exception:
            return {}
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        return result

    def sync_groups(self) -> dict[str, int]:
        wechat_db = self.connect()
        groups = wechat_db.get_groups()
        group_count = member_count = 0
        with SessionLocal() as db:
            for item in groups:
                wechat_id = item["username"]
                group = db.scalar(select(Group).where(Group.wechat_group_id == wechat_id))
                if group is None:
                    group = Group(
                        wechat_group_id=wechat_id,
                        group_name=item.get("name") or wechat_id,
                        enabled=False,
                    )
                    db.add(group)
                    db.flush()
                else:
                    group.group_name = item.get("name") or group.group_name
                group_count += 1
                # ``wechatauto`` intentionally exposes only contact nickname
                # and remark. Read the room-specific alias from WeChat's
                # read-only chat_room protobuf when available.
                group_nicknames = self._group_nickname_map(wechat_db, wechat_id)
                for raw_member in item.get("members", []):
                    member_id = raw_member["username"]
                    member = db.scalar(
                        select(GroupMember).where(
                            GroupMember.group_id == group.id,
                            GroupMember.wechat_member_id == member_id,
                        )
                    )
                    # WeChatDB exposes contact remark/nickname but not a
                    # separate room-alias field. Keep the source explicit so
                    # a future UIA room-member alias can supersede it.
                    group_nickname = (
                        raw_member.get("room_nick_name")
                        or raw_member.get("group_nick_name")
                        or group_nicknames.get(member_id)
                    )
                    display_name = group_nickname or raw_member.get("remark") or raw_member.get("nick_name") or member_id
                    display_name_source = "group_nickname" if group_nickname else (
                        "contact_remark" if raw_member.get("remark") else "contact_nickname"
                    )
                    if member is None:
                        db.add(
                            GroupMember(
                                group_id=group.id,
                                wechat_member_id=member_id,
                                display_name=display_name,
                                display_name_source=display_name_source,
                                role="unknown",
                                enabled=True,
                            )
                        )
                    else:
                        member.display_name = display_name
                        member.display_name_source = display_name_source
                    member_count += 1
                # Keep already-imported history consistent when a user changes
                # their room alias (or when the alias became available after a
                # previous sync). This is a local, read-only metadata refresh.
                name_by_member = {
                    m["username"]: (
                        m.get("room_nick_name")
                        or m.get("group_nick_name")
                        or group_nicknames.get(m["username"])
                        or m.get("remark")
                        or m.get("nick_name")
                        or m["username"]
                    )
                    for m in item.get("members", [])
                }
                for member_id, display_name in name_by_member.items():
                    db.query(WechatMessage).filter(
                        WechatMessage.group_id == group.id,
                        WechatMessage.sender_id == member_id,
                    ).update({"sender_name": display_name}, synchronize_session=False)
            db.commit()
        return {"groups": group_count, "members": member_count}

    def _payload_from_raw(self, raw: dict[str, Any], group_id: str) -> MessageIn | None:
        raw_type = str(raw.get("type") or "")
        # Keep the text-only contract while accepting human-written text that
        # WeChat wraps in a quote/reply card. Referenced images/files are never
        # downloaded or persisted as attachments.
        is_plain_text = raw_type in {"文本", "text"}
        content = str(raw.get("content") or "").strip()
        # Group rows often prefix the actual sender before the XML payload.
        # Preserve that identity before replacing a quote-card with its text.
        prefixed_sender = None
        prefix_match = re.match(r"^([^:\n]+):\r?\n", content)
        if prefix_match:
            prefixed_sender = prefix_match.group(1).strip()
        if not is_plain_text:
            content = self._card_text_content(raw)
            if not content:
                return None
        message_type = "text"
        sender_id = prefixed_sender or str(raw.get("sender_username") or raw.get("sender_id") or "unknown")
        # WeChat 4.x group text normally starts with "sender_wxid:\n".
        match = re.match(r"^([^:\n]+):\r?\n([\s\S]*)$", content)
        if match:
            sender_id, content = match.group(1), match.group(2).strip()
        # Empty text rows are not useful requirements and are not persisted.
        if not content:
            return None
        # Stable precedence: synced room nickname > per-message XML displayname
        # > contact remark/nickname > wxid. A room nickname is the user's
        # identity in this specific group and must win even when older message
        # XML contains a stale global nickname.
        sender_name = self._members.get(group_id, {}).get(sender_id) or sender_id
        mentioned_names, mentioned_member_ids, mention_status = self._extract_mentions(content, group_id)
        timestamp = int(raw.get("create_time") or 0)
        # SQLite DateTime columns in the existing application are stored as
        # naive UTC values. Normalize connector timestamps to that same form
        # so restart recovery can compare them with prior contexts safely.
        message_time_missing = not bool(timestamp)
        message_time = (
            datetime.fromtimestamp(timestamp, timezone.utc).replace(tzinfo=None)
            if timestamp
            else datetime.now(timezone.utc).replace(tzinfo=None)
        )
        source_id = f"wechat4:{group_id}:{raw.get('sort_seq') or raw.get('local_id')}"
        return MessageIn(
            source_message_id=source_id,
            group_id=group_id,
            group_name=self._watched_groups.get(group_id, group_id),
            sender_id=sender_id,
            sender_name=sender_name,
            content=content,
            message_type=message_type,
            message_time=message_time,
            mentioned_names=mentioned_names,
            mentioned_member_ids=mentioned_member_ids,
            mention_status=mention_status,
            message_time_missing=message_time_missing,
            message_time_note="微信原始消息缺少 create_time，已保留并标记" if message_time_missing else "",
        )

    def _extract_mentions(self, content: str, group_id: str) -> tuple[list[str], list[str], str]:
        names = [item.strip(" ,，。:：") for item in re.findall(r"@([^\s@,，。:：]+)", content or "") if item.strip()]
        if not names:
            return [], [], "none"
        members = self._members.get(group_id, {})
        ids_by_name = {name: member_id for member_id, name in members.items()}
        ids = [ids_by_name[name] for name in names if name in ids_by_name]
        return names, ids, "resolved" if len(ids) == len(names) else "unrecognized"

    @staticmethod
    def _card_text_content(raw: dict[str, Any]) -> str:
        """Extract readable title/reply text from a card without media."""
        value = raw.get("content") or raw.get("_raw_content") or ""
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
        blob = html.unescape(str(value))
        candidates: list[str] = []
        for pattern in (
            r"<title[^>]*>(.*?)</title>",
            r"<ref_msg_text[^>]*>(.*?)</ref_msg_text>",
            r"<content[^>]*>(.*?)</content>",
        ):
            candidates.extend(re.findall(pattern, blob, flags=re.I | re.S))
        for candidate in candidates:
            text = html.unescape(candidate)
            text = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", text, flags=re.I | re.S)
            text = re.sub(r"<[^>]+>", " ", text)
            text = re.sub(r"\s+", " ", text).strip()
            if "------" in text:
                text = text.rsplit("------", 1)[-1].strip()
            if not text or text.startswith("<?xml") or text.startswith("<msg"):
                continue
            if "撤回了一条消息" in text:
                continue
            if re.fullmatch(
                r"[^|<>]+\.(?:png|jpe?g|gif|webp|bmp|pdf|docx?|xlsx?|zip)", text, re.I
            ):
                continue
            # File cards (including WeCom “...分享的文件” without the actual
            # filename in the title) are materialized deterministically by
            # attachment_sync. Never ingest the card title as a second message.
            if "分享的文件" in text:
                continue
            if re.fullmatch(r"(?:图片|文件|语音|链接|卡片)", text, flags=re.I):
                continue
            return text
        return ""

    @staticmethod
    def _raw_content_text(raw: dict[str, Any]) -> str:
        value = raw.get("_raw_content") or raw.get("content") or ""
        if isinstance(value, bytes):
            return value.decode("utf-8", "replace")
        return str(value)

    @staticmethod
    def _image_size(path: str | None) -> tuple[int | None, int | None]:
        if not path:
            return None, None
        try:
            from PIL import Image

            with Image.open(path) as image:
                return image.width, image.height
        except Exception:
            return None, None

    def _load_selected_groups(self, db) -> list[Group]:
        enabled = list(
            db.scalars(
                select(Group).where(
                    Group.enabled.is_(True),
                    Group.wechat_group_id.like("%@chatroom"),
                )
            ).all()
        )
        self._watched_groups = {g.wechat_group_id: g.group_name for g in enabled}
        self._members = {}
        self._member_name_sources = {}
        self._member_roles = {}
        for group in enabled:
            rows = db.scalars(select(GroupMember).where(GroupMember.group_id == group.id)).all()
            self._members[group.wechat_group_id] = {
                row.wechat_member_id: row.display_name for row in rows
            }
            self._member_name_sources[group.wechat_group_id] = {
                row.wechat_member_id: row.display_name_source for row in rows
            }
            self._member_roles[group.wechat_group_id] = {
                row.wechat_member_id: row.role for row in rows
            }
        return enabled

    def _read_all_messages(self, group_id: str, limit: int = 10000, after_seq: int | None = None) -> list[dict[str, Any]]:
        """Read one group's messages across every WeChat message shard."""
        wxdb = self.connect()
        table = "Msg_" + hashlib.md5(group_id.encode("utf-8")).hexdigest()
        rows: list[dict[str, Any]] = []
        conns = []
        try:
            for rel in wxdb._message_dbs():
                conn = wxdb._open(rel)
                conns.append(conn)
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
                    (table,),
                ).fetchone()
                if not exists:
                    continue
                if after_seq is None:
                    raw_rows = conn.execute(
                        f"SELECT local_id, local_type, real_sender_id, create_time, "
                        f"server_id, message_content, source, packed_info_data, compress_content, sort_seq "
                        f"FROM {table} ORDER BY sort_seq DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
                else:
                    raw_rows = conn.execute(
                        f"SELECT local_id, local_type, real_sender_id, create_time, "
                        f"server_id, message_content, source, packed_info_data, compress_content, sort_seq "
                        f"FROM {table} WHERE sort_seq > ? ORDER BY sort_seq ASC LIMIT ?",
                        (after_seq, limit),
                    ).fetchall()
                for row in raw_rows:
                    try:
                        converted = wxdb._msg_row_to_dict(row)
                    except Exception:
                        # Some WeChat installations contain a contact.db shard
                        # without the ``contact`` table.  The package helper
                        # tries that table as a nickname fallback and aborts
                        # the whole batch.  Keep the message itself readable
                        # and let the application-level member-role filter
                        # decide whether it is a customer message.
                        converted = self._fallback_message_row(wxdb, row)
                    converted.update(
                        {
                            "_local_type": row["local_type"],
                            "_server_id": row["server_id"],
                            "_packed_info": row["packed_info_data"],
                            "_raw_content": row["message_content"],
                        }
                    )
                    rows.append(converted)
        finally:
            for conn in conns:
                conn.close()
        rows.sort(key=lambda x: (x.get("sort_seq") or 0, x.get("local_id") or 0))
        return rows[-limit:]

    @staticmethod
    def _fallback_message_row(wxdb: Any, row: Any) -> dict[str, Any]:
        content = row["message_content"]
        message_type = wxdb._msg_type_name(row["local_type"])
        if isinstance(content, bytes):
            content = wxdb._friendly_content(content, message_type)
        placeholder = f"[{message_type}]"
        if content == placeholder:
            compressed = row["compress_content"]
            if isinstance(compressed, bytes) and compressed:
                decoded = wxdb._friendly_content(compressed, message_type)
                if decoded != placeholder:
                    content = decoded
        sender_id = row["real_sender_id"]
        sender_username = ""
        if sender_id and sender_id != 2:
            try:
                sender_username = wxdb._sender_id_index().get(int(sender_id), "")
            except Exception:
                sender_username = ""
        return {
            "local_id": row["local_id"],
            "type": message_type,
            "sender_id": sender_id,
            "sender_username": sender_username,
            "create_time": row["create_time"],
            "content": content,
            "sort_seq": row["sort_seq"],
            "_local_type": row["local_type"],
            "_server_id": row["server_id"],
            "_packed_info": row["packed_info_data"],
            "_raw_content": row["message_content"],
        }

    def _save_attachment(self, db, message: WechatMessage, payload: MessageIn, raw: dict[str, Any]) -> WechatAttachment | None:
        """Persist an attachment reference and best-effort local media copy."""
        if payload.message_type == "text":
            return None
        local_id = raw.get("local_id")
        source_ref = f"wechat4:{payload.group_id}:{local_id}" if local_id else None
        existing = db.scalar(
            select(WechatAttachment).where(WechatAttachment.message_id == message.id)
        )

        raw_blob = raw.get("content") or raw.get("_raw_content") or ""
        if isinstance(raw_blob, bytes):
            raw_text = raw_blob.decode("utf-8", "replace")
            md5_match = re.search(rb"([0-9a-fA-F]{32})", raw_blob)
            media_ref = md5_match.group(1).decode().lower() if md5_match else None
        else:
            raw_text = str(raw_blob)
            md5_match = re.search(r"([0-9a-fA-F]{32})", raw_text)
            media_ref = md5_match.group(1).lower() if md5_match else None
        urls = re.findall(r"https?://[^\s<>\"']+", raw_text)
        media_url = next(
            (
                url.replace("&amp;", "&").rstrip("]>")
                for url in urls
                if "wwfile.work.weixin.qq.com/cgi-bin/download" in url
            ),
            None,
        )
        def _field_value(tag: str) -> str | None:
            match = re.search(
                rf"<{tag}(?:\s[^>]*)?>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</{tag}\s*>",
                raw_text,
                re.S,
            )
            if not match:
                return None
            value = html.unescape(match.group(1).strip())
            return value or None

        card_file_name = _field_value("des") or _field_value("title")
        if card_file_name and not Path(card_file_name).suffix and not media_url:
            card_file_name = None
        image_suffixes = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff"}
        card_suffix = Path(card_file_name or "").suffix.lower()
        # Enterprise-WeChat cards expose a thumbnail URL for every shared
        # file. The URL alone must not make an XLSX/PDF look like an image.
        attachment_type = (
            "image"
            if payload.message_type == "image" or card_suffix in image_suffixes
            else ("file" if card_file_name else payload.message_type)
        )
        is_image = attachment_type == "image"
        local_path = None
        status = "pending"
        local_type = raw.get("_local_type")
        normalized_type = (int(local_type) & 0xFF) if isinstance(local_type, int) else local_type
        if local_id and self._media is not None and local_type in {3, 34, 43, 49}:
            try:
                local_path = self._media.download_media(payload.group_id, int(local_id))
                status = "ready" if local_path else "pending"
            except Exception:
                status = "pending"
        if local_path is None and normalized_type == 49 and card_file_name:
            # Enterprise-WeChat file cards use a wrapped local_type whose low
            # byte is 49.  Once the user has opened/downloaded the file in
            # WeChat, locate the cached copy by its original filename.
            cache_root = Path(self._db.account_dir) / "msg" / "file"
            if cache_root.is_dir():
                try:
                    cached = next(
                        (item for item in cache_root.rglob(card_file_name) if item.is_file()),
                        None,
                    )
                    if cached and self._attachment_file_matches_name(str(cached), card_file_name):
                        storage = Path(get_settings().attachment_storage_dir).resolve()
                        storage.mkdir(parents=True, exist_ok=True)
                        target = storage / f"{payload.group_id.replace('@', '_')}_{local_id}_{card_file_name}"
                        shutil.copy2(cached, target)
                        local_path = str(target)
                        status = "ready"
                except OSError:
                    status = "pending"
        if local_path and not self._attachment_file_matches_name(local_path, card_file_name or local_path):
            # Enterprise cards commonly expose a PNG thumbnail beside an XLSX
            # title. Never present that thumbnail as a downloadable workbook.
            local_path = None
            status = "pending"
        if local_path is None and media_url and local_id and is_image:
            # Enterprise-WeChat image cards already have an encrypted local
            # thumbnail under msg/attach even though the session-bound HTTP
            # URL returns 403 outside WeChat. Decode that thumbnail first so
            # the dashboard and OCR pipeline have real image bytes to use.
            try:
                attach_root = Path(self._db.account_dir) / "msg" / "attach"
                encrypted = next(attach_root.glob(f"*/*/Img/{local_id}_*_t.dat"), None)
                if encrypted and self._media is not None:
                    image_bytes = self._media.decrypt_image(str(encrypted))
                    if image_bytes.startswith(b"\xff\xd8\xff"):
                        ext = ".jpg"
                    elif image_bytes.startswith(b"\x89PNG"):
                        ext = ".png"
                    else:
                        ext = ".img"
                    storage = Path(get_settings().attachment_storage_dir).resolve()
                    storage.mkdir(parents=True, exist_ok=True)
                    target = storage / f"{payload.group_id.replace('@', '_')}_{local_id}_thumbnail{ext}"
                    target.write_bytes(image_bytes)
                    local_path = self._enhance_thumbnail(str(target))
                    status = "preview_ready"
            except Exception:
                status = "pending"
        if local_path:
            suffix = Path(local_path).suffix
            mime_type = mimetypes.guess_type(local_path)[0] or (
                "image/jpeg" if media_url else None
            )
            file_name = card_file_name or Path(local_path).name
        else:
            suffix = ""
            file_name = card_file_name
            mime_type = mimetypes.guess_type(card_file_name or "")[0]
        sha256 = None
        if local_path:
            try:
                digest = hashlib.sha256()
                with open(local_path, "rb") as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(chunk)
                sha256 = digest.hexdigest()
            except OSError:
                pass
        ocr_text = existing.ocr_text if existing is not None else ""
        analysis_json = existing.analysis_json if existing is not None else ""
        if local_path and not ocr_text and get_settings().ocr_enabled and (mime_type or "").startswith("image/"):
            ocr_text = self._extract_ocr_text(local_path)
        if local_path and not analysis_json and not (mime_type or "").startswith("image/"):
            document_text = self._extract_document_text(local_path)
            if document_text:
                analysis_json = json.dumps({"document_text": document_text}, ensure_ascii=False)
        values = {
            "attachment_type": attachment_type,
            "local_path": local_path,
            "thumbnail_path": local_path if (local_path and self._is_thumbnail_path(local_path)) else None,
            "original_path": None,
            # Do not persist the enterprise-WeChat session token from the
            # temporary download URL; the stable local message reference is
            # enough for tracing and avoids leaking a credential-like value.
            "source_ref": source_ref or media_ref or (urls[0] if urls and not media_url else None),
            "file_name": file_name,
            "mime_type": mime_type,
            "sha256": sha256 or media_ref,
            "ocr_text": ocr_text,
            "analysis_json": analysis_json,
            "processing_status": status,
        }
        if existing is not None:
            # Never discard a previously recovered original when a later
            # backfill pass only sees the thumbnail again.
            if existing.original_path:
                values["original_path"] = existing.original_path
                values["local_path"] = existing.original_path
                values["is_original"] = True
                values["processing_status"] = "original_ready"
            elif existing.thumbnail_path and not values.get("thumbnail_path"):
                values["thumbnail_path"] = existing.thumbnail_path
            elif (
                existing.local_path
                and Path(existing.local_path).is_file()
                and self._attachment_file_matches_name(existing.local_path, existing.file_name or "")
            ):
                # A later history pass may only see the card metadata. Keep a
                # previously verified local document rather than replacing it
                # with ``None`` and forcing a second download.
                values["local_path"] = existing.local_path
                values["processing_status"] = "ready"
        width, height = self._image_size(values.get("local_path"))
        values["width"], values["height"] = width, height
        values["is_original"] = bool(values.get("original_path"))
        if existing is None:
            attachment = WechatAttachment(message_id=message.id, **values)
            db.add(attachment)
        else:
            for key, value in values.items():
                setattr(existing, key, value)
            attachment = existing
        return attachment

    @staticmethod
    def _safe_attachment_name(name: str) -> str:
        """Keep a user supplied WeChat filename inside our attachment directory."""
        name = Path(name or "attachment").name
        return re.sub(r"[<>:\"/\\|?*\x00-\x1f]", "_", name) or "attachment"

    @staticmethod
    def _attachment_file_matches_name(file_path: str, expected_name: str) -> bool:
        """Reject image thumbnails that arrived under an Office-card filename."""
        suffix = Path(expected_name or file_path).suffix.lower()
        path = Path(file_path)
        try:
            header = path.read_bytes()[:8]
            if suffix in {".xlsx", ".docx"}:
                if not zipfile.is_zipfile(path):
                    return False
                with zipfile.ZipFile(path) as archive:
                    required = "xl/workbook.xml" if suffix == ".xlsx" else "word/document.xml"
                    return required in archive.namelist()
            if suffix == ".pdf":
                return header.startswith(b"%PDF-")
            if suffix in {".png"}:
                return header.startswith(b"\x89PNG\r\n\x1a\n")
            if suffix in {".jpg", ".jpeg"}:
                return header.startswith(b"\xff\xd8\xff")
        except (OSError, zipfile.BadZipFile):
            return False
        return True

    def _extract_ocr_text(self, image_path: str) -> str:
        """Run OCR locally; customer images are never uploaded."""
        try:
            if self._ocr is None:
                from rapidocr_onnxruntime import RapidOCR

                self._ocr = RapidOCR()
            result, _ = self._ocr(image_path)
            lines = [str(item[1]).strip() for item in (result or []) if len(item) > 1 and str(item[1]).strip()]
            if lines:
                return "\n".join(lines)
        except Exception:
            pass
        try:
            from PIL import Image
            from wechatauto.guia import ScreenOCR

            with Image.open(image_path) as image:
                lines = ScreenOCR.recognize(image.convert("RGB"))
            return "\n".join(item[0] for item in lines if item and item[0])
        except Exception:
            pass
        return ""

    @staticmethod
    def _extract_document_text(file_path: str) -> str:
        """Extract a bounded local text summary for common office files."""
        path = Path(file_path)
        suffix = path.suffix.lower()
        try:
            if suffix in {".txt", ".csv", ".log", ".json", ".xml"}:
                return path.read_text(encoding="utf-8", errors="replace")[:12000].strip()
            if suffix not in {".xlsx", ".docx"}:
                return ""
            with zipfile.ZipFile(path) as archive:
                if suffix == ".xlsx":
                    names = [
                        name for name in archive.namelist()
                        if name == "xl/sharedStrings.xml" or name.startswith("xl/worksheets/sheet")
                    ][:4]
                else:
                    names = ["word/document.xml"]
                text: list[str] = []
                for name in names:
                    try:
                        root = ElementTree.fromstring(archive.read(name))
                        text.extend(part.strip() for part in root.itertext() if part.strip())
                    except (KeyError, ElementTree.ParseError):
                        continue
                return " ".join(text)[:12000]
        except (OSError, zipfile.BadZipFile):
            return ""

    def _enhance_thumbnail(self, image_path: str) -> str:
        """Create a readable preview immediately from a tiny thumbnail."""
        try:
            from PIL import Image, ImageFilter, ImageOps

            source = Path(image_path)
            with Image.open(source) as image:
                image = ImageOps.exif_transpose(image).convert("RGB")
                longest = max(image.width, image.height)
                if longest >= 900:
                    return image_path
                scale = min(4.0, 1400.0 / max(1, longest))
                size = (max(1, int(image.width * scale)), max(1, int(image.height * scale)))
                enhanced = image.resize(size, Image.Resampling.LANCZOS)
                enhanced = enhanced.filter(ImageFilter.UnsharpMask(radius=1.2, percent=125, threshold=3))
                target = source.with_name(f"{source.stem}_preview.jpg")
                enhanced.save(target, format="JPEG", quality=95, optimize=True)
                return str(target)
        except Exception:
            return image_path

    def _cached_file(self, file_name: str) -> Path | None:
        """Find an exact filename in the local WeChat file/cache areas.

        Enterprise-WeChat cards are downloaded by the desktop client itself;
        the HTTP URL in the XML is session-bound and must not be fetched by the
        collector.  We therefore only inspect files already present locally.
        """
        if not file_name or self._db is None:
            return None
        wanted = Path(file_name).name
        roots = [
            Path(self._db.account_dir) / "msg" / "file",
            Path(self._db.account_dir) / "temp",
            Path(self._db.account_dir) / "msg" / "attach",
            Path(self._db.account_dir) / "cache",
            Path.home() / "Downloads",
        ]
        for root in roots:
            if not root.is_dir():
                continue
            try:
                for item in root.rglob(wanted):
                    if item.is_file():
                        return item
            except OSError:
                continue
        return None

    def _copy_cached_attachment(self, attachment: WechatAttachment, source: Path) -> str:
        if not self._attachment_file_matches_name(str(source), attachment.file_name or source.name):
            raise ValueError("微信缓存内容与附件文件类型不匹配")
        storage = Path(get_settings().attachment_storage_dir).resolve()
        storage.mkdir(parents=True, exist_ok=True)
        name = self._safe_attachment_name(attachment.file_name or source.name)
        target = storage / f"attachment_{attachment.id}_{name}"
        if source.resolve() == target.resolve():
            return str(target)

        def digest(path: Path) -> str:
            value = hashlib.sha256()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    value.update(chunk)
            return value.hexdigest()

        source_digest = digest(source)
        if target.is_file():
            if digest(target) == source_digest:
                return str(target)
            target = storage / f"attachment_{attachment.id}_{source_digest[:12]}_{name}"
            if target.is_file() and digest(target) == source_digest:
                return str(target)
        # copyfile intentionally does not inherit WeChat cache read-only flags.
        shutil.copyfile(source, target)
        return str(target)

    @staticmethod
    def _message_local_id(source_ref: str | None) -> int | None:
        """Extract the WeChat local message id from our stable source ref."""
        if not source_ref or not source_ref.startswith("wechat4:"):
            return None
        try:
            return int(source_ref.rsplit(":", 1)[-1])
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _is_thumbnail_path(path: str | None) -> bool:
        return bool(path and any(token in Path(path).stem.lower() for token in ("thumbnail", "_thumb", "_preview")))

    @classmethod
    def _needs_original_image(cls, attachment: WechatAttachment | None) -> bool:
        """Whether an image should be upgraded automatically in the background."""
        if attachment is None or attachment.attachment_type != "image":
            return False
        if attachment.local_path and not cls._is_thumbnail_path(attachment.local_path):
            return False
        # Some enterprise cards carry an image URL but a non-image filename.
        # Never send those through the image-original UI path.
        suffix = Path(attachment.file_name or "").suffix.lower()
        return not suffix or suffix in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}

    def _schedule_original_retrieval(self, attachment: WechatAttachment | None) -> None:
        if not get_settings().multimodal_enabled:
            return
        if attachment is None:
            return
        needs_image = self._needs_original_image(attachment)
        needs_file = (
            attachment.attachment_type == "file"
            and bool(attachment.file_name)
            and not attachment.local_path
        )
        if not (needs_image or needs_file):
            return
        try:
            self.queue_attachment_retrieval(int(attachment.id))
        except Exception as exc:
            self._last_error = str(exc)

    def _schedule_pending_originals(self) -> None:
        """Queue all known thumbnail images after startup/backfill."""
        if not get_settings().multimodal_enabled:
            return
        with SessionLocal() as db:
            pending = list(
                db.scalars(
                    select(WechatAttachment).where(
                        WechatAttachment.processing_status != "original_ready",
                    )
                ).all()
            )
            for attachment in pending:
                if (
                    attachment.attachment_type == "file"
                    and not attachment.local_path
                    and attachment.file_name
                ):
                    candidate = Path(get_settings().attachment_storage_dir).resolve() / (
                        f"attachment_{attachment.id}_{self._safe_attachment_name(attachment.file_name)}"
                    )
                    if candidate.is_file() and self._attachment_file_matches_name(str(candidate), attachment.file_name):
                        attachment.local_path = str(candidate)
                        attachment.processing_status = "ready"
            db.commit()
        for attachment in pending:
            self._schedule_original_retrieval(attachment)

    @staticmethod
    def _is_media_card_class(class_name: str) -> bool:
        """WeChat 4 renders enterprise images as several different bubble types."""
        value = (class_name or "").lower()
        return value.startswith("mmui::chat") and any(
            token in value for token in ("image", "file", "refer", "bubble")
        )

    @classmethod
    def _media_card_matches_file(cls, card: Any, file_name: str) -> bool:
        """Return true only when a visible card identifies the requested file.

        Enterprise WeChat screenshot shares are type-33 file cards. Their
        local message id is not exposed through UI Automation, so clicking all
        media bubbles can download an unrelated file. The filename is the
        stable read-only key we can verify before opening a card.
        """
        target = (file_name or "").strip().casefold()
        if not target:
            return False

        def walk(control: Any, depth: int = 0) -> bool:
            if depth > 8:
                return False
            try:
                name = str(control.Name or "").strip().casefold()
                if target in name:
                    return True
                return any(walk(child, depth + 1) for child in control.GetChildren())
            except Exception:
                return False

        return walk(card)

    @staticmethod
    def _click_media_card(uia: Any, card: Any) -> bool:
        try:
            card.Click()
            return True
        except Exception:
            try:
                rect = card.BoundingRectangle
                uia._set_cursor((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
                uia._left_click()
                return True
            except Exception:
                return False

    def _save_wrapped_original_if_available(
        self, group_id: str, local_id: int, md5: str
    ) -> str | None:
        """Decrypt only the high-resolution cache entry belonging to this message."""
        if self._media is None:
            return None
        h_dat = self._media._find_h_dat(group_id, md5)
        if not h_dat:
            return None
        try:
            data = self._media.decrypt_image(h_dat)
            if data.startswith(b"\xff\xd8\xff"):
                ext = ".jpg"
            elif data.startswith(b"\x89PNG"):
                ext = ".png"
            else:
                return None
            storage = Path(get_settings().attachment_storage_dir).resolve()
            storage.mkdir(parents=True, exist_ok=True)
            target = storage / f"{group_id.replace('@', '_')}_{local_id}_original{ext}"
            target.write_bytes(data)
            width, height = self._image_size(str(target))
            if not width or not height:
                target.unlink(missing_ok=True)
                return None
            return str(target)
        except (OSError, ValueError):
            return None

    def _wait_for_wrapped_original(
        self, group_id: str, local_id: int, md5: str, timeout_seconds: float | None = None
    ) -> str | None:
        deadline = time.monotonic() + (
            timeout_seconds if timeout_seconds is not None else get_settings().attachment_retrieval_wait_seconds
        )
        while time.monotonic() < deadline:
            original = self._save_wrapped_original_if_available(group_id, local_id, md5)
            if original:
                return original
            time.sleep(0.5)
        return None

    def _retrieve_wrapped_image_original(
        self, group_id: str, group_name: str, local_id: int, file_name: str | None
    ) -> str | None:
        """Retrieve originals stored as Enterprise-WeChat type-49 cards.

        These cards are exposed by WeChat as a wrapped local type (the low byte
        is 49), so ``MediaDownloader.download_image_original``—which targets
        ordinary type-3 images—cannot use them directly. We still perform the
        same read-only preview action and then decrypt the resulting ``_h.dat``
        using the media helper.
        """
        if self._media is None:
            return None
        rows = self._read_all_messages(group_id, limit=10000)
        raw = next((item for item in rows if int(item.get("local_id") or -1) == local_id), None)
        if raw is None:
            return None
        raw_for_md5 = dict(raw)
        raw_for_md5["packed_info"] = raw.get("_packed_info")
        md5 = self._media._img_md5(raw_for_md5)
        if not md5:
            return None
        cached_original = self._save_wrapped_original_if_available(group_id, local_id, md5)
        if cached_original:
            return cached_original
        try:
            from wechatauto.uia_driver import WeChatUIA
            import uiautomation as auto

            uia = WeChatUIA()
            # Do not let the UI library repeatedly launch Weixin.exe when the
            # user has not opened a usable client. A retrieval task must only
            # attach to the already logged-in personal WeChat window.
            if not uia.ensure_window(wake=False) or not uia.open_chat(group_name):
                return None
            time.sleep(1.0)
            lst = uia._message_list()
            if lst is None:
                return None
            seen: set[tuple[int, int, int, int]] = set()
            for _ in range(get_settings().attachment_retrieval_max_scrolls):
                for card in list(lst.GetChildren()):
                    try:
                        if not self._is_media_card_class(card.ClassName or ""):
                            continue
                        rect = card.BoundingRectangle
                        key = (rect.left, rect.top, rect.right, rect.bottom)
                        if key in seen:
                            continue
                        seen.add(key)
                        if not self._click_media_card(uia, card):
                            continue
                        time.sleep(1.0)
                        action_clicked = self._click_preview_action(auto.GetRootControl())
                        original = self._wait_for_wrapped_original(
                            group_id, local_id, md5, 8.0 if action_clicked else 2.0
                        )
                        if original:
                            return original
                    except Exception:
                        continue
                rect = lst.BoundingRectangle
                uia._set_cursor((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
                uia._mouse_wheel(120)
                time.sleep(0.25)
        except Exception:
            return None
        return None

    @staticmethod
    def _click_preview_action(root: Any) -> bool:
        """Click the original/download control inside a WeChat preview window.

        The button itself is normally a generic ``Button`` control, rather
        than a ``Preview`` control. Searching for both on one node never
        clicked it. Restricting the scan to a PreviewWindow subtree also avoids
        clicking an unrelated download button elsewhere on the desktop.
        """
        wanted = ("图片原始大小", "下载原图", "下载文件", "下载")

        for expected in wanted:
            action: Any | None = None

            def find_expected(control: Any, inside_preview: bool = False, depth: int = 0) -> None:
                nonlocal action
                if action is not None or depth > 14:
                    return
                try:
                    cls = str(control.ClassName or "")
                    name = str(control.Name or "").strip()
                    in_preview = inside_preview or "preview" in cls.casefold()
                    if in_preview and name == expected:
                        action = control
                        return
                    for child in control.GetChildren():
                        find_expected(child, in_preview, depth + 1)
                except Exception:
                    return

            find_expected(root)
            if action is not None:
                break

        if action is None:
            return False
        try:
            action.Click()
        except Exception:
            try:
                rect = action.BoundingRectangle
                import uiautomation as auto
                auto.Click(int((rect.left + rect.right) / 2), int((rect.top + rect.bottom) / 2))
            except Exception:
                return False
        return True

    def _wait_for_cached_file(self, file_name: str, timeout_seconds: float) -> Path | None:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            cached = self._cached_file(file_name)
            if cached is not None:
                return cached
            time.sleep(0.5)
        return None

    @staticmethod
    def _is_enterprise_file_card(raw: dict[str, Any] | None) -> bool:
        """Whether the row is a WeCom file share rather than a native image."""
        content = str((raw or {}).get("content") or "")
        return bool(re.search(r"<type>\s*33\s*</type>", content, re.I))

    def retrieve_attachment_via_ui(self, attachment_id: int) -> dict[str, Any]:
        """Use the already logged-in WeChat window to retrieve one card.

        This method never types or sends a message. It opens the selected chat,
        clicks visible image/file cards, and copies a file only after it appears
        in a local WeChat cache. It is deliberately separate from the polling
        loop because UI automation can take several seconds.
        """
        with self._lock:
            with SessionLocal() as db:
                attachment = db.get(WechatAttachment, attachment_id)
                if attachment is None:
                    raise ValueError("附件不存在")
                if (
                    attachment.local_path
                    and Path(attachment.local_path).is_file()
                    and not self._is_thumbnail_path(attachment.local_path)
                ):
                    if attachment.attachment_type == "image":
                        width, height = self._image_size(attachment.local_path)
                        if width and height:
                            attachment.original_path = attachment.local_path
                            attachment.is_original = True
                            attachment.processing_status = "original_ready"
                            attachment.width, attachment.height = width, height
                        else:
                            attachment.processing_status = "pending"
                    else:
                        attachment.processing_status = "ready"
                    db.commit()
                    return {
                        "id": attachment.id,
                        "status": attachment.processing_status,
                        "local_path": attachment.local_path,
                    }
                message = db.get(WechatMessage, attachment.message_id)
                group = db.get(Group, message.group_id) if message else None
                if message is None or group is None or not attachment.file_name:
                    attachment.processing_status = "failed"
                    db.commit()
                    return {"id": attachment.id, "status": "failed", "detail": "缺少消息、群或文件名"}
                file_name = attachment.file_name
                group_name = group.group_name
                local_id = self._message_local_id(attachment.source_ref)
                attachment.processing_status = "processing"
                db.commit()

            try:
                # For image messages, ask WeChat itself for the original-size
                # asset. Group chats commonly persist only ``_t.dat`` until a
                # user opens the preview and clicks "图片原始大小". The
                # bundled downloader performs that read-only UI action and
                # decrypts the resulting ``_h.dat`` locally.
                if (
                    attachment.attachment_type == "image"
                    and local_id is not None
                    and self._media is not None
                ):
                    storage = str(Path(get_settings().attachment_storage_dir).resolve())
                    raw_image = next(
                        (
                            item
                            for item in self._read_all_messages(group.wechat_group_id, limit=10000)
                            if int(item.get("local_id") or -1) == local_id
                        ),
                        None,
                    )
                    local_type = raw_image.get("_local_type") if raw_image else None
                    if isinstance(local_type, int) and (local_type & 0xFF) == 3:
                        original = self._media.download_image_original(
                            group.wechat_group_id,
                            local_id,
                            save_dir=storage,
                            timeout=30.0,
                            chat_name=group_name,
                        )
                    else:
                        original = None
                    if original is None and not self._is_enterprise_file_card(raw_image):
                        original = self._retrieve_wrapped_image_original(
                            group.wechat_group_id, group_name, local_id, file_name
                        )
                    if original and Path(original).is_file():
                        with SessionLocal() as db:
                            attachment = db.get(WechatAttachment, attachment_id)
                            if attachment is None:
                                return {"id": attachment_id, "status": "failed", "detail": "附件不存在"}
                            previous_path = attachment.local_path
                            attachment.local_path = original
                            attachment.original_path = original
                            attachment.thumbnail_path = attachment.thumbnail_path or (
                                previous_path if self._is_thumbnail_path(previous_path) else None
                            )
                            attachment.file_name = attachment.file_name or Path(original).name
                            attachment.mime_type = attachment.mime_type or mimetypes.guess_type(original)[0]
                            attachment.processing_status = "original_ready"
                            attachment.is_original = True
                            attachment.width, attachment.height = self._image_size(original)
                            digest = hashlib.sha256()
                            with open(original, "rb") as handle:
                                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                                    digest.update(chunk)
                            attachment.sha256 = digest.hexdigest()
                            if get_settings().ocr_enabled:
                                attachment.ocr_text = self._extract_ocr_text(original)
                            db.commit()
                        return {"id": attachment_id, "status": "original_ready", "local_path": original}

                # Type-33 Enterprise WeChat cards do not contain an original
                # image MD5. Opening the matching card and clicking its
                # download action makes WeChat persist the real named file in
                # its local cache.
                cached = self._cached_file(file_name)
                if cached is None:
                    from wechatauto.uia_driver import WeChatUIA
                    import uiautomation as auto

                    uia = WeChatUIA()
                    # ``wake=False`` is intentional: failed UI discovery in
                    # this library otherwise starts a new Weixin.exe process
                    # on every retry. The collector must never create login
                    # windows or error dialogs by itself.
                    if not uia.ensure_window(wake=False):
                        raise RuntimeError("未检测到可自动化的个人微信主窗口，请先手动打开并登录微信")
                    if not uia.open_chat(group_name):
                        raise RuntimeError("未能打开微信目标群")
                    time.sleep(0.8)
                    lst = uia._message_list()
                    if lst is None:
                        raise RuntimeError("未找到微信消息列表")
                    seen: set[tuple[int, int, int, int]] = set()
                    for _ in range(get_settings().attachment_retrieval_max_scrolls):
                        matching_cards: list[Any] = []
                        for card in list(lst.GetChildren()):
                            try:
                                if not self._is_media_card_class(card.ClassName or ""):
                                    continue
                                rect = card.BoundingRectangle
                                key = (rect.left, rect.top, rect.right, rect.bottom)
                                if key in seen:
                                    continue
                                seen.add(key)
                                if not self._media_card_matches_file(card, file_name):
                                    continue
                                matching_cards.append(card)
                            except Exception:
                                continue
                        for card in matching_cards:
                            try:
                                if not self._click_media_card(uia, card):
                                    continue
                                time.sleep(0.8)
                                action_clicked = self._click_preview_action(auto.GetRootControl())
                                cached = self._wait_for_cached_file(
                                    file_name, 12.0 if action_clicked else 2.0
                                )
                                if cached is not None:
                                    break
                            except Exception:
                                continue
                        if cached is not None:
                            break
                        rect = lst.BoundingRectangle
                        uia._set_cursor((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
                        uia._mouse_wheel(120)
                        time.sleep(0.2)

                with SessionLocal() as db:
                    attachment = db.get(WechatAttachment, attachment_id)
                    if cached is None or attachment is None:
                        if attachment:
                            attachment.processing_status = "pending"
                        db.commit()
                        detail = "微信未将目标卡片下载到本机"
                        self._last_error = detail
                        return {"id": attachment_id, "status": "pending", "detail": detail}
                    local_path = self._copy_cached_attachment(attachment, cached)
                    attachment.local_path = local_path
                    if attachment.attachment_type == "image":
                        width, height = self._image_size(local_path)
                        if not width or not height:
                            attachment.processing_status = "pending"
                            db.commit()
                            return {
                                "id": attachment.id,
                                "status": "pending",
                                "detail": "微信缓存的文件无法验证为完整图片",
                            }
                        attachment.original_path = local_path
                        attachment.is_original = True
                        attachment.processing_status = "original_ready"
                        attachment.width, attachment.height = width, height
                    attachment.file_name = attachment.file_name or cached.name
                    attachment.mime_type = attachment.mime_type or mimetypes.guess_type(cached.name)[0]
                    if attachment.attachment_type != "image":
                        attachment.processing_status = "ready"
                        attachment.is_original = False
                        attachment.width, attachment.height = self._image_size(local_path)
                    digest = hashlib.sha256()
                    with open(local_path, "rb") as handle:
                        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                            digest.update(chunk)
                    attachment.sha256 = digest.hexdigest()
                    if get_settings().ocr_enabled and (attachment.mime_type or "").startswith("image/"):
                        attachment.ocr_text = self._extract_ocr_text(local_path)
                    db.commit()
                    return {"id": attachment.id, "status": "ready", "local_path": local_path}
            except Exception as exc:
                self._last_error = str(exc)
                with SessionLocal() as db:
                    attachment = db.get(WechatAttachment, attachment_id)
                    if attachment:
                        attachment.processing_status = "pending"
                        db.commit()
                return {"id": attachment_id, "status": "pending", "detail": str(exc)}

    def queue_attachment_retrieval(self, attachment_id: int) -> dict[str, Any]:
        # Retrieval is delegated to a companion process running in the user's
        # interactive desktop session. The legacy in-process worker is kept
        # available through ``retrieve_attachment_via_ui`` for diagnostics, but
        # is no longer started automatically from the API or listener.
        from .desktop_bridge_service import enqueue_attachment

        with SessionLocal() as db:
            return enqueue_attachment(db, attachment_id)

    def retrieve_task_to_staging(self, task: dict[str, Any], inbox_dir: str) -> str:
        """Run read-only UI retrieval in the companion desktop process.

        The returned path is always a newly copied file inside ``inbox_dir``;
        the backend performs the final signature/dimension/hash validation.
        """
        file_name = str(task.get("file_name") or "").strip()
        group_id = str(task.get("wechat_group_id") or "")
        group_name = str(task.get("group_name") or "")
        local_id = task.get("local_message_id")
        attachment_type = str(task.get("attachment_type") or "")
        if not file_name or not group_id or not group_name:
            raise ValueError("桥接任务缺少群组或文件名")
        inbox = Path(inbox_dir).resolve()
        inbox.mkdir(parents=True, exist_ok=True)
        source: Path | None = None

        # Native image messages can be decrypted directly from the WeChat
        # cache after the user has opened/downloaded the original once.
        if attachment_type == "image" and isinstance(local_id, int) and self._media is not None:
            rows = self._read_all_messages(group_id, limit=10000)
            raw = next((item for item in rows if int(item.get("local_id") or -1) == local_id), None)
            local_type = raw.get("_local_type") if raw else None
            if isinstance(local_type, int) and (local_type & 0xFF) == 3:
                result = self._media.download_image_original(
                    group_id, local_id, save_dir=str(inbox), timeout=30.0, chat_name=group_name
                )
                if result and Path(result).is_file():
                    source = Path(result)
            if source is None and raw is not None and not self._is_enterprise_file_card(raw):
                result = self._retrieve_wrapped_image_original(group_id, group_name, local_id, file_name)
                if result and Path(result).is_file():
                    source = Path(result)

        # Enterprise-WeChat cards and files are located by exact visible
        # filename, then downloaded through the already-open personal client.
        if source is None:
            source = self._cached_file(file_name)
        if source is None:
            from wechatauto.uia_driver import WeChatUIA
            import uiautomation as auto

            uia = WeChatUIA()
            if uia.ensure_window(wake=False) and uia.open_chat(group_name):
                time.sleep(0.8)
                lst = uia._message_list()
                if lst is not None:
                    seen: set[tuple[int, int, int, int]] = set()
                    for _ in range(get_settings().attachment_retrieval_max_scrolls):
                        for card in list(lst.GetChildren()):
                            try:
                                if not self._is_media_card_class(card.ClassName or ""):
                                    continue
                                rect = card.BoundingRectangle
                                key = (rect.left, rect.top, rect.right, rect.bottom)
                                if key in seen:
                                    continue
                                seen.add(key)
                                if not self._media_card_matches_file(card, file_name):
                                    continue
                                if not self._click_media_card(uia, card):
                                    continue
                                time.sleep(0.8)
                                action_clicked = self._click_preview_action(auto.GetRootControl())
                                source = self._wait_for_cached_file(file_name, 12.0 if action_clicked else 2.0)
                                if source is not None:
                                    break
                            except Exception:
                                continue
                        if source is not None:
                            break
                        rect = lst.BoundingRectangle
                        uia._set_cursor((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
                        uia._mouse_wheel(120)
                        time.sleep(0.2)
        if source is None:
            source = self._retrieve_via_ocr_gui(group_name, file_name)
        if source is None or not source.is_file():
            raise RuntimeError("微信未将目标卡片下载到本机")
        if not self._attachment_file_matches_name(str(source), file_name):
            raise ValueError("微信缓存内容与附件文件类型不匹配")
        safe_name = self._safe_attachment_name(file_name)
        staged = inbox / f"job_{int(task.get('job_id') or 0)}_{secrets.token_hex(8)}_{safe_name}"
        shutil.copyfile(source, staged)
        return str(staged)

    def _retrieve_via_ocr_gui(self, group_name: str, file_name: str) -> Path | None:
        """Fallback for WeChat 4.1 self-drawn chat surfaces.

        ``WeChatGUI`` uses real mouse input and local OCR only. We match the
        exact card filename before clicking, then look for the download/original
        action in the visible preview. No text is typed or sent.
        """
        try:
            gui = self._new_ocr_gui()
            if gui is None:
                return None
            if not gui.open_chat(group_name):
                return None
            target = (file_name or "").casefold()
            stem = Path(file_name or "").stem.casefold()
            for _ in range(get_settings().attachment_retrieval_max_scrolls):
                rows = gui.ocr_zoomed(
                    (gui.right_pane_left, 0, gui.render_w, gui.render_h), scale=2
                )
                for text, x, y, w, h in rows:
                    value = str(text or "").strip().casefold()
                    if not value or (target not in value and (not stem or stem not in value)):
                        continue
                    gui.wx_click(gui.origin_x + x + w // 2, gui.origin_y + y + h // 2)
                    time.sleep(0.8)
                    action = None
                    for expected in ("图片原始大小", "下载原图", "下载文件", "下载"):
                        for label, ax, ay, aw, ah in gui.ocr_zoomed(
                            (0, 0, gui.render_w, gui.render_h), scale=2
                        ):
                            if str(label or "").strip() == expected:
                                action = (ax, ay, aw, ah)
                                break
                        if action:
                            break
                    if action:
                        ax, ay, aw, ah = action
                        gui.wx_click(gui.origin_x + ax + aw // 2, gui.origin_y + ay + ah // 2)
                    cached = self._wait_for_cached_file(file_name, 12.0 if action else 3.0)
                    if cached is not None:
                        return cached
                # Scroll the message pane upward through the OCR driver's
                # coordinate input, allowing older attachments to be found.
                try:
                    gui._input._user32.SetCursorPos(
                        gui.origin_x + (gui.right_pane_left + gui.render_w) // 2,
                        gui.origin_y + int(gui.render_h * 0.55),
                    )
                    gui._input.wheel(-120)
                except Exception:
                    return None
                time.sleep(0.25)
        except Exception as exc:
            self._last_error = str(exc)
        return None

    @staticmethod
    def _new_ocr_gui() -> Any | None:
        """Construct the OCR driver without its blocking first-run calibration.

        Calibration performs several screen OCR passes and can block for many
        seconds when the desktop is covered or the Windows OCR runtime is not
        available. The bridge must remain responsive; existing saved layouts
        are still loaded by the library, while the first run safely uses its
        conservative default ratios.
        """
        try:
            from wechatauto.guia import WeChatGUI

            original = WeChatGUI.calibrate_layout
            WeChatGUI.calibrate_layout = lambda self, save=True: False
            try:
                gui = WeChatGUI()
            finally:
                WeChatGUI.calibrate_layout = original
            # A tray/minimized Weixin window can be reported as visible while
            # living at (-32000, -32000). Restore it before any OCR or mouse
            # operation; otherwise the bridge would click an off-screen HWND.
            rect = getattr(gui, "render_rect", None)
            if rect and (rect[2] <= 0 or rect[3] <= 0 or rect[0] < -1000 or rect[1] < -1000):
                try:
                    gui.bring_to_front()
                    gui._update_render_rect()
                    rect = gui.render_rect
                except Exception:
                    return None
            if not rect or rect[2] <= 0 or rect[3] <= 0 or rect[0] < -1000 or rect[1] < -1000:
                return None
            return gui
        except Exception:
            return None

    def _ingest_raw(self, db, payload: MessageIn, raw: dict[str, Any]) -> None:
        message, _ = asyncio.run(ingest_message(db, payload))

        def _apply_raw_fields() -> None:
            message.raw_content = self._raw_content_text(raw)
            message.raw_local_type = int(raw.get("_local_type")) if isinstance(raw.get("_local_type"), int) else None
            message.sort_seq = int(raw.get("sort_seq")) if raw.get("sort_seq") is not None else None
            message.parse_status = "parsed"

        commit_with_retry(db, _apply_raw_fields)

    def _save_ingestion_state(self, db, group: Group, raw: dict[str, Any], error: str = "") -> None:
        seq = int(raw.get("sort_seq") or 0)
        state = db.get(GroupIngestionState, group.id)
        if state is None:
            state = GroupIngestionState(group_id=group.id)
            db.add(state)
        state.last_saved_sort_seq = max(state.last_saved_sort_seq or 0, seq)
        state.last_ingested_at = datetime.now(timezone.utc).replace(tzinfo=None)
        timestamp = int(raw.get("create_time") or 0)
        if timestamp:
            state.last_message_time = datetime.fromtimestamp(timestamp, timezone.utc).replace(tzinfo=None)
            delay = max(0.0, (state.last_ingested_at - state.last_message_time).total_seconds())
            state.max_capture_delay_seconds = max(state.max_capture_delay_seconds or 0.0, delay)
        state.last_error = error
        db.commit()

    def backfill(self, days: int | None = None, limit: int | None = None) -> dict[str, Any]:
        """Import text messages produced while this application was stopped."""
        with self._lock:
            wechat_db = self.connect()
            cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
                days=days if days is not None else get_settings().history_backfill_days
            )
            max_messages = limit if limit is not None else get_settings().history_backfill_limit
            total = 0
            groups = 0
            with SessionLocal() as db:
                enabled = self._load_selected_groups(db)
                if not enabled:
                    raise ValueError("请先选择至少一个需要监听的微信群")
                for group in enabled:
                    group_id = group.wechat_group_id
                    rows = self._read_all_messages(group_id, limit=max_messages)
                    for raw in rows:
                        payload = self._payload_from_raw(raw, group_id)
                        if payload is None:
                            # Reconcile records created by older versions that
                            # treated filename-only cards as text. Keep the raw
                            # row for audit, but stop it contaminating text
                            # requirement contexts on the next rebuild.
                            source_id = f"wechat4:{group_id}:{raw.get('sort_seq') or raw.get('local_id')}"
                            stale = db.scalar(select(WechatMessage).where(WechatMessage.source_message_id == source_id))
                            if stale is not None and str(raw.get("type") or "") not in {"文本", "text"}:
                                stale.message_type = "card"
                                stale.parse_status = "unsupported_type"
                            commit_with_retry(db, lambda: self._save_ingestion_state(db, group, raw))
                            continue
                        if payload.message_time < cutoff:
                            continue
                        existing = db.scalar(
                            select(WechatMessage).where(
                                WechatMessage.source_message_id == payload.source_message_id
                            )
                        )
                        if existing is None:
                            self._ingest_raw(db, payload, raw)
                        else:
                            # Reparse existing rows as the connector improves
                            # its XML/text decoding.  This keeps backfill
                            # idempotent while repairing older truncated data.
                            existing.sender_id = payload.sender_id
                            existing.sender_name = payload.sender_name
                            existing.sender_role = self._member_roles.get(group_id, {}).get(
                                payload.sender_id, existing.sender_role
                            )
                            existing.content = payload.content
                            existing.message_type = payload.message_type
                            existing.message_time = payload.message_time
                            existing.mentioned_names = json.dumps(payload.mentioned_names, ensure_ascii=False)
                            existing.mentioned_member_ids = json.dumps(payload.mentioned_member_ids, ensure_ascii=False)
                            existing.mention_status = payload.mention_status
                            existing.message_time_missing = payload.message_time_missing
                            existing.message_time_note = payload.message_time_note
                            existing.capture_delay_seconds = max(0.0, (datetime.now(timezone.utc).replace(tzinfo=None) - payload.message_time).total_seconds())
                            existing.content_hash = hashlib.sha256(
                                f"{payload.group_id}|{payload.sender_id}|"
                                f"{payload.message_time.isoformat()}|{payload.content}".encode("utf-8")
                            ).hexdigest()
                            existing.raw_content = self._raw_content_text(raw)
                            existing.raw_local_type = int(raw.get("_local_type")) if isinstance(raw.get("_local_type"), int) else None
                            existing.sort_seq = int(raw.get("sort_seq")) if raw.get("sort_seq") is not None else None
                            existing.parse_status = "parsed"
                            db.commit()
                        def _apply_state() -> None:
                            state = db.get(GroupIngestionState, group.id)
                            if state is None:
                                state = GroupIngestionState(group_id=group.id)
                                db.add(state)
                            seq = int(raw.get("sort_seq") or 0)
                            state.last_saved_sort_seq = max(state.last_saved_sort_seq or 0, seq)
                            state.last_message_time = payload.message_time
                            state.last_ingested_at = datetime.now(timezone.utc).replace(tzinfo=None)
                            delay = max(0.0, (datetime.now(timezone.utc).replace(tzinfo=None) - payload.message_time).total_seconds())
                            state.max_capture_delay_seconds = max(state.max_capture_delay_seconds or 0.0, delay)
                            state.last_error = ""

                        commit_with_retry(db, _apply_state)
                        total += 1
                    groups += 1
                deduplicate_requirements(db)
                repair_requirement_dates(db)
                for requirement in db.scalars(select(Requirement)).all():
                    cleaned = clean_requirement_text(requirement.problem_description)
                    if cleaned:
                        requirement.problem_description = cleaned
                db.commit()
            self._last_backfill_count = total
            self._last_backfill_at = datetime.now(timezone.utc).isoformat()
            self._last_error = ""
            return {"groups": groups, "messages": total, "cutoff": cutoff.isoformat()}

    def start(self, *, backfill: bool = True) -> dict[str, Any]:
        with self._lock:
            if self._running:
                return self.status()
            wechat_db = self.connect()
            with SessionLocal() as db:
                enabled = self._load_selected_groups(db)
                if not enabled:
                    raise ValueError("请先选择至少一个需要监听的微信群")
            # Recover the outage window before setting listener watermarks.
            # The database uniqueness guard makes repeated recovery safe.
            if backfill:
                self.backfill()
            with SessionLocal() as db:
                self._watermarks = {}
                groups_by_id = {group.wechat_group_id: group for group in enabled}
                for group_id in self._watched_groups:
                    group = groups_by_id[group_id]
                    state = db.get(GroupIngestionState, group.id)
                    self._watermarks[group_id] = state.last_saved_sort_seq if state else 0
            self._poll_stop.clear()
            self._poll_thread = threading.Thread(
                target=self._poll_loop, name="wechat-shard-listener", daemon=True
            )
            self._poll_thread.start()
            self._running = True
            self._last_error = ""
            return self.status()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._poll_stop.set()
            if self._poll_thread is not None:
                self._poll_thread.join(timeout=5)
            self._poll_thread = None
            self._listener = None
            self._running = False
            return self.status()

    def _poll_loop(self) -> None:
        while not self._poll_stop.is_set():
            for group_id in tuple(self._watched_groups):
                try:
                    with SessionLocal() as db:
                        group = db.scalar(select(Group).where(Group.wechat_group_id == group_id))
                        state = db.get(GroupIngestionState, group.id) if group else None
                        watermark = max(self._watermarks.get(group_id, 0), state.last_saved_sort_seq if state else 0)
                    rows = self._read_all_messages(group_id, limit=10000, after_seq=watermark)
                    self._last_error = ""
                    with SessionLocal() as db:
                        group = db.scalar(select(Group).where(Group.wechat_group_id == group_id))
                        state = db.get(GroupIngestionState, group.id) if group else None
                        if state is not None:
                            state.backlog_count = len(rows)
                            state.last_error = ""
                            db.commit()
                    for raw in rows:
                        seq = int(raw.get("sort_seq") or 0)
                        if seq <= watermark:
                            continue
                        saved = self._on_message({**raw, "username": group_id}, None)
                        if saved:
                            watermark = max(watermark, seq)
                            self._watermarks[group_id] = watermark
                    with SessionLocal() as db:
                        group = db.scalar(select(Group).where(Group.wechat_group_id == group_id))
                        state = db.get(GroupIngestionState, group.id) if group else None
                        if state is not None:
                            state.backlog_count = max(0, len(rows) - sum(1 for raw in rows if int(raw.get("sort_seq") or 0) <= watermark))
                            db.commit()
                except Exception as exc:
                    self._last_error = str(exc)
                    with SessionLocal() as db:
                        group = db.scalar(select(Group).where(Group.wechat_group_id == group_id))
                        state = db.get(GroupIngestionState, group.id) if group else None
                        if state is not None:
                            state.last_error = str(exc)[:2000]
                            db.commit()
            self._poll_stop.wait(1.0)

    def _on_message(self, raw: dict[str, Any], _listener: Any) -> bool:
        try:
            group_id = str(raw["username"])
            payload = self._payload_from_raw(raw, group_id)
            if payload is None:
                with SessionLocal() as db:
                    group = db.scalar(select(Group).where(Group.wechat_group_id == group_id))
                    if group is not None:
                        self._save_ingestion_state(db, group, raw)
                return True
            with SessionLocal() as db:
                self._ingest_raw(db, payload, raw)
                group = db.scalar(select(Group).where(Group.wechat_group_id == group_id))
                if group is not None:
                    self._save_ingestion_state(db, group, raw)
            self._last_message_at = datetime.now(timezone.utc).isoformat()
            self._last_error = ""
            return True
        except Exception as exc:
            self._last_error = str(exc)
            return False


# macOS uses the Chatlog HTTP adapter; Windows keeps the original connector.
if sys.platform == "darwin":
    from .mac_wxkey_connector import WxKeyConnector

    wechat_connector = WxKeyConnector()
else:
    wechat_connector = WeChatConnector()
