"""Requirement direction categories and their mapping to Jira issue types."""

from __future__ import annotations

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class RequirementCategory:
    key: str
    label: str
    jira_issue_type: str
    aliases: tuple[str, ...]


CATEGORIES: tuple[RequirementCategory, ...] = (
    RequirementCategory("bug_fix", "Bug修复", "Fault", ("bug", "缺陷", "故障", "报错", "异常", "错误")),
    RequirementCategory("enhancement", "功能优化", "Improvement", ("优化", "改进", "体验优化", "调整", "增强")),
    RequirementCategory("new_requirement", "新需求", "New Feature", ("新功能", "新增", "增加", "需求")),
    RequirementCategory("operation_issue", "操作问题", "Normal Support", ("操作", "怎么操作", "如何操作", "使用问题", "流程问题", "咨询")),
    RequirementCategory("configuration_issue", "配置问题", "Normal Support", ("配置", "设置", "参数", "权限", "属性配置")),
    RequirementCategory("data_issue", "数据问题", "Normal Support", ("数据", "数据不一致", "脏数据", "数据异常", "库存数据")),
)

CATEGORIES_BY_KEY = {item.key: item for item in CATEGORIES}
CATEGORIES_BY_LABEL = {item.label: item for item in CATEGORIES}
DEFAULT_CATEGORY = CATEGORIES_BY_KEY["new_requirement"]


def normalize_requirement_category(value: object) -> str:
    raw = str(value or "").strip()
    key = re.sub(r"[\s\-]+", "_", raw.lower())
    if key in CATEGORIES_BY_KEY:
        return key
    if raw in CATEGORIES_BY_LABEL:
        return CATEGORIES_BY_LABEL[raw].key
    lowered = raw.lower()
    for item in CATEGORIES:
        if lowered == item.key.lower() or raw == item.label or raw.lower() in [alias.lower() for alias in item.aliases]:
            return item.key
    return DEFAULT_CATEGORY.key


def category_label(key: object) -> str:
    return CATEGORIES_BY_KEY.get(normalize_requirement_category(key), DEFAULT_CATEGORY).label


def jira_issue_type_for_category(key: object) -> str:
    return CATEGORIES_BY_KEY.get(normalize_requirement_category(key), DEFAULT_CATEGORY).jira_issue_type


def infer_requirement_category(text: object) -> str:
    """Fallback classification when an old/failed LLM response has no category."""
    value = re.sub(r"\s+", "", str(text or ""))
    rules = [
        ("configuration_issue", ("配置", "设置", "参数", "权限")),
        ("data_issue", ("数据不一致", "脏数据", "数据异常", "数据错误", "数据")),
        ("bug_fix", ("报错", "错误", "异常", "失败", "卡住", "停摆", "未同步", "没同步", "未产生", "没产生", "未回传", "没回传", "bug")),
        ("operation_issue", ("怎么操作", "如何操作", "操作路径", "操作流程", "怎么用", "如何使用", "咨询", "在哪里看", "哪里配置")),
        ("enhancement", ("优化", "改进", "体验", "调整", "更改", "变更")),
        ("new_requirement", ("新增", "增加", "希望支持", "能否支持", "需要支持", "新需求", "希望实现", "需求")),
    ]
    for key, words in rules:
        if any(word.lower() in value.lower() for word in words):
            return key
    return DEFAULT_CATEGORY.key
