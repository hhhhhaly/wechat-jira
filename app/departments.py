"""Canonical WeChat requirement departments."""

from __future__ import annotations

import re


DEPARTMENTS: tuple[str, ...] = (
    "销售",
    "采购",
    "MC 发料组",
    "财务",
    "IT",
    "MFG",
    "金桥MC",
    "仓库",
)

# No hidden default. If evidence does not identify a department, leave blank
# instead of putting every unclear requirement under MFG.
DEFAULT_DEPARTMENT = ""


def normalize_department(value: object) -> str:
    """Accept only the eight canonical department labels."""
    raw = str(value or "").strip()
    return raw if raw in DEPARTMENTS else ""


def infer_department(text: object) -> str:
    """Infer a department only from explicit business-owner evidence."""
    value = re.sub(r"\s+", "", str(text or "")).lower()
    if not value:
        return ""

    rules = [
        ("金桥MC", ("金桥mc", "金桥发料")),
        ("MC 发料组", ("mc发料组", "发料组", "物料控制")),
        ("仓库", ("仓库", "库房", "仓储")),
        ("财务", ("财务", "会计", "发票")),
        ("采购", ("采购", "purchasing", "procurement")),
        ("销售", ("销售", "sales")),
        ("IT", ("it部门", "it部", "it组", "it权限", "it同事")),
        ("MFG", ("mfg部门", "生产部门", "生产部", "车间", "现场作业", "pda作业")),
    ]
    for label, keywords in rules:
        if any(keyword.lower() in value for keyword in keywords):
            return label
    return ""
