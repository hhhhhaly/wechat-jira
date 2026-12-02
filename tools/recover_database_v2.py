"""生产库结构化恢复 v2：
  群(8) → 名册(contact.db) → 消息(wxkey重摄取,评估关闭) → 需求(cases JSONL 167)
  → 附件(11-05备份81,按source_message_id重挂) → 候选链接重跑 → 显示名清扫
执行：PYTHONPATH=. .venv/bin/python tools/recover_database_v2.py
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os_env = __import__("os").environ
os_env["LLM_BASE_URL"] = ""          # 结构恢复不调 LLM（零成本、确定性）
os_env["ACCESS_OPERATOR_CODE"] = ""  # 直写 DB，无门禁
os_env["ACCESS_TRIAL_CODE"] = ""

import hashlib
import sqlite3

from sqlalchemy import select

from sqlalchemy import text

from app.db import SessionLocal
from app.llm import Extraction, RequirementExtractor
from app.models import (
    Group, GroupMember, MessageContext, Requirement, RequirementAttachmentLink,
    WechatAttachment, WechatMessage,
)

BASELINE = ROOT / "storage/backups/recovery_20261113/baseline_20261105.db"


async def _noop_extract(self, *a, **k):
    return Extraction(False, [], summary="恢复模式：识别关闭")


def rows_of(conn, q):
    conn.row_factory = sqlite3.Row
    return [dict(r) for r in conn.execute(q).fetchall()]


def main():
    db = SessionLocal()

    print("[1] 恢复前快照:", db.execute(text("select count(*) from requirements")).scalar(), "需求")

    # ===== 1) 群定义（8 个，保留原 id）=====
    bconn = sqlite3.connect(f"file:{BASELINE}?mode=ro", uri=True)
    bconn.row_factory = sqlite3.Row
    for row in rows_of(bconn, "select * from wechat_groups order by id"):
        g = db.get(Group, row["id"]) or Group(id=row["id"])
        g.wechat_group_id = row["wechat_group_id"]
        g.group_name = row["group_name"]
        g.enabled = bool(row["enabled"])
        db.merge(g)
    db.commit()
    print("[1] 群恢复:", db.execute(text("select count(*) from wechat_groups")).scalar())

    # ===== 2) 名册（contact.db 权威昵称，覆盖全部房间）=====
    from app.services import sync_group_rosters_from_contact
    print("[2] 名册:", sync_group_rosters_from_contact(db))

    # ===== 3) 消息全量重摄取（connector 重放解密库；评估已打补丁关闭）=====
    from app.mac_wxkey_connector import WxKeyConnector
    conn_c = WxKeyConnector()
    db.execute(text("delete from group_ingestion_states")); db.commit()
    r = conn_c.backfill(days=None, limit=None)
    print("[3] 消息重摄取:", r)

    # ===== 4) 需求从 cases JSONL（167 全字段快照，原 id/单号/提出人）=====
    cases = [json.loads(line) for line in (ROOT / "evals/cases_20261112.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    groups_by_name = {g.group_name: g for g in db.scalars(select(Group)).all()}
    import datetime as _dt

    def pdt(s):
        if not s:
            return None
        s = s.replace("T", " ")[:19]
        try:
            return _dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None

    n = 0
    for c in cases:
        g = groups_by_name.get(c["group"])
        if g is None:
            continue
        first_src = (c.get("messages") or [{}])[0]
        mt = pdt(first_src.get("time")) or pdt(c["requirement_date"]) or _dt.datetime(2026, 11, 5)
        fr_desc = c["final_requirement"]["description"]
        ctx = MessageContext(group_id=g.id, trigger_customer_id="recover",
                             first_message_time=mt, last_message_time=mt,
                             message_count=1, status="closed")
        db.add(ctx); db.flush()
        ticket = c["case_id"].replace("REQ-", "")
        now = _dt.datetime.utcnow()
        r = Requirement(
            ticket_number=int(ticket) if ticket.isdigit() else None,
            context_id=ctx.id, problem_description=fr_desc,
            factory="工厂A", department="", confidence=0.85,
            requirement_type="requirement_candidate", category="new_requirement",
            jira_issue_type="New Feature", urgency="medium", missing_information="",
            trigger_text=first_src.get("content") or fr_desc,
            internal_reply_ids="[]", source_message_ids="[]",
            context_summary="", merge_reason="", decision_note="结构化恢复：cases JSONL",
            user_name=(c.get("messages") or [{}])[0].get("sender") or "未知",
            status=c["final_requirement"]["status"],
            requirement_date=mt,
            first_reported_at=mt,
            last_activity_at=max((pdt(m.get("time")) for m in c.get("messages") or [] if m.get("time")), default=mt) or mt,
            merge_count=c.get("merge_count") or 0,
            created_at=now, updated_at=now,
        )
        db.merge(r)
        n += 1
    db.commit()
    print(f"[4] 需求恢复: {n}")

    # ===== 5) 附件从 11-05 备份（按 source_message_id 重挂消息）=====
    att_rows = rows_of(bconn, "select * from wechat_attachments")
    acols = set(WechatAttachment.__table__.columns.keys())
    old_msg_src = {m["id"]: m["source_message_id"] for m in rows_of(bconn, "select id, source_message_id from wechat_messages")}
    new_msg_by_src = {m.source_message_id: m for m in db.scalars(select(WechatMessage)).all()}
    a_restored = 0
    import datetime as _dt2

    def _pdt(v):
        if isinstance(v, _dt2.datetime):
            return v
        if isinstance(v, str) and v:
            try:
                return _dt2.datetime.fromisoformat(v.replace("T", " ")[:26])
            except Exception:
                return None
        return None

    for d in att_rows:
        mid = new_msg_by_src.get(old_msg_src.get(d["message_id"]))
        if mid is None:
            continue
        d = dict(d)
        d["message_id"] = mid.id
        for dk in ("created_at", "updated_at"):
            if isinstance(d.get(dk), str) and d[dk]:
                try:
                    d[dk] = _dt2.datetime.fromisoformat(d[dk].replace("T", " ")[:26])
                except Exception:
                    d[dk] = None
        a = WechatAttachment(**{k: d[k] for k in d if k in acols and d[k] is not None})
        db.merge(a)
        a_restored += 1
    db.commit()
    print(f"[5] 附件恢复: {a_restored}")

    # ===== 6) 附件-需求链接：重跑证据匹配（不恢复旧链接，按内容重建）=====
    from app.services import rebuild_requirement_attachment_candidates
    total_links = 0
    for r in db.scalars(select(Requirement)).all():
        res = rebuild_requirement_attachment_candidates(db, r)
        total_links += sum(res.values()) if isinstance(res, dict) else 0
    db.commit()
    print(f"[6] 附件候选重跑: {total_links}")

    # ===== 7) 显示名清扫（sender_name/user_name == 原始 ID → 群昵称）=====
    nick_by_user = {}
    for g in db.scalars(select(Group)).all():
        pass
    from app.mac_wxkey_connector import WxKeyConnector
    try:
        rooms = WxKeyConnector().contact_room_nicknames()
        for room_map in rooms.values():
            for user, nick in room_map.items():
                nick_by_user.setdefault(user, nick)
    except Exception:
        pass
    fixed_msg = 0
    for m in db.scalars(select(WechatMessage)).all():
        if (m.sender_name or "") == (m.sender_id or "") and m.sender_id:
            nick = nick_by_user.get(m.sender_id)
            if nick:
                m.sender_name = nick
                fixed_msg += 1
    db.commit()
    print(f"[7] 显示名清扫: 消息 {fixed_msg}")

    # ===== 8) 终验 =====
    print("[8] 终验:",
          "需求", db.execute(text("select count(*) from requirements")).scalar(),
          "| 消息", db.execute(text("select count(*) from wechat_messages")).scalar(),
          "| 附件", db.execute(text("select count(*) from wechat_attachments")).scalar())
    db.close()
    bconn.close()


if __name__ == "__main__":
    main()
