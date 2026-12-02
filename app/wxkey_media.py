"""原生聊天图片自动捕获：wxkey 解密库图片消息 → 群昵称 → .dat 媒体解密 → 附件。

数据链（已实证）：
  1. 图片消息内容为 zstd 压缩 XML，内含每图独立 aeskey + 尺寸元数据
  2. contact.db image_hardlink_info_v4 → md5 → dir1/dir2/file_name.dat 相对路径
  3. 媒体根：~/Library/Containers/com.tencent.xinWeChat/.../xwechat_files/<账号>/msg/file/…
  4. .dat = AES 加密图片 → 解密校验魔数 → 附件落库（ready）
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from app.config import get_settings

_SHARE_RE = re.compile(r"^(.{1,60}?)分享的(?:文件|图片|视频|链接)$")
_UNRESOLVED = re.compile(r"^(?:wxid_[0-9a-zA-Z_]+|\d{6,25}@openim)$")


def _wxkey_root() -> Path:
    return Path(get_settings().wxkey_decrypted_dir)


def _decrypt_message_content(raw: bytes) -> bytes:
    import zstandard

    if raw[:4] == b"\x28\xb5\x2f\xfd":
        return zstandard.ZstdDecompressor().decompress(raw)
    return raw


def parse_image_message(raw: bytes) -> dict[str, Any] | None:
    """图片消息内容解压 + 提取 aeskey / 原始大小 / MD5 / 尺寸。失败返回 None。"""
    try:
        xml = _decrypt_message_content(raw).decode("utf-8", errors="replace")
    except Exception:
        return None
    m = re.search(r'aeskey="([0-9a-f]{32})"', xml)
    if not m:
        return None
    out: dict[str, Any] = {"aeskey": m.group(1)}
    for key in ("cdnthumburl", "cdnmidimgurl", "cdnbigimgurl"):
        mm = re.search(rf'{key}="([0-9a-f]+)"', xml)
        if mm:
            out[key] = mm.group(1)
    for key in (
        "cdnthumblength", "encryver", "length", "hdlength", "hevc_mid_size",
        "cdnthumbwidth", "cdnthumbheight", "cdnmidwidth", "cdnmidheight",
        "cdnhdwidth", "cdnhdheight",
    ):
        mm = re.search(rf'{key}="([0-9]+)"', xml)
        if mm:
            out[key] = int(mm.group(1))
    for key in ("md5", "originsourcemd5"):
        mm = re.search(rf'{key}="([0-9a-f]{{32}})"', xml, re.I)
        if mm:
            out[key] = mm.group(1).lower()
    # 原图尺寸不一定下发；有高清尺寸优先，否则用缩略图尺寸表达比例。
    out["width"] = out.get("cdnhdwidth") or out.get("cdnmidwidth") or out.get("cdnthumbwidth")
    out["height"] = out.get("cdnhdheight") or out.get("cdnmidheight") or out.get("cdnthumbheight")
    out["file_size"] = out.get("length") or out.get("hdlength") or out.get("cdnthumblength")
    return out


def _message_dbs() -> list[Path]:
    return sorted((_wxkey_root() / "message").glob("message_[0-9]*.db"))


def iter_native_image_messages(days: int = 60) -> Iterator[dict[str, Any]]:
    """遍历解密库中的原生图片消息（近 N 天，含发送者解析线索）。"""
    cutoff = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp())
    for db_path in _message_dbs():
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            tables = [
                r[0]
                for r in conn.execute(
                    "select name from sqlite_master where type='table' and name like 'Msg_%'"
                ).fetchall()
            ]
            name2id = {
                int(row[0]): str(row[1])
                for row in conn.execute("select rowid, user_name from Name2Id").fetchall()
            }
            for t in tables:
                cols = [c[1] for c in conn.execute(f"PRAGMA table_info('{t}')").fetchall()]
                if "local_type" not in cols or "message_content" not in cols:
                    continue
                for row in conn.execute(
                    f"select * from '{t}' where (local_type & 255)=3 and create_time >= ?",
                    (cutoff,),
                ):
                    parsed = parse_image_message(row["message_content"])
                    if not parsed:
                        continue
                    packed = row["packed_info_data"]
                    # packed_info_data 是 protobuf：最后 32 字节字段前有 tag/len。
                    # 实测固定偏移为 8:40，对应图片 XML 里的 md5。
                    md5_hex = packed[8:40].hex() if packed and len(packed) >= 40 else None
                    yield {
                        "db": db_path.name, "table": t, "local_id": row["local_id"],
                        "sort_seq": row["sort_seq"], "create_time": row["create_time"],
                        "sender_user": name2id.get(int(row["real_sender_id"] or 0), ""),
                        "packed_md5": md5_hex, **parsed,
                    }
        finally:
            conn.close()


def hardlink_index() -> dict[str, dict[str, Any]]:
    """md5 → {relpath, size, modify_time}。"""
    root = _wxkey_root() / "hardlink/hardlink.db"
    conn = sqlite3.connect(f"file:{root}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    out: dict[str, dict[str, Any]] = {}
    try:
        for r in conn.execute("select * from image_hardlink_info_v4").fetchall():
            out[r["md5"]] = {
                "relpath": f"{r['dir1']}/{r['dir2']}/{r['file_name']}",
                "size": r["file_size"], "modify_time": r["modify_time"],
            }
    finally:
        conn.close()
    return out


def media_roots() -> list[Path]:
    """微信媒体根目录（含 msg/file 子目录的账号目录）。"""
    base = Path.home() / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"
    roots: list[Path] = []
    try:
        children = list(base.iterdir())
    except (PermissionError, OSError):
        return roots
    for child in children:
        if child.is_dir() and (child / "msg" / "file").exists():
            roots.append(child)
    return roots


def sniff_ext(data: bytes) -> str:
    if len(data) < 12:
        return ".bin"
    if data.startswith(b"\x89PNG"):
        return ".png"
    if data.startswith(b"\xff\xd8"):
        return ".jpg"
    if data[:4] == b"GIF8":
        return ".gif"
    if data[4:8] == b"ftyp":
        return ".heic"
    return ".bin"


def dat_decrypt(data: bytes, aeskey_hex: str) -> tuple[bytes, str] | None:
    """.dat 解密变体尝试。返回 (明文, 模式名) 或 None（魔数不匹配）。"""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    key = bytes.fromhex(aeskey_hex)
    out = None
    for name, mode in (("ECB", modes.ECB()), ("CBC-zeroIV", modes.CBC(b"\x00" * 16))):
        try:
            dec = Cipher(algorithms.AES(key), mode).decryptor()
            out = dec.update(data[: len(data) // 16 * 16]) + dec.finalize()
        except Exception:
            continue
        if out[:4] == b"\x89PNG" or out[:2] == b"\xff\xd8" or out[:3] == b"GIF":
            return out, name
    return None


def probe(max_images: int = 6, days: int = 45) -> dict[str, Any]:
    """实证：媒体目录可读性 / 图片消息解析 / .dat 解密命中。"""
    report: dict[str, Any] = {"media_roots": [], "hardlink_rows": 0, "samples": [], "errors": []}
    try:
        roots = media_roots()
        report["media_roots"] = [str(r) for r in roots]
    except Exception as exc:
        report["errors"].append(f"media_roots: {exc}")
    try:
        report["hardlink_rows"] = len(hardlink_index())
    except Exception as exc:
        report["errors"].append(f"hardlink: {exc}")
    tested = 0
    for msg in iter_native_image_messages(days=days):
        if tested >= max_images:
            break
        rel = (hl_get(msg) or {}).get("relpath")
        entry: dict[str, Any] = {
            "sort_seq": msg["sort_seq"], "aeskey": msg["aeskey"][:8] + "…",
            "relpath": rel, "dat_size": None, "decrypt": None,
        }
        if rel:
            for r in media_roots():
                dat = r / "msg" / "file" / rel
                if dat.exists():
                    data = dat.read_bytes()
                    hit = dat_decrypt(data, msg["aeskey"])
                    entry["dat_size"] = len(data)
                    entry["decrypt"] = hit[1] if hit else "无变体命中"
                    break
        report["samples"].append(entry)
        tested += 1
    return report


DAT_MAGIC = bytes([0x07, 0x08, 0x56, 0x32, 0x08, 0x07])


def _image_key_config() -> tuple[str, int | None] | None:
    """Read local WeChat image key without logging it."""
    import json

    candidates = [
        Path(get_settings().wxkey_decrypted_dir).parent / "image_key.json",
        Path.home() / ".chatlog" / "chatlog.json",
    ]
    for path in candidates:
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rows = config.get("history") if isinstance(config, dict) else None
        values: list[tuple[str, int | None]] = []
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                key = str(row.get("img_key") or "")
                xor = row.get("xor_key", row.get("xor_byte"))
                xor_value = int(xor) if isinstance(xor, (int, str)) and str(xor).isdigit() else None
                if key:
                    values.append((key, xor_value))
        elif isinstance(config, dict):
            key = str(config.get("aes_key_hex") or config.get("img_key") or "")
            xor = config.get("xor_byte")
            xor_value = int(xor) if isinstance(xor, int) else None
            if key:
                values.append((key, xor_value))
        for key, xor_value in values:
            if len(key) >= 16:
                return key, xor_value
    return None


def _aligned_aes_size(size: int) -> int:
    remainder = size % 16
    return size + 16 if remainder == 0 else size + (16 - remainder)


def _decrypt_dat_head_v2(data: bytes, aes_key_hex: str) -> tuple[bytes, int] | None:
    if len(data) < 15 or data[:6] != DAT_MAGIC:
        return None
    try:
        encrypted_chunk_size = int.from_bytes(data[6:10], "little")
    except Exception:
        return None
    key = aes_key_hex.encode("ascii")[:16]
    aligned = _aligned_aes_size(encrypted_chunk_size)
    if len(data) < 15 + aligned:
        return None
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
        head = decryptor.update(data[15:15 + aligned]) + decryptor.finalize()
    except Exception:
        return None
    return head, encrypted_chunk_size


def _derive_xor_byte(data: bytes, head: bytes) -> int | None:
    if len(head) >= 2 and head[:2] == b"\xff\xd8":
        candidates = [data[-2] ^ 0xFF, data[-1] ^ 0xD9]
        if candidates[0] == candidates[1]:
            return candidates[0]
    if len(head) >= 8 and head[:8] == bytes([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]):
        start = len(data) - 8
        xor = data[start] ^ 0x49
        return xor if bytes(data[start + i] ^ xor for i in range(8)) == bytes(
            [0x49, 0x45, 0x4e, 0x44, 0xae, 0x42, 0x60, 0x82]
        ) else None
    if len(head) >= 4 and head[:4] == b"GIF8":
        candidates = [data[-2] ^ 0x00, data[-1] ^ 0x3B]
        return candidates[0] if candidates[0] == candidates[1] else None
    return None


def _resolve_xor_byte(data: bytes, dat_path: Path, aes_key_hex: str, xor_byte: int | None) -> int | None:
    if xor_byte is not None:
        return xor_byte
    head_pair = _decrypt_dat_head_v2(data, aes_key_hex)
    if head_pair:
        xor = _derive_xor_byte(data, head_pair[0])
        if xor is not None:
            return xor
    for sibling in dat_path.parent.glob("*_t.dat"):
        if sibling == dat_path or sibling.stat().st_size < 15:
            continue
        try:
            encrypted = sibling.read_bytes()
        except OSError:
            continue
        head_pair = _decrypt_dat_head_v2(encrypted, aes_key_hex)
        if head_pair:
            xor = _derive_xor_byte(encrypted, head_pair[0])
            if xor is not None:
                return xor
    return None


def _decrypt_dat_v2(data: bytes, dat_path: Path, aes_key_hex: str, xor_byte: int | None) -> bytes | None:
    head_pair = _decrypt_dat_head_v2(data, aes_key_hex)
    if not head_pair:
        return None
    head, encrypted_chunk_size = head_pair
    xor = _resolve_xor_byte(data, dat_path, aes_key_hex, xor_byte)
    if xor is None:
        return None
    try:
        xor_size = int.from_bytes(data[10:14], "little")
        aes_end = 15 + _aligned_aes_size(encrypted_chunk_size)
        remaining = data[aes_end:]
        raw_length = max(0, len(remaining) - xor_size)
        raw = remaining[:raw_length]
        xor_data = remaining[raw_length:]
        return head + raw + bytes(value ^ xor for value in xor_data)
    except Exception:
        return None


def _group_media_dirs(roots: list[Path], group_hash: str, create_time: int) -> list[Path]:
    local_dt = datetime.fromtimestamp(create_time).astimezone()
    month = local_dt.strftime("%Y-%m")
    out: list[Path] = []
    for root in roots:
        out.extend([
            root / "msg" / "attach" / group_hash / month / "Img",
            root / "cache" / month / "Message" / group_hash / "Bubble",
            root / "cache" / month / "Message" / group_hash / "ImageTemp",
        ])
    return out


def _decrypt_group_image_fallback(
    *,
    roots: list[Path],
    group_hash: str,
    create_time: int,
    aeskey: str,
    md5: str | None,
    original_length: int | None,
    thumbnail_length: int | None,
    account_image_key: tuple[str, int | None] | None = None,
) -> tuple[bytes, str, Path] | None:
    candidates = []
    for directory in _group_media_dirs(roots, group_hash, create_time):
        if directory.is_dir():
            candidates.extend(directory.glob("*.dat"))
    candidates.sort(key=lambda path: (
        abs(path.stat().st_mtime - create_time),
        0 if path.name.endswith("_h.dat") else 1 if not path.name.endswith("_t.dat") else 2,
    ))

    fallback = None
    for path in candidates[:30]:
        encrypted = path.read_bytes()
        plains = []
        hit = dat_decrypt(encrypted, aeskey)
        if hit:
            plains.append((hit[0], hit[1]))
        if account_image_key:
            plain = _decrypt_dat_v2(
                encrypted, path, account_image_key[0], account_image_key[1]
            )
            if plain:
                plains.append((plain, "v2_account_key"))

        for plain, mode in plains:
            expected = original_length or thumbnail_length
            candidate = plain[:expected] if expected and expected <= len(plain) else plain
            if md5 and hashlib.md5(candidate).hexdigest() == md5:
                return candidate, mode, path
            if path.name.endswith("_t.dat"):
                expected = thumbnail_length
                candidate = plain[:expected] if expected and expected <= len(plain) else plain
                if sniff_ext(candidate) != ".bin":
                    return candidate, f"{mode}+thumbnail", path
            elif abs(path.stat().st_mtime - create_time) <= 60:
                fallback = (candidate, mode, path)
    return fallback


_HL_CACHE: dict[str, dict[str, Any]] = {}


def hl_get(msg: dict[str, Any]) -> dict[str, Any] | None:
    global _HL_CACHE
    if not _HL_CACHE:
        try:
            _HL_CACHE = hardlink_index()
        except Exception:
            return None
    packed_md5 = msg.get("packed_md5")
    return _HL_CACHE.get(packed_md5) if packed_md5 else None


def _image_dimensions(data: bytes) -> tuple[int | None, int | None]:
    try:
        import io

        from PIL import Image

        with Image.open(io.BytesIO(data)) as image:
            return image.width, image.height
    except Exception:
        return None, None


def _attachment_storage_dir(group_id: int) -> Path:
    dest_dir = Path(get_settings().attachment_storage_dir)
    if not dest_dir.is_absolute():
        dest_dir = Path(__file__).resolve().parent.parent / dest_dir
    return dest_dir / f"group_{group_id}"


def capture_native_images(db, days: int = 60, limit: int | None = None) -> dict[str, int]:
    """原生图片捕获：解析元数据 → 解密 .dat → 附件落库 → 需求候选重建。

    每条图片消息都会先形成可审计元数据；本地已缓存原图时升级为 ready，
    未缓存/未点开时保留 pending_capture，后续刷新可继续补抓。
    """
    import json
    import mimetypes

    from sqlalchemy import select

    from app.models import Group, GroupMember, WechatAttachment, WechatMessage
    from app.services import rebuild_all_requirement_attachment_candidates

    hl = hardlink_index()
    roots = media_roots()
    nick_by_user: dict[str, str] = {}
    member_by_key: dict[tuple[int, str], GroupMember] = {}
    for member in db.scalars(select(GroupMember)).all():
        if member.wechat_member_id and not _UNRESOLVED.match(member.display_name or ""):
            nick_by_user.setdefault(member.wechat_member_id, member.display_name)
        member_by_key[(member.group_id, member.wechat_member_id)] = member

    groups_by_table: dict[str, Group] = {}
    for group in db.scalars(select(Group)).all():
        import hashlib as _hl

        groups_by_table[
            "Msg_" + _hl.md5(group.wechat_group_id.encode()).hexdigest()
        ] = group
    
    stats = {
        "scanned": 0, "captured": 0, "metadata_created": 0,
        "metadata_updated": 0, "skipped_no_dat": 0,
        "skipped_existing": 0, "skipped_no_group": 0,
        "skipped_internal": 0,
    }
    touched_attachment_ids: set[int] = set()

    for msg in iter_native_image_messages(days=days):
        stats["scanned"] += 1
        if limit is not None and stats["scanned"] > limit:
            break

        group = groups_by_table.get(str(msg["table"]))
        if group is None:
            stats["skipped_no_group"] += 1
            continue
        room_user = str(msg.get("sender_user") or "")
        sender_name = nick_by_user.get(room_user) or room_user
        member = member_by_key.get((group.id, room_user))
        # 内部成员的聊天截图不是客户需求证据：与文件卡管线同规则跳过，
        # 不再产生 pending_capture 元数据（2026-11-20 设计确认：只收客户文件）。
        if member is not None and member.role == "internal":
            stats["skipped_internal"] += 1
            continue
        source_message_id = f"wxkey-img:{group.wechat_group_id}:{msg['sort_seq']}"
        message = db.scalar(select(WechatMessage).where(
            WechatMessage.source_message_id == source_message_id
        ))
        if message is None:
            message = WechatMessage(
                source_message_id=source_message_id,
                group_id=group.id,
                sender_id=room_user,
                sender_name=sender_name,
                sender_role=member.role if member else "customer",
                content="[图片]",
                message_type="image",
                message_time=datetime.fromtimestamp(
                    msg["create_time"], tz=timezone.utc
                ).replace(tzinfo=None),
                content_hash=hashlib.sha256(source_message_id.encode()).hexdigest(),
                requirement_evaluation=False,
                evaluation_reason="原生聊天图片：附件证据，不单独进入文本需求识别",
            )
            db.add(message)
            db.flush()

        source_ref = f"wxkey-img:{group.wechat_group_id}:{msg['local_id']}"
        attachment = db.scalar(select(WechatAttachment).where(
            WechatAttachment.message_id == message.id,
            WechatAttachment.source_ref == source_ref,
        ))

        plain = None
        decrypt_mode = ""
        fallback_thumbnail = False
        rel = (hl.get(msg.get("packed_md5") or "") or {}).get("relpath")
        if rel:
            for root in roots:
                dat_path = root / "msg" / "file" / rel
                if not dat_path.is_file():
                    continue
                try:
                    encrypted = dat_path.read_bytes()
                except OSError:
                    continue
                hit = dat_decrypt(encrypted, msg["aeskey"])
                if hit is None:
                    break
                plain, decrypt_mode = hit
                break

        if plain is None:
            image_keys = _image_key_config()
            group_hash = hashlib.md5(group.wechat_group_id.encode()).hexdigest()
            hit = _decrypt_group_image_fallback(
                roots=roots,
                group_hash=group_hash,
                create_time=int(msg["create_time"]),
                aeskey=msg["aeskey"],
                md5=msg.get("md5"),
                original_length=msg.get("length"),
                thumbnail_length=msg.get("cdnthumblength"),
                account_image_key=image_keys,
            )
            if hit is not None:
                plain, decrypt_mode, source_path = hit
                fallback_thumbnail = (
                    "thumbnail" in decrypt_mode or source_path.name.endswith("_t.dat")
                )
                stats["captured_fallback"] = stats.get("captured_fallback", 0) + 1
                attachment.analysis_json = json.dumps({
                    **json.loads(attachment.analysis_json or "{}"),
                    "fallback_source": str(source_path),
                    "thumbnail": fallback_thumbnail,
                    "account_image_key": bool(image_keys),
                }, ensure_ascii=False)
                db.flush()
        if plain is not None:
            expected_size = msg.get("length") or msg.get("hdlength")
            if expected_size and 0 < expected_size <= len(plain):
                plain = plain[:expected_size]
        ext = sniff_ext(plain) if plain is not None else ".jpg"
        if plain is not None and ext == ".bin":
            # 可能原图尚未完整落盘；保留元数据，等下次刷新。
            plain = None
            stats["skipped_no_dat"] += 1

        if attachment is None:
            processing_status = (
                "thumbnail_ready" if plain is not None and fallback_thumbnail
                else "ready" if plain is not None else "pending_capture"
            )
            attachment = WechatAttachment(
                message_id=message.id,
                attachment_type="image",
                source_ref=source_ref,
                file_name=f"native_{msg.get('packed_md5') or msg.get('md5') or msg['local_id']}{ext}",
                mime_type=mimetypes.guess_type(f"name{ext}")[0] or "application/octet-stream",
                processing_status=processing_status,
                is_original=bool(plain) and not fallback_thumbnail,
            )
            db.add(attachment)
            db.flush()
            stats["metadata_created"] += 1
            if plain is not None:
                stats["captured"] += 1
        else:
            stats["skipped_existing"] += 1

        if plain is not None:
            sha = hashlib.sha256(plain).hexdigest()
            width, height = _image_dimensions(plain)
            dest_dir = _attachment_storage_dir(group.id)
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / f"{sha[:12]}_img{ext}"
            if not dest.exists():
                dest.write_bytes(plain)
            attachment.local_path = str(dest)
            attachment.sha256 = sha
            attachment.width = width or attachment.width
            attachment.height = height or attachment.height
            attachment.file_size = len(plain)
            attachment.processing_status = (
                "thumbnail_ready" if fallback_thumbnail else "ready"
            )
            attachment.is_original = not fallback_thumbnail
        else:
            attachment.width = msg.get("width") or attachment.width
            attachment.height = msg.get("height") or attachment.height
            attachment.file_size = msg.get("file_size") or attachment.file_size

        attachment.source_md5 = msg.get("md5") or attachment.source_md5
        attachment.analysis_json = json.dumps({
            "capture": "wxkey_native_image",
            "decrypt_mode": decrypt_mode,
            "hardlink_relpath": rel,
            "packed_md5": msg.get("packed_md5"),
            "xml_md5": msg.get("md5"),
            "xml_file_size": msg.get("file_size"),
            "thumbnail_width": msg.get("cdnthumbwidth"),
            "thumbnail_height": msg.get("cdnthumbheight"),
            "hd_width": msg.get("cdnhdwidth"),
            "hd_height": msg.get("cdnhdheight"),
            "aeskey": msg.get("aeskey"),
        }, ensure_ascii=False)

        if attachment.id not in touched_attachment_ids:
            touched_attachment_ids.add(attachment.id)

    if touched_attachment_ids:
        # 只做规则候选；语义复核仍由既有异步/人工流程控制。
        rebuild_all_requirement_attachment_candidates(db)
    db.commit()
    return stats
