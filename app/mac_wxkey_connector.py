"""macOS connector backed by wxkey-hook decrypted WeChat 4.1 databases."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import sqlite3
import logging
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy import select

from .config import get_settings
from .db import SessionLocal, commit_with_retry
from .models import Group, GroupIngestionState, GroupMember, WechatMessage
from .schemas import MessageIn
from .services import ingest_message

_ZSTD = None
try:
    _ZSTD = importlib.import_module("zstandard")
except ImportError:
    _ZSTD = None


def _md5_table(value: str) -> str:
    return "Msg_" + hashlib.md5(value.encode("utf-8")).hexdigest()


def _decompress_content(value: bytes | str | None) -> str:
    if not value:
        return ""
    if isinstance(value, str):
        return value
    if value[:4] == b"\x28\xb5\x2f\xfd" and _ZSTD is not None:
        try:
            value = _ZSTD.ZstdDecompressor().decompress(value)
        except Exception:
            return ""
    return value.decode("utf-8", errors="replace")


class WxKeyConnector:
    """Read only adapter over databases produced by tools/wxkey-hook."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._nick_cache: dict[str, dict[str, str]] = {}
        self._nick_cache_at: float = 0.0
        self._poll_thread: threading.Thread | None = None
        self._poll_stop = threading.Event()
        self._running = False
        self._last_error = ""
        self._last_message_at: str | None = None
        self._last_backfill_at: str | None = None
        self._last_backfill_count = 0
        self._last_refresh_at: str | None = None
        self._last_refresh_changed = 0
        self._last_refresh_checked = 0
        self._last_refresh_error = ""
        self._watched_groups: dict[str, str] = {}

    def _root(self) -> Path:
        return Path(get_settings().wxkey_decrypted_dir).expanduser().resolve()

    def _required_files(self) -> list[Path]:
        root = self._root()
        return [root / "contact" / "contact.db", *sorted(root.glob("message/message_*.db"))]

    def _ready(self) -> bool:
        files = self._required_files()
        if not files[0].is_file() or len(files) < 2:
            return False
        try:
            with sqlite3.connect(f"file:{files[0]}?mode=ro", uri=True) as conn:
                conn.execute("select 1").fetchone()
            return True
        except Exception:
            return False

    def _self_wxid(self) -> str:
        configured = get_settings().wxkey_self_wxid.strip()
        if configured:
            return configured
        # Fallback: account wxid is usually the basename of the source db_storage parent.
        return "unknown-self"

    def status(self) -> dict[str, Any]:
        ready = self._ready()
        self._load_selected_groups()
        return {
            "connected": ready,
            "source_mode": "wxkey",
            "decrypted_dir": str(self._root()),
            "ui_automation_available": False,
            "ui_automation_error": "" if ready else "wxkey 解密数据库尚未生成",
            "running": self._running,
            "account_name": self._self_wxid(),
            "watched_group_count": len(self._watched_groups),
            "watched_groups": list(self._watched_groups.values()),
            "last_message_at": self._last_message_at,
            "last_backfill_at": self._last_backfill_at,
            "last_backfill_count": self._last_backfill_count,
            "last_refresh_at": self._last_refresh_at,
            "last_refresh_changed": self._last_refresh_changed,
            "last_refresh_checked": self._last_refresh_checked,
            "last_refresh_error": self._last_refresh_error,
            "last_error": self._last_error,
            "text_only_mode": True,
        }

    def sync_groups(self) -> dict[str, int]:
        root = self._root()
        contact_db = root / "contact" / "contact.db"
        if not contact_db.is_file():
            raise ValueError("wxkey 解密数据库尚未生成；请先运行 setup_wxkey_mac.command")
        groups = 0
        with SessionLocal() as db:
            with sqlite3.connect(f"file:{contact_db}?mode=ro", uri=True) as src:
                rows = src.execute(
                    "select username, ifnull(remark,''), ifnull(nick_name,'') "
                    "from contact where username like '%@chatroom' order by username"
                ).fetchall()
            for username, remark, nick_name in rows:
                group_name = remark or nick_name or username
                group = db.scalar(select(Group).where(Group.wechat_group_id == username))
                if group is None:
                    db.add(Group(wechat_group_id=username, group_name=group_name, enabled=False))
                else:
                    group.group_name = group_name
                groups += 1
            db.commit()
        self._load_selected_groups()
        return {"groups": groups, "members": 0}

    def _sync_attachments_after_refresh(self) -> None:
        """wxkey 刷新后同步确定性解析的监控群文件卡。

        安全面：只读解密库、写入采集器数据库、扫描微信已落盘缓存；
        绝不激活微信窗口、绝不发送键盘/鼠标事件。
        """
        settings = get_settings()
        if not settings.multimodal_enabled or not settings.attachment_autosync_enabled:
            return
        try:
            from .attachment_content import archive_all_requirement_files
            from .attachment_sync import sync_wechat_attachment_files
            db = SessionLocal()
            try:
                result = sync_wechat_attachment_files(db)
                new_items = result.get("new_attachments") or []
                self._notify_new_attachments(new_items)

                # 原生聊天图片：先入库元数据，本地已有缓存时自动解密抓取。
                # 周期只扫近 7 天；历史图片可通过专用接口补抓 60 天。
                from .wxkey_media import capture_native_images
                native = capture_native_images(db, days=7)

                ocr = {"ocr_done": 0}
                if settings.ocr_enabled:
                    ocr = archive_all_requirement_files(db)
                # 手动另存图片按 MD5 对齐 pending_capture 原生消息
                # （霍曼等群的问题反馈图不点开微信就无法落地，靠手动另存补齐）。
                from .attachment_sync import (
                    match_manual_images_by_ocr,
                    match_manual_saves_to_native_captures,
                )
                native_manual = match_manual_saves_to_native_captures(db)
                card_manual = match_manual_images_by_ocr(db)
                if (result.get("imported") or result.get("matched_local")
                        or native.get("captured") or native.get("metadata_created")
                        or ocr.get("ocr_done") or native_manual.get("matched")
                        or card_manual.get("matched")):
                    logger.info(
                        "附件安全同步: 文件新增 %s，本机命中 %s，待取回 %s；"
                        "原生图片捕获 %s、新增元数据 %s；手动图MD5对齐 %s；manual图片OCR匹配 %s；OCR %s",
                        result.get("imported", 0),
                        result.get("matched_local", 0),
                        result.get("pending_remote", 0),
                        native.get("captured", 0),
                        native.get("metadata_created", 0),
                        native_manual.get("matched", 0),
                        card_manual.get("matched", 0),
                        ocr.get("ocr_done", 0),
                    )
            finally:
                db.close()
        except Exception as exc:  # 自动化失败不影响主刷新
            logger.warning("附件安全同步失败: %s", str(exc)[:200])

    def _notify_new_attachments(self, items: list[dict[str, Any]]) -> None:
        """macOS 通知提醒用户手动打开最新附件；不自动操作微信。"""
        if not items or not get_settings().attachment_notifications_enabled:
            return
        cutoff = datetime.now(timezone.utc) - timedelta(
            minutes=max(1, get_settings().attachment_notification_recent_minutes)
        )
        recent = []
        for item in items:
            occurred = item.get("message_time")
            if not isinstance(occurred, datetime):
                continue
            if occurred.tzinfo is None:
                occurred = occurred.replace(tzinfo=timezone.utc)
            if occurred.astimezone(timezone.utc) >= cutoff:
                recent.append(item)
        if not recent:
            return

        if len(recent) == 1:
            item = recent[0]
            title = "微信客户附件"
            subtitle = str(item.get("sender_name") or "客户")
            body = f"请点开一次：{item.get('file_name') or '附件'}"
        else:
            names = "、".join(
                str(item.get("file_name") or "附件") for item in recent[:3]
            )
            title = "微信客户附件"
            subtitle = f"{len(recent)} 个新文件"
            body = f"请在微信中点开一次：{names}" + ("…" if len(recent) > 3 else "")

        script = (
            'display notification ' + self._applescript_string(body)
            + ' with title ' + self._applescript_string(title)
            + ' subtitle ' + self._applescript_string(subtitle)
            + ' sound name "Glass"'
        )
        try:
            subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
        except Exception as exc:
            logger.warning("附件通知失败: %s", str(exc)[:200])

    @staticmethod
    def _applescript_string(value: Any) -> str:
        text = str(value or "").replace("\\", "\\\\").replace('"', '\\"')
        return '"' + text + '"'

    def _refresh_decrypted_databases(self) -> bool:
        """Refresh decrypted DBs even when uvicorn was started directly."""
        root = self._root()
        keys_file = root.parent / "keys.json"
        project_root = Path(__file__).resolve().parents[1]
        script = project_root / "tools" / "wxkey-hook" / "refresh_incremental.py"
        if not keys_file.is_file() or not script.is_file():
            self._last_refresh_error = "keys.json 或 refresh_incremental.py 不存在"
            return False
        try:
            result = subprocess.run(
                [sys.executable, str(script), "--keys-file", str(keys_file),
                 "--db-dir", "auto", "--out-dir", str(root), "--once"],
                cwd=str(script.parent),
                capture_output=True,
                text=True,
                timeout=120,
            )
            changed = checked = 0
            for line in (result.stdout or "").splitlines():
                if "refreshed=" in line and "unchanged_or_failed=" in line:
                    try:
                        parts=dict(part.split("=",1) for part in line.split("refreshed=",1)[1].split() if "=" in part)
                        changed=int(parts.get("refreshed",0)); checked=int(parts.get("unchanged_or_failed",0))
                    except Exception:
                        pass
            self._last_refresh_at = datetime.now(timezone.utc).isoformat()
            self._last_refresh_changed = changed
            self._last_refresh_checked = checked
            if result.returncode:
                self._last_refresh_error = (result.stderr or result.stdout or "refresh failed").strip()[-1000:]
                return False
            self._last_refresh_error = ""
            try:
                self._sync_attachments_after_refresh()
            except Exception:
                pass
            return True
        except Exception as exc:
            self._last_refresh_at = datetime.now(timezone.utc).isoformat()
            self._last_refresh_error = str(exc)[-1000:]
            return False

    def _poll_cutoff(self, group_id: str) -> datetime:
        """Continue from the stored message time after restarts/downtime."""
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=2)
        try:
            with SessionLocal() as db:
                group = db.scalar(select(Group).where(Group.wechat_group_id == group_id))
                state = db.get(GroupIngestionState, group.id) if group else None
                if state and state.last_message_time:
                    cutoff = min(cutoff, state.last_message_time - timedelta(minutes=10))
        except Exception:
            pass
        return cutoff

    def backfill(self, days: int | None = None, limit: int | None = None) -> dict[str, Any]:
        settings = get_settings()
        # 并发守卫：补抓与实时轮询/重复点击并发时，同一消息可能同时通过
        # 存在性检查造成 UNIQUE 冲突（2026-11-20 用户反馈）。进行中直接返回。
        with self._lock:
            if getattr(self, "_backfill_running", False):
                return {"ok": False, "reason": "已有补抓任务进行中，请稍后再试",
                        "messages": 0, "groups": 0}
            self._backfill_running = True
        duplicates = 0
        failed = 0
        try:
            cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
                days=days if days is not None else settings.history_backfill_days
            )
            selected = self._selected_groups()
            if not selected:
                raise ValueError("请先选择至少一个需要监听的微信群")
            remaining = limit if limit is not None else settings.history_backfill_limit
            total = 0
            groups = 0
            for group_id, group_name in selected.items():
                count = 0
                for raw in self._read_messages(group_id, cutoff):
                    if remaining <= 0:
                        break
                    # 单条容错：已存在（UNIQUE 冲突）或单条异常都跳过继续，
                    # 不让一条旧消息中断整个 60 天补抓。
                    try:
                        ingested = self._ingest_raw(raw, group_id, group_name, ignore_watermark=True)
                    except Exception as exc:
                        if "UNIQUE constraint failed" in str(exc):
                            duplicates += 1
                        else:
                            failed += 1
                        continue
                    if ingested:
                        count += 1
                        remaining -= 1
                if count:
                    groups += 1
                total += count
            self._last_backfill_at = datetime.now(timezone.utc).isoformat()
            self._last_backfill_count = total
            return {"ok": True, "groups": groups, "messages": total,
                    "duplicates": duplicates, "failed": failed,
                    "cutoff": cutoff.isoformat()}
        finally:
            with self._lock:
                self._backfill_running = False

    def start(self, *, backfill: bool = True) -> dict[str, Any]:
        with self._lock:
            if self._running:
                return self.status()
            if not self._ready():
                raise ValueError("wxkey 解密数据库尚未生成；请先运行 setup_wxkey_mac.command")
            self._load_selected_groups()
            if not self._watched_groups:
                raise ValueError("请先选择至少一个需要监听的微信群")
            self._poll_stop.clear()
            self._poll_thread = threading.Thread(target=self._poll_loop, name="wxkey-poller", daemon=True)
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
        last_refresh = 0.0
        refresh_interval = max(5.0, settings.wxkey_refresh_seconds)
        while not self._poll_stop.is_set():
            try:
                now = time.monotonic()
                if now - last_refresh >= refresh_interval:
                    self._refresh_decrypted_databases()
                    last_refresh = time.monotonic()
                selected = self._selected_groups()
                if not selected:
                    self._last_error = ""
                else:
                    total = 0
                    for group_id, group_name in selected.items():
                        cutoff = self._poll_cutoff(group_id)
                        for raw in self._read_messages(group_id, cutoff):
                            if self._ingest_raw(raw, group_id, group_name, ignore_watermark=True):
                                total += 1
                    self._last_error = ""
            except Exception as exc:
                self._last_error = str(exc)
            self._poll_stop.wait(settings.wxkey_poll_seconds)

    def _message_dbs(self) -> list[Path]:
        return sorted(self._root().glob("message/message_*.db"))

    def _read_messages(self, group_id: str, cutoff: datetime | None = None) -> Iterable[dict[str, Any]]:
        table = _md5_table(group_id)
        cutoff_ts = int(cutoff.timestamp()) if cutoff else 0
        for db_path in self._message_dbs():
            if not db_path.is_file():
                continue
            try:
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                conn.row_factory = sqlite3.Row
                exists = conn.execute(
                    "select 1 from sqlite_master where type='table' and name=?", (table,)
                ).fetchone()
                if not exists:
                    conn.close()
                    continue
                rows = conn.execute(
                    f"""select m.sort_seq, m.server_id, m.local_type, m.create_time,
                               m.message_content, ifnull(n.user_name,'') as user_name
                        from {table} m left join Name2Id n on n.rowid=m.real_sender_id
                        where m.create_time >= ?
                        order by m.sort_seq asc""",
                    (cutoff_ts,),
                ).fetchall()
                for row in rows:
                    yield dict(row)
                conn.close()
            except sqlite3.Error as exc:
                self._last_error = f"{db_path.name}: {exc}"
                continue

    def _ingest_raw(
        self,
        raw: dict[str, Any],
        group_id: str,
        group_name: str,
        *,
        ignore_watermark: bool = False,
    ) -> bool:
        local_type = int(raw.get("local_type") or 0) & 255
        # File cards are handled deterministically by attachment_sync.
        if local_type not in {1, 49}:
            return False
        seq = int(raw.get("sort_seq") or 0)
        content = _decompress_content(raw.get("message_content"))
        if not content:
            return False

        sender_id = str(raw.get("user_name") or "")
        if ":\n" in content:
            maybe_sender, rest = content.split(":\n", 1)
            if maybe_sender and not maybe_sender.startswith("<"):
                sender_id, content = maybe_sender, rest

        if not sender_id:
            sender_id = self._self_wxid()
        role = "internal" if sender_id == self._self_wxid() else "customer"

        if local_type == 49:
            from .wechat_connector import WeChatConnector
            content = WeChatConnector._card_text_content({"content": content})
            if not content:
                return False

        occurred = datetime.fromtimestamp(int(raw.get("create_time") or 0), timezone.utc)

        with SessionLocal() as db:
            group = db.scalar(select(Group).where(Group.wechat_group_id == group_id))
            if group is None:
                return False
            state = db.get(GroupIngestionState, group.id)
            watermark = state.last_saved_sort_seq if state else 0
            if not ignore_watermark and seq <= watermark:
                return False

            self._ensure_member(db, group.id, sender_id, role)
            payload = MessageIn(
                source_message_id=f"wxkey:{group_id}:{seq}",
                group_id=group_id,
                group_name=group_name,
                sender_id=sender_id,
                sender_name=self._member_display_name(group_id, sender_id),
                content=content,
                message_type="text",
                message_time=occurred,
            )
            message, _ = asyncio.run(ingest_message(db, payload))

            def _apply_raw_fields() -> None:
                message.raw_content = "wxkey"
                message.raw_local_type = int(raw.get("local_type") or 0)
                message.sort_seq = seq

            commit_with_retry(db, _apply_raw_fields)
            commit_with_retry(db, lambda: self._save_state(db, group, seq, occurred))
            self._last_message_at = datetime.now(timezone.utc).isoformat()
            return True

    def _ensure_member(self, db: Any, group_id: int, sender_id: str, role: str) -> None:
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
                    display_name=sender_id,
                    display_name_source="wxkey",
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

    def _member_display_name(self, group_id: str, sender_id: str) -> str:
        """群昵称解析（contact.db 权威源，10 分钟缓存）；无则回落原始 ID。"""
        import time

        now = time.monotonic()
        if now - self._nick_cache_at > 600:
            try:
                self._nick_cache = self.contact_room_nicknames()
                self._nick_cache_at = now
            except Exception:
                pass
        return (self._nick_cache.get(group_id, {}) or {}).get(sender_id) or sender_id

    def contact_room_nicknames(self) -> dict[str, dict[str, str]]:
        """从解密 contact.db 读取每个群的成员群昵称。

        chatroom_member(room_id, member_id) × contact(id→username, nick_name)
        返回 {群id(如 44375553663@chatroom): {成员username: 群昵称}}。
        这是群成员显示名的权威来源（含企微外部联系人，联系人表查不到）。
        """
        out: dict[str, dict[str, str]] = {}
        contact_db = self._root() / "contact" / "contact.db"
        if not contact_db.exists():
            return out
        import sqlite3 as _sq

        conn = _sq.connect(f"file:{contact_db}?mode=ro", uri=True)
        try:
            rooms = {
                r[0]: r[1]
                for r in conn.execute("select id, username from chat_room").fetchall()
            }
            for room_id, room_name in rooms.items():
                members: dict[str, str] = {}
                for row in conn.execute(
                    "select member_id from chatroom_member where room_id=?",
                    (room_id,),
                ).fetchall():
                    c = conn.execute(
                        "select username, nick_name from contact where id=?",
                        (row[0],),
                    ).fetchone()
                    if c and c[0] and c[1]:
                        members[c[0]] = c[1]
                if members:
                    out[room_name] = members
        finally:
            conn.close()
        return out

    def contact_room_rosters(self) -> dict[str, list[dict]]:
        """全量群名册：{群id: [{username, nickname}]}（contact.db chatroom_member×contact）。
        潜水成员也在名册里；无联系人行的成员无法映射 username，跳过。"""
        out: dict[str, list[dict]] = {}
        contact_db = self._root() / "contact" / "contact.db"
        if not contact_db.exists():
            return out
        import sqlite3 as _sq

        conn = _sq.connect(f"file:{contact_db}?mode=ro", uri=True)
        try:
            rooms = {
                r[0]: r[1]
                for r in conn.execute("select id, username from chat_room").fetchall()
            }
            for room_id, room_name in rooms.items():
                members: list[dict] = []
                for row in conn.execute(
                    "select member_id from chatroom_member where room_id=?",
                    (room_id,),
                ).fetchall():
                    c = conn.execute(
                        "select username, nick_name, remark from contact where id=?",
                        (row[0],),
                    ).fetchone()
                    if c and c[0]:
                        members.append({
                            "username": c[0],
                            "nickname": c[1] or "",
                            "remark": c[2] or "",
                        })
                out[room_name] = members
        finally:
            conn.close()
        return out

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
