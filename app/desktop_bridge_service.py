from __future__ import annotations

import hashlib
import json
import mimetypes
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .models import (
    AttachmentRetrievalJob,
    DesktopBridgeClient,
    Group,
    WechatAttachment,
    WechatMessage,
    utcnow,
)
from .wechat_connector import WeChatConnector

# Reuse the connector attachment helpers on macOS, whose text-only WxKey adapter does not implement them.
_ATTACHMENT_UTILITY = WeChatConnector.__new__(WeChatConnector)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def authorize_bridge(token: str | None) -> None:
    configured = get_settings().desktop_bridge_token.strip()
    if not configured:
        raise RuntimeError("DESKTOP_BRIDGE_TOKEN 尚未配置")
    if not token or not secrets.compare_digest(configured, token):
        raise PermissionError("桌面桥接令牌无效")


def heartbeat(db: Session, payload: Any) -> dict[str, Any]:
    client = db.get(DesktopBridgeClient, payload.client_id)
    if client is None:
        client = DesktopBridgeClient(client_id=payload.client_id)
        db.add(client)
    client.version = payload.version
    client.status = payload.status
    client.last_error = payload.last_error
    client.last_seen_at = utcnow()
    db.commit()
    return {"status": "ok", "server_time": utcnow()}


def enqueue_attachment(db: Session, attachment_id: int) -> dict[str, Any]:
    row = db.execute(
        select(WechatAttachment, WechatMessage, Group)
        .join(WechatMessage, WechatMessage.id == WechatAttachment.message_id)
        .join(Group, Group.id == WechatMessage.group_id)
        .where(WechatAttachment.id == attachment_id)
    ).one_or_none()
    if row is None:
        raise ValueError("附件不存在")
    attachment, _message, group = row
    if not group.enabled:
        raise ValueError("附件所属微信群未启用")
    if attachment.processing_status in {"ready", "original_ready"} and attachment.local_path:
        return {"id": attachment.id, "status": attachment.processing_status, "queued": False}

    job = db.scalar(
        select(AttachmentRetrievalJob).where(
            AttachmentRetrievalJob.attachment_id == attachment.id
        )
    )
    if job is None:
        job = AttachmentRetrievalJob(attachment_id=attachment.id, group_id=group.id)
        db.add(job)
    elif job.status != "leased":
        job.status = "pending"
        job.error_message = ""
        job.lease_token = None
        job.lease_expires_at = None
    attachment.processing_status = "queued"
    db.commit()
    db.refresh(job)
    return {"id": attachment.id, "job_id": job.id, "status": job.status, "queued": True}


def lease_next_job(db: Session) -> dict[str, Any] | None:
    now = utcnow()
    jobs = list(
        db.scalars(
            select(AttachmentRetrievalJob)
            .where(AttachmentRetrievalJob.status.in_(("pending", "leased")))
            .order_by(AttachmentRetrievalJob.created_at, AttachmentRetrievalJob.id)
        ).all()
    )
    job = next(
        (
            item
            for item in jobs
            if item.status == "pending"
            or (_aware(item.lease_expires_at) is not None and _aware(item.lease_expires_at) <= now)
        ),
        None,
    )
    if job is None:
        return None

    row = db.execute(
        select(WechatAttachment, WechatMessage, Group)
        .join(WechatMessage, WechatMessage.id == WechatAttachment.message_id)
        .join(Group, Group.id == WechatMessage.group_id)
        .where(WechatAttachment.id == job.attachment_id)
    ).one_or_none()
    if row is None:
        job.status = "failed"
        job.error_message = "附件、消息或群记录不存在"
        db.commit()
        return None
    attachment, message, group = row
    if not group.enabled:
        job.status = "failed"
        job.error_message = "附件所属微信群已停用"
        attachment.processing_status = "pending"
        db.commit()
        return None

    job.status = "leased"
    job.attempt_count += 1
    job.lease_token = secrets.token_urlsafe(32)
    job.lease_expires_at = now + timedelta(seconds=get_settings().desktop_bridge_lease_seconds)
    job.error_message = ""
    attachment.processing_status = "processing"
    db.commit()
    return {
        "job_id": job.id,
        "attachment_id": attachment.id,
        "lease_token": job.lease_token,
        "lease_expires_at": job.lease_expires_at,
        "attempt_count": job.attempt_count,
        "group_id": group.id,
        "wechat_group_id": group.wechat_group_id,
        "group_name": group.group_name,
        "source_message_id": message.source_message_id,
        "local_message_id": _local_message_id(attachment.source_ref),
        "raw_local_type": message.raw_local_type,
        "message_time": message.message_time,
        "attachment_type": attachment.attachment_type,
        "file_name": attachment.file_name,
        "source_ref": attachment.source_ref,
    }


def _local_message_id(source_ref: str | None) -> int | None:
    if not source_ref or not source_ref.startswith("wechat4:"):
        return None
    try:
        return int(source_ref.rsplit(":", 1)[-1])
    except (TypeError, ValueError):
        return None


def _leased_job(db: Session, job_id: int, lease_token: str) -> AttachmentRetrievalJob:
    job = db.get(AttachmentRetrievalJob, job_id)
    if job is None:
        raise ValueError("桥接任务不存在")
    if job.status != "leased" or not job.lease_token or not secrets.compare_digest(job.lease_token, lease_token):
        raise PermissionError("桥接任务租约无效或已经过期")
    expires = _aware(job.lease_expires_at)
    if expires is None or expires < utcnow():
        raise PermissionError("桥接任务租约已经过期")
    return job


def complete_job(db: Session, connector: Any, job_id: int, lease_token: str, staged_name: str) -> dict[str, Any]:
    job = _leased_job(db, job_id, lease_token)
    if Path(staged_name).name != staged_name:
        raise ValueError("暂存文件名不能包含路径")
    inbox = Path(get_settings().desktop_bridge_inbox_dir).resolve()
    source = (inbox / staged_name).resolve()
    if inbox not in source.parents or not source.is_file():
        raise ValueError("桥接暂存文件不存在或路径非法")
    if source.stat().st_size <= 0 or source.stat().st_size > get_settings().desktop_bridge_max_file_bytes:
        raise ValueError("桥接文件大小不合法")

    attachment = db.get(WechatAttachment, job.attachment_id)
    group = db.get(Group, job.group_id)
    if attachment is None or group is None or not group.enabled:
        raise ValueError("附件不存在或所属微信群已停用")
    expected_name = attachment.file_name or source.name
    matches_name = getattr(
        connector,
        "_attachment_file_matches_name",
        WeChatConnector._attachment_file_matches_name,
    )
    if not matches_name(str(source), expected_name):
        _retry_or_fail(db, job, attachment, "文件签名与附件类型不匹配")
        raise ValueError("文件签名与附件类型不匹配")

    is_image = attachment.attachment_type == "image" or Path(expected_name).suffix.lower() in {
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"
    }
    width = height = None
    if is_image:
        image_size = getattr(connector, "_image_size", WeChatConnector._image_size)
        width, height = image_size(str(source))
        settings = get_settings()
        if (
            not width
            or not height
            or max(width, height) < settings.desktop_bridge_min_image_long_edge
            or width * height < settings.desktop_bridge_min_image_pixels
        ):
            _retry_or_fail(db, job, attachment, "图片尺寸过小，仍可能是缩略图")
            raise ValueError("图片尺寸过小，仍可能是缩略图")

    copy_cached = getattr(connector, "_copy_cached_attachment", _ATTACHMENT_UTILITY._copy_cached_attachment)
    local_path = copy_cached(attachment, source)
    digest = hashlib.sha256()
    with open(local_path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    attachment.local_path = local_path
    attachment.sha256 = digest.hexdigest()
    attachment.mime_type = mimetypes.guess_type(expected_name)[0] or "application/octet-stream"
    attachment.width, attachment.height = width, height
    if is_image:
        attachment.original_path = local_path
        attachment.is_original = True
        attachment.processing_status = "original_ready"
        if get_settings().ocr_enabled:
            extract_ocr = getattr(connector, "_extract_ocr_text", _ATTACHMENT_UTILITY._extract_ocr_text)
            attachment.ocr_text = extract_ocr(local_path)
    else:
        attachment.is_original = False
        attachment.processing_status = "ready"
        extract_document = getattr(
                connector, "_extract_document_text", WeChatConnector._extract_document_text
            )
        text = extract_document(local_path)
        if text:
            attachment.analysis_json = json.dumps({"document_text": text}, ensure_ascii=False)
    job.status = "verified"
    job.lease_token = None
    job.lease_expires_at = None
    job.error_message = ""
    db.commit()
    try:
        source.unlink()
    except OSError:
        pass
    return {
        "job_id": job.id,
        "attachment_id": attachment.id,
        "status": attachment.processing_status,
        "width": attachment.width,
        "height": attachment.height,
        "sha256": attachment.sha256,
    }


def fail_job(db: Session, job_id: int, lease_token: str, error_message: str) -> dict[str, Any]:
    job = _leased_job(db, job_id, lease_token)
    attachment = db.get(WechatAttachment, job.attachment_id)
    _retry_or_fail(db, job, attachment, error_message)
    return {"job_id": job.id, "status": job.status, "attempt_count": job.attempt_count}


def _retry_or_fail(
    db: Session,
    job: AttachmentRetrievalJob,
    attachment: WechatAttachment | None,
    error_message: str,
) -> None:
    # UI discovery is an environmental condition, not a bad attachment. Keep
    # the task retryable so opening the real desktop client later can recover
    # it without manually recreating every request.
    ui_unavailable = "未检测到可自动化的个人微信主窗口" in error_message
    job.status = (
        "failed"
        if not ui_unavailable and job.attempt_count >= get_settings().desktop_bridge_max_attempts
        else "pending"
    )
    job.error_message = error_message[:2000]
    job.lease_token = None
    job.lease_expires_at = None
    if attachment is not None:
        attachment.processing_status = "failed" if job.status == "failed" else "queued"
    db.commit()


def bridge_status(db: Session) -> dict[str, Any]:
    client = db.scalar(
        select(DesktopBridgeClient).order_by(DesktopBridgeClient.last_seen_at.desc())
    )
    now = utcnow()
    last_seen = _aware(client.last_seen_at) if client else None
    connected = bool(
        last_seen
        and (now - last_seen).total_seconds() <= get_settings().desktop_bridge_online_seconds
    )
    jobs = list(db.scalars(select(AttachmentRetrievalJob)).all())
    settings = get_settings()
    text_only = not settings.multimodal_enabled
    safe_mode = (
        settings.attachment_autosync_enabled
        and settings.attachment_notifications_enabled
    )
    return {
        "text_only_mode": text_only,
        "attachment_safe_mode": safe_mode,
        "desktop_bridge_connected": connected,
        "desktop_bridge_ready": connected and client.status != "error" and not (client.last_error or "").strip(),
        "desktop_bridge_client_id": client.client_id if client else None,
        "desktop_bridge_status": client.status if client else "offline",
        "desktop_bridge_last_seen_at": client.last_seen_at if client else None,
        "desktop_bridge_last_error": client.last_error if client else "",
        # Legacy jobs remain auditable in SQLite, but are inactive in the
        # current text-only mode and must not look like work still pending.
        "desktop_bridge_pending_jobs": 0 if text_only else sum(item.status in {"pending", "leased"} for item in jobs),
        "desktop_bridge_failed_jobs": 0 if text_only else sum(item.status == "failed" for item in jobs),
    }
