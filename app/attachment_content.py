"""附件内容层：图片 OCR / 文档文本提取 / 按需求单归档。"""
from __future__ import annotations

import shutil
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .models import RequirementAttachmentLink, WechatAttachment

_ocr_utility: Any = None  # type: ignore[name-defined]


def _get_ocr_utility():
    """复用连接器的 OCR 实例（RapidOCR 优先，失败自动降级）。"""
    global _ocr_utility
    if _ocr_utility is None:
        from .wechat_connector import WeChatConnector
        _ocr_utility = WeChatConnector.__new__(WeChatConnector)
    return _ocr_utility


def extract_image_ocr(image_path: str) -> str:
    try:
        return _get_ocr_utility()._extract_ocr_text(image_path)[:4000]
    except Exception:
        return ""


def extract_document_text(file_path: str) -> str:
    try:
        return _get_ocr_utility()._extract_document_text(file_path)[:4000]
    except Exception:
        return ""


def extract_attachment_content(attachment: WechatAttachment) -> str:
    """按附件类型提取内容：图片走 OCR，文档走文本提取。"""
    path = attachment.local_path
    if not path or not Path(path).is_file():
        return ""
    mime = (attachment.mime_type or "").lower()
    suffix = Path(path).suffix.lower()
    if mime.startswith("image/") or suffix in {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".wxgf"}:
        return extract_image_ocr(path)
    if suffix in {".xlsx", ".docx", ".txt", ".csv", ".log", ".json", ".xml"}:
        return extract_document_text(path)
    return ""


def archive_requirement_files(db: Session, requirement) -> dict[str, int]:
    """把需求关联的附件按需求单归档：storage/requirements/需求单_N/。"""
    links = db.scalars(
        select(RequirementAttachmentLink).where(
            RequirementAttachmentLink.requirement_id == requirement.id)
    ).all()
    if not links:
        return {"archived": 0, "ocr_done": 0}
    ticket = requirement.ticket_number or requirement.id
    settings = get_settings()
    storage = Path(settings.attachment_storage_dir)
    if not storage.is_absolute():
        storage = Path(__file__).resolve().parent.parent / storage
    base = storage / f"需求单_{ticket}"
    base.mkdir(parents=True, exist_ok=True)
    archived = ocr_done = 0
    for link in links:
        attachment = db.get(WechatAttachment, link.attachment_id)
        if attachment is None or not attachment.local_path:
            continue
        src = Path(attachment.local_path)
        if not src.is_file():
            continue
        # 内容提取（幂等）：图片 OCR / 文档文本，统一存 ocr_text
        if not attachment.ocr_text:
            attachment.ocr_text = extract_attachment_content(attachment)
            ocr_done += 1
        # 归档副本（幂等）
        dest = base / src.name
        if not dest.exists():
            shutil.copy2(src, dest)
            archived += 1
    db.commit()
    return {"archived": archived, "ocr_done": ocr_done}


def archive_all_requirement_files(db: Session) -> dict[str, int]:
    """为全部需求归档附件文件 + 补跑图片 OCR。"""
    from app.models import Requirement
    totals = {"archived": 0, "ocr_done": 0, "requirements": 0}
    for requirement in db.scalars(select(Requirement).order_by(Requirement.id)).all():
        result = archive_requirement_files(db, requirement)
        totals["archived"] += result["archived"]
        totals["ocr_done"] += result["ocr_done"]
        totals["requirements"] += 1
    return totals
