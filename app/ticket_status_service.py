"""Idempotent synchronization of detected WeChat status updates to Jira."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import Settings, get_settings
from .jira_client import JiraBridgeClient, JiraBridgeError
from .llm import RequirementExtractor
from .models import Requirement, RequirementJiraLink, RequirementObsidianLink, RequirementStatusUpdate, WechatMessage
from .obsidian_service import _atomic_write, _parse_note
from .ticket_statuses import staff_confirms_resolved, STATUSES_BY_KEY, normalize_status_key


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _display_time(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc).isoformat()


def _json_ids(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return []
    return [str(item).strip() for item in parsed if str(item).strip()] if isinstance(parsed, list) else []


def _discussion_payload(message: WechatMessage, *, max_chars: int = 1200) -> dict[str, Any]:
    return {
        "source_message_id": message.source_message_id,
        "sender_name": message.sender_name,
        "sender_role": message.sender_role,
        "message_time": _display_time(message.message_time),
        "content": message.content[:max_chars],
    }


def _update_note_status(note_path: str, status_name: str, status_label: str) -> None:
    path = Path(note_path)
    metadata, title, _note_body = _parse_note(path)
    metadata["ticket_status"] = status_name
    metadata["ticket_status_label"] = status_label
    text = path.read_text(encoding="utf-8")
    delimiter_lines = [
        index for index, line in enumerate(text.splitlines()) if line.strip() == "---"
    ]
    if len(delimiter_lines) < 2:
        raise ValueError("Obsidian 笔记 front-matter 没有正确闭合。")
    lines = text.splitlines()
    body = "\n".join(lines[delimiter_lines[1] + 1 :])
    rendered = yaml.safe_dump(
        metadata, allow_unicode=True, sort_keys=False, default_flow_style=False
    ).rstrip()
    _atomic_write(path, "---\n" + rendered + "\n---\n\n" + body)


def process_pending_ticket_status_updates(
    db: Session,
    settings: Settings | None = None,
    bridge: JiraBridgeClient | None = None,
) -> dict[str, Any]:
    """Apply queued transitions; temporary Jira failures remain retryable."""
    settings = settings or get_settings()
    bridge = bridge or JiraBridgeClient(settings)
    updates = list(
        db.scalars(
            select(RequirementStatusUpdate)
            .where(RequirementStatusUpdate.state.in_(["pending", "failed"]))
            .order_by(RequirementStatusUpdate.message_time, RequirementStatusUpdate.id)
        )
    )
    synced = skipped = failed = 0
    errors: list[dict[str, int | str]] = []
    for update in updates:
        definition = STATUSES_BY_KEY.get(update.status_key)
        requirement = db.get(Requirement, update.requirement_id)
        jira_link = db.scalar(
            select(RequirementJiraLink).where(
                RequirementJiraLink.requirement_id == update.requirement_id
            )
        )
        if definition is None or requirement is None or jira_link is None or not jira_link.jira_key:
            update.state = "pending"
            update.last_error = "" if definition else "未知 Jira 状态。"
            db.commit()
            skipped += 1
            continue
        if jira_link.jira_status == definition.jira_name and update.state in ("pending", "unreachable"):
            update.state = "synced"
            update.synced_at = _utcnow()
            update.jira_key = jira_link.jira_key
            db.commit()
            skipped += 1
            continue
        # Final transition-time guard: never apply a queued legacy Resolved
        # update unless internal/staff confirmation exists in the requirement
        # discussion (or the evidence itself is an internal confirmation).
        if definition.key == "resolved":
            message_ids = list(dict.fromkeys(
                _json_ids(requirement.source_message_ids)
                + _json_ids(requirement.internal_reply_ids)
                + [update.source_message_id.split(":discussion:", 1)[0]]
            ))
            messages = list(db.scalars(select(WechatMessage).where(
                WechatMessage.source_message_id.in_(message_ids)
            )).all()) if message_ids else []
            confirmed = (
                any(
                    staff_confirms_resolved(message.sender_role, message.content)
                    for message in messages
                )
                # Live updates were already gated by sender role before enqueue;
                # allow their stored evidence to satisfy the transition guard.
                or staff_confirms_resolved("internal", update.evidence)
            )
            if not confirmed:
                update.state = "rejected"
                update.last_error = "硬性规则：缺少内部人员明确回复问题已解决，不能转为 Resolved。"
                db.commit()
                skipped += 1
                continue
        try:
            update.attempt_count += 1
            db.commit()
            comment = (
                f"微信状态更新: {definition.label} / {definition.jira_name}\n"
                f"置信度: {update.confidence:.2f}\n"
                f"来源消息: {update.source_message_id}\n"
                f"原话: {update.evidence}\n"
                f"判断理由: {update.reason}"
            )
            bridge.update_issue(
                jira_link.jira_key,
                transition_name=definition.jira_name,
                comment_text=comment,
            )
            jira_link.jira_status = definition.jira_name
            update.jira_key = jira_link.jira_key
            update.state = "synced"
            update.last_error = ""
            update.synced_at = _utcnow()
            db.commit()

            obsidian_link = db.scalar(
                select(RequirementObsidianLink).where(
                    RequirementObsidianLink.requirement_id == requirement.id
                )
            )
            if obsidian_link and Path(obsidian_link.note_path).is_file():
                _update_note_status(
                    obsidian_link.note_path, definition.jira_name, definition.label
                )
            synced += 1
        except JiraBridgeError as exc:
            actual_status = ""
            try:
                actual_status = str(bridge.get_issue_detail(jira_link.jira_key).get("status") or "")
            except JiraBridgeError:
                actual_status = ""
            if actual_status.casefold() == definition.jira_name.casefold():
                jira_link.jira_status = definition.jira_name
                update.jira_key = jira_link.jira_key
                update.state = "synced"
                update.last_error = ""
                update.synced_at = _utcnow()
                db.commit()
                skipped += 1
                continue
            error_text = str(exc)
            if "可用转移" in error_text or "可用转" in error_text:
                # 工作流没有从当前状态直达目标状态的通道：永久失败，
                # 停止重试（人工在 Jira 调整后，若状态到位会自动标记 synced）
                update.state = "unreachable"
                update.last_error = f"目标状态不可直达（工作流限制），需人工在 Jira 处理。{error_text}"[:1000]
                db.commit()
                failed += 1
                errors.append({"requirement_id": requirement.id,
                               "error": "目标状态不可直达，已停止重试"})
                continue
            update.state = "failed"
            update.last_error = error_text
            db.commit()
            failed += 1
            errors.append({"requirement_id": requirement.id, "error": error_text})
        except (OSError, ValueError, yaml.YAMLError) as exc:
            update.state = "failed"
            update.last_error = str(exc)
            db.commit()
            failed += 1
            errors.append({"requirement_id": requirement.id, "error": str(exc)})
    return {"synced": synced, "skipped": skipped, "failed": failed, "errors": errors}


def _linked_requirements(db: Session, only_jira_linked: bool) -> list[tuple[Requirement, RequirementJiraLink | None]]:
    query = (
        select(Requirement, RequirementJiraLink)
        .outerjoin(RequirementJiraLink, RequirementJiraLink.requirement_id == Requirement.id)
        .order_by(Requirement.id)
    )
    if only_jira_linked:
        query = query.where(RequirementJiraLink.jira_key.isnot(None)).where(RequirementJiraLink.jira_key != "")
    return list(db.execute(query).all())


async def _infer_requirement_statuses_from_discussion_async(
    db: Session,
    *,
    settings: Settings | None = None,
    only_jira_linked: bool = True,
    apply: bool = False,
    force: bool = False,
    batch_size: int = 8,
    limit: int | None = None,
) -> dict[str, Any]:
    """Infer the current stage from each requirement's complete known discussion.

    This is the historical counterpart to live message classification.  It
    deliberately evaluates the whole requirement discussion instead of matching
    one keyword, then enqueues only the final stage for Jira.
    """
    settings = settings or get_settings()
    extractor = RequirementExtractor(settings)
    rows = _linked_requirements(db, only_jira_linked=only_jira_linked)
    if limit is not None:
        rows = rows[-max(0, limit) :]

    prepared: list[dict[str, Any]] = []
    no_discussion = 0
    for requirement, link in rows:
        message_ids = list(dict.fromkeys(
            _json_ids(requirement.source_message_ids)
            + _json_ids(requirement.internal_reply_ids)
        ))
        messages = list(
            db.scalars(
                select(WechatMessage)
                .where(WechatMessage.source_message_id.in_(message_ids))
                .order_by(WechatMessage.message_time, WechatMessage.id)
            ).all()
        ) if message_ids else []
        if not messages:
            no_discussion += 1
            continue
        prepared.append({
            "requirement": requirement,
            "link": link,
            "messages": messages,
            "item": {
                "id": requirement.id,
                "summary": requirement.problem_description,
                "current_status": link.jira_status if link else None,
                "category": requirement.category,
                "latest_message": _discussion_payload(messages[-1]),
                "discussion": [_discussion_payload(item) for item in messages[-40:]],
            },
        })

    results: list[dict[str, Any]] = []
    proposals: list[dict[str, Any]] = []
    for start in range(0, len(prepared), max(1, batch_size)):
        chunk = prepared[start : start + max(1, batch_size)]
        try:
            chunk_results = await extractor.classify_requirement_status_discussion_batch(
                [item["item"] for item in chunk]
            )
        except Exception as exc:
            for item in chunk:
                results.append({
                    "requirement_id": item["requirement"].id,
                    "jira_key": item["link"].jira_key if item["link"] else None,
                    "status_key": None,
                    "status_label": None,
                    "jira_status_name": None,
                    "confidence": 0.0,
                    "evidence": item["messages"][-1].content,
                    "reason": f"状态推断失败：{exc}",
                    "eligible": False,
                })
            continue
        by_id = {str(row.get("id")): row for row in chunk_results}
        for item in chunk:
            raw = by_id.get(str(item["requirement"].id), {})
            status_key = normalize_status_key(str(raw.get("status_key") or ""))
            definition = STATUSES_BY_KEY.get(status_key or "")
            try:
                confidence = max(0.0, min(1.0, float(raw.get("confidence", 0.0))))
            except (TypeError, ValueError):
                confidence = 0.0
            reason = str(raw.get("reason") or "")[:500]
            latest = item["messages"][-1]
            resolved_confirmations = []
            if definition and definition.key == "resolved":
                resolved_confirmations = [
                    message for message in item["messages"]
                    if staff_confirms_resolved(message.sender_role, message.content)
                ]
                if resolved_confirmations:
                    latest = resolved_confirmations[-1]
                    reason = (f"{reason}；硬性规则：内部人员已明确确认解决。" if reason
                              else "硬性规则：内部人员已明确确认解决。")[:500]
            eligible = bool(
                definition
                and confidence >= settings.ticket_status_confidence_threshold
                and item["link"] is not None
                and item["link"].jira_key
                and (definition.key != "resolved" or resolved_confirmations)
            )
            if definition and definition.key == "resolved" and not resolved_confirmations:
                reason = "硬性规则：缺少内部人员明确回复问题已解决，不能转为 Resolved。"
                confidence = 0.0
            payload = {
                "requirement_id": item["requirement"].id,
                "jira_key": item["link"].jira_key if item["link"] else None,
                "current_status": item["link"].jira_status if item["link"] else None,
                "status_key": definition.key if definition else None,
                "status_label": definition.label if definition else None,
                "jira_status_name": definition.jira_name if definition else None,
                "confidence": confidence,
                "evidence": latest.content,
                "reason": reason,
                "eligible": eligible,
            }
            results.append(payload)
            if not eligible:
                continue
            assert item["link"] is not None and definition is not None
            if item["link"].jira_status == definition.jira_name and not force:
                continue

            suffix = f":discussion:{definition.key}"
            source_message_id = f"{latest.source_message_id}{suffix}"
            existing = db.scalar(
                select(RequirementStatusUpdate).where(
                    RequirementStatusUpdate.requirement_id == item["requirement"].id,
                    RequirementStatusUpdate.source_message_id == source_message_id,
                )
            )
            if existing is not None and not force:
                continue
            proposal = {
                **payload,
                "source_message_id": source_message_id,
                "message_time": _display_time(latest.message_time),
                "existing_update": existing is not None,
            }
            proposals.append(proposal)
            if not apply:
                continue
            if existing is None:
                existing = RequirementStatusUpdate(
                    requirement_id=item["requirement"].id,
                    source_message_id=source_message_id,
                    message_time=latest.message_time,
                )
                db.add(existing)
            existing.jira_key = item["link"].jira_key or ""
            existing.status_key = definition.key
            existing.jira_status_name = definition.jira_name
            existing.status_label = definition.label
            existing.confidence = confidence
            existing.evidence = latest.content
            existing.reason = reason
            existing.state = "pending"
            existing.last_error = ""
            existing.message_time = latest.message_time

    if apply:
        db.commit()

    return {
        "scanned": len(rows),
        "with_discussion": len(prepared),
        "without_discussion": no_discussion,
        "classified": len(results),
        "proposals": proposals,
        "results": results,
        "applied": bool(apply),
    }


def infer_requirement_statuses_from_discussion(
    db: Session,
    *,
    settings: Settings | None = None,
    only_jira_linked: bool = True,
    apply: bool = False,
    force: bool = False,
    batch_size: int = 8,
    limit: int | None = None,
) -> dict[str, Any]:
    """Sync wrapper for FastAPI routes and maintenance scripts."""
    return asyncio.run(_infer_requirement_statuses_from_discussion_async(
        db,
        settings=settings,
        only_jira_linked=only_jira_linked,
        apply=apply,
        force=force,
        batch_size=batch_size,
        limit=limit,
    ))
