"""微信附件同步：从 wxkey 解密库确定性解析监控群文件卡片。

目录 mtime 兜底扫描已暂停；本地明文文件只允许作为文件消息的精确文件名
缓存使用，避免把其他会话附件错配到当前群。
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any
import mimetypes

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .models import Group, GroupMember, MessageContext, Requirement, RequirementAttachmentLink, WechatAttachment, WechatMessage


def _extra_scan_roots() -> list[Path]:
    """解析 extra_attachment_scan_dirs（逗号分隔，支持 ~）为存在的目录列表。"""
    out: list[Path] = []
    raw = get_settings().extra_attachment_scan_dirs or ""
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        path = Path(part).expanduser()
        if path.is_dir() and path not in out:
            out.append(path)
    return out


def _iter_flat_dir_files(root: Path):
    """扁平目录全量枚举（Downloads 等）：跳过隐藏文件、.app 包和子目录深潜。"""
    import os

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if not d.startswith(".") and not d.endswith(".app")
        ]
        for name in filenames:
            if name == "aliases.json" or name.startswith(".") or name.startswith("~$"):
                continue
            candidate = Path(dirpath) / name
            try:
                if candidate.is_file() and candidate.stat().st_size > 0:
                    yield candidate
            except OSError:
                continue


def _default_wechat_file_root() -> Path | None:
    base = Path.home() / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"
    if not base.is_dir():
        return None
    accounts = [p for p in base.iterdir() if p.is_dir() and p.name.startswith("wxid_")]
    return max(accounts, key=lambda p: p.stat().st_mtime) if accounts else None


def _iter_attachment_files(root: Path):
    for sub in ("msg/file", "msg/image", "msg/attach"):
        folder = root / sub
        if folder.is_dir():
            for path in folder.rglob("*"):
                if (path.is_file() and path.stat().st_size > 0
                        and not path.name.startswith(".")):
                    yield path


def sync_wechat_attachment_files(db: Session, include_group_files: bool = True) -> dict[str, Any]:
    """同步监控群文件消息；不使用目录时间窗兜底，避免跨会话错配。"""
    result: dict[str, Any] = {"ok": True, "imported": 0, "unmatched": 0}
    if not include_group_files:
        return result
    try:
        group_result = sync_group_file_messages(db)
        result["imported"] = group_result.get("imported", 0)
        result["group_file_messages"] = group_result.get("file_messages", 0)
        result["group_files_imported"] = group_result.get("imported", 0)
        result["matched_local"] = group_result.get("matched_local", 0)
        result["pending_remote"] = group_result.get("pending_remote", 0)
        result["skipped"] = group_result.get("skipped", 0)
    except Exception as exc:
        result["ok"] = False
        result["group_files_error"] = str(exc)[:200]
    return result

def _decode_file_card(value: bytes | bytearray | memoryview | str) -> tuple[str, str, str, dict] | None:
    """Decode a WeChat/WeCom appmsg into filename and audit metadata."""
    from xml.etree import ElementTree as ET

    from .mac_wxkey_connector import _decompress_content

    content = _decompress_content(bytes(value) if not isinstance(value, str) else value)
    xml_start = content.find("<?xml")
    if xml_start < 0:
        xml_start = content.find("<msg")
    if xml_start < 0:
        return None
    content_xml = content[xml_start:]
    try:
        root = ET.fromstring(content_xml)
    except ET.ParseError:
        return None
    card_type = (root.findtext(".//appmsg/type") or "").strip()
    if card_type not in {"6", "33"}:
        return None
    title = (root.findtext(".//title") or "").strip()
    filename = (root.findtext(".//des") or "").strip()
    if not filename and card_type == "6":
        filename = title
    # WeCom type-33 cards use a generic card title; `des` is the actual filename.
    if "分享的文件" in title and not filename:
        return None
    filename = Path(filename).name if filename else ""
    if not filename or not Path(filename).suffix:
        return None

    def _int(path: str) -> int | None:
        value = (root.findtext(path) or "").strip()
        return int(value) if value.isdigit() else None

    def _text(path: str) -> str | None:
        value = (root.findtext(path) or "").strip().lower()
        return value or None

    metadata: dict = {
        "card_type": card_type,
        "title": title,
        "file_size": _int(".//appmsg/appattach/totallen"),
        "source_md5": _text(".//md5"),
        "thumbnail_width": _int(".//appmsg/appattach/cdnthumbwidth")
                          or _int(".//appmsg/appattach/tpthumbwidth"),
        "thumbnail_height": _int(".//appmsg/appattach/cdnthumbheight")
                            or _int(".//appmsg/appattach/tpthumbheight"),
        "thumbnail_length": _int(".//appmsg/appattach/cdnthumblength")
                            or _int(".//appmsg/appattach/tpthumblength"),
        "thumbnail_md5": _text(".//appmsg/appattach/cdnthumbmd5")
                          or _text(".//appmsg/appattach/tpthumbmd5"),
        "aeskey": _text(".//appmsg/appattach/aeskey")
                  or _text(".//appmsg/appattach/cdnthumbaeskey")
                  or _text(".//appmsg/appattach/tpthumbaeskey"),
        "cdn_url": _text(".//appmsg/appattach/cdnthumburl"),
        # File-card originals are usually CDN IDs, while WeCom shares expose an
        # authenticated HTTPS preview URL. Persist all retrieval candidates so
        # sync can recover a preview immediately and audit expiry later.
        "cdn_attach_url": _text(".//appmsg/appattach/cdnattachurl"),
        "cdn_big_file_url": _text(".//appmsg/appattach/cdnbigfileurl"),
        "attach_id": _text(".//appmsg/appattach/attachid"),
        "file_ext": (root.findtext(".//appmsg/appattach/fileext") or "").strip().lower() or None,
        "download_url": _text(".//appmsg/url"),
        "thumbnail_url": None,
    }
    tpthumb_url = (root.findtext(".//appmsg/appattach/tpthumburl") or "").strip()
    cdn_thumb = _text(".//appmsg/appattach/cdnthumburl")
    # Prefer an HTTPS WeCom URL when present; the generic CDN field may be an
    # opaque CDN ID that needs a different transport.
    metadata["thumbnail_url"] = tpthumb_url if tpthumb_url.startswith("http") else cdn_thumb
    return content_xml, card_type, filename, metadata


def _safe_attachment_filename(filename: str) -> str:
    return Path(filename).name.replace("/", "_").replace("\\", "_")


def _attachment_type(filename: str) -> str:
    suffix = Path(filename).suffix.lower().lstrip(".")
    return "image" if suffix in {"jpg", "jpeg", "png", "gif", "webp", "bmp"} else "file"


def _project_path(value: str | Path) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else Path(__file__).resolve().parent.parent / path


def _load_manual_aliases(manual_root: Path) -> dict[str, str | int]:
    """Load human-confirmed mappings from WeChat export names to attachment IDs.

    Values may also be original filenames for convenience, but numeric
    attachment IDs are preferred because they are unambiguous.
    """
    import json

    path = manual_root / "aliases.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"aliases.json 无法解析: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("aliases.json 顶层必须是对象：{保存文件名: 附件ID或原始附件名}")

    aliases: dict[str, str | int] = {}
    for saved, target in data.items():
        saved_name = Path(str(saved)).name
        if not saved_name:
            continue
        text = str(target).strip()
        if text.isdigit():
            aliases[saved_name] = int(text)
        else:
            original_name = Path(text).name
            if original_name:
                aliases[saved_name] = original_name
    # 2026-11 改进：同一张图重复另存（内容指纹相同）自动继承同一绑定，
    # 用户无需区分"哪一份才是有效保存"，重复文件同步时自动归入同图。
    import hashlib as _hl
    by_digest: dict[str, str | int] = {}
    for name, target_value in aliases.items():
        p = manual_root / name
        if p.is_file():
            by_digest[_hl.sha256(p.read_bytes()).hexdigest()] = target_value
    for p in sorted(manual_root.iterdir()):
        if not p.is_file() or p.name == "aliases.json" or p.name in aliases:
            continue
        digest = _hl.sha256(p.read_bytes()).hexdigest()
        if digest in by_digest:
            aliases[p.name] = by_digest[digest]
    return aliases


def _local_attachment_index(
    *roots: Path | None,
    aliases: dict[str, str] | None = None,
    flat_roots: list[Path] | None = None,
) -> dict[str, list[Path]]:
    result: dict[str, list[Path]] = {}
    seen: set[Path] = set()
    aliases = aliases or {}
    for root in roots:
        if root is None:
            continue
        # WeChat roots contain msg/file and msg/image subtrees. The controlled
        # manual-import root may contain files directly after "Save As".
        candidates = list(_iter_attachment_files(root))
        if root.name in {"manual_attachments", "manual-attachments"}:
            candidates.extend(
                path for path in root.rglob("*")
                if path.is_file() and path.name != "aliases.json"
            )
        for path in candidates:
            if path.name.startswith(".") or path.name == "aliases.json":
                continue
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            result.setdefault(path.name, []).append(path)
    for flat_root in flat_roots or []:
        for path in _iter_flat_dir_files(flat_root):
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            result.setdefault(path.name, []).append(path)

    # WeChat often renames saved screenshots. A human-confirmed alias imports
    # the saved file under the original evidence filename.
    for saved_name, original_name in aliases.items():
        if saved_name == original_name:
            continue  # 同名映射（如 Excel 原名另存）无需改名导入，且避免自追加死循环
        for path in result.get(saved_name, []):
            result.setdefault(original_name, []).append(path)
    for paths in result.values():
        paths.sort(key=lambda item: item.stat().st_mtime, reverse=True)
    return result


def _copy_attachment(file_path: Path, group: Group, digest: str, filename: str) -> Path:
    settings = get_settings()
    dest_dir = _project_path(settings.attachment_storage_dir) / f"group_{group.id}"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{digest[:12]}_{_safe_attachment_filename(filename)}"
    if not dest.exists():
        shutil.copy2(file_path, dest)
    return dest



def _contact_display_names(decrypted_root: Path) -> dict[str, str]:
    """Read optional display names for openim members from the wxkey contact DB."""
    import sqlite3 as _sq

    db_path = decrypted_root / "contact" / "contact.db"
    if not db_path.is_file():
        return {}
    try:
        conn = _sq.connect(f"file:{db_path}?mode=ro", uri=True)
        rows = conn.execute(
            "select username, ifnull(nullif(remark, ''), nullif(nick_name, '')) "
            "from contact where delete_flag = 0"
        ).fetchall()
        conn.close()
        return {str(username): str(display) for username, display in rows if display}
    except _sq.Error:
        return {}

def _download_card_preview(
    url: str,
    aeskey: str,
    expected_md5: str | None,
    expected_size: int | None,
) -> tuple[bytes, str] | None:
    """下载企微授权缩略图并按 AES-ECB 解密。"""
    import urllib.request

    from .wxkey_media import sniff_ext

    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            encrypted = response.read(10 * 1024 * 1024)
    except OSError:
        return None

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    aligned = encrypted[: len(encrypted) // 16 * 16]
    decryptor = Cipher(algorithms.AES(bytes.fromhex(aeskey)), modes.ECB()).decryptor()
    plain = decryptor.update(aligned) + decryptor.finalize()
    if expected_size and expected_size <= len(plain):
        plain = plain[:expected_size]
    ext = sniff_ext(plain)
    if ext == ".bin" or (expected_md5 and hashlib.md5(plain).hexdigest() != expected_md5):
        return None
    return plain, ext


def _capture_card_preview(
    attachment: WechatAttachment,
    group: Group,
    create_time: int,
    card_metadata: dict,
    local_root: Path | None,
) -> bool:
    """读取本群 v2 缩略图缓存，作为企微图卡的低清预览。"""
    from .wxkey_media import (
        _attachment_storage_dir,
        _decrypt_dat_v2,
        _group_media_dirs,
        _image_dimensions,
        _image_key_config,
        sniff_ext,
    )

    account_keys = _image_key_config()
    if local_root is None or account_keys is None:
        return False

    group_hash = hashlib.md5(group.wechat_group_id.encode()).hexdigest()
    candidates = []
    for directory in _group_media_dirs([local_root], group_hash, create_time):
        for path in directory.glob("*.dat") if directory.is_dir() else []:
            if abs(path.stat().st_mtime - create_time) <= 600:
                candidates.append(path)
    candidates.sort(key=lambda path: (
        abs(path.stat().st_mtime - create_time),
        0 if path.name.endswith("_t.dat") else 1,
    ))

    for path in candidates[:30]:
        plain = _decrypt_dat_v2(
            path.read_bytes(), path, account_keys[0], account_keys[1]
        )
        expected_size = card_metadata.get("thumbnail_length")
        if expected_size and expected_size <= len(plain):
            plain = plain[:expected_size]
        ext = sniff_ext(plain)
        expected_md5 = card_metadata.get("thumbnail_md5")
        if ext == ".bin" or (expected_md5 and hashlib.md5(plain).hexdigest() != expected_md5):
            continue

        digest = hashlib.sha256(plain).hexdigest()
        dest_dir = _attachment_storage_dir(group.id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{digest[:12]}_card_preview{ext}"
        if not dest.exists():
            dest.write_bytes(plain)
        width, height = _image_dimensions(plain)
        attachment.local_path = str(dest)
        attachment.thumbnail_path = str(dest)
        attachment.sha256 = digest
        attachment.file_size = len(plain)
        attachment.width = width or card_metadata.get("thumbnail_width")
        attachment.height = height or card_metadata.get("thumbnail_height")
        attachment.mime_type = mimetypes.guess_type(f"name{ext}")[0]
        attachment.processing_status = "thumbnail_ready"
        attachment.is_original = False
        attachment.analysis_json = json.dumps({
            **card_metadata,
            "preview_source": str(path),
            "preview_kind": "local_v2_thumbnail",
        }, ensure_ascii=False)
        return True
    return False


def sync_group_file_messages(db: Session) -> dict[str, Any]:
    """从 wxkey 解密库解析监控群客户文件卡片，并建立可取回的附件记录。

    只使用“监控群会话表 + 显式客户成员 + appmsg 文件名”三个确定性条件。
    type 33 是企微互通文件分享：个人微信目录通常没有原文件，因此先落
    pending 附件，再由已登录微信窗口的桌面桥接按文件名取回。
    """
    import hashlib as _hl
    import json as _json
    import sqlite3 as _sq
    from datetime import datetime as _dt, timedelta as _td, timezone as _timezone

    settings = get_settings()
    decrypted_root = _project_path(settings.wxkey_decrypted_dir)
    message_dbs = sorted((decrypted_root / "message").glob("message_*.db"))
    local_root = None if not get_settings().wechat_local_cache_scan else _default_wechat_file_root()
    manual_root = _project_path(settings.manual_attachment_dir)
    manual_root.mkdir(parents=True, exist_ok=True)
    manual_alias_specs = _load_manual_aliases(manual_root)
    manual_aliases: dict[str, str] = {}
    for saved_name, target in manual_alias_specs.items():
        if isinstance(target, int):
            attachment = db.get(WechatAttachment, target)
            if attachment is not None and attachment.file_name:
                manual_aliases[saved_name] = attachment.file_name
        else:
            manual_aliases[saved_name] = target
    local_files = _local_attachment_index(
        local_root, manual_root, flat_roots=_extra_scan_roots(), aliases=manual_aliases
    )
    contact_names = _contact_display_names(decrypted_root)

    groups = db.scalars(select(Group).where(Group.enabled.is_(True))).all()
    imported = matched_local = pending_remote = file_messages = skipped = 0
    created_attachments = False
    upgraded_attachments = False
    preview_captured = 0
    direct_preview_attempts = 0
    new_attachments: list[dict[str, Any]] = []

    for group in groups:
        table = "Msg_" + _hl.md5(group.wechat_group_id.encode()).hexdigest()
        members = {
            member.wechat_member_id: member
            for member in db.scalars(
                select(GroupMember).where(GroupMember.group_id == group.id)
            ).all()
        }

        for msg_db in message_dbs:
            conn: _sq.Connection | None = None
            try:
                conn = _sq.connect(f"file:{msg_db}?mode=ro", uri=True)
                conn.row_factory = _sq.Row
                exists = conn.execute(
                    "select 1 from sqlite_master where type='table' and name=?",
                    (table,),
                ).fetchone()
                if exists is None:
                    continue
                rows = conn.execute(
                    f"""select local_id, local_type, real_sender_id, create_time,
                               message_content, sort_seq
                        from {table}
                        where (local_type & 255) = 49
                        order by sort_seq"""
                ).fetchall()
                name2id = {
                    int(row[0]): str(row[1])
                    for row in conn.execute("select rowid, user_name from Name2Id")
                }
            except _sq.Error:
                skipped += 1
                continue
            finally:
                if conn is not None:
                    conn.close()

            for raw in rows:
                decoded = _decode_file_card(raw["message_content"])
                if decoded is None:
                    skipped += 1
                    continue
                content_xml, _card_type, filename, card_metadata = decoded

                sender_id = name2id.get(_as_int(raw["real_sender_id"]), str(raw["real_sender_id"]))
                member = members.get(sender_id)
                if member is None:
                    # wxkey only materializes members that have sent text before.
                    # A previously unseen non-self member in a monitored customer
                    # group is therefore an external customer, while known staff
                    # remain explicitly marked internal in group_members.
                    self_id = local_root.name if local_root is not None else ""
                    if not sender_id or sender_id == self_id:
                        skipped += 1
                        continue
                    display_name = contact_names.get(sender_id) or sender_id
                    member = GroupMember(
                        group_id=group.id,
                        wechat_member_id=sender_id,
                        display_name=display_name,
                        display_name_source="wxkey_sender",
                        role="customer",
                        enabled=True,
                    )
                    db.add(member)
                    db.flush()
                    members[sender_id] = member
                elif (
                    member.display_name_source == "wxkey_sender"
                    and contact_names.get(sender_id)
                    and member.display_name != contact_names[sender_id]
                ):
                    member.display_name = contact_names[sender_id]
                if member.role != "customer":
                    skipped += 1
                    continue

                sort_seq = _as_int(raw["sort_seq"]) or _as_int(raw["local_id"])
                local_id = _as_int(raw["local_id"])
                source_id = f"wechat4:{group.wechat_group_id}:{sort_seq or local_id}"
                attachment_ref = f"wechat4:{group.wechat_group_id}:{local_id or sort_seq}"
                occurred = _dt.fromtimestamp(
                    _as_int(raw["create_time"]) or 0, _timezone.utc
                ).replace(tzinfo=None)

                file_msg = db.scalar(
                    select(WechatMessage).where(
                        WechatMessage.source_message_id == source_id,
                        WechatMessage.group_id == group.id,
                    )
                )
                if file_msg is None:
                    file_msg = WechatMessage(
                        source_message_id=source_id,
                        group_id=group.id,
                        sender_id=sender_id,
                        sender_name=member.display_name or sender_id,
                        sender_role="customer",
                        content=f"[文件] {filename}",
                        message_type="file",
                        message_time=occurred,
                        content_hash=_hl.sha256(source_id.encode("utf-8")).hexdigest(),
                        raw_local_type=_as_int(raw["local_type"]),
                        sort_seq=sort_seq,
                        raw_content=content_xml[:2000],
                        requirement_evaluation=True,
                        evaluation_reason="微信/企微文件消息：客户发送的文件，自动入库",
                    )
                    db.add(file_msg)
                    db.flush()
                elif file_msg.sender_name != (member.display_name or sender_id):
                    # Keep historical file cards aligned when a room/contact alias
                    # becomes available after the first deterministic import.
                    file_msg.sender_name = member.display_name or sender_id

                attachment = db.scalar(
                    select(WechatAttachment).where(
                        WechatAttachment.message_id == file_msg.id,
                        WechatAttachment.source_ref == attachment_ref,
                    )
                )
                created = attachment is None
                if not created:
                    # 企业微信卡片的 totallen/缩略尺寸/摘要可能晚到；重复同步时补齐。
                    attachment.file_size = card_metadata.get("file_size") or attachment.file_size
                    attachment.source_md5 = card_metadata.get("source_md5") or attachment.source_md5
                    attachment.width = card_metadata.get("thumbnail_width") or attachment.width
                    attachment.height = card_metadata.get("thumbnail_height") or attachment.height
                    try:
                        previous_meta = _json.loads(attachment.analysis_json or "{}")
                    except (TypeError, _json.JSONDecodeError):
                        previous_meta = {}
                    attachment.analysis_json = _json.dumps({
                        **previous_meta,
                        "retrieval": "wechat_window",
                        "source": "wechat_wecom_file_card",
                        **card_metadata,
                    }, ensure_ascii=False)
                if attachment is None:
                    attachment = WechatAttachment(
                        message_id=file_msg.id,
                        attachment_type=_attachment_type(filename),
                        file_name=filename,
                        source_ref=attachment_ref,
                        mime_type=mimetypes.guess_type(filename)[0],
                        processing_status="pending",
                        is_original=False,
                        file_size=card_metadata.get("file_size"),
                        source_md5=card_metadata.get("source_md5"),
                        width=card_metadata.get("thumbnail_width"),
                        height=card_metadata.get("thumbnail_height"),
                        analysis_json=_json.dumps(
                            {"retrieval": "wechat_window",
                             "source": "wechat_wecom_file_card",
                             **card_metadata},
                            ensure_ascii=False,
                        ),
                    )
                    db.add(attachment)
                    created_attachments = True
                db.flush()

                candidates = local_files.get(filename, [])
                local = candidates[0] if candidates else None
                if local is None:
                    captured_preview = False
                    if (
                        not attachment.local_path
                        and attachment.attachment_type == "image"
                    ):
                        captured_preview = _capture_card_preview(
                            attachment,
                            group,
                            _as_int(raw["create_time"]) or 0,
                            card_metadata,
                            local_root,
                        )
                        if captured_preview:
                            preview_captured += 1
                            upgraded_attachments = True

                    # WeCom authenticated URLs usually expire in about two days.
                    # Try only fresh cards and cap the work in a 30-second sync.
                    thumbnail_url = card_metadata.get("thumbnail_url") or ""
                    if (
                        not captured_preview
                        and not attachment.local_path
                        and attachment.attachment_type == "image"
                        and thumbnail_url.startswith("http")
                        and card_metadata.get("aeskey")
                        and not "preview_url_failed_at" in (attachment.analysis_json or "")
                    ):
                        age = _dt.now(_timezone.utc).replace(tzinfo=None) - occurred
                        if age <= _td(days=2):
                            direct_preview_attempts += 1
                            hit = _download_card_preview(
                                thumbnail_url,
                                card_metadata["aeskey"],
                                card_metadata.get("thumbnail_md5"),
                                card_metadata.get("thumbnail_length"),
                            )
                            if hit is not None:
                                plain, ext = hit
                                digest = _hl.sha256(plain).hexdigest()
                                dest_dir = _attachment_storage_dir(group.id)
                                dest_dir.mkdir(parents=True, exist_ok=True)
                                dest = dest_dir / f"{digest[:12]}_card_preview{ext}"
                                if not dest.exists():
                                    dest.write_bytes(plain)
                                attachment.local_path = str(dest)
                                attachment.thumbnail_path = str(dest)
                                attachment.sha256 = digest
                                attachment.file_size = len(plain)
                                attachment.mime_type = mimetypes.guess_type(f"name{ext}")[0]
                                attachment.processing_status = "thumbnail_ready"
                                attachment.is_original = False
                                attachment.analysis_json = _json.dumps({
                                    **card_metadata,
                                    "preview_kind": "wecom_url_thumbnail",
                                }, ensure_ascii=False)
                                preview_captured += 1
                                upgraded_attachments = True
                                captured_preview = True
                            else:
                                attachment.analysis_json = _json.dumps({
                                    **card_metadata,
                                    "preview_url_failed_at": _dt.now(
                                        _timezone.utc
                                    ).isoformat(),
                                    "preview_url_error": "download_or_decrypt_failed",
                                }, ensure_ascii=False)

                    if not attachment.local_path:
                        pending_remote += 1
                else:
                    matched_local += 1
                    digest = _hl.sha256(local.read_bytes()).hexdigest()
                    if attachment.sha256 != digest or not attachment.local_path:
                        dest = _copy_attachment(local, group, digest, filename)
                        attachment.local_path = str(dest)
                        attachment.sha256 = digest
                        attachment.mime_type = mimetypes.guess_type(filename)[0]
                        attachment.processing_status = "ready"
                        attachment.is_original = True
                        upgraded_attachments = True

                if created:
                    imported += 1
                    new_attachments.append({
                        "attachment_id": attachment.id,
                        "message_id": file_msg.id,
                        "group_name": group.group_name,
                        "sender_name": member.display_name or sender_id,
                        "file_name": filename,
                        "attachment_type": attachment.attachment_type,
                        "processing_status": attachment.processing_status,
                        "message_time": occurred,
                    })
                file_messages += 1

    if created_attachments or upgraded_attachments:
        from .services import rebuild_all_requirement_attachment_candidates

        rebuild_all_requirement_attachment_candidates(db)
    db.commit()
    return {
        "ok": True,
        "file_messages": file_messages,
        "imported": imported,
        "matched_local": matched_local,
        "pending_remote": pending_remote,
        "preview_captured": preview_captured,
        "skipped": skipped,
        "new_attachments": new_attachments,
    }


_MANUAL_MD5_CACHE: dict[str, tuple[tuple[int, int], str]] = {}


def _manual_image_md5_index(manual_root: Path) -> dict[str, list[Path]]:
    """手动文件夹图片的 md5 → 文件列表。（size+mtime 缓存避免每 30s 全量重哈希）"""
    import hashlib as _hl

    index: dict[str, list[Path]] = {}
    for p in sorted(manual_root.iterdir()):
        if not p.is_file() or p.name == "aliases.json":
            continue
        if p.suffix.lower() not in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}:
            continue
        st = p.stat()
        key = str(p.resolve())
        cached = _MANUAL_MD5_CACHE.get(key)
        if cached and cached[0] == (st.st_size, st.st_mtime_ns):
            digest = cached[1]
        else:
            digest = _hl.md5(p.read_bytes()).hexdigest()
            _MANUAL_MD5_CACHE[key] = ((st.st_size, st.st_mtime_ns), digest)
        index.setdefault(digest, []).append(p)
    return index


def match_manual_saves_to_native_captures(db: Session) -> dict[str, int]:
    """手动另存图片按 MD5 对齐 pending_capture 原生消息（霍曼等群的问题反馈图）。

    微信右键另存的是解密后的原图，MD5 与消息 XML 的 source_md5 一致；
    命中即归档置 ready。解决"原生图片不点开就永远无法展示"的缺口。
    """
    import mimetypes as _mimetypes

    settings = get_settings()
    manual_root = _project_path(settings.manual_attachment_dir)
    if not manual_root.is_dir():
        return {"matched": 0}
    index = _manual_image_md5_index(manual_root)
    if not index:
        return {"matched": 0}
    rows = db.execute(
        select(WechatAttachment, Group)
        .join(WechatMessage, WechatMessage.id == WechatAttachment.message_id)
        .join(Group, Group.id == WechatMessage.group_id)
        .where(
            WechatAttachment.processing_status == "pending_capture",
            WechatAttachment.source_md5.is_not(None),
        )
    ).all()
    from .wxkey_media import _image_dimensions

    upgraded = 0
    for attachment, group in rows:
        candidates = index.get(attachment.source_md5.lower())
        if not candidates:
            continue
        local = candidates[0]
        try:
            data = local.read_bytes()
        except OSError:
            continue
        sha = hashlib.sha256(data).hexdigest()
        dest = _copy_attachment(local, group, sha, attachment.file_name)
        attachment.local_path = str(dest)
        attachment.sha256 = sha
        attachment.mime_type = _mimetypes.guess_type(local.name)[0] or attachment.mime_type
        attachment.processing_status = "ready"
        attachment.is_original = True
        width, height = _image_dimensions(data)
        if width:
            attachment.width = width
            attachment.height = height
        attachment.file_size = len(data)
        upgraded += 1
    if upgraded:
        from .services import rebuild_all_requirement_attachment_candidates

        rebuild_all_requirement_attachment_candidates(db)
    db.commit()
    return {"matched": upgraded}


_BUSINESS_ID_RE = re.compile(
    r"(?<![\dA-Za-z-])\d{3}-\d{5,8}-\d{3}-[A-Za-z]\d{2}(?![\dA-Za-z-])|(?<!\d)\d{6,}(?!\d)",
    re.I,
)
_CONTENT_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{4,}|[\u4e00-\u9fff]{2,}")


def _business_ids(text: str) -> set[str]:
    return set(_BUSINESS_ID_RE.findall(text))


def _content_words(text: str) -> set[str]:
    return set(_CONTENT_WORD_RE.findall(text))


def _adopt_manual_save_for_attachment(
    db: Session,
    attachment: WechatAttachment,
    group: Group,
    saved_path: Path,
) -> None:
    data = saved_path.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    dest = _copy_attachment(saved_path, group, sha, attachment.file_name or saved_path.name)
    attachment.local_path = str(dest)
    attachment.thumbnail_path = str(dest)
    attachment.sha256 = sha
    attachment.mime_type = mimetypes.guess_type(attachment.file_name or saved_path.name)[0] or attachment.mime_type
    attachment.file_size = len(data)
    attachment.processing_status = "ready"
    attachment.is_original = True
    attachment.analysis_json = json.dumps({
        "manual_saved_source": str(saved_path),
        "manual_match": "ocr_content",
    }, ensure_ascii=False)
    db.flush()


def match_manual_images_by_ocr(db: Session) -> dict[str, int]:
    """解析 manual 图片，按 OCR 业务标识匹配需求并确认附件。"""
    from .ocr import ocr_image

    manual_root = _project_path(get_settings().manual_attachment_dir)
    aliases = _load_manual_aliases(manual_root)
    requirements = []
    for requirement in db.scalars(select(Requirement)).all():
        context = db.get(MessageContext, requirement.context_id)
        requirements.append({
            "row": requirement,
            "group_id": context.group_id if context else None,
            "ids": _business_ids(requirement.problem_description or ""),
            "words": _content_words(requirement.problem_description or ""),
        })

    pending_rows = db.execute(
        select(WechatAttachment, Group)
        .join(WechatMessage, WechatMessage.id == WechatAttachment.message_id)
        .join(Group, Group.id == WechatMessage.group_id)
        .where(
            WechatAttachment.processing_status == "pending",
            WechatAttachment.attachment_type == "image",
            Group.enabled.is_(True),
        )
        .order_by(WechatMessage.message_time.desc(), WechatAttachment.id.desc())
    ).all()

    used_cards: set[int] = set()
    matched = linked = parsed = 0
    mappings: dict[str, int] = {}
    linked_keys: set[tuple[int, int]] = set()
    for path in manual_root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in {
            ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"
        }:
            continue
        text, _dates = ocr_image(path)
        if not text:
            continue
        parsed += 1
        ocr_ids = _business_ids(text)
        ocr_words = _content_words(text)

        attachment_id = aliases.get(path.name)
        attachment = db.get(WechatAttachment, attachment_id) if isinstance(attachment_id, int) else None
        if attachment is None:
            best = None
            for candidate, group in pending_rows:
                if candidate.id in used_cards:
                    continue
                message = candidate.message
                candidate_score = 0.0
                for item in requirements:
                    id_hits = len(ocr_ids & item["ids"])
                    word_hits = len((ocr_words & item["words"]) - ocr_ids)
                    if not id_hits and word_hits < 6:
                        continue
                    requirement = item["row"]
                    distance = abs((message.message_time - requirement.requirement_date).total_seconds())
                    if item["group_id"] != message.group_id or distance > 3 * 86400:
                        continue
                    score = 100 * id_hits + word_hits - distance / 86400
                    if score > candidate_score:
                        candidate_score = score
                if candidate_score >= 80:
                    best = (candidate_score, candidate, group)
            if best is None:
                continue
            _score, attachment, group = best
            used_cards.add(attachment.id)
            mappings[path.name] = attachment.id
            _adopt_manual_save_for_attachment(db, attachment, group, path)

        attachment.ocr_text = text[:4000]
        if not attachment.local_path:
            message = db.get(WechatMessage, attachment.message_id)
            _adopt_manual_save_for_attachment(db, attachment, message.group, path)

        best_requirement = None
        best_score = 0.0
        best_hits: list[str] = []
        for item in requirements:
            id_hits = sorted(ocr_ids & item["ids"])
            word_hits = len((ocr_words & item["words"]) - ocr_ids)
            score = 100 * len(id_hits) + word_hits
            if score > best_score:
                best_requirement = item["row"]
                best_score = score
                best_hits = id_hits

        card_message = attachment.message
        near_requirement = None
        near_score = 0.0
        near_state = "candidate"
        near_confidence = 0.85
        for item in requirements:
            if item["group_id"] != card_message.group_id:
                continue
            distance = abs((card_message.message_time - item["row"].requirement_date).total_seconds())
            same_sender = card_message.sender_name == item["row"].user_name
            if same_sender and distance <= 600:
                score = 1000 - distance
                state, confidence = "confirmed", 0.95
            elif distance <= 2700:
                score = 500 - distance
                state, confidence = "candidate", 0.85
            else:
                continue
            if score > near_score:
                near_requirement = item["row"]
                near_score = score
                near_state = state
                near_confidence = confidence

        if best_score < 80 and near_requirement is None:
            continue
        if best_score < 80:
            best_requirement = near_requirement

        link = db.scalar(select(RequirementAttachmentLink).where(
            RequirementAttachmentLink.requirement_id == best_requirement.id,
            RequirementAttachmentLink.attachment_id == attachment.id,
        ))
        exact_match = best_score >= 80
        reason = (
            "OCR业务标识匹配：" + "、".join(best_hits[:3])
            if exact_match else "OCR图片内容与需求时间/发送人匹配"
        )
        state = "confirmed" if exact_match else near_state
        confidence = 0.95 if exact_match else near_confidence
        link_key = (best_requirement.id, attachment.id)
        if link_key in linked_keys:
            continue
        linked_keys.add(link_key)
        if link is None:
            db.add(RequirementAttachmentLink(
                requirement_id=best_requirement.id,
                attachment_id=attachment.id,
                state=state,
                confidence=confidence,
                reason=reason,
                decision_source="manual",
            ))
        elif link.state != "rejected":
            link.state = "confirmed" if exact_match else max(link.state, state, key=lambda value: {"candidate": 0, "confirmed": 1}[value])
            link.confidence = max(link.confidence, confidence)
            link.reason = reason
            link.decision_source = "manual"
        linked += 1

    # 已有人工映射的 manual 图片，即使 OCR 没有强业务号，也按同群/时间
    # 找最近需求生成候选；同客户 10 分钟内确认为原始证据。
    for attachment_id in set(value for value in aliases.values() if isinstance(value, int)):
        attachment = db.get(WechatAttachment, attachment_id)
        if attachment is None:
            continue
        message = attachment.message
        near_requirement = None
        near_score = 0.0
        near_state = "candidate"
        for requirement in db.scalars(select(Requirement)).all():
            context = db.get(MessageContext, requirement.context_id)
            if context is None or context.group_id != message.group_id:
                continue
            distance = abs((message.message_time - requirement.requirement_date).total_seconds())
            if distance > 2700:
                continue
            same_sender = message.sender_name == requirement.user_name
            if not same_sender and distance > 600:
                continue
            score = 1000 - distance
            state = "confirmed" if same_sender and distance <= 600 else "candidate"
            if score > near_score:
                near_requirement = requirement
                near_score = score
                near_state = state
        if near_requirement is None:
            continue
        link_key = (near_requirement.id, attachment.id)
        if link_key in linked_keys:
            continue
        link = db.scalar(select(RequirementAttachmentLink).where(
            RequirementAttachmentLink.requirement_id == near_requirement.id,
            RequirementAttachmentLink.attachment_id == attachment.id,
        ))
        if link is not None and link.state == "rejected":
            continue
        linked_keys.add(link_key)
        if link is None:
            db.add(RequirementAttachmentLink(
                requirement_id=near_requirement.id,
                attachment_id=attachment.id,
                state=near_state,
                confidence=0.95 if near_state == "confirmed" else 0.85,
                reason="manual图片OCR内容与需求时间/发送人匹配",
                decision_source="manual",
            ))
        elif link.state != "rejected":
            link.state = "confirmed" if near_state == "confirmed" else "candidate"
            link.reason = "manual图片OCR内容与需求时间/发送人匹配"
            link.decision_source = "manual"
        linked += 1

    if mappings:
        alias_path = manual_root / "aliases.json"
        stored_aliases = json.loads(alias_path.read_text()) if alias_path.exists() else {}
        stored_aliases.update(mappings)
        alias_path.write_text(json.dumps(stored_aliases, ensure_ascii=False, indent=2))
    if linked:
        from .services import rebuild_all_requirement_attachment_candidates
        rebuild_all_requirement_attachment_candidates(db)
    db.commit()
    return {"parsed": parsed, "matched": len(mappings), "linked": linked}


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
