"""Integration with the local JIRA-main service.

The collector deliberately does not store Atlassian credentials. JIRA-main
continues to own those credentials and exposes its authenticated API on the
local machine.
"""

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import Settings, get_settings
from .models import GroupMember, JiraStaffAccount, MessageContext, Requirement, RequirementJiraLink, WechatMessage
from .requirement_categories import category_label, normalize_requirement_category
from .ticket_title import build_ticket_title

DISPLAY_TIMEZONE = timezone(timedelta(hours=8))


class JiraBridgeError(RuntimeError):
    """A user-safe error returned by the local JIRA-main bridge."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _request_error(action: str, response: httpx.Response) -> JiraBridgeError:
    if response.status_code == 500:
        return JiraBridgeError(
            f"JIRA 服务无法{action}：请检查 JIRA-main 到 Atlassian 的网络连接、"
            "Jira 凭证和项目权限。"
        )
    detail = ""
    try:
        body = response.json().get("detail")
        if isinstance(body, str):
            detail = body
        elif isinstance(body, dict):
            transitions = body.get("availableTransitions") or []
            if transitions:
                detail = "可用转移：" + "; ".join(
                    str(item.get("to") or item.get("transition") or item) for item in transitions
                )
    except (ValueError, AttributeError):
        pass
    suffix = f"：{detail}" if detail else "。"
    return JiraBridgeError(f"JIRA 服务无法{action}（HTTP {response.status_code}）{suffix}")


class JiraBridgeClient:
    def __init__(self, settings: Settings):
        self.base_url = settings.jira_bridge_url.rstrip("/")
        self.timeout = settings.jira_timeout_seconds

    def _jira_paused(self) -> bool:
        return bool(get_settings().obsidian_jira_paused)

    def _client(self) -> httpx.Client:
        if not self.base_url:
            raise JiraBridgeError("未配置 JIRA_BRIDGE_URL。")
        return httpx.Client(base_url=self.base_url, timeout=self.timeout, trust_env=False)

    def status(self) -> dict[str, Any]:
        try:
            with self._client() as client:
                # JIRA-main exposes FastAPI's schema but has no /health route.
                response = client.get("/openapi.json")
        except httpx.RequestError as exc:
            return {"configured": bool(self.base_url), "connected": False, "detail": f"无法连接 JIRA-main：{exc.__class__.__name__}"}
        return {
            "configured": bool(self.base_url),
            "connected": response.is_success,
            "detail": "JIRA-main 服务已连接" if response.is_success else f"JIRA-main 服务响应 HTTP {response.status_code}",
            "bridge_url": self.base_url,
        }

    def find_issue_by_marker(self, project_key: str, marker: str) -> dict[str, Any] | None:
        """Recover a timed-out create from Jira before making another issue."""
        try:
            with self._client() as client:
                response = client.get(
                    "/api/issues", params={"project_key": project_key, "max_results": 100}
                )
        except httpx.RequestError as exc:
            raise JiraBridgeError(f"无法连接 JIRA-main：{exc.__class__.__name__}") from exc
        if not response.is_success:
            raise _request_error("查询已有工单", response)
        for item in response.json().get("items", []):
            if marker in (item.get("description") or ""):
                return item
        return None

    def create_issue(
        self,
        project_key: str,
        summary: str,
        description: str,
        issue_type: str,
        internal_contacts: str | None = None,
        requirement_department: str | None = None,
        requirement_issue_type: str | None = None,
        consultant_accounts: list[str] | None = None,
    ) -> dict[str, Any]:
        if self._jira_paused():
            raise JiraBridgeError("试用期 Jira 建单已暂停（OBSIDIAN_JIRA_PAUSE=true）")
        try:
            with self._client() as client:
                response = client.post(
                    "/api/issues",
                    params={"project_key": project_key},
                    json={
                        "summary": summary,
                        "description": description,
                        "issuetype": issue_type,
                        "wechat_internal_contacts": internal_contacts,
                        "requirement_department": requirement_department,
                        "requirement_issue_type": requirement_issue_type,
                        "consultant_accounts": consultant_accounts,
                    },
                )
        except httpx.RequestError as exc:
            raise JiraBridgeError(f"无法连接 JIRA-main：{exc.__class__.__name__}") from exc
        if not response.is_success:
            raise _request_error("创建工单", response)
        body = response.json()
        jira_response = body.get("jiraResponse") or {}
        key = jira_response.get("key")
        if not key:
            raise JiraBridgeError("JIRA-main 创建工单后没有返回 JIRA 号码。")
        api_url = jira_response.get("self") or ""
        parsed = urlsplit(api_url)
        browse_url = f"{parsed.scheme}://{parsed.netloc}/browse/{key}" if parsed.netloc else None

        # Jira's create response contains the key but not the workflow status.
        # Fetch the issue once so the local status cache starts from reality.
        status = ""
        try:
            detail = client.get(f"/api/issues/{key}")
            if detail.is_success:
                status = str(detail.json().get("status") or "")
                browse_url = detail.json().get("url") or browse_url
        except httpx.RequestError:
            pass
        return {"key": key, "url": browse_url, "status": status}

    def get_issue_detail(self, jira_key: str) -> dict[str, Any]:
        try:
            with self._client() as client:
                response = client.get(f"/api/issues/{jira_key}")
        except httpx.RequestError as exc:
            raise JiraBridgeError(f"无法连接 JIRA-main：{exc.__class__.__name__}") from exc
        if not response.is_success:
            raise _request_error("查询工单详情", response)
        return response.json()

    def delete_issue(self, jira_key: str) -> None:
        """Permanently delete a duplicate issue through the local Jira bridge."""
        if self._jira_paused():
            raise JiraBridgeError("试用期 Jira 建单已暂停（OBSIDIAN_JIRA_PAUSE=true）")
        try:
            with self._client() as client:
                response = client.delete(f"/api/issues/{jira_key}")
        except httpx.RequestError as exc:
            raise JiraBridgeError(f"无法连接 JIRA-main：{exc.__class__.__name__}") from exc
        if not response.is_success:
            raise _request_error("删除重复工单", response)

    def delete_comment(self, jira_key: str, comment_id: str) -> None:
        try:
            with self._client() as client:
                response = client.delete(f"/api/issues/{jira_key}/comments/{comment_id}")
        except httpx.RequestError as exc:
            raise JiraBridgeError(f"无法连接 JIRA-main：{exc.__class__.__name__}") from exc
        if not response.is_success:
            raise _request_error("删除 Jira 评论", response)

    def update_issue(
        self,
        jira_key: str,
        description: str | None = None,
        summary: str | None = None,
        transition_name: str | None = None,
        comment_text: str | None = None,
        internal_contacts: str | None = None,
        issue_type: str | None = None,
        requirement_department: str | None = None,
        requirement_issue_type: str | None = None,
        consultant_accounts: list[str] | None = None,
    ) -> None:
        if self._jira_paused():
            raise JiraBridgeError("试用期 Jira 建单已暂停（OBSIDIAN_JIRA_PAUSE=true）")
        payload: dict[str, str] = {}
        if description:
            payload["description"] = description
        if summary:
            payload["summary"] = summary
        if transition_name:
            payload["transition_name"] = transition_name
        if comment_text:
            payload["comment_text"] = comment_text
        if internal_contacts is not None:
            payload["wechat_internal_contacts"] = internal_contacts
        if issue_type:
            payload["issuetype"] = issue_type
        if requirement_department is not None:
            payload["requirement_department"] = requirement_department
        if requirement_issue_type is not None:
            payload["requirement_issue_type"] = requirement_issue_type
        if consultant_accounts is not None:
            payload["consultant_accounts"] = consultant_accounts
        if not payload:
            raise JiraBridgeError("JIRA 更新请求不能为空。")
        try:
            with self._client() as client:
                response = client.put(f"/api/issues/{jira_key}", json=payload)
        except httpx.RequestError as exc:
            raise JiraBridgeError(f"无法连接 JIRA-main：{exc.__class__.__name__}") from exc
        if not response.is_success:
            raise _request_error("更新工单", response)


def _json_list(value: str | None) -> list[str]:
    try:
        parsed = json.loads(value or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    return [str(item) for item in parsed] if isinstance(parsed, list) else []


def _mentioned_internal_contacts(db: Session, requirement: Requirement) -> list[str]:
    """Return WeChat names explicitly @-mentioned by customer messages."""
    source_ids = _json_list(requirement.source_message_ids)
    if not source_ids:
        return []
    messages = list(
        db.scalars(
            select(WechatMessage)
            .where(WechatMessage.source_message_id.in_(source_ids))
            .order_by(WechatMessage.message_time, WechatMessage.id)
        ).all()
    )
    mentioned_ids: list[str] = []
    for message in messages:
        if message.sender_role != "customer":
            continue
        for member_id in _json_list(message.mentioned_member_ids):
            if member_id not in mentioned_ids:
                mentioned_ids.append(member_id)
    if not mentioned_ids:
        return []
    members = list(
        db.scalars(
            select(GroupMember).where(
                GroupMember.wechat_member_id.in_(mentioned_ids),
                GroupMember.role == "internal",
            )
        ).all()
    )
    order = {member_id: index for index, member_id in enumerate(mentioned_ids)}
    members.sort(key=lambda member: order.get(member.wechat_member_id, len(order)))
    return _canonical_internal_contact_names(db, members)


def _mentioned_internal_members(db: Session, requirement: Requirement) -> list[GroupMember]:
    """Return internal GroupMembers explicitly @-mentioned by customer messages."""
    source_ids = _json_list(requirement.source_message_ids)
    if not source_ids:
        return []
    mentioned_ids: list[str] = []
    for message in db.scalars(
        select(WechatMessage)
        .where(WechatMessage.source_message_id.in_(source_ids))
        .order_by(WechatMessage.message_time, WechatMessage.id)
    ).all():
        if message.sender_role != "customer":
            continue
        for member_id in _json_list(message.mentioned_member_ids):
            if member_id not in mentioned_ids:
                mentioned_ids.append(member_id)
    if not mentioned_ids:
        return []
    members = list(
        db.scalars(
            select(GroupMember).where(
                GroupMember.wechat_member_id.in_(mentioned_ids),
                GroupMember.role == "internal",
            )
        ).all()
    )
    order = {member_id: index for index, member_id in enumerate(mentioned_ids)}
    members.sort(key=lambda member: order.get(member.wechat_member_id, len(order)))
    return members


def jira_account_for_group_member(db: Session, member: GroupMember) -> str:
    """Resolve a member through the central staff directory, then group cache."""
    if member.wechat_member_id:
        row = db.scalar(select(JiraStaffAccount).where(
            JiraStaffAccount.wechat_member_id == member.wechat_member_id,
            JiraStaffAccount.enabled.is_(True),
        ))
        if row and row.jira_account:
            return row.jira_account
    row = db.scalar(select(JiraStaffAccount).where(
        JiraStaffAccount.display_name == member.display_name,
        JiraStaffAccount.enabled.is_(True),
    ))
    return row.jira_account if row and row.jira_account else member.jira_account


def _canonical_internal_contact_names(db: Session, members: list[GroupMember]) -> list[str]:
    """Deduplicate contact aliases that resolve to the same Jira person.

    A person may appear as ``胡五亿`` in one group and a decorated group
    nickname in another.  Identity is the mapped Jira account when available;
    otherwise the stable WeChat member ID is used.  Shorter non-group names are
    preferred as the canonical display name.
    """
    source_rank = {
        "contact_nickname": 0,
        "chatlog": 1,
        "contact_remark": 2,
        "group_nickname": 3,
        "wxkey": 4,
    }
    identities: dict[str, list[GroupMember]] = {}
    ordered_identities: list[str] = []
    for member in members:
        if not member.display_name:
            continue
        account = jira_account_for_group_member(db, member)
        identity = f"jira:{account.casefold()}" if account else f"wechat:{member.wechat_member_id}"
        if identity not in identities:
            identities[identity] = []
            ordered_identities.append(identity)
        identities[identity].append(member)

    names: list[str] = []
    for identity in ordered_identities:
        candidates = identities[identity]
        def rank(member: GroupMember):
            source = member.display_name_source or ""
            return (
                source_rank.get(source, 99),
                len(member.display_name.strip()),
                member.id,
            )

        name = min(candidates, key=rank).display_name.strip()
        if name and name not in names:
            names.append(name)
    return names


def wechat_consultant_members(db: Session, requirement: Requirement) -> list[GroupMember]:
    """Return all mapped ORBIS Consultants for a requirement.

    Customer @-mentions win.  If no one was @-mentioned, every enabled internal
    member in the same group with a Jira mapping is selected.  This pairs with
    the multi-user ``ORBIS Consultants`` Jira field.
    """
    mentioned = [
        member for member in _mentioned_internal_members(db, requirement)
        if jira_account_for_group_member(db, member)
    ]
    if mentioned:
        return list(dict.fromkeys(mentioned))
    group_id = db.scalar(
        select(MessageContext.group_id).where(MessageContext.id == requirement.context_id)
    )
    if group_id is None:
        return []
    members = list(db.scalars(
        select(GroupMember)
        .where(
            GroupMember.group_id == group_id,
            GroupMember.role == "internal",
            GroupMember.enabled.is_(True),
        )
        .order_by(GroupMember.display_name, GroupMember.id)
    ).all())
    return [member for member in members if jira_account_for_group_member(db, member)]


def wechat_internal_contacts(db: Session, requirement: Requirement) -> list[str]:
    """Capture @-mentioned staff, or all internal members in the same group.

    The Jira field is intentionally a text field, so WeChat nicknames do not
    need to exist as Atlassian users. A group has no separate project-owner
    table yet; role=internal members are treated as responsible staff.
    """
    mentioned = _mentioned_internal_contacts(db, requirement)
    if mentioned:
        return mentioned
    group_id = db.scalar(
        select(MessageContext.group_id).where(MessageContext.id == requirement.context_id)
    )
    if group_id is None:
        return []
    members = list(
        db.scalars(
            select(GroupMember)
            .where(
                GroupMember.group_id == group_id,
                GroupMember.role == "internal",
                GroupMember.enabled.is_(True),
            )
            .order_by(GroupMember.display_name)
        ).all()
    )
    return _canonical_internal_contact_names(db, members)


def _snapshot(requirement: Requirement, problem_max_chars: int = 50) -> dict[str, str]:
    date = requirement.requirement_date
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return {
        "需求方向": category_label(requirement.category),
        "Issue type": category_label(requirement.category),
        "Jira Issue Type": requirement.jira_issue_type,
        "工单标题": build_ticket_title(
            requirement.problem_description,
            requirement.factory,
            requirement.department,
            requirement.user_name,
            problem_max_chars,
        ),
        "问题描述": requirement.problem_description.strip(),
        "工厂": requirement.factory.strip(),
        "部门": requirement.department.strip(),
        "Jira 部门": requirement.department.strip(),
        "用户": requirement.user_name.strip(),
        "需求提出日期": date.astimezone(DISPLAY_TIMEZONE).isoformat(),
    }


def _payload_hash(snapshot: dict[str, str]) -> str:
    return hashlib.sha256(
        json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _description(
    jira_key: str,
    snapshot: dict[str, str],
    marker: str,
    internal_contacts: list[str] | None = None,
) -> str:
    return "\n".join([
        f"JIRA号码: {jira_key}",
        f"需求方向: {snapshot['需求方向']}",
        f"Issue type: {snapshot['Issue type']}",
        f"Jira Issue Type: {snapshot['Jira Issue Type']}",
        f"问题描述: {snapshot['问题描述']}",
        f"微信内部联系人: {'、'.join(internal_contacts or []) or '-'}",
        f"工厂: {snapshot['工厂']}",
        f"部门: {snapshot['部门']}",
        f"Jira 部门: {snapshot['Jira 部门']}",
        f"用户: {snapshot['用户']}",
        f"需求提出日期: {snapshot['需求提出日期']}",
        f"采集器标识: {marker}",
    ])


def _summary(requirement: Requirement, problem_max_chars: int = 50) -> str:
    return build_ticket_title(
        requirement.problem_description,
        requirement.factory,
        requirement.department,
        requirement.user_name,
        problem_max_chars=problem_max_chars,
    )


def _link_payload(link: RequirementJiraLink) -> dict[str, Any]:
    return {
        "jira_key": link.jira_key,
        "jira_url": link.jira_url,
        "jira_status": link.jira_status,
        "status": link.status,
        "synced_at": link.synced_at,
        "last_error": link.last_error,
    }


INTERNAL_REPLY_MARKER_PREFIX = "[微信内部回复:"


def _internal_reply_records(db: Session, requirement: Requirement) -> list[dict[str, Any]]:
    """Return internal replies attached to a requirement, plus contextual replies.

    Some wxkey backfills create the requirement only after a short customer
    question, while staff replies happened between earlier customer messages.
    Those replies may not exist in ``internal_reply_ids`` yet. For comments we
    recover them from the same group/time window and require a relevance signal.
    """
    group_id = db.scalar(
        select(MessageContext.group_id).where(MessageContext.id == requirement.context_id)
    )
    if group_id is None:
        return []

    linked_ids = set(_json_list(requirement.internal_reply_ids))
    source_ids = _json_list(requirement.source_message_ids)
    source_rows = list(
        db.scalars(
            select(WechatMessage)
            .where(
                WechatMessage.source_message_id.in_(source_ids),
                WechatMessage.group_id == group_id,
            )
            .order_by(WechatMessage.message_time, WechatMessage.id)
        ).all()
    )
    source_times = sorted(row.message_time for row in source_rows if row.message_time)
    if not source_times:
        # 来源消息已不在库（历史清理/数据修复后可能发生）：优雅返回，
        # 不让单个需求的缺失拖垮整轮 Jira 同步。
        return []
    segment_bounds = []
    for index, source_time in enumerate(source_times):
        segment_end = (
            source_times[index + 1] - timedelta(minutes=1)
            if index + 1 < len(source_times)
            else source_time + timedelta(hours=24)
        )
        segment_bounds.append((source_time, segment_end))

    window_start = source_times[0] - timedelta(hours=1)
    window_end = segment_bounds[-1][1]
    internal_rows = list(
        db.scalars(
            select(WechatMessage)
            .where(
                WechatMessage.group_id == group_id,
                WechatMessage.sender_role == "internal",
                WechatMessage.message_time >= window_start,
                WechatMessage.message_time <= window_end,
            )
            .order_by(WechatMessage.message_time, WechatMessage.id)
        ).all()
    )

    display_names = {}
    sender_ids = list(dict.fromkeys(row.sender_id for row in internal_rows))
    if sender_ids:
        members = list(
            db.scalars(
                select(GroupMember).where(
                    GroupMember.group_id == group_id,
                    GroupMember.wechat_member_id.in_(sender_ids),
                )
            ).all()
        )
        display_names = {member.wechat_member_id: member.display_name for member in members}

    requirement_user = re.sub(r"[\s\u2005]+", "", requirement.user_name or "")
    evidence_text = "\n".join([
        requirement.problem_description or "",
        requirement.trigger_text or "",
        *(row.content or "" for row in source_rows),
    ])
    requirement_tokens = _requirement_evidence_tokens(evidence_text)
    selected: list[WechatMessage] = []
    selected_ids: set[str] = set()

    for row in internal_rows:
        content = (row.content or "").strip()
        if not content or row.source_message_id in selected_ids:
            continue
        if row.source_message_id in linked_ids:
            selected.append(row)
            selected_ids.add(row.source_message_id)
            continue

        # Skip image placeholders and bare acknowledgements.
        compact = re.sub(r"[\s\u2005]+", "", content)
        if re.fullmatch(r"(?:\[文本\]|好的|OK|ok|收到|了解|嗯+)", compact):
            continue

        normalized_content = re.sub(r"[\s\u2005]+", "", content)
        mentions_user = bool(requirement_user and requirement_user in normalized_content)
        tokens = _requirement_evidence_tokens(content)
        shares_evidence = bool(tokens & requirement_tokens)

        in_relevant_segment = False
        near_source = False
        for source_time, segment_end in segment_bounds:
            if source_time <= row.message_time <= segment_end:
                in_relevant_segment = True
            if timedelta(0) <= row.message_time - source_time <= timedelta(minutes=30):
                near_source = True
            if in_relevant_segment:
                break

        if in_relevant_segment and (mentions_user or shares_evidence or near_source):
            selected.append(row)
            selected_ids.add(row.source_message_id)

    selected.sort(key=lambda row: (row.message_time, row.id))
    return [
        {
            "message": row,
            "source_message_id": row.source_message_id,
            "sender": display_names.get(row.sender_id) or row.sender_name or row.sender_id,
            "content": (row.content or "").strip(),
        }
        for row in selected
        if (row.content or "").strip()
    ]


def _requirement_evidence_tokens(text: str) -> set[str]:
    """Small domain-token set used only for Jira comment relevance."""
    value = (text or "").lower()
    tokens = set(re.findall(r"[a-z]{2,}|\d{4,}", value))
    domain_words = (
        "接口", "报文", "转库", "发料", "拣配", "库存", "任务", "工单", "打印",
        "报错", "异常", "同步", "位置", "数据", "字段", "审批", "生产", "仓储",
        "库房", "销售", "采购", "财务", "权限", "配置", "job", "pda", "sap",
        "rcs", "mes", "ewm", "wt", "ssc", "agv", "layout",
    )
    tokens.update(word for word in domain_words if word in value)
    return tokens


def _sync_internal_reply_comments(
    db: Session,
    requirement: Requirement,
    link: RequirementJiraLink,
    bridge: JiraBridgeClient,
) -> int:
    """Add internal replies to Jira comments once, using stable markers."""
    replies = _internal_reply_records(db, requirement)
    if not replies:
        return 0
    detail = bridge.get_issue_detail(link.jira_key)
    selected_markers = {
        f"{INTERNAL_REPLY_MARKER_PREFIX} {reply['source_message_id']}]"
        for reply in replies
    }
    retained_comments: list[dict[str, Any]] = []
    retained_markers: set[str] = set()
    for comment in detail.get("comments") or []:
        body = str(comment.get("bodyText") or "")
        comment_id = str(comment.get("id") or "")
        marker = body.split("\n", 1)[0].strip() if body.startswith(INTERNAL_REPLY_MARKER_PREFIX) else ""
        # Remove both unrelated collector comments and duplicate rows caused by
        # concurrent historical repairs.  One marker must map to one comment.
        should_delete = bool(
            comment_id
            and body.startswith(INTERNAL_REPLY_MARKER_PREFIX)
            and (marker not in selected_markers or marker in retained_markers)
        )
        if should_delete:
            bridge.delete_comment(link.jira_key, comment_id)
        else:
            retained_comments.append(comment)
            if marker:
                retained_markers.add(marker)

    existing_text = "\n".join(
        str(comment.get("bodyText") or "")
        for comment in retained_comments
    )
    added = 0
    for reply in replies:
        marker = f"{INTERNAL_REPLY_MARKER_PREFIX} {reply['source_message_id']}]"
        if marker in existing_text:
            continue
        occurred = reply["message"].message_time
        if occurred.tzinfo is None:
            occurred = occurred.replace(tzinfo=__import__('datetime').timezone.utc)
        comment = "\n".join([
            marker,
            f"发送人：{reply['sender']}",
            f"时间：{occurred.astimezone(__import__('datetime').timezone.utc).isoformat()}",
            "内容：",
            reply["content"],
        ])
        bridge.update_issue(link.jira_key, comment_text=comment)
        existing_text += "\n" + comment
        added += 1
    return added


def delete_issue_via_bridge(issue_key: str, settings: Settings | None = None) -> tuple[bool, str]:
    """通过本地 Jira 桥接删除工单（进入 Jira 回收站，管理员可恢复）。"""
    settings = settings or get_settings()
    url = f"{settings.jira_bridge_url.rstrip('/')}/api/issues/{issue_key}"
    response = httpx.delete(url, timeout=30)
    if response.status_code in (200, 204):
        return True, ""
    return False, f"HTTP {response.status_code}: {response.text[:200]}"


def sync_requirement_to_jira(
    db: Session,
    requirement: Requirement,
    settings: Settings | None = None,
    bridge: JiraBridgeClient | None = None,
) -> dict[str, Any]:
    """Create or update exactly one Jira issue for a requirement."""
    if requirement.requirement_type in {"noise", "confirmation", "user_error"} or requirement.status == "pending_review":
        raise JiraBridgeError("确认语、噪音或待人工确认项不会同步到 JIRA。")
    settings = settings or get_settings()
    bridge = bridge or JiraBridgeClient(settings)
    contacts = wechat_internal_contacts(db, requirement)
    consultants = wechat_consultant_members(db, requirement)
    snapshot = _snapshot(requirement, settings.obsidian_title_problem_max_chars)
    current_hash = _payload_hash(snapshot)
    link = db.scalar(
        select(RequirementJiraLink).where(RequirementJiraLink.requirement_id == requirement.id)
    )
    if link is None:
        link = RequirementJiraLink(
            requirement_id=requirement.id,
            project_key=settings.jira_project_key,
            sync_token=f"WECHAT-REQ-{requirement.id}",
        )
        db.add(link)
        db.flush()

    try:
        link.attempt_count += 1
        if not link.jira_key:
            recovered = bridge.find_issue_by_marker(link.project_key, link.sync_token)
            if recovered:
                link.jira_key = recovered.get("key")
                link.jira_url = recovered.get("url") or recovered.get("self")
                link.jira_status = str(recovered.get("status") or link.jira_status or "")
        if not link.jira_key:
            created = bridge.create_issue(
                link.project_key,
                _summary(requirement, settings.obsidian_title_problem_max_chars),
                _description("创建中", snapshot, link.sync_token, contacts),
                requirement.jira_issue_type or settings.jira_issue_type,
                internal_contacts="、".join(contacts),
                requirement_department=requirement.department,
                requirement_issue_type=category_label(requirement.category),
                consultant_accounts=list(dict.fromkeys(
                    jira_account_for_group_member(db, member)
                    for member in consultants
                )),
            )
            link.jira_key = created["key"]
            link.jira_url = created.get("url")
            link.jira_status = created.get("status") or "New"

        # Keep staff replies as Jira comments. Stable markers make this
        # idempotent when a requirement receives later internal context.
        added_comments = _sync_internal_reply_comments(db, requirement, link, bridge)
        latest_reply_at = max(
            (item["message"].message_time for item in _internal_reply_records(db, requirement)),
            default=None,
        )
        link.internal_replies_synced_at = latest_reply_at or _utcnow()

        if link.payload_hash != current_hash or link.status != "synced":
            bridge.update_issue(
                link.jira_key,
                _description(link.jira_key, snapshot, link.sync_token, contacts),
                summary=_summary(requirement, settings.obsidian_title_problem_max_chars),
                internal_contacts="、".join(contacts),
                requirement_department=requirement.department,
                requirement_issue_type=category_label(requirement.category),
                consultant_accounts=[jira_account_for_group_member(db, member) for member in consultants],
            )
        link.payload_hash = current_hash
        link.status = "synced"
        link.last_error = ""
        link.synced_at = _utcnow()
        db.commit()
    except JiraBridgeError as exc:
        link.status = "failed"
        link.last_error = str(exc)
        db.commit()
        raise
    return _link_payload(link)


def jira_link_for_requirement(db: Session, requirement_id: int) -> dict[str, Any] | None:
    link = db.scalar(
        select(RequirementJiraLink).where(RequirementJiraLink.requirement_id == requirement_id)
    )
    return _link_payload(link) if link else None


def jira_sync_needed(db: Session, requirement: Requirement) -> bool:
    from .config import get_settings

    """Whether the stored Jira representation is missing or stale."""
    if requirement.requirement_type in {"noise", "confirmation", "user_error"} or requirement.status == "pending_review":
        return False
    link = db.scalar(
        select(RequirementJiraLink).where(RequirementJiraLink.requirement_id == requirement.id)
    )
    contacts = wechat_internal_contacts(db, requirement)
    internal_replies = _internal_reply_records(db, requirement)
    if link is not None and link.internal_replies_synced_at is None and internal_replies:
        return True
    return bool(
        link is None
        or link.status != "synced"
        or link.payload_hash != _payload_hash(_snapshot(requirement, get_settings().obsidian_title_problem_max_chars))
    )
