import json, re
from sqlalchemy import select
from app.db import SessionLocal
from app.models import Requirement, WechatMessage
from app.services import repair_requirement_dates

with SessionLocal() as db:
    # ① 日期矫正（只提前、取最早）
    repaired = repair_requirement_dates(db)
    db.commit()
    print(f"① 日期矫正：{repaired} 行")

    rows = db.scalars(select(Requirement).order_by(Requirement.id)).all()
    msg_time = {}
    for r in rows:
        try:
            ids = json.loads(r.source_message_ids or "[]")
        except Exception:
            ids = []
        times = []
        for sid in ids:
            m = db.scalar(select(WechatMessage).where(WechatMessage.source_message_id == sid))
            if m is not None:
                times.append(m.message_time)
        # ② last_activity 下限 = 来源消息最晚时间
        if times:
            latest = max(times)
            if r.last_activity_at is None or latest > r.last_activity_at:
                r.last_activity_at = latest
        if times:
            earliest = min(times)
            if earliest < r.requirement_date:
                r.requirement_date = earliest
            if r.first_reported_at is None or earliest < r.first_reported_at:
                r.first_reported_at = earliest
    db.commit()
    print("② last_activity / first_reported 下限修复完成")

    # ③ 严格按 (requirement_date, id) 重排
    ordered = sorted(rows, key=lambda r: (r.requirement_date, r.id))
    mapping = {}  # old_ticket_number -> new_ticket_number
    for new_num, r in enumerate(ordered, start=1):
        if r.ticket_number is not None and r.ticket_number != new_num:
            mapping[r.ticket_number] = new_num
    # 两阶段替换，避免级联覆盖
    token_map = {old: f"⟦N{old}⟧" for old in mapping}
    def rewrite(text):
        if not text:
            return text
        for old, tok in token_map.items():
            text = text.replace(f"#{old}", tok)
        for old, tok in token_map.items():
            text = text.replace(tok, f"#{mapping[old]}")
        return text

    changed = 0
    for r in rows:
        fields = {}
        for f in ("decision_note", "merge_reason"):
            new_text = rewrite(getattr(r, f))
            if new_text != getattr(r, f):
                fields[f] = new_text
        # 描述里的灰区标记（待确认：可能与需求单 #N 相关）单独重写
        if r.problem_description:
            m = re.search(r"（待确认：可能与需求单? ?#(\d+) 相关）", r.problem_description)
            if m and int(m.group(1)) in mapping:
                old_n, new_n = int(m.group(1)), mapping[int(m.group(1))]
                r.problem_description = r.problem_description.replace(f"#{old_n} 相关）", f"#{new_n} 相关）")
                fields["problem_description"] = r.problem_description
        if fields:
            for f, v in fields.items():
                setattr(r, f, v)
            changed += 1
    for new_num, r in enumerate(ordered, start=1):
        r.ticket_number = new_num
    db.commit()
    print(f"③ 重排完成：{len(ordered)} 条；改写引用 {changed} 行；映射 {len(mapping)} 个号变更")
    # 验证
    bad = 0
    prev = None
    for r in ordered:
        if r.ticket_number is None or (prev is not None and r.requirement_date < prev):
            bad += 1
        prev = r.requirement_date
    print(f"验证：序号严格按时间递增，异常 {bad} 行")
    inv = db.execute(select(Requirement)).scalars().all()
    bad2 = sum(1 for r in inv if r.first_reported_at and r.last_activity_at and r.first_reported_at > r.last_activity_at)
    print(f"验证：首次提出>最近活动 的行 = {bad2}")
    r43 = db.scalar(select(Requirement).where(Requirement.ticket_number == None.order_by())) if False else None
