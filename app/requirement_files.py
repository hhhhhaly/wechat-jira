"""需求级附件接口：显式上传 + 与原生聊天图片的确定性/评分匹配。"""
from __future__ import annotations

import hashlib
import io
import mimetypes
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .models import (
    Group,
    MessageContext,
    Requirement,
    RequirementAttachmentLink,
    WechatAttachment,
    WechatMessage,
)


def _safe_name(name: str | None) -> str:
    value = Path(name or "").name.strip().replace("/", "_").replace("\\", "_")
    return value or "attachment.bin"


def _project_path(value: str | Path) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else Path(__file__).resolve().parent.parent / path


def _image_dimensions(data: bytes) -> tuple[int | None, int | None]:
    try:
        with Image.open(io.BytesIO(data)) as image:
            return image.width, image.height
    except Exception:
        return None, None


def _aspect_ratio(width: int | None, height: int | None) -> float | None:
    if not width or not height or height <= 0:
        return None
    return width / height


def _metadata_file_size(attachment: WechatAttachment) -> int | None:
    if attachment.file_size:
        return attachment.file_size
    try:
        import json

        metadata = json.loads(attachment.analysis_json or "{}")
        size = metadata.get("xml_file_size")
        return int(size) if size else None
    except Exception:
        return None


def _match_score(
    *,
    attachment: WechatAttachment,
    message: WechatMessage,
    requirement: Requirement,
    filename: str,
    digest_md5: str,
    digest_sha256: str,
    file_size: int,
    width: int | None,
    height: int | None,
) -> tuple[float, list[str]]:
    """Compare an explicit upload with native WeChat image metadata.

    Exact source MD5 / SHA256 dominates. Time + size is strong; dimensions are
    a supporting signal because WeChat XML often exposes thumbnail dimensions.
    """
    reasons: list[str] = []
    source_name = (attachment.file_name or "").strip().lower()
    upload_name = filename.strip().lower()
    filename_match = bool(source_name and upload_name and source_name == upload_name)

    if attachment.source_md5 and attachment.source_md5 == digest_md5:
        return 1.0, ["微信/企微附件源 MD5 精确匹配"]
    if attachment.sha256 and attachment.sha256 == digest_sha256:
        return 1.0, ["已捕获附件 SHA256 精确匹配"]

    delta_seconds = abs((message.message_time - requirement.requirement_date).total_seconds())
    source_size = _metadata_file_size(attachment)
    score = 0.0
    if filename_match:
        score = 0.72
        reasons.append("文件名精确匹配")
    if delta_seconds <= 120:
        score = max(score, 0.58)
        reasons.append("与需求触发时间相差 2 分钟内")
    elif delta_seconds <= 600:
        score = max(score, 0.48)
        reasons.append("与需求触发时间相差 10 分钟内")
    elif delta_seconds <= 1800:
        score = max(score, 0.38)
        reasons.append("与需求触发时间相差 30 分钟内")
    elif delta_seconds <= 3600:
        score = max(score, 0.30)
        reasons.append("与需求触发时间相差 1 小时内")
    else:
        reasons.append("时间距离较远")

    if filename_match:
        if delta_seconds <= 1800:
            score = max(score, 0.94)
        elif delta_seconds <= 3600:
            score = max(score, 0.86)
        else:
            score = max(score, 0.72)

    if source_size and source_size == file_size:
        score = max(score, 0.88)
        reasons.append("文件大小精确匹配")
    elif source_size and abs(source_size - file_size) <= max(1024, source_size * 0.02):
        score = max(score, score + 0.04)
        reasons.append("文件大小接近")

    upload_ratio = _aspect_ratio(width, height)
    source_ratio = _aspect_ratio(attachment.width, attachment.height)
    if upload_ratio and source_ratio and abs(upload_ratio - source_ratio) <= 0.03:
        score = max(score, score + 0.06)
        reasons.append("图片宽高比例一致")

    if message.sender_name == requirement.user_name:
        score = max(score, score + 0.06)
        reasons.append("发送人与需求提出人一致")
    return min(1.0, max(0.0, score)), reasons


def _ensure_link(
    db: Session,
    requirement: Requirement,
    attachment: WechatAttachment,
    *,
    state: str,
    confidence: float,
    reason: str,
    source: str,
) -> RequirementAttachmentLink:
    link = db.scalar(select(RequirementAttachmentLink).where(
        RequirementAttachmentLink.requirement_id == requirement.id,
        RequirementAttachmentLink.attachment_id == attachment.id,
    ))
    if link is None:
        link = RequirementAttachmentLink(
            requirement_id=requirement.id,
            attachment_id=attachment.id,
            state=state,
            confidence=confidence,
            reason=reason[:1000],
            decision_source=source,
        )
        db.add(link)
        db.flush()
        return link
    if link.decision_source == "manual" and link.state in {"confirmed", "rejected"}:
        return link
    link.state = state
    link.confidence = confidence
    link.reason = reason[:1000]
    link.decision_source = source
    db.flush()
    return link


def store_requirement_file(
    db: Session,
    *,
    requirement: Requirement,
    original_name: str | None,
    data: bytes,
) -> dict[str, Any]:
    """Store a requirement-scoped upload and attempt native message matching."""
    if not data:
        raise ValueError("空文件")
    filename = _safe_name(original_name)
    digest_sha256 = hashlib.sha256(data).hexdigest()
    digest_md5 = hashlib.md5(data).hexdigest()
    width, height = _image_dimensions(data)
    mime = mimetypes.guess_type(filename)[0]
    if (width, height) == (None, None):
        guessed = mimetypes.guess_type(filename)[0] or ""
        if guessed.startswith("image/") or filename.lower().endswith(
            (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".heic")
        ):
            raise ValueError("图片文件无法解析或格式不受支持")

    context = db.get(MessageContext, requirement.context_id)
    if context is None:
        raise ValueError("需求上下文不存在")
    group = db.get(Group, context.group_id)
    if group is None:
        raise ValueError("需求群组不存在")

    candidates = list(db.execute(
        select(WechatAttachment, WechatMessage)
        .join(WechatMessage, WechatMessage.id == WechatAttachment.message_id)
        .where(
            WechatMessage.group_id == group.id,
        )
    ).all())
    scored: list[tuple[float, list[str], WechatAttachment, WechatMessage]] = []
    for attachment, message in candidates:
        score, reasons = _match_score(
            attachment=attachment,
            message=message,
            requirement=requirement,
            filename=filename,
            digest_md5=digest_md5,
            digest_sha256=digest_sha256,
            file_size=len(data),
            width=width,
            height=height,
        )
        scored.append((score, reasons, attachment, message))
    scored.sort(key=lambda item: item[0], reverse=True)
    best_score, best_reasons, best_attachment, best_message = scored[0] if scored else (0.0, [], None, None)

    if best_attachment is not None and best_score >= 0.90:
        if not best_attachment.local_path:
            dest_dir = _project_path(get_settings().attachment_storage_dir) / f"group_{group.id}"
            dest_dir.mkdir(parents=True, exist_ok=True)
            ext = Path(filename).suffix.lower() or ".bin"
            dest = dest_dir / f"{digest_sha256[:12]}_{filename}"
            dest.write_bytes(data)
            best_attachment.local_path = str(dest)
            best_attachment.sha256 = digest_sha256
            best_attachment.file_size = len(data)
            best_attachment.mime_type = mime or best_attachment.mime_type
            best_attachment.width = width or best_attachment.width
            best_attachment.height = height or best_attachment.height
            best_attachment.processing_status = "ready"
            best_attachment.is_original = True
        link = _ensure_link(
            db, requirement, best_attachment,
            state="confirmed", confidence=max(0.90, best_score),
            reason="需求文件接口上传匹配：" + "；".join(best_reasons),
            source="requirement_upload",
        )
        db.commit()
        return {
            "ok": True,
            "match_status": "confirmed",
            "confidence": link.confidence,
            "attachment_id": best_attachment.id,
            "matched_message_id": best_message.id,
            "matched_source_message_id": best_message.source_message_id,
            "reason": link.reason,
        }

    # 没有高置信原生消息时，显式上传仍是需求附件；若存在中置信候选，
    # 同时保留一条候选关系，方便人工核对其微信来源。
    suffix = Path(filename).suffix.lower()
    dest_dir = _project_path(get_settings().attachment_storage_dir) / f"requirement_{requirement.id}"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{digest_sha256[:12]}_{filename}"
    if not dest.exists():
        dest.write_bytes(data)

    attachment = db.scalar(select(WechatAttachment).where(
        WechatAttachment.sha256 == digest_sha256,
        WechatAttachment.local_path == str(dest),
    ))
    if attachment is None:
        source_message_id = f"manual-attachment:{requirement.id}:{uuid.uuid4().hex}"
        message = WechatMessage(
            source_message_id=source_message_id,
            group_id=group.id,
            sender_id="manual-uploader",
            sender_name="需求文件接口",
            sender_role="operator",
            content=f"[需求附件] {filename}",
            message_type="file" if not (width and height) else "image",
            message_time=datetime.utcnow(),
            content_hash=hashlib.sha256(source_message_id.encode()).hexdigest(),
            requirement_evaluation=False,
            evaluation_reason="需求级文件接口上传：只作为证据，不进入需求识别",
        )
        db.add(message)
        db.flush()
        attachment = WechatAttachment(
            message_id=message.id,
            attachment_type="image" if (width and height) else "file",
            local_path=str(dest),
            file_name=filename,
            mime_type=mime or mimetypes.guess_type(filename)[0] or "application/octet-stream",
            sha256=digest_sha256,
            file_size=len(data),
            width=width,
            height=height,
            processing_status="ready",
            is_original=True,
            analysis_json="",
        )
        db.add(attachment)
        db.flush()

    link = _ensure_link(
        db, requirement, attachment,
        state="confirmed", confidence=1.0,
        reason="需求文件接口显式上传",
        source="manual",
    )

    suggested: dict[str, Any] | None = None
    if best_attachment is not None and 0.70 <= best_score < 0.90:
        candidate_link = _ensure_link(
            db, requirement, best_attachment,
            state="candidate", confidence=best_score,
            reason="需求文件接口上传的相似来源：" + "；".join(best_reasons),
            source="requirement_upload",
        )
        suggested = {
            "attachment_id": best_attachment.id,
            "message_id": best_message.id,
            "confidence": candidate_link.confidence,
            "reason": candidate_link.reason,
        }

    db.commit()
    return {
        "ok": True,
        "match_status": "manual_saved",
        "confidence": 1.0,
        "attachment_id": attachment.id,
        "file_name": filename,
        "size": len(data),
        "link_state": link.state,
        "suggested_native_match": suggested,
    }
