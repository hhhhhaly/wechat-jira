"""Obsidian-backed staging area between WeChat capture and Jira creation.

The collector writes one Markdown note per eligible requirement. A note can be
edited in Obsidian; when its ``jira_status`` front-matter field is ``ready``,
the collector imports the four title components back into SQLite and creates
or updates the Jira issue through the existing local JIRA-main bridge.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from datetime import datetime, timezone
import re
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from .config import Settings, get_settings
from .db import SessionLocal
from .jira_client import JiraBridgeClient, JiraBridgeError, jira_sync_needed, sync_requirement_to_jira, wechat_internal_contacts
from .departments import normalize_department
from .requirement_categories import category_label
from .models import GroupMember, Requirement, RequirementObsidianLink, WechatMessage
from .ticket_title import build_ticket_title

logger = logging.getLogger(__name__)


class ObsidianTicketError(RuntimeError):
    """A user-safe staging/import error."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _jira_eligible(requirement: Requirement) -> bool:
    return requirement.requirement_type not in {"noise", "confirmation", "user_error"}


def _missing(value: str | None) -> list[str]:
    try:
        parsed = json.loads(value or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    return parsed if isinstance(parsed, list) else []


def _safe_text(value: object | None) -> str:
    return str(value or "").strip()


def _member_display_name(db: Session, requirement: Requirement) -> str | None:
    """Prefer the operator-maintained group member name over a raw OpenIM id."""
    try:
        source_ids = json.loads(requirement.source_message_ids or "[]")
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(source_ids, list) or not source_ids:
        return None
    row = db.execute(
        select(GroupMember.display_name)
        .join(
            WechatMessage,
            and_(
                WechatMessage.group_id == GroupMember.group_id,
                WechatMessage.sender_id == GroupMember.wechat_member_id,
            ),
        )
        .where(WechatMessage.source_message_id.in_([str(item) for item in source_ids]))
        .order_by(WechatMessage.message_time)
        .limit(1)
    ).first()
    return row[0].strip() if row and row[0] else None


def _note_path(settings: Settings, requirement_id: int) -> Path:
    vault = Path(settings.obsidian_vault_dir).expanduser()
    folder = str(settings.obsidian_ticket_dir).strip("/ \\")
    if not folder:
        folder = "Tickets"
    return vault.joinpath(*folder.split("/")) / f"REQ-{requirement_id:06d}.md"


def _front_matter(
    requirement: Requirement,
    title: str,
    status: str,
    settings: Settings,
    jira_key: str | None = None,
    internal_contacts: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "requirement_id": requirement.id,
        "jira_status": status,
        "ticket_title": title,
        "problem_description": requirement.problem_description,
        "factory": requirement.factory,
        "department": requirement.department,
        "user": requirement.user_name,
        "category": requirement.category,
        "category_label": category_label(requirement.category),
        "internal_contacts": internal_contacts if internal_contacts is not None else [],
        "requirement_date": requirement.requirement_date.isoformat() if requirement.requirement_date else None,
        "sync_token": f"WECHAT-REQ-{requirement.id}",
        "jira_key": jira_key,
        "ticket_status": "",
        "ticket_status_label": "",
        "issue_type": requirement.jira_issue_type or settings.jira_issue_type,
        "project_key": settings.jira_project_key,
    }


def _note_text(
    requirement: Requirement,
    title: str,
    status: str,
    settings: Settings,
    jira_key: str | None = None,
    last_error: str = "",
    internal_contacts: list[str] | None = None,
) -> str:
    contacts = internal_contacts if internal_contacts is not None else []
    meta = _front_matter(requirement, title, status, settings, jira_key, contacts)
    lines = [
        "---",
        yaml.safe_dump(meta, allow_unicode=True, sort_keys=False, default_flow_style=False).rstrip(),
        "---",
        "",
        f"# {title}",
        "",
        f"- JIRA状态：**{status}**",
        f"- JIRA号码：{jira_key or '-'}",
        f"- Jira状态：{jira_key and '见 front-matter ticket_status' or '-'}",
        f"- 采集器需求：#{requirement.id}",
        "",
        "## 整理字段",
        "",
        f"- 问题描述：{requirement.problem_description}",
        f"- 工厂：{requirement.factory}",
        f"- 部门：{requirement.department}",
        f"- 用户：{requirement.user_name}",
        f"- 需求方向：{category_label(requirement.category)}",
        f"- Jira Issue Type：{requirement.jira_issue_type or settings.jira_issue_type}",
        f"- 微信内部联系人：{'、'.join(contacts) or '-'}",
        "",
        "## 操作",
        "",
        "1. 修正描述请编辑下方 `问题描述` 行（完整文本，标题只是摘要、不会回写）；工厂/部门/用户可直接改标题四段。",
        "2. 确认无误后，把 front-matter 中的 `jira_status` 改为 `ready`。",
        "3. 采集器会自动导入标题、创建/更新 Jira，并把本笔记改为 `synced`。",
        "",
        "## 原始触发",
        "",
        f"> {requirement.trigger_text or requirement.problem_description}",
    ]
    if last_error:
        lines.extend(["", "## 最近错误", "", f"> {last_error}"])
    lines.append("")
    return "\n".join(lines)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _parse_note(path: Path) -> tuple[dict[str, Any], str, str]:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        raise ObsidianTicketError("Obsidian 笔记缺少 YAML front-matter。")
    delimiter_lines = [
        index for index, line in enumerate(text.splitlines()) if line.strip() == "---"
    ]
    if len(delimiter_lines) < 2 or delimiter_lines[1] <= delimiter_lines[0]:
        raise ObsidianTicketError("Obsidian 笔记 front-matter 没有正确闭合。")
    lines = text.splitlines()
    raw_meta = "\n".join(lines[delimiter_lines[0] + 1 : delimiter_lines[1]])
    body = "\n".join(lines[delimiter_lines[1] + 1 :])
    try:
        metadata = yaml.safe_load(raw_meta) or {}
    except yaml.YAMLError as exc:
        raise ObsidianTicketError(f"Obsidian 笔记 YAML 解析失败：{exc}") from exc
    if not isinstance(metadata, dict):
        raise ObsidianTicketError("Obsidian 笔记 front-matter 必须是键值结构。")
    title = next(
        (line[2:].strip() for line in body.splitlines() if line.startswith("# ")),
        "",
    )
    return metadata, title, body


def _note_field(note_body: str, label: str) -> str | None:
    """读取正文中“- 标签：值”字段（完整文本所在，标题只是截断摘要）。"""
    match = re.search(rf"^\s*-\s*{label}[：:]\s*(.+)$", note_body, re.MULTILINE)
    value = match.group(1).strip() if match else ""
    return value or None


def _title_fields(title: str) -> dict[str, str]:
    parts = [part.strip().replace("／", "/") for part in title.split("/")]
    if len(parts) != 4 or not all(parts):
        raise ObsidianTicketError(
            "标题必须是“问题描述/工厂/部门/用户”四段，且每段不能为空。"
        )
    # 标题第一段受 Jira 摘要 50 字上限截断，绝不能作为描述来源回写；
    # 完整描述以正文“问题描述”行为准（见 process 循环）。
    return {
        "factory": parts[1],
        "department": normalize_department(parts[2]),
        "user_name": parts[3],
    }


def _link_payload(link: RequirementObsidianLink) -> dict[str, Any]:
    return {
        "status": link.status,
        "note_path": link.note_path,
        "title": link.title,
        "attempt_count": link.attempt_count,
        "last_error": link.last_error,
        "exported_at": link.exported_at,
        "synced_at": link.synced_at,
    }


def obsidian_link_for_requirement(db: Session, requirement_id: int) -> dict[str, Any] | None:
    link = db.scalar(
        select(RequirementObsidianLink).where(
            RequirementObsidianLink.requirement_id == requirement_id
        )
    )
    return _link_payload(link) if link else None


def stage_requirement_for_obsidian(
    db: Session,
    requirement: Requirement,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Create or refresh the editable Obsidian staging note for a requirement."""
    if not _jira_eligible(requirement):
        raise ObsidianTicketError("确认语或噪音不会进入 Obsidian/JIRA 流程。")
    settings = settings or get_settings()
    if not settings.obsidian_enabled or not settings.obsidian_vault_dir:
        raise ObsidianTicketError("未启用或未配置 OBSIDIAN_VAULT_DIR。")

    display_name = _member_display_name(db, requirement)
    if display_name and display_name != requirement.user_name:
        requirement.user_name = display_name
        db.commit()
    # 四段标题每段不能为空：部门缺失时降级为“待定”（人工可在笔记里改）
    department_for_title = (
        requirement.department
        or settings.default_department
        or "待定"
    )
    title = build_ticket_title(
        requirement.problem_description,
        requirement.factory or "未指定",
        department_for_title,
        requirement.user_name or "未知",
        settings.obsidian_title_problem_max_chars,
    )
    # Automatic creation policy: every recognized requirement (except noise and
    # confirmation messages) is sent to Jira immediately. Missing-info hints and
    # low-confidence related-requirement flags remain visible in the note, but no
    # longer block creation.
    initial_status = "ready" if settings.obsidian_auto_sync else "draft"
    link = db.scalar(
        select(RequirementObsidianLink).where(
            RequirementObsidianLink.requirement_id == requirement.id
        )
    )
    if link is None:
        link = RequirementObsidianLink(requirement_id=requirement.id)
        db.add(link)
    link.title = title
    link.note_path = str(_note_path(settings, requirement.id))
    link.status = initial_status
    link.last_error = ""
    link.exported_at = _utcnow()
    db.commit()

    _atomic_write(
        Path(link.note_path),
        _note_text(
            requirement,
            title,
            initial_status,
            settings,
            internal_contacts=wechat_internal_contacts(db, requirement),
        ),
    )
    return _link_payload(link)


def stage_unstaged_requirements(db: Session, settings: Settings | None = None) -> dict[str, int]:
    settings = settings or get_settings()
    requirements = list(
        db.execute(
            select(Requirement)
            .outerjoin(RequirementObsidianLink, RequirementObsidianLink.requirement_id == Requirement.id)
            .where(RequirementObsidianLink.id.is_(None))
            .order_by(Requirement.id)
        ).scalars()
    )
    staged = skipped = 0
    for requirement in requirements:
        if not _jira_eligible(requirement):
            skipped += 1
            continue
        stage_requirement_for_obsidian(db, requirement, settings)
        staged += 1
    return {"staged": staged, "skipped": skipped}


def _mark_failed(db: Session, link: RequirementObsidianLink, error: Exception) -> None:
    link.status = "failed"
    link.last_error = str(error)
    db.commit()


def process_ready_obsidian_notes(
    db: Session,
    settings: Settings | None = None,
    bridge: JiraBridgeClient | None = None,
) -> dict[str, Any]:
    """Import ready notes and send them to Jira. Failures remain editable notes."""
    settings = settings or get_settings()
    if not settings.obsidian_enabled or not settings.obsidian_vault_dir:
        raise ObsidianTicketError("未启用或未配置 OBSIDIAN_VAULT_DIR。")
    # 试用期建单暂停：ready 笔记保持 ready，不送 Jira（恢复后下个轮询自动补建）
    if getattr(settings, "obsidian_jira_paused", False):
        return {"ready": 0, "synced": 0, "failed": 0, "errors": [], "paused": True}
    links = list(
        db.scalars(
            select(RequirementObsidianLink).order_by(RequirementObsidianLink.requirement_id)
        )
    )
    ready = synced = failed = 0
    errors: list[dict[str, int | str]] = []
    for link in links:
        requirement = db.get(Requirement, link.requirement_id)
        path = Path(link.note_path)
        if requirement is None or not path.is_file():
            error = ObsidianTicketError("Obsidian 笔记不存在，无法同步 JIRA。")
            _mark_failed(db, link, error)
            failed += 1
            errors.append({"requirement_id": link.requirement_id, "error": str(error)})
            continue
        try:
            metadata, title, note_body = _parse_note(path)
            note_status = _safe_text(metadata.get("jira_status")).lower()
            if note_status != "ready":
                # Synced notes can remain archived; other notes track their current
                # draft state without being sent to Jira. Clear stale errors left
                # by an older parser once the current note parses successfully.
                if link.status != "synced":
                    link.status = note_status or "draft"
                    if link.last_error:
                        link.last_error = ""
                        db.commit()
                continue
            if link.status == "synced":
                # Reopening a synced note is intentional: update the existing issue.
                link.status = "ready"
                db.commit()
            fields = _title_fields(title)
            for column, value in fields.items():
                setattr(requirement, column, value)
            body_description = _note_field(note_body, "问题描述")
            if body_description:
                requirement.problem_description = body_description
            # Changing the note to ready is an explicit human confirmation.
            requirement.status = "confirmed"
            link.title = title
            link.attempt_count += 1
            db.commit()

            jira_link = sync_requirement_to_jira(
                db,
                requirement,
                settings=settings,
                bridge=bridge or JiraBridgeClient(settings),
            )
            link.status = "synced"
            link.synced_at = _utcnow()
            link.last_error = ""
            db.commit()
            _atomic_write(
                path,
                _note_text(
                    requirement,
                    title,
                    "synced",
                    settings,
                    jira_key=jira_link.get("jira_key"),
                    internal_contacts=wechat_internal_contacts(db, requirement),
                ),
            )
            ready += 1
            synced += 1
        except (ObsidianTicketError, JiraBridgeError, OSError, yaml.YAMLError) as exc:
            _mark_failed(db, link, exc)
            failed += 1
            errors.append({"requirement_id": link.requirement_id, "error": str(exc)})
    return {"ready": ready, "synced": synced, "failed": failed, "errors": errors}


def sync_via_obsidian(
    db: Session,
    settings: Settings | None = None,
    bridge: JiraBridgeClient | None = None,
) -> dict[str, Any]:
    """Synchronous one-shot pass used by APIs and tests."""
    settings = settings or get_settings()
    staged = stage_unstaged_requirements(db, settings)
    # Draft notes are owned by the user in Obsidian. Never regenerate them on
    # the worker poll, otherwise human edits to "问题描述" would be overwritten.

    processed = process_ready_obsidian_notes(db, settings, bridge)
    from .ticket_status_service import process_pending_ticket_status_updates

    statuses = process_pending_ticket_status_updates(db, settings, bridge)

    # Internal replies can make an already-created Jira issue pending. Sync
    # those here so staff responses appear as Jira comments automatically.
    synced_existing = failed_existing = 0
    requirements = list(db.scalars(select(Requirement).order_by(Requirement.id)).all())
    for requirement in requirements:
        if not jira_sync_needed(db, requirement):
            continue
        try:
            sync_requirement_to_jira(db, requirement, settings, bridge)
            synced_existing += 1
        except (JiraBridgeError, ObsidianTicketError):
            failed_existing += 1

    return {
        **staged,
        **processed,
        "status_updates": statuses,
        "existing_synced": synced_existing,
        "existing_failed": failed_existing,
    }


class ObsidianWorker(threading.Thread):
    """Poll the local vault without blocking FastAPI's event loop."""

    def __init__(self, settings: Settings | None = None):
        super().__init__(name="obsidian-jira-worker", daemon=True)
        self.settings = settings or get_settings()
        self.stop_event = threading.Event()

    def run(self) -> None:
        if not self.settings.obsidian_enabled:
            return
        while not self.stop_event.is_set():
            try:
                with SessionLocal() as db:
                    sync_via_obsidian(db, self.settings)
            except Exception:
                logger.exception("Obsidian → JIRA 自动同步失败")
            self.stop_event.wait(self.settings.obsidian_poll_seconds)

    def stop(self) -> None:
        self.stop_event.set()


obsidian_worker = ObsidianWorker()
