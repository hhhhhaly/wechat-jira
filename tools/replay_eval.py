"""需求切分 golden eval：副本库全量回放 + 与基线对比。

用法：
  PYTHONPATH=. .venv/bin/python tools/replay_eval.py            # 本地规则快速冒烟（不调 LLM）
  PYTHONPATH=. .venv/bin/python tools/replay_eval.py --llm      # 走 .env 的 LLM（真实门禁，约 30-60 分钟）
  加 --report-only 则只出报告不因失败改退出码

硬检查（anchors.json）：锚点独立成单、禁同描述共存对、无 " | " 拼接、
单号严格时间序、首次提出 <= 最近活动。
"""
import argparse
import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "evals/requirements_split/baseline.json"
ANCHORS = ROOT / "evals/requirements_split/anchors.json"


def compare(replay_reqs: list[dict], baseline: dict, anchors: dict) -> dict:
    """纯函数：对比回放结果与基线/锚点，返回报告 dict（可单测）。"""
    report: dict = {"pass": True, "failures": [], "info": {}}
    descs = [(r.get("ticket_number"), r.get("problem_description") or "") for r in replay_reqs]

    def fail(msg: str):
        report["pass"] = False
        report["failures"].append(msg)

    rules = anchors.get("hard_rules", {})
    if rules.get("no_pipe_concatenation"):
        pipes = [num for num, d in descs if " | " in d]
        if pipes:
            fail(f"存在拼接描述：{pipes}")
    if rules.get("ticket_number_strictly_time_ordered"):
        nums = sorted(replay_reqs, key=lambda r: r["ticket_number"])
        prev = None
        for r in nums:
            d = r["requirement_date"]
            if prev is not None and d < prev:
                fail(f"单号 #{r['ticket_number']} 日期({d}) 早于前一号({prev})")
            prev = d
    if rules.get("first_reported_lte_last_activity"):
        bad = [r["ticket_number"] for r in replay_reqs
               if r.get("first_reported_at") and r.get("last_activity_at")
               and r["first_reported_at"] > r["last_activity_at"]]
        if bad:
            fail(f"首次提出晚于最近活动：{bad}")

    for item in anchors.get("must_exist_standalone", []):
        hit = [num for num, d in descs if item["keyword"].lower() in d.lower()]
        if not hit:
            fail(f"锚点缺失：{item['topic']}（{item['keyword']}）")
        report["info"][item["keyword"]] = hit

    for pair in anchors.get("must_not_coexist_in_one_description", []):
        for num, d in descs:
            low = d.lower()
            if all(k.lower() in low for k in pair):
                fail(f"锚点 {pair} 被并入同一描述（需求 #{num}）")

    report["info"]["baseline_count"] = len(baseline.get("requirements", []))
    report["info"]["replay_count"] = len(replay_reqs)
    return report


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--llm", action="store_true", help="走 .env 的 LLM（默认本地规则冒烟）")
    ap.add_argument("--source-db", default=str(ROOT / "wechat_requirements.db"))
    ap.add_argument("--baseline", default=str(BASELINE))
    ap.add_argument("--anchors", default=str(ANCHORS))
    ap.add_argument("--report-only", action="store_true", help="只出报告，不改退出码")
    args = ap.parse_args()

    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
    anchors = json.loads(Path(args.anchors).read_text(encoding="utf-8"))

    tmp = Path(tempfile.mkdtemp(prefix="req_eval_"))
    eval_db = tmp / "eval.db"
    src = sqlite3.connect(f"file:{args.source_db}?mode=ro", uri=True)
    dst = sqlite3.connect(eval_db)
    src.backup(dst)
    dst.close(); src.close()

    os.environ["DATABASE_URL"] = f"sqlite:///{eval_db}"
    os.environ["OBSIDIAN_ENABLED"] = "false"
    if not args.llm:
        os.environ["LLM_BASE_URL"] = ""
        os.environ["EMBEDDING_MODEL"] = ""
    else:
        env_llm = (ROOT / ".env").read_text(encoding="utf-8") if (ROOT / ".env").exists() else ""
        for line in env_llm.splitlines():
            if line.startswith("LLM_BASE_URL=") or line.startswith("LLM_API_KEY=") or line.startswith("LLM_MODEL="):
                k, _, v = line.partition("=")
                os.environ.setdefault(k, v)

    sys.path.insert(0, str(ROOT))
    import asyncio

    from app.db import SessionLocal
    from app.services import rebuild_requirements

    with SessionLocal() as db:
        result = asyncio.run(rebuild_requirements(db))
    print(f"[eval] 回放结果：{result}")

    with SessionLocal() as db:
        from sqlalchemy import select
        from app.models import Requirement, WechatMessage
        # 生产惯例归一化：日期矫正（只提前）→ last_activity 下限 → 按时间重排单号。
        # 与 scripts/renumber_by_date.py 保持一致，之后才做断言检查。
        from app.services import repair_requirement_dates
        repair_requirement_dates(db)
        db.commit()
        rows = db.scalars(select(Requirement)).all()
        for r in rows:
            try:
                ids = json.loads(r.source_message_ids or "[]")
            except Exception:
                ids = []
            times = [m.message_time for m in db.scalars(
                select(WechatMessage).where(WechatMessage.source_message_id.in_(ids) if ids else WechatMessage.source_message_id.is_(None))
            ).all()] if ids else []
            if times:
                if min(times) < r.requirement_date:
                    r.requirement_date = min(times)
                if r.first_reported_at is None or min(times) < r.first_reported_at:
                    r.first_reported_at = min(times)
                if max(times) > (r.last_activity_at or r.requirement_date):
                    r.last_activity_at = max(times)
        db.commit()
        ordered = sorted(rows, key=lambda r: (r.requirement_date, r.id))
        for new_num, r in enumerate(ordered, start=1):
            r.ticket_number = new_num
            r.first_reported_at = r.requirement_date
        db.commit()
        replay = [
            {"ticket_number": r.ticket_number, "requirement_date": r.requirement_date,
             "first_reported_at": r.first_reported_at, "last_activity_at": r.last_activity_at,
             "problem_description": r.problem_description}
            for r in db.scalars(select(Requirement).order_by(Requirement.requirement_date)).all()
        ]

    report = compare(replay, baseline, anchors)
    print(json.dumps(report, ensure_ascii=False, indent=1))
    shutil.rmtree(tmp, ignore_errors=True)
    if not args.report_only and not report["pass"]:
        return 1
    return 0


if __name__ == "__main__":
    import os
    sys.exit(main())
