"""golden eval compare 纯函数回归（不触库、不调 LLM）。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
from replay_eval import compare  # noqa: E402


ANCHORS = {
    "must_exist_standalone": [{"keyword": "440-10136", "topic": "t1"}],
    "must_not_coexist_in_one_description": [["440-10136", "Order number"]],
    "hard_rules": {
        "no_pipe_concatenation": True,
        "ticket_number_strictly_time_ordered": True,
        "first_reported_lte_last_activity": True,
    },
}


def _req(num, date, desc, first=None, last=None):
    return {"ticket_number": num, "requirement_date": date,
            "first_reported_at": first or date, "last_activity_at": last or date,
            "problem_description": desc}


def test_compare_passes_on_clean_split():
    reqs = [
        _req(1, "2026-11-05 03:31", "客户反馈物料440-10136上传成功后PDA没有生成任务"),
        _req(2, "2026-11-05 06:46", "客户反映PDA任务编号与接口返回的Order number无关联性"),
    ]
    report = compare(reqs, {"requirements": []}, ANCHORS)
    assert report["pass"] is True


def test_compare_fails_on_pipe_concatenation():
    reqs = [_req(1, "2026-11-05 03:31", "A | B")]
    report = compare(reqs, {"requirements": []}, ANCHORS)
    assert report["pass"] is False


def test_compare_fails_when_anchors_coalesce():
    reqs = [_req(1, "2026-11-05 03:31",
                 "440-10136 上传成功后 PDA 无任务，且与 Order number 无关联，需排查")]
    report = compare(reqs, {"requirements": []}, ANCHORS)
    assert report["pass"] is False
    assert any("并入同一描述" in f for f in report["failures"])


def test_compare_fails_on_inverted_dates_and_order():
    reqs = [
        _req(1, "2026-11-05 03:31", "客户反馈物料440-10136上传成功后PDA没有生成任务",
             first="2026-11-06 00:00", last="2026-11-05 00:00"),
        _req(2, "2026-11-04 00:00", "客户反映PDA任务编号与接口返回的Order number无关联性"),
    ]
    report = compare(reqs, {"requirements": []}, ANCHORS)
    assert report["pass"] is False
    assert any("早于前一号" in f for f in report["failures"])
    assert any("首次提出晚于最近活动" in f for f in report["failures"])
