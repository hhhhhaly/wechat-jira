"""业务实体提取与锚定。

规则（按真实消息归纳，2026-10 校验）：
- 同类型同实体 → 同一需求讨论的强信号（合并佐证）
- 同类型不同实体 → 不同业务对象 → 否决合并（即使文本高度相似）
"""
from __future__ import annotations

import re

ENTITY_PATTERNS = {
    "工单号": re.compile(r"\bTSP\d{8,}\b", re.IGNORECASE),
    "物料号": re.compile(r"\b\d{3}-\d{5}-[0-9A-Za-z]+(?:-[0-9A-Za-z]+)*\b"),
    "JOB名": re.compile(r"\bZ[A-Z]{2,}_[A-Z][A-Z0-9_]{2,}\b"),
    "库位": re.compile(r"\b[0-9A-Z]{1,4}-[0-9A-Z]{2,3}-[0-9A-Z]{2,3}\b"),
}


def extract_entities(text: str | None) -> dict[str, set[str]]:
    """从文本提取业务实体：{类型: {值集合}}，值统一大写以便比较。"""
    if not text:
        return {}
    out: dict[str, set[str]] = {}
    for name, pattern in ENTITY_PATTERNS.items():
        values = {m.group(0).upper() for m in pattern.finditer(text)}
        if values:
            out[name] = values
    return out


def entity_veto(left_text: str | None, right_text: str | None) -> str | None:
    """同类型实体集合不相交 → 不同业务对象，返回否决原因；否则 None。"""
    left_entities = extract_entities(left_text)
    right_entities = extract_entities(right_text)
    for etype in sorted(set(left_entities) & set(right_entities)):
        left_vals, right_vals = left_entities[etype], right_entities[etype]
        if left_vals and right_vals and not (left_vals & right_vals):
            return f"{etype}不同（{sorted(left_vals)[0]} ≠ {sorted(right_vals)[0]}）"
    return None


def shared_entity_values(left_text: str | None, right_text: str | None) -> list[str]:
    """双方共同出现的实体值（合并佐证），格式 '类型:值'。"""
    left_entities = extract_entities(left_text)
    right_entities = extract_entities(right_text)
    shared: list[str] = []
    for etype in sorted(set(left_entities) & set(right_entities)):
        for value in sorted(left_entities[etype] & right_entities[etype]):
            shared.append(f"{etype}:{value}")
    return shared
