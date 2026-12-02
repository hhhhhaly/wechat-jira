"""Canonical Jira ticket statuses and safe local status-transition detection."""

from __future__ import annotations

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class TicketStatus:
    key: str
    jira_name: str
    label: str
    aliases: tuple[str, ...]


STATUS_DEFINITIONS: tuple[TicketStatus, ...] = (
    TicketStatus("new", "New", "新增", ("新建", "新单")),
    TicketStatus("waiting_for_support", "Waiting for support", "待处理", ("等待支持", "等待处理", "待支持", "尽快处理", "帮忙看下", "看下这个问题", "协助排查")),
    TicketStatus("in_progress", "In progress", "处理中", ("进行中", "开始处理", "处理中", "正在处理", "排查中", "我看一下", "我看下", "看一下", "正在看", "我们在看", "我们看", "debug", "Debug", "打了个断点", "打好断点", "正在排查", "处理一下", "我们测试看看", "在测试环境")),
    TicketStatus("resolved", "Resolved", "已完成", ("已解决", "解决了", "处理完成", "已完成", "已完成处理", "修复完成", "测试通过", "测试通过了", "调整好", "调整好了", "已调整", "已修复", "已经修复", "搞定了", "已处理完成")),
    TicketStatus("cancelled", "Cancelled", "已取消", ("已经取消", "己取消", "工单取消", "取消工单", "cancelled")),
    TicketStatus(
        "awaiting_user_approval_for_transporting",
        "Awaiting user approval for transporting",
        "待用户审批上传",
        ("等待用户审批上传", "待用户审批后上传", "等待用户审批后上传"),
    ),
    TicketStatus("waiting_for_issue_recur", "Waiting for issue recur", "待再现问题", ("等待问题再现", "等待复现", "待复现", "观察是否复现", "先观察一下", "后面观察一下", "下次再发生再看")),
    TicketStatus("waiting_for_customer_response", "Waiting for customer response", "待客户回复", ("等待客户回复", "等客户回复", "待顾客回复", "等你确认", "等用户确认", "麻烦回复", "等反馈", "等待反馈")),
    TicketStatus("waiting_for_transporting_to_p", "Waiting for transporting to P", "待传P", ("等待传P", "等待上传P", "待上传P", "节后传P", "后续传P", "准备传P", "准备上传P")),
    TicketStatus("waiting_for_customer_test", "Waiting for customer test", "待用户测试", ("等待用户测试", "等用户测试", "待客户测试", "等待客户测试", "你也可以测测", "你可以测试", "麻烦你测试", "请你测试")),
    TicketStatus("already_transported_to_p", "Already transported to P", "已经传P", ("已经上传P", "已经传P", "己经传P", "已传P", "己传P", "已上传P", "己上传P", "已经运输到P")),
)

STATUSES_BY_KEY: dict[str, TicketStatus] = {item.key: item for item in STATUS_DEFINITIONS}
STATUSES_BY_JIRA_NAME: dict[str, TicketStatus] = {
    item.jira_name.lower(): item for item in STATUS_DEFINITIONS
}

# Cheap gate first: only messages with these cues are sent to the LLM. This
# prevents ordinary chat from causing a status-classification API call.
_STATUS_CUES = re.compile(
    r"(?is)(?:状态|工单|处理|处理中|处理完|已完成|已解决|解决|解决了|取消|排查|看下|看一下|看看|正在看|"
    r"debug|断点|传\s*p|上传\s*p|审批|再现|复现|观察|客户回复|用户测试|客户测试|测试通过|测试通过了|测测|"
    r"调整好|调整好了|已调整|修复|搞定|support|progress|resolved|cancelled|waiting\s+for|already\s+transported)"
)
_JIRA_KEY = re.compile(r"\b(?P<key>[A-Z][A-Z0-9]+-\d+)\b")


@dataclass(frozen=True)
class StatusDetection:
    status: TicketStatus
    confidence: float
    matched_text: str


def normalize_status_key(value: str | None) -> str | None:
    raw = (value or "").strip()
    key = re.sub(r"[\s\-]+", "_", raw.lower())
    if key in STATUSES_BY_KEY:
        return key
    definition = STATUSES_BY_JIRA_NAME.get(raw.lower())
    return definition.key if definition else None


_STAFF_RESOLVED_POSITIVE_RE = re.compile(
    r"(?is)(?:"
    r"问题\s*(?:已经|已)?\s*解决了?"
    r"|(?:已经|已)\s*解决了?"
    r"|(?:问题|工单)?\s*(?:已经|已)?\s*完成了?"
    r"|(?:已经|已)?\s*修复(?:完成|好了?|了)?"
    r"|(?:已经|已)?\s*处理完成"
    r"|测试\s*通过了?"
    r"|\b(?:issue|problem)\s+is\s+resolved\b"
    r"|\bresolved\b"
    r")"
)
_STAFF_RESOLVED_NEGATIVE_RE = re.compile(
    r"(?is)(?:还没|尚未|暂未|没有|未|不能|无法|不用|不要)\s*(?:完全\s*)?"
    r"(?:解决|修复|处理|完成|关闭)"
)


def is_internal_sender(sender_role: str | None) -> bool:
    return (sender_role or "").strip().lower() in {"internal", "staff", "support", "supporter"}


def staff_confirms_resolved(sender_role: str | None, content: str | None) -> bool:
    """Hard gate for Resolved: only an internal/staff explicit confirmation passes.

    This is intentionally stricter than general status inference.  A customer
    saying "好的" or even describing a fix cannot move the ticket to Resolved;
    an internal/staff message must explicitly state completion/resolution.
    """
    if not is_internal_sender(sender_role):
        return False
    value = content or ""
    positive = bool(_STAFF_RESOLVED_POSITIVE_RE.search(value))
    negative = bool(_STAFF_RESOLVED_NEGATIVE_RE.search(value))
    return positive and not negative


def has_status_cue(text: str | None) -> bool:
    return bool(_STATUS_CUES.search(text or ""))


def find_jira_keys(text: str | None) -> list[str]:
    return list(dict.fromkeys(match.group("key") for match in _JIRA_KEY.finditer(text or "")))


def detect_status(text: str | None) -> StatusDetection | None:
    """Explicit fallback used when the LLM is unavailable or fails."""
    value = re.sub(r"\s+", " ", (text or "").strip())
    if not value:
        return None
    candidates: list[tuple[float, int, int, TicketStatus, str]] = []
    for definition in STATUS_DEFINITIONS:
        phrases = (definition.label, definition.jira_name, *definition.aliases)
        for phrase in phrases:
            pattern = re.compile(re.escape(phrase), re.I)
            match = pattern.search(value)
            if not match:
                continue
            phrase_len = len(phrase)
            prefix = value[max(0, match.start() - 16) : match.start()]
            negative = re.search(r"(?:还没有|尚未|暂未|未|没有|不用|不要)$", prefix)
            if negative:
                continue
            if phrase.lower() == definition.jira_name.lower() or value == phrase:
                strength = 0.98
            elif re.search(r"(?:状态|工单|当前|确认|更新|改为|改成|已经|已|己)[：:，,\s]*\s*$", prefix) or re.search(r"\b[A-Z][A-Z0-9]+-\d+\s*$", prefix):
                strength = 0.92
            elif phrase in definition.aliases:
                # Curated aliases are operational statements from real chats.
                strength = 0.92
            else:
                # Uncurated/long official text should not accidentally win over
                # an exact label; the LLM may still evaluate surrounding context.
                strength = min(0.68, 0.55 + phrase_len / 50)
            candidates.append((strength, phrase_len, match.start(), definition, match.group(0)))
    if not candidates:
        return None
    confidence, _, _, definition, matched = max(candidates, key=lambda item: (item[0], item[1], -item[2]))
    return StatusDetection(definition, confidence, matched)


def status_payload() -> list[dict[str, str]]:
    return [
        {"key": item.key, "jira_name": item.jira_name, "label": item.label}
        for item in STATUS_DEFINITIONS
    ]
