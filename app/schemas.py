from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class GroupCreate(BaseModel):
    wechat_group_id: str
    group_name: str
    enabled: bool = False


class GroupRead(GroupCreate):
    id: int

    model_config = {"from_attributes": True}


class GroupEnable(BaseModel):
    enabled: bool


class BackfillRequest(BaseModel):
    days: int = Field(default=30, ge=1, le=3650)
    limit: int = Field(default=10000, ge=1, le=100000)

class MemberCreate(BaseModel):
    wechat_member_id: str
    display_name: str
    role: Literal["customer", "internal", "other", "unknown"] = "unknown"
    enabled: bool = True
    jira_account: str = Field(default="", max_length=255)


class MemberRead(MemberCreate):
    id: int
    group_id: int
    display_name_source: str = "contact"

    model_config = {"from_attributes": True}


class JiraStaffAccountUpsert(BaseModel):
    wechat_member_id: str = ""
    display_name: str = Field(min_length=1, max_length=255)
    jira_account: str = Field(min_length=3, max_length=255)
    enabled: bool = True


class JiraStaffAccountRead(JiraStaffAccountUpsert):
    id: int
    created_at: datetime | None = None
    updated_at: datetime | None = None

    model_config = {"from_attributes": True}


class MessageIn(BaseModel):
    source_message_id: str
    group_id: str = Field(description="微信侧群 ID")
    group_name: str
    sender_id: str
    sender_name: str
    content: str
    message_type: Literal["text", "image", "file", "link", "card"] = "text"
    message_time: datetime | None = None
    mentioned_names: list[str] = Field(default_factory=list)
    mentioned_member_ids: list[str] = Field(default_factory=list)
    mention_status: str = "none"
    message_time_missing: bool = False
    message_time_note: str = ""


class MessageRead(BaseModel):
    id: int
    source_message_id: str
    group_name: str
    sender_name: str
    sender_role: str
    content: str
    message_type: str = "text"
    message_time: datetime
    created_at: datetime
    attachments: list["AttachmentRead"] = Field(default_factory=list)
    parse_status: str = "parsed"
    mentioned_names: list[str] = Field(default_factory=list)
    mentioned_member_ids: list[str] = Field(default_factory=list)
    mentioned_roles: list[str] = Field(default_factory=list)
    mention_status: str = "none"
    requirement_evaluation: bool = False
    evaluation_reason: str = ""
    capture_delay_seconds: float | None = None
    message_time_missing: bool = False
    message_time_note: str = ""

    model_config = {"from_attributes": True}


class AttachmentRead(BaseModel):
    id: int
    attachment_type: str
    thumbnail_path: str | None = None
    original_path: str | None = None
    width: int | None = None
    height: int | None = None
    is_original: bool = False
    local_path: str | None = None
    source_ref: str | None = None
    file_name: str | None = None
    mime_type: str | None = None
    sha256: str | None = None
    file_size: int | None = None
    source_md5: str | None = None
    ocr_text: str = ""
    analysis_json: str = ""
    processing_status: str = "pending"
    download_url: str | None = None
    retrieve_url: str | None = None
    source_message_id: str | None = None
    message_content: str | None = None
    sender_name: str | None = None
    message_time: datetime | None = None

    model_config = {"from_attributes": True}


class AttachmentLinkRead(AttachmentRead):
    link_id: int
    link_state: str
    link_confidence: float
    link_reason: str = ""
    decision_source: str = "rule"


class AttachmentLinkDecision(BaseModel):
    state: Literal["confirmed", "rejected", "candidate"]
    reason: str = Field(default="", max_length=1000)


class DesktopBridgeHeartbeat(BaseModel):
    client_id: str = Field(default="local-desktop", min_length=1, max_length=120)
    version: str = Field(default="0.1.0", max_length=40)
    status: Literal["online", "busy", "error"] = "online"
    last_error: str = Field(default="", max_length=2000)


class DesktopBridgeJobComplete(BaseModel):
    lease_token: str = Field(min_length=16, max_length=128)
    staged_name: str = Field(min_length=1, max_length=300)


class DesktopBridgeJobFail(BaseModel):
    lease_token: str = Field(min_length=16, max_length=128)
    error_message: str = Field(min_length=1, max_length=2000)


class RequirementJiraLinkRead(BaseModel):
    jira_key: str | None = None
    jira_url: str | None = None
    jira_status: str = ""


class RequirementStatusUpdateRead(BaseModel):
    id: int
    requirement_id: int
    source_message_id: str
    jira_key: str
    status_key: str
    jira_status_name: str
    status_label: str
    confidence: float
    evidence: str
    reason: str
    state: str
    attempt_count: int
    last_error: str
    message_time: datetime
    detected_at: datetime
    synced_at: datetime | None = None


class RequirementObsidianLinkRead(BaseModel):
    status: str
    note_path: str
    title: str
    attempt_count: int
    last_error: str
    exported_at: datetime | None = None
    synced_at: datetime | None = None


class MessageReferenceRead(BaseModel):
    source_message_id: str
    sender_name: str
    sender_role: str
    content: str
    message_time: datetime
    ingested_at: datetime
    capture_delay_seconds: float | None = None


class RequirementRead(BaseModel):
    id: int
    ticket_number: int
    group_name: str = ""
    family_root_id: int | None = None
    is_family_root: bool = False
    context_id: int
    problem_description: str
    factory: str
    department: str
    user_name: str
    requirement_date: datetime
    confidence: float
    requirement_type: str = "requirement_candidate"
    category: str = "new_requirement"
    category_label: str = "新需求"
    jira_issue_type: str = "New Feature"
    urgency: str = "medium"
    missing_information: list[str] = Field(default_factory=list)
    trigger_text: str = ""
    status: str
    internal_contacts: list[str] = Field(default_factory=list)
    source_message_ids: list[str]
    jira: RequirementJiraLinkRead | None = None
    obsidian: RequirementObsidianLinkRead | None = None
    status_update: RequirementStatusUpdateRead | None = None
    attachments: list[AttachmentLinkRead] = Field(default_factory=list)
    attachment_candidates: list[AttachmentLinkRead] = Field(default_factory=list)
    internal_reply_ids: list[str] = Field(default_factory=list)
    merge_count: int = 0
    first_reported_at: datetime | None = None
    last_activity_at: datetime | None = None
    context_summary: str = ""
    merge_reason: str = ""
    decision_note: str = ""
    related_requirement_id: int | None = None
    created_at: datetime
    source_messages: list[MessageReferenceRead] = Field(default_factory=list)
    internal_replies: list[MessageReferenceRead] = Field(default_factory=list)
