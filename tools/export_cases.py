"""导出确认案例 JSONL：大模型学习的结构化语料。

每行一个案例：
  {group, messages:[{sender,content,time}], initial_extraction, final_requirement, feedback, confirmed}

用法：
  PYTHONPATH=. .venv/bin/python tools/export_cases.py --out evals/cases_20261112.jsonl [--min-date 2026-10-01] [--mask]
"""
import argparse
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def mask(text: str) -> str:
    return text


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "wechat_requirements.db"))
    ap.add_argument("--out", default=str(ROOT / "evals/cases_export.jsonl"))
    ap.add_argument("--min-date", default="")
    ap.add_argument("--mask", action="store_true", help="人名→编号（单号/物料保留）")
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    con.row_factory = sq_Row = sqlite3.Row
    reqs = con.execute("""
        select r.id, r.ticket_number, r.user_name, r.problem_description, r.status,
               r.source_message_ids, r.merge_count, r.requirement_date, g.group_name
        from requirements r
        join message_contexts c on c.id = r.context_id
        join wechat_groups g on g.id = c.group_id
        where r.requirement_type not in ('noise','confirmation','user_error')
        order by r.requirement_date""").fetchall()

    out_lines = []
    for r in reqs:
        if args.min_date and r["requirement_date"] < args.min_date:
            continue
        src_ids = json.loads(r["source_message_ids"] or "[]")
        messages = []
        placeholders = {}
        for i, sid in enumerate(src_ids):
            m = con.execute("select sender_name, message_time, content from wechat_messages where source_message_id=?", (sid,)).fetchone()
            if m:
                name = m["sender_name"]
                if args.mask:
                    placeholders.setdefault(name, f"客户{chr(65 + len(placeholders))}")
                    name = placeholders[name]
                messages.append({"sender": name, "content": m["content"], "time": m["message_time"]})
        fb = [dict(row) for row in con.execute(
            "select tag, note, created_by from requirement_feedback where requirement_id=?", (r["id"],))]
        llm = con.execute("""
            select l.response_json from llm_calls l
            where l.context_id = (select context_id from requirements where id=?)
            order by l.id limit 1""", (r["id"],)).fetchone()
        initial = None
        if llm and llm["response_json"]:
            try:
                initial = json.loads(llm["response_json"])
            except Exception:
                initial = None
        out_lines.append({
            "case_id": f"REQ-{r['ticket_number'] or r['id']}",
            "group": r["group_name"],
            "confirmed": r["status"] == "confirmed",
            "messages": messages,
            "initial_extraction": initial,
            "final_requirement": {
                "description": r["problem_description"],
                "status": r["status"], "merge_count": r["merge_count"],
            },
            "feedback": fb,
        })
    con.close()

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as f:
        for line in out_lines:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    confirmed = sum(1 for x in out_lines if x["confirmed"])
    print(f"导出 {len(out_lines)} 条案例 → {out}（confirmed {confirmed}）")


class sq_Row:
    pass


# sqlite3.Row 兼容：直接用 tuple 下标
def _row_get(row, key):
    return row[key]


if __name__ == "__main__":
    main()
