import hashlib
import json
import logging
import re
import shutil
from datetime import datetime, timedelta, timezone
import sys
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm.exc import StaleDataError
from sqlalchemy.orm import Session

from .config import get_settings
from .embeddings import EmbeddingClient, content_hash, cosine_similarity
from .jira_client import JiraBridgeError
from .llm import RequirementExtractor
from .models import (
    Group,
    GroupMember,
    LlmCall,
    MessageContext,
    Requirement,
    RequirementAttachmentLink,
    RequirementEmbedding,
    RequirementObsidianLink,
    RouteDecisionLog,
    UserErrorCase,
    RequirementJiraLink,
    RequirementStatusUpdate,
    WechatAttachment,
    WechatMessage,
)
from .schemas import MessageIn
from .entities import entity_veto, shared_entity_values
from .departments import infer_department, normalize_department
from .requirement_categories import category_label, infer_requirement_category, jira_issue_type_for_category, normalize_requirement_category
from .ticket_statuses import find_jira_keys, has_status_cue, normalize_status_key, staff_confirms_resolved, STATUSES_BY_KEY


def _naive_utc(value: datetime) -> datetime:
    """Normalize API and SQLite timestamps to the collector's UTC storage form."""
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _hash_message(message: MessageIn) -> str:
    raw = f"{message.group_id}|{message.sender_id}|{message.message_time.isoformat()}|{message.content}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _requirement_key(problem: str, factory: str, user_name: str) -> str:
    normalized = re.sub(r"\s+", "", problem).lower()
    return hashlib.sha256(f"{normalized}|{factory}|{user_name}".encode("utf-8")).hexdigest()


_UNRESOLVED_NAME = re.compile(r"^(?:wxid_[0-9a-zA-Z_]+|\d{15,25}@openim)$")


def sync_group_rosters_from_contact(db: Session) -> dict[str, int]:
    """把 contact.db 全量群名册同步进群成员表。

    - 名册里缺失的成员（潜水、从未发消息）补建为“未分类”
    - 显示名仍是 wxid/openim 原始 ID 的成员，用群昵称修正
    - 连锁更新对应消息的 sender_name
    潜水成员补进来后，可在“设置成员角色”里标记客户/内部。
    """
    from .mac_wxkey_connector import WxKeyConnector

    try:
        rosters = WxKeyConnector().contact_room_rosters()
    except Exception:
        return {"created": 0, "renamed": 0, "messages_updated": 0}

    created = renamed = msg_updated = 0
    # 覆盖所有有对应房间的群（不限启用状态）——用户随时可能启用任何群，
    # 名册应预先就位；未启用的群成员默认“未分类”，启用即用。
    groups = db.scalars(select(Group)).all()
    for group in groups:
        roster = rosters.get(group.wechat_group_id)
        if not roster:
            continue
        existing = {
            m.wechat_member_id: m
            for m in db.scalars(select(GroupMember).where(GroupMember.group_id == group.id)).all()
        }
        for entry in roster:
            username, nick = entry["username"], entry["nickname"]
            if not username:
                continue
            m = existing.get(username)
            if m is None:
                db.add(GroupMember(
                    group_id=group.id,
                    wechat_member_id=username,
                    display_name=nick or username,
                    display_name_source="contact_room",
                    role="unknown",
                    enabled=True,
                ))
                created += 1
                continue
            unresolved = (m.display_name or "").startswith(("wxid_", "2598")) or "@openim" in (m.display_name or "")
            if nick and unresolved and nick != m.display_name:
                old = m.display_name
                m.display_name = nick
                m.display_name_source = "contact_room"
                renamed += 1
                for msg in db.scalars(select(WechatMessage).where(
                        WechatMessage.group_id == group.id,
                        WechatMessage.sender_id == username)).all():
                    if msg.sender_name == old or msg.sender_name == username:
                        msg.sender_name = nick
                        msg_updated += 1
    db.commit()
    return {"created": created, "renamed": renamed, "messages_updated": msg_updated}


def refresh_member_display_names_from_contact(db: Session) -> dict[str, int]:
    """用 contact.db 群昵称（权威源）回填群成员与历史数据显示名。

    覆盖三类显示问题：wxid_*/openim 原始 ID、企微英文名（Chenxiao Gu 等）、
    以及群昵称变更。只更新确实不同的行；需求提出人一并修正。
    """
    try:
        # 延迟导入：mac_wxkey_connector 顶层 import services，函数内取避免循环
        from .mac_wxkey_connector import WxKeyConnector
        rooms = WxKeyConnector().contact_room_nicknames()
    except Exception:
        return {"updated": 0}
    nick_by_user = {}
    for room_map in rooms.values():
        for user, nick in room_map.items():
            nick_by_user.setdefault(user, nick)

    members = db.scalars(select(GroupMember)).all()
    updated_members = 0
    old_name_of = {}
    for m in members:
        nick = nick_by_user.get(m.wechat_member_id)
        if nick and nick != m.display_name:
            old_name_of[m.wechat_member_id] = m.display_name
            m.display_name = nick
            m.display_name_source = "contact_room"
            updated_members += 1
    if updated_members:
        db.flush()
    msg_updated = req_updated = 0
    # 兜底：提出人字段仍是原始 ID 的历史行（成员创建前落的需求），
    # 按群成员表解析显示名
    member_name_by_id: dict[str, str] = {}
    for m in db.scalars(select(GroupMember)).all():
        if m.wechat_member_id and m.display_name:
            member_name_by_id.setdefault(m.wechat_member_id, m.display_name)
    for r in db.scalars(select(Requirement)).all():
        real = member_name_by_id.get(r.user_name)
        if real and r.user_name != real:
            r.user_name = real
            req_updated += 1
    # 消息行兜底：实时摄取落库的 sender_name 仍是原始 ID 的，按群昵称修正
    for m in db.scalars(select(WechatMessage).where(
            WechatMessage.sender_name == WechatMessage.sender_id)).all():
        nick = member_name_by_id.get(m.sender_id)
        if nick and m.sender_name != nick:
            m.sender_name = nick
            msg_updated += 1
    for user_id, old in old_name_of.items():
        new_name = nick_by_user.get(user_id)
        for m in db.scalars(select(WechatMessage).where(WechatMessage.sender_id == user_id)).all():
            if m.sender_name != new_name:
                m.sender_name = new_name
                msg_updated += 1
        for r in db.scalars(select(Requirement).where(Requirement.user_name == old)).all():
            if r.user_name != new_name:
                r.user_name = new_name
                req_updated += 1
    if msg_updated or req_updated:
        db.commit()
    return {"members_updated": updated_members, "messages_updated": msg_updated,
            "requirements_updated": req_updated}


def backfill_member_display_names(db: Session) -> dict[str, int]:
    """从历史消息挖掘群成员真实昵称并回填显示名（采集盲区修复）。

    来源A："<昵称>分享的文件/图片" 文本与同刻(±10秒)同 sender 的消息成对出现
           （企业微信转发卡必带分享者真名）。
    来源B：消息 @提及的 mentioned_member_ids ↔ mentioned_names（被@时显示的群昵称）。
    仅回填形如 wxid_*/123456@openim 的未解析显示名；已有人类可读名不动。
    连锁更新：wechat_messages.sender_name（同 sender 全部消息）、
    requirements.user_name（仍等于旧 wxid 名的行）。
    """
    members = db.scalars(
        select(GroupMember).where(GroupMember.display_name.like("%@openim")
                                  | GroupMember.display_name.like("wxid_%"))
    ).all()
    unresolved: dict[str, GroupMember] = {}
    for m in members:
        if not m.wechat_member_id:
            continue
        if _UNRESOLVED_NAME.match(m.display_name or ""):
            unresolved.setdefault(m.wechat_member_id, m)

    if not unresolved:
        return {"members": 0, "resolved": 0, "messages_updated": 0, "requirements_updated": 0}

    resolved_b: dict[str, str] = {}
    resolved_a: dict[str, str] = {}
    texts = db.scalars(
        select(WechatMessage).where(WechatMessage.message_type == "text")
        .order_by(WechatMessage.id)
    ).all()
    share_re = re.compile(r"^(.{1,60}?)分享的(?:文件|图片|视频|链接)$")
    for m in texts:
        sid = m.sender_id
        if sid in unresolved and sid not in resolved_a:
            hit = share_re.match((m.content or "").strip())
            if hit:
                resolved_a[sid] = hit.group(1).strip()
        # 来源B：@提及（ids 与 names 按序对应），被@时显示的是群昵称
        try:
            ids = json.loads(m.mentioned_member_ids or "[]")
            names = json.loads(m.mentioned_names or "[]")
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(ids, list) and isinstance(names, list) and ids and len(ids) == len(names):
            for mid, name in zip(ids, names):
                mid = str(mid)
                if mid in unresolved and mid not in resolved_b and isinstance(name, str) and name.strip():
                    resolved_b[mid] = name.strip()
    # 群昵称（来源B，中文习惯名）优先，企微英文名（来源A）兜底
    resolved = {sid: resolved_b.get(sid) or resolved_a[sid] for sid in unresolved
                if sid in resolved_b or sid in resolved_a}

    if not resolved:
        return {"members": len(unresolved), "resolved": 0, "messages_updated": 0, "requirements_updated": 0}

    msg_updated = 0
    for sid, name in resolved.items():
        for m in db.scalars(select(WechatMessage).where(WechatMessage.sender_id == sid)).all():
            if m.sender_name != name:
                m.sender_name = name
                msg_updated += 1
    req_updated = 0
    for r in db.scalars(select(Requirement)).all():
        old = r.user_name
        if old in unresolved and old in resolved:
            r.user_name = resolved[old]
            req_updated += 1
    for sid, name in resolved.items():
        member = unresolved[sid]
        old = member.display_name
        member.display_name = name
        member.display_name_source = "chat_mined"
        if old and old != name:
            # 需求 user_name 若等于旧 wxid 名（含未在 resolved 场景）也一并修
            for r in db.scalars(select(Requirement).where(Requirement.user_name == old)).all():
                r.user_name = name
    db.commit()
    return {
        "members": len(unresolved),
        "resolved": len(resolved),
        "messages_updated": msg_updated,
        "requirements_updated": req_updated,
    }


def _normalize_requirement_text(value: str) -> str:
    value = re.sub(r"分享的文件\s*[|｜].*", "", value or "", flags=re.I)
    value = re.sub(r"撤回了?[^|｜]*|撤回这句", "", value)
    value = re.sub(r"[\s\W_]+", "", value, flags=re.UNICODE).lower()
    return value


def clean_requirement_text(value: str) -> str:
    """Remove attachment-card/revoke boilerplate from a requirement title."""
    # Older records may contain quoted image placeholders and long dash
    # separators copied from WeChat's card rendering. They are not customer
    # requirements and must not leak into the text-only view.
    value = re.sub(r"[\"']?[^\n|:：]{0,80}[：:]\s*\[(?:图片|文件|语音|链接|卡片)\][\"']?", "", value or "", flags=re.I)
    value = re.sub(r"[-—]{3,}", "|", value)
    parts = re.split(r"\n|\|", value or "")
    kept = []
    for part in parts:
        text = part.strip()
        if (
            not text
            or "分享的文件" in text
            or "撤回这句" in text
            or "撤回了" in text
            or re.fullmatch(r"(?:好的|收到|了解|我看看|我来确认一下|这个调整好了)(?:\s*[@＠].*)?", text)
            or re.fullmatch(r"\[(?:图片|文件|语音|链接|卡片)\]", text, flags=re.I)
            or re.search(r"\.(?:png|jpe?g|gif|webp|bmp|pdf|docx?|xlsx?|zip)$", text, re.I)
        ):
            continue
        kept.append(text)
    # Keep only substantive segments; acknowledgements and status updates are
    # context, not standalone requirement text.
    substantive = [
        item for item in kept
        if not re.fullmatch(r"(?:好的|收到|了解|我看看|我来确认一下|这个调整好了|现在正确是因为被改成正确的了|这里改的)", item)
        and not re.fullmatch(r"@?[^|]{0,120}(?:好的|现在正确是因为被改成正确的了|这里改的)", item)
    ]
    return " | ".join(dict.fromkeys(substantive or kept))


def _same_requirement(left: str, right: str) -> bool:
    """Treat incremental context expansions as the same requirement."""
    a, b = _normalize_requirement_text(left), _normalize_requirement_text(right)
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    # Do not merge merely because two Chinese messages share a few common
    # characters (for example "帮忙看下"). A continuation must contain the
    # earlier normalized statement; otherwise it remains a separate semantic
    # candidate for review.
    return a in b or b in a


def _requirement_source_messages(
    customer_messages: list[WechatMessage], problem: str, fallback: WechatMessage
) -> list[WechatMessage]:
    """Choose customer messages that actually support one extracted requirement."""
    normalized_problem = _normalize_requirement_text(problem)
    matches = [
        item for item in customer_messages
        if _normalize_requirement_text(item.content)
        and (
            _normalize_requirement_text(item.content) in normalized_problem
            or normalized_problem in _normalize_requirement_text(item.content)
        )
    ]
    # The trigger is authoritative when wording was condensed by an LLM.
    return matches or [fallback]


def _message_extraction_payload(message: WechatMessage, db: Session | None = None) -> dict:
    """Build model context without exposing local filesystem paths."""
    payload = {
        "source_message_id": message.source_message_id,
        "sender_name": message.sender_name,
        "sender_id": message.sender_id,
        "sender_role": message.sender_role,
        "content": message.content,
        "message_type": message.message_type,
        "message_time": message.message_time.isoformat(),
        "mentioned_names": _json_load_list(message.mentioned_names),
        "mentioned_member_ids": _json_load_list(message.mentioned_member_ids),
        "mentioned_roles": _json_load_list(message.mentioned_roles),
        "mention_status": message.mention_status,
        "requirement_evaluation": message.requirement_evaluation,
        "evaluation_reason": message.evaluation_reason,
    }
    # 附件内容注入：图片 OCR / 文档文本摘要（让模型"看见"附件）
    if db is not None:
        attachment_rows = db.execute(
            select(WechatAttachment)
            .where(WechatAttachment.message_id == message.id,
                   WechatAttachment.ocr_text.is_not(None) | WechatAttachment.analysis_json.is_not(None))
            .limit(3)
        ).scalars().all()
        summaries = [
            (a.ocr_text or a.analysis_json or "")[:600]
            for a in attachment_rows
            if (a.ocr_text or a.analysis_json or "").strip()
        ]
        if summaries:
            payload["attachment_content_summary"] = summaries
    # The current collector is text-only. Keep the field available for old
    # integrations, but do not send legacy attachment metadata to the model
    # unless multimodal processing is explicitly enabled.
    if get_settings().multimodal_enabled:
        payload["attachments"] = [
            {
                "attachment_type": item.attachment_type,
                "file_name": item.file_name,
                "mime_type": item.mime_type,
                "ocr_text": item.ocr_text,
                "analysis": item.analysis_json,
                "is_original": item.is_original,
                "processing_status": item.processing_status,
            }
            for item in message.attachments
        ]
    else:
        payload["attachments"] = []
    return payload


def _model_source_messages(
    item: dict, customer_messages: list[WechatMessage], trigger: WechatMessage
) -> list[WechatMessage]:
    """Accept only real customer evidence IDs and always retain the trigger."""
    sender_id = item.get("customer_sender_id") or trigger.sender_id
    allowed = {
        message.source_message_id: message
        for message in customer_messages
        if message.sender_id == sender_id
    }
    requested_ids = item.get("source_message_ids") or []
    if not isinstance(requested_ids, list):
        requested_ids = []
    if requested_ids:
        selected = [allowed[source_id] for source_id in requested_ids if source_id in allowed]
        if trigger.sender_id == sender_id and trigger.source_message_id not in {
            message.source_message_id for message in selected
        }:
            selected.append(trigger)
        if selected:
            return selected
    return _requirement_source_messages(
        list(allowed.values()), item.get("problem_description", ""), trigger
    )


def _source_messages_for_requirement(db: Session, requirement: Requirement) -> list[WechatMessage]:
    try:
        source_ids = json.loads(requirement.source_message_ids or "[]")
    except (TypeError, json.JSONDecodeError):
        source_ids = []
    if not source_ids:
        return []
    return list(
        db.scalars(
            select(WechatMessage)
            .where(WechatMessage.source_message_id.in_(source_ids))
            .order_by(WechatMessage.message_time, WechatMessage.id)
        ).all()
    )


def _item_missing_information(item: dict) -> str:
    value = item.get("missing_information") or []
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return json.dumps([str(item) for item in value if str(item).strip()], ensure_ascii=False)
    return ""


def _item_department(item: dict) -> str:
    text = "\n".join([
        str(item.get("department") or ""),
        str(item.get("problem_description") or ""),
        str(item.get("trigger_text") or ""),
    ])
    if str(item.get("department") or "").strip():
        return normalize_department(item.get("department"))
    return infer_department(text)


def _item_category(item: dict) -> str:
    return normalize_requirement_category(
        item.get("category")
        or item.get("issue_category")
        or infer_requirement_category(item.get("problem_description"))
    )


def _item_type(item: dict) -> str:
    value = str(item.get("requirement_type") or "requirement_candidate").strip().lower()
    return value if value in {"requirement_candidate", "consultation", "confirmation", "noise", "user_error"} else "requirement_candidate"


def _json_load_list(value: str | None) -> list[str]:
    try:
        parsed = json.loads(value or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    return [str(item) for item in parsed] if isinstance(parsed, list) else []


def _mention_decision(payload: MessageIn, role: str, group: Group, db: Session) -> tuple[bool, str, list[str]]:
    """Apply the explicit @ role gate before semantic extraction."""
    if role == "internal":
        return False, "内部人员消息仅作为已有客户需求上下文", []
    if role != "customer":
        return False, "只有客户消息可以作为需求起点", []
    # 客户消息一律进入语义评估：艾特对象/识别失败不再作为硬拦截。
    # 噪音、确认语由 LLM 分类兜底（requirement_type=noise/confirmation），
    # 之前的硬门禁曾漏掉 17 条真实客户反馈。
    if payload.mention_status == "unrecognized":
        return True, "艾特对象未识别，仍进入语义评估", []
    if not payload.mentioned_member_ids:
        return True, "未艾特对象，结合客户消息和内部回复判断", []
    mentioned_roles = [
        member.role
        for member in db.scalars(
            select(GroupMember).where(
                GroupMember.group_id == group.id,
                GroupMember.wechat_member_id.in_(payload.mentioned_member_ids),
            )
        ).all()
    ]
    if "internal" in mentioned_roles:
        return True, "艾特了至少一名内部人员", mentioned_roles
    return True, "艾特非内部成员，仍进入语义评估", mentioned_roles


def _enrich_mentions(payload: MessageIn, group: Group, db: Session) -> None:
    """Resolve @names from raw text while retaining unknown names."""
    members = list(db.scalars(select(GroupMember).where(GroupMember.group_id == group.id)).all())
    ids_by_name = {member.display_name: member.wechat_member_id for member in members}
    names = list(payload.mentioned_names)
    if not names:
        names = [name for name in sorted(ids_by_name, key=len, reverse=True) if f"@{name}" in (payload.content or "")]
        raw_names = [item.strip(" ,，。:：") for item in re.findall(r"@([^\s@,，。:：]+)", payload.content or "") if item.strip()]
        names.extend(name for name in raw_names if not any(name.startswith(known) for known in names))
    names = list(dict.fromkeys(names))
    if not names:
        payload.mention_status = "none"
        return
    payload.mentioned_names = names
    payload.mentioned_member_ids = list(dict.fromkeys(ids_by_name[name] for name in names if name in ids_by_name))
    payload.mention_status = "resolved" if len(payload.mentioned_member_ids) == len(names) else "unrecognized"


USER_ERROR_PATTERN = re.compile(r"主数据没维护|填错|操作问题|人为|权限没开|重新操作一下")


def mark_requirement_user_error(db: Session, requirement: Requirement,
                                evidence: str = "", source: str = "manual") -> dict:
    """标记为操作问题/非需求：改类型、删已建 Jira 单（进回收站）、存案例库。"""
    from .jira_client import delete_issue_via_bridge
    from .models import RequirementJiraLink, UserErrorCase

    link = db.scalar(
        select(RequirementJiraLink).where(RequirementJiraLink.requirement_id == requirement.id)
    )
    jira_key = link.jira_key if link else None
    delete_error = ""
    if jira_key:
        try:
            ok, delete_error = delete_issue_via_bridge(jira_key)
            if ok and link is not None:
                db.delete(link)
        except Exception as exc:  # noqa: BLE001 桥接不可达时仍完成标记
            delete_error = str(exc)[:200]
    matched = USER_ERROR_PATTERN.search(message_evidence := (evidence or ""))
    requirement.requirement_type = "user_error"
    requirement.decision_note = (
        (requirement.decision_note + " | " if requirement.decision_note else "")
        + f"已标记为操作问题/非需求（{source}判定）"
    )[:500]
    db.add(UserErrorCase(
        requirement_id=requirement.id,
        problem_excerpt=requirement.problem_description[:400],
        internal_evidence=(matched.group(0) if matched else message_evidence)[:400],
        source=source,
        jira_key=jira_key,
        jira_delete_error=delete_error,
    ))
    # 归档 Obsidian 暂存笔记并清除关联，去掉界面上的失败徽标
    for link in db.scalars(
        select(RequirementObsidianLink).where(RequirementObsidianLink.requirement_id == requirement.id)
    ).all():
        try:
            note = Path(link.note_path) if link.note_path else None
            if note and note.is_file():
                archive = note.parent / "archive-20261019"
                archive.mkdir(exist_ok=True)
                shutil.move(str(note), str(archive / note.name))
        except OSError:
            pass
        db.delete(link)
    db.commit()
    return {"ok": True, "requirement_id": requirement.id, "jira_key": jira_key,
            "jira_deleted": bool(jira_key) and not delete_error, "jira_delete_error": delete_error}


def _next_ticket_number(db: Session) -> int:
    """固定单号：创建时分配 max+1，永不复用、不随合并删除改变。"""
    return (db.scalar(select(func.max(Requirement.ticket_number))) or 0) + 1


def confirm_pending_requirement(db: Session, requirement: Requirement, decision: str) -> dict:
    """人工处置待确认需求：归并到疑似原单，或确认为独立需求。"""
    target_id = requirement.related_requirement_id

    if decision == "merge":
        if not target_id:
            return {"changed": False, "reason": "无关联需求，无法归并"}
        keep = db.get(Requirement, target_id)
        if keep is None:
            return {"changed": False, "reason": "关联需求已不存在，请改判为独立需求"}
        keep_link = db.scalar(
            select(RequirementJiraLink).where(RequirementJiraLink.requirement_id == keep.id)
        )
        drop_link = db.scalar(
            select(RequirementJiraLink).where(RequirementJiraLink.requirement_id == requirement.id)
        )
        if drop_link is not None and drop_link.jira_key:
            _retire_duplicate_jira_issue(db, keep, requirement, keep_link, drop_link)
        _merge_requirement_children(db, keep, requirement)
        keep_ids = _json_load_list(keep.source_message_ids)
        drop_ids = _json_load_list(requirement.source_message_ids)
        keep.source_message_ids = json.dumps(
            list(dict.fromkeys(keep_ids + drop_ids)), ensure_ascii=False)
        keep.merge_count = (keep.merge_count or 0) + 1
        if requirement.requirement_date and requirement.requirement_date < keep.requirement_date:
            keep.requirement_date = requirement.requirement_date
        _sync_first_reported(keep)
        keep.last_activity_at = datetime.now(timezone.utc).replace(tzinfo=None)
        # 2026-11 修正：人工归并也不再拼接描述，取信息更完整的一条作
        # canonical；被并入的表述记入 merge_reason 审计，避免长文本
        # 继续吸引相似话题。
        pending_marker = r"（待确认：可能与需求单? ?#\d+ 相关）"
        keep_text = re.sub(pending_marker, "", keep.problem_description or "").strip()
        drop_text = re.sub(pending_marker, "", requirement.problem_description or "").strip()
        if len(_normalize_requirement_text(drop_text)) > len(_normalize_requirement_text(keep_text)):
            keep.problem_description = drop_text
        else:
            keep.problem_description = keep_text
        keep.merge_reason = (
            f"人工确认归并（待确认单 需求单 #{requirement.ticket_number or requirement.id}）"
            f"；并入相似描述：{drop_text[:120]}"
        )
        db.delete(requirement)
        _normalize_related_links(db)
        db.commit()
        return {"changed": True, "action": "merged",
                "merged_into": keep.id, "ticket_number": keep.ticket_number}

    if decision == "standalone":
        original_target = target_id
        requirement.status = "confirmed"
        # 独立确认后清空关联：离开该问题族（聚类相邻的目的已达成）
        requirement.related_requirement_id = None
        requirement.decision_note = (
            (requirement.decision_note + " | " if requirement.decision_note else "")
            + f"人工确认：独立需求，不归并（原疑似关联 内部ID {original_target}）"
        )[:500]
        db.commit()
        return {"changed": True, "action": "standalone",
                "requirement_id": requirement.id,
                "ticket_number": requirement.ticket_number}

    return {"changed": False, "reason": f"未知决策: {decision}"}


def _resolve_requirement_root(db: Session, requirement: Requirement) -> Requirement:
    """沿 related_requirement_id 链解析到规范根单（星型结构，防环限深）。"""
    seen = {requirement.id}
    current = requirement
    for _ in range(10):
        if current.related_requirement_id is None or current.related_requirement_id in seen:
            break
        seen.add(current.related_requirement_id)
        nxt = db.get(Requirement, current.related_requirement_id)
        if nxt is None:
            break
        current = nxt
    return current


def _record_internal_context(db: Session, group: Group, message: WechatMessage) -> Requirement | None:
    """Attach internal replies to open customer tickets without creating one."""
    cutoff = message.message_time - timedelta(days=get_settings().context_max_days)
    rows = db.scalars(
        select(Requirement)
        .join(MessageContext, MessageContext.id == Requirement.context_id)
        .where(
            MessageContext.group_id == group.id,
            Requirement.status.not_in(["closed", "resolved", "done"]),
            Requirement.requirement_date >= cutoff,
        )
    ).all()
    if not rows:
        return None
    best, score, reason, _veto = _find_semantic_candidate(db, group, message.content, "")
    if best not in rows or score < 0.55:
        recent = [item for item in rows if message.message_time - (item.last_activity_at or item.requirement_date) <= timedelta(hours=24)]
        best = max(recent, key=lambda item: item.last_activity_at or item.requirement_date) if recent else None
        reason = "同群最近 24 小时内的内部回复上下文" if best else ""
    if best is None:
        return None
    requirement = best
    ids = _json_load_list(requirement.internal_reply_ids)
    if message.source_message_id not in ids:
        ids.append(message.source_message_id)
        requirement.internal_reply_ids = json.dumps(ids, ensure_ascii=False)
        requirement.merge_count = (requirement.merge_count or 0) + 1
        requirement.last_activity_at = message.message_time
        requirement.context_summary = (requirement.context_summary + "\n" + message.content).strip()[-4000:]
        requirement.merge_reason = f"内部人员回复作为上下文：{reason}"
        message.evaluation_reason = f"已作为 需求单 #{requirement.ticket_number or requirement.id} 的内部回复上下文"
        from .models import RequirementJiraLink
        jira_link = db.scalar(
            select(RequirementJiraLink).where(RequirementJiraLink.requirement_id == requirement.id)
        )
        if jira_link is not None:
            jira_link.internal_replies_synced_at = None
            jira_link.status = "pending"
        # 内部回复命中操作问题关键词 → 自动标记 user_error 并删除已建 Jira 单
        if requirement.requirement_type in {"requirement_candidate", "consultation"} \
                and USER_ERROR_PATTERN.search(message.content or ""):
            mark_requirement_user_error(db, requirement,
                                        evidence=message.content[:300], source="auto")
        return requirement


async def _refine_requirement_department_from_discussion(
    db: Session,
    group: Group,
    message: WechatMessage,
    requirement: Requirement,
) -> bool:
    """Update the department from discussion semantics, not just explicit names."""
    settings = get_settings()
    if not settings.llm_base_url:
        return False

    source_ids = _json_load_list(requirement.source_message_ids) + _json_load_list(
        requirement.internal_reply_ids
    )
    context_rows = list(
        db.scalars(
            select(WechatMessage)
            .where(WechatMessage.source_message_id.in_(source_ids))
            .order_by(WechatMessage.message_time)
        ).all()
    )[-16:] if source_ids else []

    extractor = RequirementExtractor(settings)
    result = await extractor.classify_requirement_department(
        content=message.content,
        requirement_summary=requirement.problem_description,
        current_department=requirement.department,
        sender_role=message.sender_role,
        context_messages=[_message_extraction_payload(row) for row in context_rows],
    )
    if not result:
        return False
    try:
        confidence = max(0.0, min(1.0, float(result.get("confidence", 0.0))))
    except (TypeError, ValueError):
        confidence = 0.0
    if confidence < settings.department_confidence_threshold:
        return False

    old_department = requirement.department
    new_department = normalize_department(result.get("department"))
    if not new_department or new_department == old_department:
        return False

    requirement.department = new_department
    requirement.decision_note = (
        f"{requirement.decision_note}\n部门语义判断：{old_department or '空'} → {new_department}；"
        f"{result.get('reason', '')}"
    ).strip()[-4000:]
    return True


_BUSINESS_ID_PATTERN = re.compile(r"[A-Za-z]{1,8}-?\d{3,}|\d{6,}", re.IGNORECASE)


def _shared_business_ids(left: str, right: str) -> set[str]:
    """业务编号交集（与 _semantic_tokens 的编号口径一致）。

    entities.py 的 4 类实体模式覆盖有限（TSP 单号/物料号/JOB/库位），
    而订单号等 6 位以上数字编号同样能锚定同一业务对象。
    """
    def ids(text: str) -> set[str]:
        return {m.group(0).lower() for m in _BUSINESS_ID_PATTERN.finditer(text or "")}
    return ids(left) & ids(right)


def _semantic_tokens(value: str) -> set[str]:
    text = value or ""
    ids = set(re.findall(r"[A-Za-z]{1,8}-?\d{3,}|\d{6,}", text))
    keywords = {
        word for word in (
            "库存", "分配", "拣货", "标签", "SN", "地址", "任务单", "包装任务",
            "入库", "出库", "导出", "上传", "权限", "报错", "错位", "WMS", "订单", "料号",
            # Cross-system incident words.  Customers often rewrite the same
            # incident with different wording, so match business object + fault
            # instead of requiring literal sentence containment.
            "RCS", "SAP", "同步", "未同步", "位置", "停线", "网络", "绑定", "手动绑",
        ) if word.lower() in text.lower()
    }
    return {item.lower() for item in ids | keywords}


def _embedding_client() -> EmbeddingClient:
    return EmbeddingClient(get_settings())


def _embedding_model_name() -> str:
    return get_settings().embedding_model.strip()


def _vector_for_texts(texts: list[str]) -> list[list[float]] | None:
    return _embedding_client().embed_texts(texts)


def _cached_vectors(db: Session, rows: list[Requirement]) -> dict[int, list[float]]:
    """Get-or-create one cached vector per requirement, keyed by requirement id.

    The cache is keyed by (model, text hash). A changed description or a new
    embedding model invalidates the stale vector automatically. Returns an empty
    dict when the embedding service is unavailable so callers keep the
    keyword-based scoring path.
    """
    rows = [row for row in rows if row.id is not None]
    if not rows:
        return {}
    model = _embedding_model_name()
    if not model:
        return {}
    wanted = {row.id: content_hash(row.problem_description, model) for row in rows}
    vectors: dict[int, list[float]] = {}
    missing: list[Requirement] = []
    for row in rows:
        cached = db.scalar(
            select(RequirementEmbedding).where(RequirementEmbedding.requirement_id == row.id)
        )
        try:
            valid = (
                cached is not None
                and cached.model == model
                and cached.content_hash == wanted[row.id]
                and bool(json.loads(cached.embedding or "[]"))
            )
        except (TypeError, json.JSONDecodeError):
            valid = False
        if valid:
            vectors[row.id] = [float(item) for item in json.loads(cached.embedding)]
        else:
            missing.append(row)
    if missing:
        embedded = _vector_for_texts([row.problem_description for row in missing])
        if embedded is not None:
            for row, vector in zip(missing, embedded):
                vectors[row.id] = vector
                digest = content_hash(row.problem_description, model)
                cached = db.scalar(
                    select(RequirementEmbedding).where(RequirementEmbedding.requirement_id == row.id)
                )
                if cached is None:
                    db.add(
                        RequirementEmbedding(
                            requirement_id=row.id,
                            model=model,
                            content_hash=digest,
                            embedding=json.dumps(vector),
                            dim=len(vector),
                        )
                    )
                else:
                    cached.model = model
                    cached.content_hash = digest
                    cached.embedding = json.dumps(vector)
                    cached.dim = len(vector)
    return vectors


def _find_semantic_candidate(
    db: Session, group: Group, problem: str, user_name: str,
    now: datetime | None = None,
) -> tuple[Requirement | None, float, str, str | None]:
    """返回 (最佳候选, 评分, 评分理由, 否决原因)。

    - now：触发消息时间。给定后只在 semantic_dedup_window_hours 窗口内找
      候选，防止数月前的同域需求持续吸收新消息。
    - 否决原因非空表示：相似度本可达标，但双方同类型业务实体不同
      （不同工单号/物料号/JOB名），按实体锚定规则判定为不同需求。
    """
    contexts = db.scalars(select(MessageContext).where(MessageContext.group_id == group.id)).all()
    context_ids = {item.id for item in contexts}
    rows = db.scalars(select(Requirement).where(Requirement.context_id.in_(context_ids))).all()
    if now is not None:
        # 时间窗只限制“无实体佐证”的纯语义候选；相同业务单号/料号/JOB
        # 的复发不受窗口限制（同一对象数周后再次报障仍是同一族问题）。
        cutoff = now - timedelta(hours=get_settings().semantic_dedup_window_hours)
        recent_rows = [row for row in rows if row.requirement_date >= cutoff]
        entity_rows = [
            row for row in rows
            if row.requirement_date < cutoff
            and (
                _shared_business_ids(problem, row.problem_description)
                or shared_entity_values(problem, row.problem_description)
            )
        ]
        rows = recent_rows + entity_rows
    if not rows:
        return None, 0.0, "", None
    veto_reason: str | None = None
    settings = get_settings()
    # Vector similarity is the primary signal: it catches paraphrased
    # duplicates ("无法导出" vs "导出功能用不了") that share no exact keyword.
    new_vectors = _vector_for_texts([problem])
    old_vectors = _cached_vectors(db, rows) if new_vectors else {}
    new_vector = new_vectors[0] if new_vectors else None

    new_tokens = _semantic_tokens(problem)
    best: tuple[Requirement | None, float, str] = (None, 0.0, "")
    normalized = _normalize_requirement_text(problem)
    for row in rows:
        # 附件 OCR 内容并入实体判定：图片里的工单号/物料号参与锚定
        row_text = row.problem_description or ""
        row_att_ocr = []
        for a in db.scalars(
            select(WechatAttachment).where(WechatAttachment.message_id.in_(
                _json_load_list(row.source_message_ids) or ["∅"])).limit(4)
        ):
            if a.ocr_text:
                row_att_ocr.append(a.ocr_text)
        row_full_text = row_text + "\n" + "\n".join(row_att_ocr)
        row_veto = entity_veto(problem, row_full_text) or entity_veto(row_full_text, problem)
        if row_veto:
            # 同类型业务实体不同 → 不同需求，即使文本高度相似也不归并
            if veto_reason is None:
                veto_reason = row_veto
            continue
        old_tokens = _semantic_tokens(row.problem_description + "\n" + "\n".join(row_att_ocr))
        shared = new_tokens & old_tokens
        identifiers = [token for token in shared if re.fullmatch(r"[a-z0-9-]*\d{3,}", token)]
        identifiers.extend(shared_entity_values(problem, row.problem_description))
        score = 0.0
        reasons: list[str] = []
        if identifiers:
            score += 0.75
            reasons.append(f"相同业务编号 {identifiers[0]}")
        shared_topics = [token for token in shared if token not in identifiers]
        if len(shared_topics) >= 2:
            score += 0.65
            reasons.append("相同业务模块和故障")
        elif shared_topics:
            score += 0.15
            reasons.append(f"共同主题 {shared_topics[0]}")
        old_normalized = _normalize_requirement_text(row.problem_description)
        if normalized and old_normalized and (normalized in old_normalized or old_normalized in normalized):
            score = max(score, 0.9)
            reasons.append("问题描述为补充或重复反馈")
        if row.user_name == user_name:
            score += 0.1
            reasons.append("同一客户")
        vector_score = 0.0
        if new_vector is not None:
            old_vector = old_vectors.get(row.id)
            if old_vector:
                vector_score = cosine_similarity(new_vector, old_vector)
                # 2026-11 修正：同客户不再给向量加分。此前 +0.08 会把
                # embedding_merge_threshold=0.82 的自动合并门等效降到 0.74，
                # 同域不同问题被持续误并（生产库实测 0.68~0.79 即触发）。
                # 同客户只作为关键词侧佐证（+0.1），不改变向量本身。
                if vector_score >= settings.embedding_review_threshold:
                    reasons.append(f"向量相似度 {vector_score:.2f}")
        score = min(1.0, max(score, vector_score))
        if score > best[1]:
            best = (row, score, " + ".join(reasons))
    if best[0] is not None:
        row_veto = entity_veto(problem, best[0].problem_description)
        if row_veto:
            return None, 0.0, "", row_veto
    return best[0], best[1], best[2], veto_reason


def _attachment_is_evidence(attachment: WechatAttachment) -> bool:
    return bool(attachment.local_path or attachment.file_name or attachment.ocr_text)


def _attachment_filename_mentioned(requirement: Requirement, attachment: WechatAttachment) -> bool:
    name = Path(attachment.file_name or "").stem
    normalized_name = _normalize_requirement_text(name)
    normalized_problem = _normalize_requirement_text(requirement.problem_description)
    return len(normalized_name) >= 3 and normalized_name in normalized_problem


def rebuild_requirement_attachment_candidates(db: Session, requirement: Requirement) -> dict[str, int]:
    """Create narrowly scoped evidence candidates without changing manual decisions."""
    source_messages = _source_messages_for_requirement(db, requirement)
    if not source_messages:
        return {"confirmed": 0, "candidates": 0}
    context = db.get(MessageContext, requirement.context_id)
    if context is None:
        return {"confirmed": 0, "candidates": 0}
    source_ids = {message.id for message in source_messages}
    sender_ids = {message.sender_id for message in source_messages if message.sender_role == "customer"}
    if not sender_ids:
        return {"confirmed": 0, "candidates": 0}
    window_start = min(message.message_time for message in source_messages) - timedelta(minutes=10)
    window_end = max(message.message_time for message in source_messages) + timedelta(minutes=10)
    rows = list(
        db.execute(
            select(WechatAttachment, WechatMessage)
            .join(WechatMessage, WechatMessage.id == WechatAttachment.message_id)
            .where(
                WechatMessage.group_id == context.group_id,
                WechatMessage.sender_id.in_(sender_ids),
                WechatMessage.message_time >= window_start,
                WechatMessage.message_time <= window_end,
            )
            .order_by(WechatMessage.message_time, WechatAttachment.id)
        ).all()
    )
    existing = {
        link.attachment_id: link
        for link in db.scalars(
            select(RequirementAttachmentLink).where(
                RequirementAttachmentLink.requirement_id == requirement.id
            )
        ).all()
    }
    confirmed = candidates = 0
    eligible_attachment_ids: set[int] = set()
    for attachment, message in rows:
        if not _attachment_is_evidence(attachment):
            continue
        eligible_attachment_ids.add(attachment.id)
        same_message = message.id in source_ids
        mentioned = _attachment_filename_mentioned(requirement, attachment)
        delta_seconds = min(
            abs((message.message_time - source.message_time).total_seconds())
            for source in source_messages
        )
        if same_message:
            state, confidence, reason = "confirmed", 0.99, "与需求来源消息相同"
        elif mentioned:
            state, confidence, reason = "candidate", 0.90, "文件名在需求文字中被提及"
        elif delta_seconds <= 120:
            state, confidence, reason = "candidate", 0.85, "同一客户在需求前后 2 分钟内发送"
        else:
            state, confidence, reason = "candidate", 0.65, "同一客户在需求前后 10 分钟内发送"
        link = existing.get(attachment.id)
        if link is None:
            db.add(RequirementAttachmentLink(
                requirement_id=requirement.id,
                attachment_id=attachment.id,
                state=state,
                confidence=confidence,
                reason=reason,
                decision_source="rule",
            ))
        elif link.decision_source != "manual":
            link.state = state
            link.confidence = confidence
            link.reason = reason
            link.decision_source = "rule"
        confirmed += int(state == "confirmed")
        candidates += int(state == "candidate")
    for attachment_id, link in existing.items():
        if attachment_id not in eligible_attachment_ids and link.decision_source != "manual":
            db.delete(link)
    db.flush()
    return {"confirmed": confirmed, "candidates": candidates}


def rebuild_all_requirement_attachment_candidates(db: Session) -> dict[str, int]:
    totals = {"requirements": 0, "confirmed": 0, "candidates": 0}
    for requirement in db.scalars(select(Requirement).order_by(Requirement.id)).all():
        counts = rebuild_requirement_attachment_candidates(db, requirement)
        totals["requirements"] += 1
        totals["confirmed"] += counts["confirmed"]
        totals["candidates"] += counts["candidates"]
    return totals


def _attachment_analysis_text(attachment: WechatAttachment) -> str:
    """Expose local OCR/document analysis to the reviewer, never a file path."""
    parts = [attachment.ocr_text]
    if attachment.analysis_json:
        try:
            analysis = json.loads(attachment.analysis_json)
            if isinstance(analysis, dict):
                parts.extend(str(value) for value in analysis.values() if isinstance(value, (str, int, float)))
            elif isinstance(analysis, str):
                parts.append(analysis)
        except (TypeError, json.JSONDecodeError):
            parts.append(attachment.analysis_json)
    return "\n".join(part.strip() for part in parts if isinstance(part, str) and part.strip())[:6000]


async def review_requirement_attachment_candidates(db: Session, requirement: Requirement) -> dict[str, int]:
    """Use the configured model only to review existing candidates.

    A failed or low-confidence review leaves candidates visible for a human;
    it never turns an uncertain result into an automatically attached file.
    """
    context = db.get(MessageContext, requirement.context_id)
    if context is None:
        return {"confirmed": 0, "rejected": 0}
    rows = list(
        db.execute(
            select(RequirementAttachmentLink, WechatAttachment, WechatMessage)
            .join(WechatAttachment, WechatAttachment.id == RequirementAttachmentLink.attachment_id)
            .join(WechatMessage, WechatMessage.id == WechatAttachment.message_id)
            .where(
                RequirementAttachmentLink.requirement_id == requirement.id,
                RequirementAttachmentLink.state == "candidate",
                RequirementAttachmentLink.decision_source != "manual",
            )
        ).all()
    )
    if not rows:
        return {"confirmed": 0, "rejected": 0}
    source_messages = _source_messages_for_requirement(db, requirement)
    if not source_messages:
        return {"confirmed": 0, "rejected": 0}
    start = min(message.message_time for message in source_messages) - timedelta(minutes=10)
    end = max(message.message_time for message in source_messages) + timedelta(minutes=10)
    messages = list(
        db.scalars(
            select(WechatMessage)
            .where(
                WechatMessage.group_id == context.group_id,
                WechatMessage.message_time >= start,
                WechatMessage.message_time <= end,
            )
            .order_by(WechatMessage.message_time, WechatMessage.id)
        ).all()
    )
    candidates = [
        {
            "attachment_id": attachment.id,
            "file_name": attachment.file_name,
            "attachment_type": attachment.attachment_type,
            "mime_type": attachment.mime_type,
            "message_source_id": message.source_message_id,
            "message_time": message.message_time.isoformat(),
            "message_content": message.content,
            "ocr_or_document_text": _attachment_analysis_text(attachment),
            "rule_confidence": link.confidence,
            "rule_reason": link.reason,
        }
        for link, attachment, message in rows
    ]
    decisions = await RequirementExtractor(get_settings()).review_attachment_candidates(
        {
            "id": requirement.id,
            "problem_description": requirement.problem_description,
            "source_message_ids": [message.source_message_id for message in source_messages],
        },
        [_message_extraction_payload(message) for message in messages],
        candidates,
    )
    allowed = {link.attachment_id: link for link, _, _ in rows}
    confirmed = rejected = 0
    for item in decisions:
        if not isinstance(item, dict):
            continue
        attachment_id = item.get("attachment_id")
        link = allowed.get(attachment_id)
        decision = item.get("decision")
        try:
            confidence = float(item.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        if link is None or decision not in {"confirmed", "rejected"} or confidence < 0.85:
            continue
        # 源消息附件是定义性证据（客户为说明问题而发），模型不得否决
        if link.state == "confirmed" and link.reason == "与需求来源消息相同":
            continue
        link.state = decision
        link.confidence = min(1.0, max(0.0, confidence))
        link.reason = str(item.get("reason") or "模型语义复核")[:1000]
        link.decision_source = "semantic"
        confirmed += int(decision == "confirmed")
        rejected += int(decision == "rejected")
    db.flush()
    return {"confirmed": confirmed, "rejected": rejected}


async def review_all_requirement_attachment_candidates(db: Session) -> dict[str, int]:
    totals = {"requirements": 0, "confirmed": 0, "rejected": 0}
    for requirement in db.scalars(select(Requirement).order_by(Requirement.id)).all():
        result = await review_requirement_attachment_candidates(db, requirement)
        totals["requirements"] += 1
        totals["confirmed"] += result["confirmed"]
        totals["rejected"] += result["rejected"]
    return totals


# 离线降级去重的“业务对象词”：与通用故障词（报错/失败/上传）组合才构成
# 合并佐证。单纯两个通用动作词在同域不同问题中天然共现，不构成同一需求。
_DEDUP_OBJECT_TOKENS = {
    "rcs", "sap", "wms", "订单", "料号", "库存", "sn", "标签",
    "地址", "任务单", "包装任务",
}


def _source_overlap(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / min(len(left), len(right))


def _merge_requirement_children(db: Session, keep: Requirement, drop: Requirement) -> None:
    """Move/drop child rows so the canonical requirement can replace a duplicate."""
    from .models import (
        RequirementAttachmentLink,
        RequirementJiraLink,
        RequirementObsidianLink,
        RequirementStatusUpdate,
    )

    for link in db.scalars(
        select(RequirementAttachmentLink).where(RequirementAttachmentLink.requirement_id == drop.id)
    ).all():
        conflict = db.scalar(
            select(RequirementAttachmentLink).where(
                RequirementAttachmentLink.requirement_id == keep.id,
                RequirementAttachmentLink.attachment_id == link.attachment_id,
            )
        )
        if conflict is None:
            link.requirement_id = keep.id
        else:
            db.delete(link)

    for update in db.scalars(
        select(RequirementStatusUpdate).where(RequirementStatusUpdate.requirement_id == drop.id)
    ).all():
        conflict = db.scalar(
            select(RequirementStatusUpdate).where(
                RequirementStatusUpdate.requirement_id == keep.id,
                RequirementStatusUpdate.source_message_id == update.source_message_id,
            )
        )
        if conflict is None:
            update.requirement_id = keep.id
        else:
            db.delete(update)

    keep_link = db.scalar(
        select(RequirementJiraLink).where(RequirementJiraLink.requirement_id == keep.id)
    )
    drop_link = db.scalar(
        select(RequirementJiraLink).where(RequirementJiraLink.requirement_id == drop.id)
    )
    if keep_link is None and drop_link is not None:
        drop_link.requirement_id = keep.id
    elif keep_link is not None and drop_link is not None:
        # Retire the older external issue so local and Jira state do not fork.
        _retire_duplicate_jira_issue(db, keep, drop, keep_link, drop_link)
        db.delete(drop_link)

    drop_note = db.scalar(
        select(RequirementObsidianLink).where(RequirementObsidianLink.requirement_id == drop.id)
    )
    if drop_note is not None:
        note_path = Path(drop_note.note_path)
        db.delete(drop_note)
        try:
            note_path.unlink(missing_ok=True)
        except OSError:
            pass


def _retire_duplicate_jira_issue(db: Session, keep, drop, keep_link, drop_link) -> None:
    """Retire a duplicate external Jira issue before merging local requirements."""
    import logging as _logging

    from .jira_client import JiraBridgeClient, JiraBridgeError

    if not drop_link.jira_key:
        # 没有远端工单（同步失败/未建单），本地链接替换即可，无需撤销。
        return
    bridge = JiraBridgeClient(get_settings())
    # The user explicitly wants duplicate tickets removed from Jira rather than
    # left behind as Cancelled records. 但归并是本地操作：Jira 暂停/桥接掉线时
    # 只记录告警继续归并，绝不能让 Jira 副作用阻塞本地合并（2026-11-20 反馈）。
    try:
        bridge.delete_issue(drop_link.jira_key)
    except JiraBridgeError as exc:
        _logging.getLogger(__name__).warning(
            "归并撤销重复 Jira 工单失败（jira_key=%s）：%s；本地归并继续",
            drop_link.jira_key, exc,
        )
        return
    db.delete(drop_link)


def deduplicate_requirements(db: Session) -> int:
    """Merge duplicate model passes, continuations, and multi-factory restatements."""
    rows = list(db.scalars(select(Requirement).order_by(Requirement.id)).all())
    contexts = {item.id: item for item in db.scalars(select(MessageContext)).all()}
    source_sets: dict[int, set[str]] = {}
    normalized: dict[int, str] = {}
    for item in rows:
        try:
            source_sets[item.id] = set(json.loads(item.source_message_ids or "[]"))
        except (TypeError, json.JSONDecodeError):
            source_sets[item.id] = set()
        normalized[item.id] = _normalize_requirement_text(item.problem_description)

    # Vector similarity catches rewritten duplicates that share no source
    # message and no containment relationship. Persist the cache first so a
    # failed Jira deletion below cannot roll back unrelated vector rows.
    vectors = _cached_vectors(db, rows)
    if vectors:
        db.commit()

    removed = 0
    dedup_window_seconds = get_settings().semantic_dedup_window_hours * 3600
    for current in rows:
        if current not in db or current.id is None:
            continue
        current_context = contexts.get(current.context_id)
        candidates = [
            item for item in rows
            if item.id != current.id
            and item in db
            and item.user_name == current.user_name
            and contexts.get(item.context_id)
            and current_context
            and contexts[item.context_id].group_id == current_context.group_id
            and abs((item.requirement_date - current.requirement_date).total_seconds()) <= dedup_window_seconds
        ]
        for other in candidates:
            if current not in db or other not in db:
                continue
            other_context = contexts.get(other.context_id)
            if not other_context or other_context.group_id != current_context.group_id:
                continue
            # 2026-11 修正：持久合并前先做实体否决。此前仅候选评分阶段有
            # veto，持久去重仍会把不同单号/料号的相似描述删行合并。
            durable_veto = entity_veto(current.problem_description, other.problem_description)
            if durable_veto:
                continue
            overlap = _source_overlap(
                source_sets.get(current.id, set()), source_sets.get(other.id, set())
            )
            left = normalized.get(current.id, "")
            right = normalized.get(other.id, "")
            semantic = bool(left and right and (left in right or right in left))
            # A customer may continue the same incident in a later message with
            # fresh source IDs and a rewritten summary.  Same sender + same
            # business objects/fault within 72h is a continuation, not a new
            # ticket.  Example: RCS/SAP position sync recurring the next day.
            vector_semantic = False
            if current.user_name == other.user_name:
                left_vector = vectors.get(current.id)
                right_vector = vectors.get(other.id)
                vector_similarity = (
                    cosine_similarity(left_vector, right_vector)
                    if left_vector and right_vector
                    else 0.0
                )
                vector_semantic = vector_similarity >= get_settings().embedding_merge_threshold
                # 2026-11 修正：任意 >=2 共同词不再合并；离线降级时要求
                # “共同业务对象 + >=2 共同主题”组合（如 RCS+SAP+同步）。
                # 单纯“上传/报错”等通用动作词不构成合并依据。
                if not semantic:
                    shared_topic_tokens = (
                        _semantic_tokens(current.problem_description)
                        & _semantic_tokens(other.problem_description)
                    )
                    if len(shared_topic_tokens) >= 2 and shared_topic_tokens & _DEDUP_OBJECT_TOKENS:
                        semantic = True
            # 2026-11 修正：来源重叠单独不再构成合并。同一条消息拆出的多个
            # 不同话题共享 source_message_ids 是预期行为（例如“库存分配有问题，
            # 另外导出也报错”），旧规则会把它们重新并回一条。
            # 重叠必须叠加佐证：文本包含 / 向量达标 / 相同业务实体。
            overlap_corroborated = overlap >= 0.5 and bool(
                shared_entity_values(current.problem_description, other.problem_description)
            )
            if not (semantic or vector_semantic or overlap_corroborated):
                continue

            keep, drop = (current, other) if current.id > other.id else (other, current)
            try:
                keep_ids = json.loads(keep.source_message_ids or "[]")
                drop_ids = json.loads(drop.source_message_ids or "[]")
            except (TypeError, json.JSONDecodeError):
                keep_ids, drop_ids = [], []
            keep.source_message_ids = json.dumps(list(dict.fromkeys(keep_ids + drop_ids)), ensure_ascii=False)
            if len(_normalize_requirement_text(drop.problem_description)) > len(_normalize_requirement_text(keep.problem_description)):
                keep.problem_description = drop.problem_description
            keep.confidence = max(keep.confidence, other.confidence)
            # 2026-11 修正：吸收更早的需求时，首次提出取两者更早者，
            # 保证首次提出 <= 最近活动、且序号按时间重排后仍然单调。
            # 注意：keep/drop 重分配后 other 可能就是 keep 本身，
            # 被吸收行的字段必须从 drop 取（否则 min/max 恒等不生效）。
            keep.requirement_date = min(keep.requirement_date, drop.requirement_date)
            _sync_first_reported(keep)
            keep.merge_count = (keep.merge_count or 0) + (other.merge_count or 0) + 1
            keep.last_activity_at = max(
                keep.last_activity_at or keep.requirement_date,
                drop.last_activity_at or drop.requirement_date,
            )
            drop_id = drop.id
            keep.merge_reason = f"已合并重复需求 #{drop_id}（来源消息重叠或语义相同" + (
                "，含向量相似度）" if vector_semantic else ")"
            )
            try:
                # Commit each duplicate pair independently.  A Jira deletion
                # failure must not roll back unrelated merges that already
                # succeeded in this historical repair run.
                _merge_requirement_children(db, keep, drop)
                source_sets.pop(drop_id, None)
                normalized.pop(drop_id, None)
                vectors.pop(drop_id, None)
                # 悬空引用防护：指向被删行的引用改指保留行
                # （排除保留行自身，防止 self-reference）
                db.query(Requirement).filter(
                    Requirement.related_requirement_id == drop.id,
                    Requirement.id != keep.id,
                ).update({Requirement.related_requirement_id: keep.id},
                         synchronize_session=False)
                # keep 自身若关联着被删行（同问题先后两单合并），清除指向
                if getattr(keep, "related_requirement_id", None) == drop_id:
                    keep.related_requirement_id = None
                # 活性指令同步改写：其他行判断说明里指向被删行的引用改指保留行
                new_ref = f"#{keep.ticket_number or keep.id}"
                old_ref = f"#{drop.id}"
                for other in db.scalars(select(Requirement).where(
                        Requirement.id != keep.id,
                        Requirement.decision_note.like(f"%{old_ref}%"))).all():
                    other.decision_note = (other.decision_note or "").replace(old_ref, new_ref)
                db.delete(drop)
                db.flush()
                db.commit()
            except (ValueError, JiraBridgeError, OSError, StaleDataError):
                db.rollback()
                # StaleDataError：同一会话里对象已被早前配对合并删除但仍带
                # 脏改动（重放路径高频触发）。整对放弃并强制过期会话对象，
                # 下一条消息的 dedup 会以干净状态重试。
                db.expire_all()
                # Restore in-memory lookup data after the pair-level rollback.
                source_sets[keep.id] = set(keep_ids)
                source_sets[drop_id] = set(drop_ids)
                normalized[keep.id] = _normalize_requirement_text(keep.problem_description)
                normalized[drop_id] = _normalize_requirement_text(drop.problem_description)
                continue
            source_sets[keep.id] = set(keep_ids) | set(drop_ids)
            normalized[keep.id] = _normalize_requirement_text(keep.problem_description)
            removed += 1
            break
    _normalize_related_links(db)
    return removed


def _normalize_related_links(db: Session) -> int:
    """把 related 链归一成“子单 → 业务根单”的星型结构。

    related 的语义始终是 child.related_requirement_id -> root。旧实现把并查集
    边方向写反了（parent[root] = child），低置信挂载会被反向成 cycle
    （例如 #92 <-> #101）。这里按无向连通分量归组：
    1. 优先保留原本没有有效父单的业务根；
    2. 若旧数据已形成环，选最早单号/最早时间作为展示根；
    3. 组件内所有非根单统一挂到根单，根单清空 related。
    """
    rows = db.scalars(select(Requirement)).all()
    by_id = {r.id: r for r in rows}

    def _valid_target(row: Requirement) -> Requirement | None:
        target = by_id.get(row.related_requirement_id or 0)
        return target if target is not None and target.id != row.id else None

    parent = {r.id: r.id for r in rows}

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for row in rows:
        target = _valid_target(row)
        if target is not None:
            a, b = _find(row.id), _find(target.id)
            if a != b:
                parent[a] = b

    components: dict[int, list[Requirement]] = {}
    for row in rows:
        components.setdefault(_find(row.id), []).append(row)

    changed = 0
    for members in components.values():
        member_ids = {row.id for row in members}
        # 组件内“没有指向本组件其他成员”的行才是原有业务根。
        root_candidates = [
            row for row in members
            if _valid_target(row) is None or (_valid_target(row).id not in member_ids)
        ]
        root = min(
            root_candidates or members,
            key=lambda row: (
                row.ticket_number if row.ticket_number is not None else 10**12,
                row.requirement_date,
                row.id,
            ),
        )
        for row in members:
            desired = None if row.id == root.id else root.id
            if row.related_requirement_id != desired:
                row.related_requirement_id = desired
                changed += 1
    if changed:
        db.flush()
    return changed


def sweep_requirements_on_role_change(db: Session, group_id: int, member_id: str,
                                      old_role: str, new_role: str,
                                      display_name: str) -> dict[str, int]:
    """角色变更追溯：及时修正该成员此前被识别的需求。

    customer→internal：他提出的“需求”实为内部人员的操作问题/沟通，
    标记为操作问题并移出建单流程（含撤销已建 Jira 单）。
    internal→customer：此前被误标为操作问题的恢复为需求候选。
    """
    from app.models import MessageContext

    names = {n for n in (display_name, member_id) if n}

    # 角色是人工分类后的权威事实。除按需求姓名匹配外，还必须按来源消息
    # sender_id 匹配：需求可能吸收了该成员的补充消息，但触发人显示的是别人。
    rows = db.execute(
        select(Requirement, MessageContext)
        .join(MessageContext, MessageContext.id == Requirement.context_id)
        .where(MessageContext.group_id == group_id)
    ).all()
    all_messages = list(db.scalars(
        select(WechatMessage).where(WechatMessage.group_id == group_id)
    ).all())
    messages_by_source = {message.source_message_id: message for message in all_messages}

    def _belongs_to_member(requirement: Requirement, context: MessageContext) -> bool:
        if context.trigger_customer_id == member_id or requirement.user_name in names:
            return True
        try:
            source_ids = json.loads(requirement.source_message_ids or "[]")
        except (TypeError, json.JSONDecodeError):
            source_ids = []
        return any(messages_by_source.get(str(source_id)).sender_id == member_id
                   for source_id in source_ids
                   if str(source_id) in messages_by_source)

    reqs = [requirement for requirement, context in rows if _belongs_to_member(requirement, context)]

    # 历史消息的角色也要修正，否则后续“补漏回放/重建”会按旧角色再次识别。
    for message in all_messages:
        if message.sender_id == member_id and message.sender_role != new_role:
            message.sender_role = new_role

    marked = restored = 0
    if new_role == "internal":
        from app.jira_client import JiraBridgeError

        for r in reqs:
            if r.requirement_type == "user_error":
                continue
            try:
                mark_requirement_user_error(
                    db, r,
                    evidence=f"角色更正：成员 {display_name} 实为内部人员",
                    source="role_change",
                )
                marked += 1
            except JiraBridgeError:
                db.rollback()
    elif new_role == "customer":
        for r in reqs:
            if r.requirement_type == "user_error":
                r.requirement_type = "requirement_candidate"
                r.decision_note = (
                    (r.decision_note + " | " if r.decision_note else "")
                    + "角色更正恢复：成员实为客户")[:500]
                restored += 1
    db.commit()
    return {"marked": marked, "restored": restored}


def _sync_first_reported(requirement: Requirement) -> None:
    """日期单一真值：first_reported_at 恒等于 requirement_date。

    显示层（首页“首次提出”）优先取 first_reported_at，二者一旦各自演化
    就会出现“首次提出与排序/实际不符”的变体倒挂（需求单 #43 教训）。
    """
    requirement.first_reported_at = requirement.requirement_date


def repair_requirement_dates(db: Session) -> int:
    """Backfill requirement dates from their contributing customer messages."""
    updated = 0
    messages = {
        item.source_message_id: item
        for item in db.scalars(select(WechatMessage).where(WechatMessage.sender_role == "customer")).all()
    }
    for requirement in db.scalars(select(Requirement)).all():
        try:
            source_ids = json.loads(requirement.source_message_ids or "[]")
        except (TypeError, json.JSONDecodeError):
            source_ids = []
        candidates = [
            messages[source_id]
            for source_id in source_ids
            if source_id in messages and messages[source_id].sender_name == requirement.user_name
        ]
        if not candidates:
            continue
        # 首次提出 = 最早的支持消息。旧实现无匹配时回退 candidates[-1]（最新），
        # 会把日期向后推，产生“首次提出晚于最近活动”的倒挂（需求单 #43 实证）。
        normalized_problem = _normalize_requirement_text(requirement.problem_description)
        text_matched = [
            item for item in candidates
            if _normalize_requirement_text(item.content)
            and (_normalize_requirement_text(item.content) in normalized_problem
                 or normalized_problem in _normalize_requirement_text(item.content))
        ]
        pool = text_matched or candidates
        actual_time = min(item.message_time for item in pool)
        if actual_time < requirement.requirement_date:
            requirement.requirement_date = actual_time
            _sync_first_reported(requirement)
            updated += 1
    if updated:
        db.flush()
    return updated


def get_or_create_group(db: Session, payload: MessageIn) -> Group:
    group = db.scalar(select(Group).where(Group.wechat_group_id == payload.group_id))
    if group is None:
        group = Group(wechat_group_id=payload.group_id, group_name=payload.group_name, enabled=False)
        db.add(group)
        db.flush()
    elif group.group_name != payload.group_name:
        group.group_name = payload.group_name
    return group


async def rebuild_requirements(db: Session) -> dict[str, int]:
    """Re-extract requirements from retained raw messages using current rules.

    The collector deliberately keeps raw messages and attachments separate from
    derived requirements. That lets us replace bad historical extraction
    without deleting the evidence we need for audit and later model upgrades.
    """
    db.query(LlmCall).delete(synchronize_session=False)
    db.query(RequirementJiraLink).delete(synchronize_session=False)
    db.query(RequirementObsidianLink).delete(synchronize_session=False)
    db.query(RequirementStatusUpdate).delete(synchronize_session=False)
    db.query(RequirementAttachmentLink).delete(synchronize_session=False)
    db.query(Requirement).delete(synchronize_session=False)
    db.query(MessageContext).delete(synchronize_session=False)
    db.flush()

    settings = get_settings()
    messages = list(
        db.scalars(
            select(WechatMessage)
            .join(Group, Group.id == WechatMessage.group_id)
            .where(Group.enabled.is_(True))
            .order_by(WechatMessage.message_time, WechatMessage.id)
        ).all()
    )
    contexts: dict[tuple[int, str], MessageContext] = {}
    extracted = 0
    errors = 0
    for message in messages:
        group = db.get(Group, message.group_id)
        if group is None:
            continue
        if not message.mentioned_names and "@" in (message.content or ""):
            historical_payload = MessageIn(
                source_message_id=message.source_message_id,
                group_id=group.wechat_group_id,
                group_name=group.group_name,
                sender_id=message.sender_id,
                sender_name=message.sender_name,
                content=message.content,
                message_type=message.message_type,
                message_time=message.message_time,
            )
            _enrich_mentions(historical_payload, group, db)
            message.mentioned_names = json.dumps(historical_payload.mentioned_names, ensure_ascii=False)
            message.mentioned_member_ids = json.dumps(historical_payload.mentioned_member_ids, ensure_ascii=False)
            message.mention_status = historical_payload.mention_status
            message.mentioned_roles = json.dumps(
                [member.role for member in db.scalars(select(GroupMember).where(GroupMember.group_id == group.id, GroupMember.wechat_member_id.in_(historical_payload.mentioned_member_ids))).all()],
                ensure_ascii=False,
            )
        if message.sender_role == "internal":
            _record_internal_context(db, group, message)
            continue
        if message.sender_role != "customer":
            continue
        print(f"[replay] {message.message_time} {message.sender_name}: {message.content[:40]}", file=sys.stderr, flush=True)
        try:
            requirements = await _evaluate_customer_message(db, group, message)
            extracted += len(requirements)
        except Exception as exc:  # noqa: BLE001 单条失败不炸穿整个重放
            db.rollback()
            note = f"重建评估失败（{type(exc).__name__}: {str(exc)[:160]}），可重试"
            message.evaluation_reason = (
                (message.evaluation_reason + " | " if message.evaluation_reason else "") + note
            )[:2000]
            db.add(message)
            db.commit()
            errors += 1
            print(f"[replay] !! 评估失败，已跳过：{note}", file=sys.stderr, flush=True)
            continue
        print(f"[replay] → 累计需求 {extracted}", file=sys.stderr, flush=True)
    db.commit()
    return {
        "messages_replayed": len(messages),
        "requirements_created": extracted,
        "message_errors": errors,
    }




def _ticket_status_candidate(
    db: Session, group: Group, message: WechatMessage
) -> tuple[Requirement, RequirementJiraLink, str] | None:
    """Match a status message to a ticket by Jira key, semantics, or recency."""
    keys = find_jira_keys(message.content)
    base_rows = list(
        db.execute(
            select(Requirement, RequirementJiraLink)
            .join(MessageContext, MessageContext.id == Requirement.context_id)
            .outerjoin(RequirementJiraLink, RequirementJiraLink.requirement_id == Requirement.id)
            .where(MessageContext.group_id == group.id)
        ).all()
    )
    if keys:
        exact = [
            row for row in base_rows
            if row[1] is not None and row[1].jira_key in keys
        ]
        if exact:
            row = exact[0]
            return row[0], row[1], f"消息明确引用 JIRA {row[1].jira_key}"

    semantic, score, reason, _veto = _find_semantic_candidate(db, group, message.content, message.sender_name)
    if semantic is not None and score >= 0.55:
        for requirement, link in base_rows:
            if requirement.id == semantic.id and link is not None:
                return requirement, link, reason or f"语义匹配（置信度 {score:.2f}）"

    recent_cutoff = message.message_time - timedelta(hours=get_settings().ticket_status_recent_hours)
    recent = [
        (requirement, link)
        for requirement, link in base_rows
        if link is not None
        and (requirement.last_activity_at or requirement.requirement_date) >= recent_cutoff
    ]
    if recent:
        requirement, link = max(
            recent,
            key=lambda item: item[0].last_activity_at or item[0].requirement_date,
        )
        return requirement, link, "同群近期活跃工单"
    return None


async def _record_ticket_status_update(db: Session, group: Group, message: WechatMessage) -> RequirementStatusUpdate | None:
    """Classify one gated message and enqueue at most one Jira transition."""
    settings = get_settings()
    if not settings.ticket_status_auto_update or not has_status_cue(message.content):
        return None
    candidate = _ticket_status_candidate(db, group, message)
    if candidate is None:
        return None
    requirement, jira_link, match_reason = candidate
    existing = db.scalar(
        select(RequirementStatusUpdate).where(
            RequirementStatusUpdate.requirement_id == requirement.id,
            RequirementStatusUpdate.source_message_id == message.source_message_id,
        )
    )
    if existing is not None:
        return existing

    source_ids = _json_load_list(requirement.source_message_ids) + _json_load_list(requirement.internal_reply_ids)
    context_rows = list(
        db.scalars(
            select(WechatMessage).where(WechatMessage.source_message_id.in_(source_ids)).order_by(WechatMessage.message_time)
        ).all()
    )[-12:] if source_ids else []
    extractor = RequirementExtractor(settings)
    result = await extractor.extract_ticket_status(
        content=message.content,
        requirement_summary=requirement.problem_description,
        current_status=jira_link.jira_status or None,
        sender_role=message.sender_role,
        context_messages=[_message_extraction_payload(item) for item in context_rows],
    )
    if result is None:
        return None
    status_key = normalize_status_key(result.get("status_key"))
    definition = STATUSES_BY_KEY.get(status_key or "")
    if definition is None:
        return None
    # Hard transition rule: Resolved requires an internal/staff confirmation.
    # This gate runs even when the model has inferred it from wider context.
    if definition.key == "resolved" and not staff_confirms_resolved(message.sender_role, message.content):
        return None
    try:
        confidence = max(0.0, min(1.0, float(result.get("confidence", 0.0))))
    except (TypeError, ValueError):
        confidence = 0.0

    update = RequirementStatusUpdate(
        requirement_id=requirement.id,
        source_message_id=message.source_message_id,
        jira_key=jira_link.jira_key or "",
        status_key=definition.key,
        jira_status_name=definition.jira_name,
        status_label=definition.label,
        confidence=confidence,
        evidence=message.content,
        reason=f"{result.get('reason', '').strip()}；匹配依据：{match_reason}",
        state="pending",
        message_time=message.message_time,
    )
    db.add(update)
    db.flush()
    suffix = f"；已识别 Jira 状态更新：{definition.label} / {definition.jira_name}"
    message.evaluation_reason = (message.evaluation_reason or "") + suffix
    return update


def _log_route_decision(db: Session, group, message, route, action: str,
                        requirement_id: int | None = None,
                        entity_veto_detail: str = "") -> None:
    """路由决策全量落库（第三期案例沉淀）。"""
    from .models import RouteDecisionLog
    db.add(RouteDecisionLog(
        group_id=group.id,
        requirement_id=requirement_id,
        source_message_id=message.source_message_id,
        message_excerpt=(message.content or "")[:200],
        target=(route or {}).get("target", "NEW"),
        role=(route or {}).get("role", "new_issue"),
        confidence=float((route or {}).get("confidence") or 0.0),
        reason=str((route or {}).get("reason") or "")[:300],
        action=action,
        entity_veto=entity_veto_detail[:300],
    ))


async def _evaluate_customer_message(db: Session, group: Group, message: WechatMessage) -> list[Requirement]:
    """对一条客户消息执行 上下文归组→LLM 抽取→去重落库 的完整评估流程。

    实时接入与历史补漏共用，保证两条路径行为一致。
    """
    settings = get_settings()
    # —— 讨论路由器：判定本条消息是 补充/回答顾问/新问题/无关 ——
    # 所有分支显式落库（evaluation_reason / decision_note），无静默灰区。
    route = None
    route_unavailable = False
    open_for_route = []
    extractor = RequirementExtractor(settings)
    if settings.discussion_route_enabled:
        cutoff_route = message.message_time - timedelta(days=settings.context_max_days)
        open_for_route = list(db.execute(
            select(Requirement)
            .join(MessageContext, MessageContext.id == Requirement.context_id)
            .where(
                MessageContext.group_id == group.id,
                Requirement.status.notin_(["merged", "duplicate"]),
                Requirement.requirement_type.notin_(["noise", "confirmation", "user_error"]),
                Requirement.requirement_date >= cutoff_route,
            )
            .order_by(Requirement.requirement_date.desc())
            .limit(10)
        ).scalars())
    if settings.discussion_route_enabled and open_for_route:
        tail_rows = list(db.scalars(
            select(WechatMessage)
            .where(WechatMessage.group_id == group.id,
                   WechatMessage.message_time <= message.message_time)
            .order_by(WechatMessage.message_time.desc()).limit(8)
        ).all())
        recent_tail = [{"sender": m.sender_name, "content": (m.content or "")[:120]}
                       for m in reversed(tail_rows)]
        # —— 确定性预判：顾问最近有提问/索要资料，客户此消息为提供资料/回答 ——
        # （提问信号 vs 新问题信号：后者优先，含"另外/报错/无法"等按新需求处理）
        ask_pattern = re.compile(
            r"？|吗[?？]?|请(提供|发|截图)|发(一下|个)|麻烦(提供|发|看|确认)|需要确认|测试记录|日志|截图|数据")
        new_issue_marker = re.compile(
            r"另外|还有|新增|希望|建议|能不能|可不可以|优化|增加|报错|失败|异常|无法|卡住|不行|错误|需求")
        recent_internal_ask = any(
            m.sender_role == "internal" and ask_pattern.search(m.content or "")
            for m in tail_rows)
        msg_is_new_issue = bool(new_issue_marker.search(message.content or ""))
        if (recent_internal_ask and not msg_is_new_issue
                and message.sender_role == "customer"):
            def _route_topic_related(row: Requirement) -> bool:
                # 2026-11 修正：确定性预判并入前必须有话题佐证
                # （共同业务实体，或 >=2 个共同主题词），禁止“最新需求”
                # 兜底吞掉同客户随后提出的新问题。
                msg_text = message.content or ""
                target_text = row.problem_description or ""
                if shared_entity_values(msg_text, target_text):
                    return True
                return len(_semantic_tokens(msg_text) & _semantic_tokens(target_text)) >= 2

            # 单线程启发：该客户只有 1 个 open 需求且顾问正在提问时，
            # “发你了/看下数据”这类指代式回答可以安全并入（无词汇重叠也成立）。
            # 多线程时必须话题佐证；没有该客户的 open 需求时不再兜底并入
            # open_for_route[0]，避免吞掉其他话题/其他客户的新问题。
            customer_rows = [
                r for r in open_for_route
                if r.user_name == message.sender_name or r.user_name == "客户A"
            ]
            if len(customer_rows) == 1:
                evidence_target = customer_rows[0]
            elif customer_rows:
                related_rows = [r for r in customer_rows if _route_topic_related(r)]
                evidence_target = related_rows[0] if related_rows else None
            else:
                related_rows = [r for r in open_for_route if _route_topic_related(r)]
                evidence_target = related_rows[0] if related_rows else None
            if evidence_target is not None:
                ids = _json_load_list(evidence_target.source_message_ids)
                is_new_source = message.source_message_id not in ids
                if is_new_source:
                    ids.append(message.source_message_id)
                    evidence_target.source_message_ids = json.dumps(ids, ensure_ascii=False)
                    evidence_target.merge_count = (evidence_target.merge_count or 0) + 1
                    evidence_target.last_activity_at = message.message_time
                    evidence_target.decision_note = (
                        (evidence_target.decision_note + " | " if evidence_target.decision_note else "")
                        + "讨论路由：判定为向顾问提供的资料/回答（顾问最近有提问），作为证据补充")[:500]
                message.evaluation_reason = (
                    f"讨论路由：判定为 需求单 #{evidence_target.ticket_number or evidence_target.id} "
                    f"的资料提供（{'新证据' if is_new_source else '已并入'}）")
                message.evaluation_reason = (
                    f"讨论路由：判定为向顾问提供的资料/回答"
                    f"（顾问最近有提问），已并入 需求单 #{evidence_target.ticket_number or evidence_target.id}")
                _log_route_decision(db, group, message,
                                    {"target": str(evidence_target.id), "role": "evidence",
                                     "confidence": 0.85, "reason": "顾问提问在先，无新问题信号"},
                                    "evidence_attached", requirement_id=evidence_target.id)
                db.commit()
                return []

        recent_route_examples = [
            {"message": log.message_excerpt, "decision": log.target,
             "role": log.role, "reason": log.reason}
            for log in db.scalars(
                select(RouteDecisionLog)
                .where(RouteDecisionLog.confidence >= 0.75,
                       RouteDecisionLog.action.in_(["supplement_attached", "new_requirement"]))
                .order_by(RouteDecisionLog.id.desc()).limit(5)
            ).all()
        ]
        try:
            route = await extractor.route_discussion(
                message.content or "", recent_tail,
                [{"id": str(r.id),
                  "title": f"需求单 #{r.ticket_number or r.id} {r.problem_description[:50]}",
                  "status": r.status} for r in open_for_route],
                examples=recent_route_examples or None)
        except Exception as exc:  # noqa: BLE001 路由不可用 → 显式按新需求处理
            route = {"target": "NEW", "role": "new_issue", "confidence": 0.0,
                     "reason": f"路由不可用: {exc}"[:180]}
            route_unavailable = True

    def _resolve_route_target():
        if not route:
            return None, 0.0, ""
        raw = str(route.get("target") or "NEW").strip()
        if not raw.isdigit():
            return None, 0.0, ""
        rid = int(raw)
        return (next((r for r in open_for_route if r.id == rid), None),
                float(route.get("confidence") or 0.0),
                str(route.get("reason") or ""))

    # 分支一：无关消息（高置信）→ 只记录，不建单
    if route and str(route.get("target")) == "NOISE" \
            and float(route.get("confidence") or 0) >= 0.7:
        message.evaluation_reason = (
            f"讨论路由：无关消息（{route.get('reason')}，置信 {float(route['confidence']):.2f}）")
        _log_route_decision(db, group, message, route, "noise_ignored")
        db.commit()
        return []

    # 分支二：高置信补充/回答顾问 → 并入目标需求，不新建
    route_target, route_conf, route_reason = _resolve_route_target()
    if route and route_target is not None and route_conf >= settings.discussion_route_confidence:
        ids = _json_load_list(route_target.source_message_ids)
        if message.source_message_id not in ids:
            ids.append(message.source_message_id)
            route_target.source_message_ids = json.dumps(ids, ensure_ascii=False)
        route_target.merge_count = (route_target.merge_count or 0) + 1
        route_target.last_activity_at = message.message_time
        route_target.decision_note = (
            (route_target.decision_note + " | " if route_target.decision_note else "")
            + f"讨论路由：判定为该需求的补充（{route_reason}，置信 {route_conf:.2f}）")[:500]
        message.evaluation_reason = (
            f"讨论路由：判定为 需求单 #{route_target.ticket_number or route_target.id} "
            f"的补充（置信 {route_conf:.2f}）")
        _log_route_decision(db, group, message, route, "supplement_attached",
                            requirement_id=route_target.id)
        db.commit()
        return []

    # 其余路径（新问题 / 低置信 / 路由不可用）→ 继续正常评估建单；
    # 路由结论记录在消息上，可审计
    if route and route_unavailable:
        message.evaluation_reason = (
            f"讨论路由不可用（{route.get('reason')}），按新需求处理")
    elif route:
        route_target_a, route_conf_a, route_reason_a = _resolve_route_target()
        if route_target_a is not None:
            message.evaluation_reason = (
                f"讨论路由：疑似关联 需求单 #{route_target_a.ticket_number or route_target_a.id}"
                f"（置信 {route_conf_a:.2f}），按新需求处理")
        else:
            message.evaluation_reason = f"讨论路由：判定为新问题（{route_reason_a}）"
    earliest = message.message_time - timedelta(days=settings.context_max_days)
    context = db.scalar(
        select(MessageContext)
        .where(
            MessageContext.group_id == group.id,
            MessageContext.trigger_customer_id == message.sender_id,
            MessageContext.status == "open",
            MessageContext.last_message_time >= earliest,
            MessageContext.message_count < settings.context_max_messages,
        )
        .order_by(MessageContext.last_message_time.desc())
    )
    if context is None:
        context = MessageContext(group_id=group.id, trigger_customer_id=message.sender_id, first_message_time=message.message_time, last_message_time=message.message_time)
        db.add(context)
        db.flush()
    # 补漏回放可能处理早于上下文起点的历史消息：窗口起点不得晚于消息本身，
    # 否则窗口为空、LLM 收不到任何消息（曾导致 11 条补漏被二次跳过）。
    context.last_message_time = max(context.last_message_time or message.message_time, message.message_time)
    window_start = max(
        min(context.first_message_time, message.message_time),
        message.message_time - timedelta(days=settings.context_max_days),
    )
    window = list(db.scalars(select(WechatMessage).where(WechatMessage.group_id == group.id, WechatMessage.message_time >= window_start, WechatMessage.message_time <= message.message_time).order_by(WechatMessage.message_time)).all())
    window = window[-settings.context_max_messages:]
    context.message_count = len(window)
    context_payload = [_message_extraction_payload(m, db=db) for m in window]
    extractor = RequirementExtractor(settings)
    # 注入操作问题案例（few-shot）：让模型学会区分使用问题与系统需求
    user_error_cases = [
        {"message": c.problem_excerpt, "conclusion": c.internal_evidence}
        for c in db.scalars(
            select(UserErrorCase).order_by(UserErrorCase.id.desc()).limit(15)
        ).all()
    ]
    # 2026-11：检索同群近期已确认需求作为 few-shot 案例注入（Prompt/案例优化）
    confirmed_cases_payload = None
    if get_settings().case_injection_enabled:
        try:
            case_rows = db.execute(
                select(Requirement)
                .join(MessageContext, MessageContext.id == Requirement.context_id)
                .where(
                    MessageContext.group_id == group.id,
                    Requirement.status == "confirmed",
                    Requirement.requirement_type.notin_(["noise", "confirmation", "user_error"]),
                )
                .order_by(Requirement.requirement_date.desc()).limit(3)
            ).scalars().all()
            if case_rows:
                confirmed_cases_payload = [
                    {"situation": c.problem_description[:200],
                     "confirmed_requirement": c.problem_description[:200],
                     "ticket": c.ticket_number}
                    for c in case_rows
                ]
        except Exception:
            confirmed_cases_payload = None
    # 2026-11-20 修复：上面 db.add(context)+db.flush() 已取得 SQLite 写锁，
    # extract 是 LLM 网络调用（可能 >30s），携锁调用会锁死并发采集线程。
    db.commit()
    result = await extractor.extract(context_payload, context.summary, message.source_message_id,
                                     user_error_cases=user_error_cases,
                                     confirmed_cases=confirmed_cases_payload)
    context.summary = result.summary
    db.add(LlmCall(
        context_id=context.id,
        model_name=settings.llm_model or result.backend,
        request_message_count=len(window),
        response_status="success" if not result.error_message else "fallback",
        response_json=json.dumps(result.raw or {"is_requirement": result.is_requirement}, ensure_ascii=False),
        error_message=result.error_message,
    ))
    requirements: list[Requirement] = []
    if result.is_requirement:
        customer_messages = [m for m in window if m.sender_role == "customer" and m.message_type == "text"]
        latest_by_sender: dict[str, WechatMessage] = {}
        for m in customer_messages:
            latest_by_sender[m.sender_id] = m
        for item in result.requirements:
            sender_id = item.get("customer_sender_id") or message.sender_id
            requirement_type = _item_type(item)
            if requirement_type in {"noise", "confirmation"}:
                continue
            source = latest_by_sender.get(sender_id) or message
            factories = [str(row).strip() for row in (item.get("factories") or []) if str(row).strip()]
            factory = factories[0] if factories else settings.default_factory
            problem = clean_requirement_text(item.get("problem_description", "").strip() or payload.content)
            source_messages = _model_source_messages(
                item,
                [m for m in customer_messages if m.sender_id == sender_id],
                message,
            )
            # Requirement time is the customer's actual message time,
            # never the first message in a long-lived context.
            source = min(source_messages, key=lambda row: row.message_time)
            source_ids = [row.source_message_id for row in source_messages]
            # A context is re-analyzed as customers add details. Do not create
            # a second local requirement when the same normalized result is
            # returned again; keep the original source and update its summary.
            key = _requirement_key(problem, factory, source.sender_name)
            duplicates = list(db.scalars(select(Requirement).where(Requirement.context_id == context.id, Requirement.user_name == source.sender_name)).all())
            duplicate = next((row for row in duplicates if _same_requirement(row.problem_description, problem) or _requirement_key(row.problem_description, row.factory, row.user_name) == key), None)
            merge_candidate, merge_score, merge_reason, merge_veto = _find_semantic_candidate(
                db, group, problem, source.sender_name, now=message.message_time
            )
            recurrence_of = None
            # 2026-11 修正：自动合并门改用 EMBEDDING_MERGE_THRESHOLD（0.82）。
            # 旧硬编码 0.75 叠加“≥2 共同词=0.65+同客户0.1”的算术，
            # 恰好让两个领域关键词就触发自动合并。
            merge_cut = settings.embedding_merge_threshold
            if (
                duplicate is None
                and merge_candidate is not None
                and merge_score >= merge_cut
                and merge_candidate.status not in {"closed", "resolved", "done"}
            ):
                duplicate = merge_candidate
            elif merge_candidate is not None and merge_score >= merge_cut:
                recurrence_of = merge_candidate
            if merge_veto:
                decision_note = f"实体锚定：{merge_veto}，判定为不同需求，不自动归并"
                _log_route_decision(db, group, message,
                                    {"target": "NEW", "role": "new_issue",
                                     "confidence": 0.0,
                                     "reason": f"实体否决拆分（{merge_veto}）"},
                                    "entity_veto_standalone",
                                    entity_veto_detail=merge_veto)
            if duplicate:
                # 2026-11 修正：合并不再拼接描述。拼接成的长文本会同时
                # “包含”多个子话题，持续吸引后续相似消息（滚雪球误并）。
                # 包含式续报取更完整表述；非包含式相似并入保留 canonical
                # 描述，被并入的表述记入 merge_reason 审计。
                same_problem = _same_requirement(duplicate.problem_description, problem)
                if same_problem and len(_normalize_requirement_text(problem)) > len(
                    _normalize_requirement_text(duplicate.problem_description)
                ):
                    duplicate.problem_description = problem
                merged_variant_note = "" if same_problem else f"；并入相似描述：{problem[:120]}"
                duplicate.confidence = max(duplicate.confidence, float(item.get("confidence", 0.0)))
                try:
                    prior_ids = json.loads(duplicate.source_message_ids or "[]")
                except (TypeError, json.JSONDecodeError):
                    prior_ids = []
                duplicate.source_message_ids = json.dumps(list(dict.fromkeys(prior_ids + source_ids)), ensure_ascii=False)
                duplicate.requirement_date = min(duplicate.requirement_date, source.message_time)
                _sync_first_reported(duplicate)
                duplicate.requirement_type = requirement_type
                duplicate.category = _item_category(item)
                duplicate.jira_issue_type = jira_issue_type_for_category(duplicate.category)
                duplicate.urgency = str(item.get("urgency") or duplicate.urgency)
                duplicate.missing_information = _item_missing_information(item)
                duplicate.trigger_text = str(item.get("trigger_text") or problem)
                duplicate.last_activity_at = message.message_time
                duplicate.context_summary = (context.summary or "")[-4000:]
                duplicate.merge_count = (duplicate.merge_count or 0) + 1
                duplicate.merge_reason = (
                    merge_reason or "同一客户同一上下文的后续补充已归并"
                ) + merged_variant_note
                duplicate.last_activity_at = max(duplicate.last_activity_at or duplicate.requirement_date, message.message_time)
                requirements.append(duplicate)
                continue
            ticket_status = "detected"
            related_requirement_id = None
            if recurrence_of is not None:
                related_requirement_id = _resolve_requirement_root(db, recurrence_of).id
                decision_note = f"已解决问题复发，关联原 需求单 #{recurrence_of.ticket_number or recurrence_of.id}"
                merge_reason = decision_note
            elif merge_candidate is not None and settings.embedding_review_threshold <= merge_score < merge_cut:
                # 灰区关联需要佐证：共同业务实体/同一客户，否则独立建单不挂关联
                # （单领域内向量/关键词底噪高，纯相似度不足以构成"相关"）
                root_req = _resolve_requirement_root(db, merge_candidate)
                ref_no = root_req.ticket_number or root_req.id
                corroborated = bool(
                    shared_entity_values(problem, merge_candidate.problem_description)
                ) or (source.sender_name == merge_candidate.user_name)
                if corroborated:
                    problem = f"{problem}（待确认：可能与需求单 #{ref_no} 相关）"
                    decision_note = f"待人工确认是否归并至 需求单 #{ref_no}，匹配度 {merge_score:.2f}"
                    ticket_status = "pending_review"
                    related_requirement_id = root_req.id
                else:
                    decision_note = f"疑似相似但无佐证（匹配度 {merge_score:.2f}），独立建单"
                    ticket_status = "detected"
            else:
                decision_note = message.evaluation_reason or "客户消息语义评估"
            requirement = Requirement(
                context_id=context.id,
                problem_description=problem,
                factory=factory or settings.default_factory,
                department=_item_department(item),
                user_name=source.sender_name,
                requirement_date=source.message_time,
                confidence=float(item.get("confidence", 0.0)),
                requirement_type=requirement_type,
                category=_item_category(item),
                jira_issue_type=jira_issue_type_for_category(_item_category(item)),
                urgency=str(item.get("urgency") or "medium"),
                missing_information=_item_missing_information(item),
                trigger_text=str(item.get("trigger_text") or problem),
                source_message_ids=json.dumps(source_ids, ensure_ascii=False),
                first_reported_at=source.message_time,
                last_activity_at=message.message_time,
                context_summary=(context.summary or "")[-4000:],
                decision_note=decision_note,
                merge_reason=merge_reason,
                related_requirement_id=related_requirement_id,
                status=ticket_status,
            )
            db.add(requirement)
            requirements.append(requirement)
    db.flush()
    # Live ingestion can receive a continuation that the model renders as a new
    # requirement even though it overlaps the prior source messages. Run the
    # same durable merge here as historical replay; otherwise duplicates such as
    # "在哪里分流？" followed by "按什么逻辑分流？" reach Jira twice.
    deduplicate_requirements(db)
    requirements = [item for item in requirements if item in db]
    # 固定单号分配：只给去重后存活的需求编号，被合并淘汰的行不占号
    for item in sorted(requirements, key=lambda r: (r.requirement_date, r.id)):
        if item.ticket_number is None:
            item.ticket_number = _next_ticket_number(db)
            # autoflush=False：max(ticket_number) 查询看不到未 flush 的脏值，
            # 同批次多条需求会拿到同一个号。逐条 flush 让下一次 max 立即可见。
            db.flush()
    # 讨论路由线索显式化：低置信疑似关联 / 路由不可用，都写在判断说明里
    if requirements and route:
        route_target2, route_conf2, _r = _resolve_route_target()
        route_action = ("unavailable_new" if route_unavailable else
                        ("low_conf_new_linked" if route_target2 is not None else "new_requirement"))
        for item in requirements:
            _log_route_decision(db, group, message, route, route_action,
                                requirement_id=item.id)
    if requirements and route:
        for item in requirements:
            if route_unavailable:
                item.decision_note = (
                    (item.decision_note + " | " if item.decision_note else "")
                    + "讨论路由不可用，已按新需求建单")[:500]
            elif route_target2 is not None and route_conf2 < settings.discussion_route_confidence:
                item.related_requirement_id = route_target2.id
                item.decision_note = (
                    (item.decision_note + " | " if item.decision_note else "")
                    + f"讨论路由低置信（{route_conf2:.2f}）：疑似关联 "
                      f"需求单 #{route_target2.ticket_number or route_target2.id}，"
                      "已按新需求建单待人工归并")[:500]
    # Prime/refresh the vector cache for created and merged requirements so the
    # next customer message can reuse them without another remote call per row.
    # 2026-11-20 修复：embeddings/附件审核均为网络调用，前后提交释放写锁。
    db.commit()
    _cached_vectors(db, requirements)
    db.commit()
    for requirement in {item.id: item for item in requirements}.values():
        rebuild_requirement_attachment_candidates(db, requirement)
        await review_requirement_attachment_candidates(db, requirement)
        db.commit()
    return requirements


async def backfill_missed_messages(db: Session) -> dict[str, int]:
    """重新评估历史上被旧门禁拦下的客户消息（定向补漏）。

    只回放 requirement_evaluation=False 的客户消息，不删除任何现有需求、
    Jira/Obsidian 关联；新需求照常走语义去重，重复的会自动归并。
    """
    messages = list(db.scalars(
        select(WechatMessage)
        .join(Group, Group.id == WechatMessage.group_id)
        .where(
            Group.enabled.is_(True),
            WechatMessage.sender_role == "customer",
            (WechatMessage.requirement_evaluation.is_(False))
            | (WechatMessage.evaluation_reason.like("补漏回放%")),
        )
        .order_by(WechatMessage.message_time, WechatMessage.id)
    ).all())
    replayed = touched = failed = 0
    for message in messages:
        msg_id = message.id
        group = db.get(Group, message.group_id)
        if group is None:
            continue
        try:
            message.requirement_evaluation = True
            message.evaluation_reason = "补漏回放：原门禁拦截，已重新评估"
            requirements = await _evaluate_customer_message(db, group, message)
            # 逐条提交：补抓每条都串行调用 LLM/embedding，若整个循环共用一个
            # 事务，SQLite 写锁会被持有数分钟，后台采集线程写
            # group_ingestion_states 时等待 30 秒后报 "database is locked"。
            db.commit()
            replayed += 1
            touched += len(requirements)
        except Exception:
            db.rollback()
            failed += 1
            logging.getLogger(__name__).warning(
                "补漏回放单条失败（已回滚，不影响其余消息）: message_id=%s",
                msg_id,
                exc_info=True,
            )
    return {"replayed": replayed, "requirements_touched": touched, "failed": failed}


async def ingest_message(db: Session, payload: MessageIn) -> tuple[WechatMessage, list[Requirement]]:
    settings = get_settings()
    if payload.message_time is None:
        payload.message_time = datetime.now(timezone.utc)
        payload.message_time_missing = True
        payload.message_time_note = payload.message_time_note or "微信原始消息缺少发生时间，使用入库时间并明确标记"
    payload.message_time = _naive_utc(payload.message_time)
    group = get_or_create_group(db, payload)
    member = db.scalar(select(GroupMember).where(GroupMember.group_id == group.id, GroupMember.wechat_member_id == payload.sender_id))
    role = member.role if member else "unknown"
    _enrich_mentions(payload, group, db)
    existing = db.scalar(select(WechatMessage).where(WechatMessage.source_message_id == payload.source_message_id))
    if existing:
        return existing, []
    message = WechatMessage(
        source_message_id=payload.source_message_id,
        group_id=group.id,
        sender_id=payload.sender_id,
        sender_name=payload.sender_name,
        sender_role=role,
        content=payload.content,
        message_type=payload.message_type,
        message_time=payload.message_time,
        content_hash=_hash_message(payload),
        mentioned_names=json.dumps(payload.mentioned_names, ensure_ascii=False),
        mentioned_member_ids=json.dumps(payload.mentioned_member_ids, ensure_ascii=False),
        mention_status=payload.mention_status,
        message_time_missing=payload.message_time_missing,
        message_time_note=payload.message_time_note,
        capture_delay_seconds=max(0.0, (datetime.now(timezone.utc).replace(tzinfo=None) - payload.message_time).total_seconds()),
    )
    db.add(message)
    db.flush()
    should_evaluate, reason, mentioned_roles = _mention_decision(payload, role, group, db)
    message.mentioned_roles = json.dumps(mentioned_roles, ensure_ascii=False)
    message.requirement_evaluation = should_evaluate and bool(group.enabled)
    message.evaluation_reason = reason if group.enabled else "群组未启用监听"
    if role == "internal":
        department_requirement = _record_internal_context(db, group, message)
        # 2026-11-20 修复：先提交消息本体，释放 SQLite 写锁。
        # 后续工单状态识别/部门精简均为 LLM 网络调用（可能 >30s），
        # 写锁跨网络调用持有会让并发采集线程报 database is locked。
        db.commit()
        if await _record_ticket_status_update(db, group, message) is not None:
            db.commit()
        if department_requirement is not None:
            await _refine_requirement_department_from_discussion(
                db, group, message, department_requirement
            )
            db.commit()
        return message, []
    # 2026-11-20 修复：同上，先提交释放写锁，再做一切网络调用。
    db.commit()
    if group.enabled:
        if await _record_ticket_status_update(db, group, message) is not None:
            db.commit()
    if not should_evaluate or not group.enabled:
        return message, []

    requirements = await _evaluate_customer_message(db, group, message)
    _normalize_related_links(db)
    db.commit()
    if requirements and get_settings().obsidian_enabled:
        from .obsidian_service import stage_requirement_for_obsidian

        for requirement in requirements:
            stage_requirement_for_obsidian(db, requirement)
    return message, requirements


_SOURCE_KEY_RE = re.compile(r"^(?:wxkey|wechat4):(.+)$")


def deduplicate_ingest_messages(db: Session) -> dict[str, int]:
    """删除 wxkey/wechat4 双管线造成的同一消息重复，保留文件卡原消息。"""
    grouped: dict[tuple[int, str], list[WechatMessage]] = {}
    for row in db.scalars(select(WechatMessage)).all():
        match = _SOURCE_KEY_RE.fullmatch(row.source_message_id or "")
        if match:
            grouped.setdefault((row.group_id, match.group(1)), []).append(row)

    removed = 0
    moved_attachments = 0
    source_map: dict[str, str] = {}
    for messages in grouped.values():
        if len(messages) < 2:
            continue
        keep = next(
            (row for row in messages if row.source_message_id.startswith("wechat4:")),
            messages[0],
        )
        for duplicate in messages:
            if duplicate.id == keep.id:
                continue
            for attachment in list(duplicate.attachments):
                attachment.message_id = keep.id
                moved_attachments += 1
            source_map[duplicate.source_message_id] = keep.source_message_id
            db.delete(duplicate)
            removed += 1

    for requirement in db.scalars(select(Requirement)).all():
        ids = json.loads(requirement.source_message_ids or "[]")
        updated = [source_map.get(str(value), str(value)) for value in ids]
        if updated != ids:
            requirement.source_message_ids = json.dumps(updated, ensure_ascii=False)

    for update in db.scalars(select(RequirementStatusUpdate)).all():
        if update.source_message_id in source_map:
            update.source_message_id = source_map[update.source_message_id]
    for route in db.scalars(select(RouteDecisionLog)).all():
        if route.source_message_id in source_map:
            route.source_message_id = source_map[route.source_message_id]

    db.flush()
    return {
        "removed": removed,
        "moved_attachments": moved_attachments,
        "remapped_references": len(source_map),
    }
