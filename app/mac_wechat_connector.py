"""macOS adapter backed by the local Chatlog HTTP service.

The Windows connector is not loaded on macOS because it depends on Win32 and
WeChat's Windows data layout.  This adapter uses a local Chatlog instance to
read the user's own already-decrypted WeChat data and exposes the original
collector workflow without changing the dashboard UI.
"""

from __future__ import annotations

import re
import shutil
import threading
import zipfile
from pathlib import Path
from xml.etree import ElementTree
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy import select

from .config import get_settings
from .db import SessionLocal
from .models import Group, GroupIngestionState, GroupMember, WechatMessage
from .schemas import MessageIn
from .services import ingest_message


class ChatlogConnector:
    """Bridge the original collector models to Chatlog's local HTTP API."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._poll_thread: threading.Thread | None = None
        self._poll_stop = threading.Event()
        self._running = False
        self._last_error = ""
        self._last_message_at: str | None = None
        self._last_backfill_at: str | None = None
        self._last_backfill_count = 0
        self._watched_groups: dict[str, str] = {}

    def _client(self) -> httpx.Client:
        return httpx.Client(base_url=get_settings().chatlog_base_url, timeout=20, trust_env=False)

    def _api_ready(self) -> bool:
        try:
            with self._client() as client:
                response = client.get("/api/v1/session", params={"limit": 1})
                return response.status_code == 200
        except Exception as exc:
            self._last_error = self._friendly_error(exc)
            return False

    @staticmethod
    def _friendly_error(exc: Exception) -> str:
        if isinstance(exc, httpx.ConnectError):
            return "Chatlog HTTP 服务未启动；请先运行 chatlog 的 server/HTTP 服务"
        response = getattr(exc, "response", None)
        if response is not None and response.status_code == 503:
            return "Chatlog 已连接，但本地微信数据库尚未解密完成"
        return str(exc)

    def status(self) -> dict[str, Any]:
        connected = self._api_ready()
        self._load_selected_groups()
        return {
            "connected": connected,
            "source_mode": "chatlog",
            "chatlog_url": get_settings().chatlog_base_url,
            "ui_automation_available": False,
            "ui_automation_error": "" if connected else "Chatlog 服务不可用或数据库尚未解密",
            "running": self._running,
            "account_name": "Chatlog",
            "watched_group_count": len(self._watched_groups),
            "watched_groups": list(self._watched_groups.values()),
            "last_message_at": self._last_message_at,
            "last_backfill_at": self._last_backfill_at,
            "last_backfill_count": self._last_backfill_count,
            "last_error": self._last_error,
            "text_only_mode": True,
        }

    def sync_groups(self) -> dict[str, int]:
        try:
            with self._client() as client:
                response = client.get("/api/v1/chatroom", params={"format": "json", "limit": 0})
                response.raise_for_status()
                rooms = response.json().get("items", [])
        except Exception as exc:
            raise ValueError(self._friendly_error(exc)) from exc

        group_count = 0
        member_count = 0
        with SessionLocal() as db:
            for room in rooms:
                group_id = str(room.get("name") or "").strip()
                if not group_id:
                    continue
                group_name = str(room.get("remark") or room.get("nickName") or group_id)
                group = db.scalar(select(Group).where(Group.wechat_group_id == group_id))
                if group is None:
                    group = Group(wechat_group_id=group_id, group_name=group_name, enabled=False)
                    db.add(group)
                    db.flush()
                else:
                    group.group_name = group_name
                group_count += 1

                for user in room.get("users") or []:
                    member_id = str(user.get("userName") or "").strip()
                    if not member_id:
                        continue
                    display_name = str(user.get("displayName") or member_id)
                    member = db.scalar(
                        select(GroupMember).where(
                            GroupMember.group_id == group.id,
                            GroupMember.wechat_member_id == member_id,
                        )
                    )
                    if member is None:
                        db.add(
                            GroupMember(
                                group_id=group.id,
                                wechat_member_id=member_id,
                                display_name=display_name,
                                display_name_source="chatlog",
                                role="unknown",
                                enabled=True,
                            )
                        )
                        member_count += 1
                    elif member.display_name != display_name:
                        member.display_name = display_name
                        member.display_name_source = "chatlog"
            db.commit()
        self._load_selected_groups()
        return {"groups": group_count, "members": member_count}

    def backfill(self, days: int | None = None, limit: int | None = None) -> dict[str, Any]:
        settings = get_settings()
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            days=days if days is not None else settings.history_backfill_days
        )
        selected = self._selected_groups()
        if not selected:
            raise ValueError("请先选择至少一个需要监听的微信群")

        total = 0
        start_date = cutoff.date()
        end_date = datetime.now(timezone.utc).astimezone().date() + timedelta(days=1)
        time_range = f"{start_date.isoformat()}~{end_date.isoformat()}"
        max_messages = limit if limit is not None else settings.history_backfill_limit
        with self._client() as client:
            for group_id, group_name in selected.items():
                response = client.get(
                    "/api/v1/chatlog",
                    params={"time": time_range, "talker": group_id, "format": "json"},
                )
                response.raise_for_status()
                for raw in response.json():
                    if total >= max_messages:
                        break
                    if self._ingest_raw(raw, group_id, group_name):
                        total += 1
        self._last_backfill_at = datetime.now(timezone.utc).isoformat()
        self._last_backfill_count = total
        return {"groups": len(selected), "messages": total, "cutoff": cutoff.isoformat()}

    def start(self, *, backfill: bool = True) -> dict[str, Any]:
        with self._lock:
            if self._running:
                return self.status()
            if not self._api_ready():
                raise ValueError("Chatlog 服务不可用；请先启动 Chatlog HTTP 服务并完成本地数据库解密")
            self._load_selected_groups()
            if not self._watched_groups:
                raise ValueError("请先选择至少一个需要监听的微信群")
            self._poll_stop.clear()
            self._poll_thread = threading.Thread(target=self._poll_loop, name="chatlog-poller", daemon=True)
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
            self._running = False
            return self.status()

    def _poll_loop(self) -> None:
        settings = get_settings()
        while not self._poll_stop.is_set():
            try:
                selected = self._selected_groups()
                if selected:
                    today = datetime.now().astimezone().date().isoformat()
                    total = 0
                    with self._client() as client:
                        for group_id, group_name in selected.items():
                            response = client.get(
                                "/api/v1/chatlog",
                                params={"time": today, "talker": group_id, "format": "json"},
                            )
                            response.raise_for_status()
                            for raw in response.json():
                                if self._ingest_raw(raw, group_id, group_name):
                                    total += 1
                    self._last_error = ""
                else:
                    self._last_error = ""
            except Exception as exc:
                self._last_error = str(exc)
            self._poll_stop.wait(settings.chatlog_poll_seconds)

    def _ingest_raw(self, raw: dict[str, Any], group_id: str, group_name: str) -> bool:
        if not raw.get("isChatRoom") or int(raw.get("type") or 0) != 1:
            return False
        seq = int(raw.get("seq") or 0)
        content = str(raw.get("content") or "").strip()
        if not content:
            return False
        with SessionLocal() as db:
            group = db.scalar(select(Group).where(Group.wechat_group_id == group_id))
            if group is None:
                return False
            state = db.get(GroupIngestionState, group.id)
            watermark = state.last_saved_sort_seq if state else 0
            if seq <= watermark:
                return False

            sender_id = str(raw.get("sender") or "")
            sender_name = str(raw.get("senderName") or sender_id or "未知成员")
            role = "internal" if raw.get("isSelf") else "customer"
            self._ensure_member(db, group.id, sender_id, sender_name, role)
            occurred = datetime.fromisoformat(str(raw["time"]).replace("Z", "+00:00"))
            payload = MessageIn(
                source_message_id=f"chatlog:{group_id}:{seq}",
                group_id=group_id,
                group_name=group_name,
                sender_id=sender_id,
                sender_name=sender_name,
                content=content,
                message_type="text",
                message_time=occurred,
            )
            message, _ = self._run_ingest(db, payload)
            message.raw_content = "chatlog"
            message.sort_seq = seq
            db.commit()
            self._save_state(db, group, seq, occurred)
            self._last_message_at = datetime.now(timezone.utc).isoformat()
            return True

    @staticmethod
    def _run_ingest(db: Any, payload: MessageIn):
        import asyncio

        return asyncio.run(ingest_message(db, payload))

    def _ensure_member(self, db: Any, group_id: int, sender_id: str, sender_name: str, role: str) -> None:
        if not sender_id:
            return
        member = db.scalar(
            select(GroupMember).where(
                GroupMember.group_id == group_id,
                GroupMember.wechat_member_id == sender_id,
            )
        )
        if member is None:
            db.add(
                GroupMember(
                    group_id=group_id,
                    wechat_member_id=sender_id,
                    display_name=sender_name,
                    display_name_source="chatlog",
                    role=role,
                    enabled=True,
                )
            )
            db.flush()
        elif member.role == "unknown":
            member.role = role

    def _save_state(self, db: Any, group: Group, seq: int, occurred: datetime) -> None:
        state = db.get(GroupIngestionState, group.id)
        if state is None:
            state = GroupIngestionState(group_id=group.id)
            db.add(state)
        naive_utc = occurred.astimezone(timezone.utc).replace(tzinfo=None)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        state.last_saved_sort_seq = max(state.last_saved_sort_seq or 0, seq)
        state.last_message_time = naive_utc
        state.last_ingested_at = now
        state.last_error = ""
        state.max_capture_delay_seconds = max(
            state.max_capture_delay_seconds or 0.0,
            max(0.0, (now - naive_utc).total_seconds()),
        )

    @staticmethod
    def _safe_attachment_name(name: str) -> str:
        value = Path(name or "attachment").name
        return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value) or "attachment"

    @staticmethod
    def _attachment_file_matches_name(file_path: str, expected_name: str) -> bool:
        path = Path(file_path)
        suffix = Path(expected_name or file_path).suffix.lower()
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
            if suffix == ".png":
                return header.startswith(b"\x89PNG\r\n\x1a\n")
            if suffix in {".jpg", ".jpeg"}:
                return header.startswith(b"\xff\xd8\xff")
            return True
        except (OSError, zipfile.BadZipFile):
            return False

    @staticmethod
    def _image_size(path: str | None) -> tuple[int | None, int | None]:
        if not path:
            return None, None
        try:
            data = Path(path).read_bytes()
            if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
                return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
            if data.startswith(b"\xff\xd8") and len(data) >= 64:
                offset = 2
                while offset + 9 < len(data):
                    if data[offset] != 0xFF:
                        offset += 1
                        continue
                    marker = data[offset + 1]
                    length = int.from_bytes(data[offset + 2:offset + 4], "big")
                    if marker in {0xC0, 0xC1, 0xC2, 0xC3} and offset + 9 <= len(data):
                        return (
                            int.from_bytes(data[offset + 7:offset + 9], "big"),
                            int.from_bytes(data[offset + 5:offset + 7], "big"),
                        )
                    offset += 2 + length
        except OSError:
            pass
        return None, None

    @staticmethod
    def _extract_ocr_text(_image_path: str) -> str:
        return ""

    @staticmethod
    def _extract_document_text(file_path: str) -> str:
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
                output: list[str] = []
                for name in names:
                    try:
                        root = ElementTree.fromstring(archive.read(name))
                        output.extend(part.strip() for part in root.itertext() if part.strip())
                    except (KeyError, ElementTree.ParseError):
                        continue
                return "\n".join(output)[:12000]
        except (OSError, zipfile.BadZipFile):
            return ""

    def _copy_cached_attachment(self, attachment: Any, source: Path) -> str:
        if not self._attachment_file_matches_name(str(source), attachment.file_name or source.name):
            raise ValueError("导入文件内容与附件类型不匹配")
        storage = Path(get_settings().attachment_storage_dir).expanduser().resolve()
        storage.mkdir(parents=True, exist_ok=True)
        name = self._safe_attachment_name(attachment.file_name or source.name)
        target = storage / f"attachment_{attachment.id}_{name}"
        if source.resolve() == target.resolve():
            return str(target)
        shutil.copyfile(source, target)
        return str(target)

    def _selected_groups(self) -> dict[str, str]:
        with SessionLocal() as db:
            return self._load_selected_groups(db)

    def _load_selected_groups(self, db: Any | None = None) -> dict[str, str]:
        if db is not None:
            rows = list(db.scalars(select(Group).where(Group.enabled.is_(True))).all())
            self._watched_groups = {row.wechat_group_id: row.group_name for row in rows}
            return self._watched_groups
        with SessionLocal() as session:
            return self._load_selected_groups(session)
