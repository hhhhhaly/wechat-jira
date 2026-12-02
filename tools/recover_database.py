"""生产库结构化恢复：消息从 wxkey 解密库重建 + 需求从 cases JSONL 恢复 + 名册/附件/链接。

前提：当前库已被误清空（requirements/messages/attachments 空）。
执行：PYTHONPATH=. .venv/bin/python tools/recover_database.py
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 结构恢复不调 LLM：识别产物从 cases JSONL 恢复（确定性、零成本）
os.environ["LLM_BASE_URL"] = ""
os.environ["ACCESS_OPERATOR_CODE"] = ""
os.environ["ACCESS_TRIAL_CODE"] = ""

from sqlalchemy import select

from app.db import SessionLocal
from app.llm import Extraction, RequirementExtractor
from app.models import (
    Group, GroupMember, MessageContext, Requirement, RequirementAttachmentLink,
    WechatAttachment, WechatMessage,
)


async def _noop_extract(self, *args, **kwargs):
    return Extraction(False, [], summary="恢复模式：识别关闭")


RequirementExtractor.extract = _noop_extract

import hashlib

from app.attachment_sync import sync_group_file_messages
from app.mac_wxkey_connector import WxKeyConnector


def main():
    from app.db import SessionLocal as _SL

    db = _SL()

    # ===== 0) 现状快照 =====
    print("[0] 恢复前快照:", db.execute(_t_count("requirements")).fetchone()[0], "需求")

    # ===== 1) 群定义恢复（从 11-05 备份库）=====
    backup = sqlite3_connect_ro(ROOT / "storage/backups/wechat_requirements_before_rebuild_20261105.db")
    groups_rows = backup.execute("select * from wechat_groups").fetchall()
    gcols = groups_rows[0].keys()
    existing_groups = {g.wechat_group_id: g for g in db.scalars(select(Group)).all()}
    for row in groups_rows:
        d = {k: row[k] for k in gcols}
        g = existing_groups.get(d["wechat_group_id"])
        if g is None:
            g = Group(wechat_group_id=d["wechat_group_id"], group_name=d["group_name"], enabled=d["enabled"])
            db.add(g); db.flush()
            existing_groups[d["wechat_group_id"]] = g
            print("  + 群:", d["group_name"])
    db.commit()

    # ===== 2) 名册（contact.db 全量 + 昵称）=====
    from app.services import sync_group_rosters_from_contact
    r = sync_group_rosters_from_contact(db)
    print("[2] 名册同步:", r)

    # ===== 3) 消息全量重摄取（connector 重放解密库，评估关闭）=====
    from app.mac_wxkey_connector import WxKeyConnector
    conn_state = db.execute(_t_count("group_ingestion_states")).fetchone()[0]
    if conn_state:
        db.execute(_t_clear("group_ingestion_states")); db.commit()
    connector = WxKeyConnector()
    connector.backfill(days=None, limit=None)
    n_msgs = db.execute(_t_count("wechat_messages")).fetchone()[0]
    n_reqs_after_ingest = db.execute(_t_count("requirements")).fetchone()[0]
    print(f"[3] 消息重摄取完成: messages={n_msgs}, 本地规则误产需求(将清理)={n_reqs_after_ingest}")

    # 清理本地规则误产的需求（真需求从 cases 恢复）
    db.execute(_t_clear("requirements")); db.execute(_t_clear("message_contexts")); db.commit()

    # ===== 4) 需求从 cases JSONL 恢复 =====
    cases = [json.loads(line) for line in (ROOT / "evals/cases_20261112.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    restored = 0
    for c in cases:
        gid_row = db.execute(_t_group_by_name(c["group"])).fetchone()
        gid = gid_row[0] if gid_row else None
        if gid is None:
            print("  !! 群不存在，跳过:", c["group"]); continue
        # 上下文补建（最小）
        first = (c.get("messages") or [{}])[0]
        mtime = first.get("time") or c.get("requirement_date") or c.get("first_reported_at")
        import datetime as _dt
        mt = _parse_dt(mtime)
        ctx = MessageContext(group_id=gid, trigger_customer_id="recover",
                             first_message_time=mt, last_message_time=mt, message_count=1, status="closed")
        db.add(ctx); db.flush()
        r = Requirement(
            id=c["internal_id"], ticket_number=c["ticket_number"],
            context_id=ctx.id, problem_description=c["problem_description"],
            user_name=c["user_name"], status=c["status"],
            requirement_date=_parse_dt(c["requirement_date"]),
            first_reported_at=_parse_dt(c.get("first_reported_at") or c["requirement_date"]),
            last_activity_at=_parse_dt(c.get("last_activity_at") or c["requirement_date"]),
            source_message_ids=json.dumps(c.get("source_message_ids") or [], ensure_ascii=False),
            merge_count=c.get("merge_count") or 0,
        )
        db.add(r); db.flush()
        restored += 1
    db.commit()
    print(f"[4] 需求恢复: {restored}")

    # ===== 5) 附件从 11-05 备份恢复（rematch 消息 id）=====
    att_rows = backup.execute("select * from wechat_attachments").fetchall()
    acols = att_rows[0].keys() if att_rows else []
    msg_map = {m.source_message_id: m.id for m in db.scalars(select(WechatMessage)).all()}
    att_restored = 0
    for row in att_rows:
        d = {k: row[k] for k in acols}
        mid = msg_map.get(d.get("source_message_id") or "")
        if mid is None:
            continue
        d["message_id"] = mid
        a = WechatAttachment(**{k: d[k] for k in d if k in {c.name for c in WechatAttachment.__table__.columns} and d[k] is not None})
        db.add(a); att_restored += 1
    db.commit()
    print(f"[5] 附件恢复: {att_restored}")

    # ===== 6) 附件-需求链接（从备份）=====
    link_rows = backup.execute("select * from requirement_attachment_links").fetchall()
    lcols = link_rows[0].keys() if link_rows else []
    lc_restored = 0
    for row in link_rows:
        d = {k: row[k] for k in lcols}
        link = RequirementAttachmentLink(**{k: d[k] for k in d if k in {c.name for c in RequirementAttachmentLink.__table__.columns} and d[k] is not None})
        db.add(link); lc_restored += 1
    db.commit()
    print(f"[6] 附件链接恢复: {lc_restored}")

    db.close()
    backup.close()


def _t_count(t): ...
def _t_clear(t): ...
def _t_group_by_name(name): ...
def _parse_dt(s): ...
def sqlite3_connect_ro(p): ...

main()
