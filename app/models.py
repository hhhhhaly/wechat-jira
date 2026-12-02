from datetime import datetime, timezone

from sqlalchemy import DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Group(Base):
    __tablename__ = "wechat_groups"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    wechat_group_id: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    group_name: Mapped[str] = mapped_column(String(255))
    enabled: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    members: Mapped[list["GroupMember"]] = relationship(back_populates="group", cascade="all, delete-orphan")


class GroupMember(Base):
    __tablename__ = "group_members"
    __table_args__ = (UniqueConstraint("group_id", "wechat_member_id", name="uq_group_member"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("wechat_groups.id"), index=True)
    wechat_member_id: Mapped[str] = mapped_column(String(255))
    display_name: Mapped[str] = mapped_column(String(255))
    display_name_source: Mapped[str] = mapped_column(String(30), default="contact")
    role: Mapped[str] = mapped_column(String(20), default="unknown")
    enabled: Mapped[bool] = mapped_column(default=True)
    jira_account: Mapped[str] = mapped_column(String(255), default="", index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    group: Mapped[Group] = relationship(back_populates="members")


class JiraStaffAccount(Base):
    """Central staff directory used to resolve WeChat members to Jira accounts.

    The WeChat member ID is the preferred linkage because group nicknames can
    change. ``display_name`` is a human-readable fallback for manual setup.
    """
    __tablename__ = "jira_staff_accounts"
    __table_args__ = (UniqueConstraint("wechat_member_id", "jira_account", name="uq_jira_staff_wechat_account"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    wechat_member_id: Mapped[str] = mapped_column(String(255), default="", index=True)
    display_name: Mapped[str] = mapped_column(String(255), index=True)
    jira_account: Mapped[str] = mapped_column(String(255), index=True)
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class WechatMessage(Base):
    __tablename__ = "wechat_messages"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_message_id: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("wechat_groups.id"), index=True)
    sender_id: Mapped[str] = mapped_column(String(255), index=True)
    sender_name: Mapped[str] = mapped_column(String(255))
    sender_role: Mapped[str] = mapped_column(String(20), default="unknown")
    content: Mapped[str] = mapped_column(Text)
    message_type: Mapped[str] = mapped_column(String(30), default="text")
    message_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    content_hash: Mapped[str] = mapped_column(String(64), index=True)
    raw_content: Mapped[str] = mapped_column(Text, default="")
    raw_local_type: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sort_seq: Mapped[int | None] = mapped_column(Integer, index=True, nullable=True)
    parse_status: Mapped[str] = mapped_column(String(30), default="parsed")
    mentioned_names: Mapped[str] = mapped_column(Text, default="[]")
    mentioned_member_ids: Mapped[str] = mapped_column(Text, default="[]")
    mentioned_roles: Mapped[str] = mapped_column(Text, default="[]")
    mention_status: Mapped[str] = mapped_column(String(30), default="none")
    requirement_evaluation: Mapped[bool] = mapped_column(default=False)
    evaluation_reason: Mapped[str] = mapped_column(Text, default="")
    message_time_missing: Mapped[bool] = mapped_column(default=False)
    message_time_note: Mapped[str] = mapped_column(Text, default="")
    capture_delay_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    attachments: Mapped[list["WechatAttachment"]] = relationship(
        back_populates="message", cascade="all, delete-orphan"
    )


class WechatAttachment(Base):
    __tablename__ = "wechat_attachments"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("wechat_messages.id"), index=True)
    attachment_type: Mapped[str] = mapped_column(String(30))
    local_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    thumbnail_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    original_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    file_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    mime_type: Mapped[str | None] = mapped_column(String(120), nullable=True)
    sha256: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    file_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_md5: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    ocr_text: Mapped[str] = mapped_column(Text, default="")
    analysis_json: Mapped[str] = mapped_column(Text, default="")
    processing_status: Mapped[str] = mapped_column(String(30), default="pending")
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_original: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    message: Mapped[WechatMessage] = relationship(back_populates="attachments")


class AttachmentRetrievalJob(Base):
    """Durable hand-off from the collector to the interactive desktop bridge."""

    __tablename__ = "attachment_retrieval_jobs"
    __table_args__ = (UniqueConstraint("attachment_id", name="uq_retrieval_job_attachment"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    attachment_id: Mapped[int] = mapped_column(
        ForeignKey("wechat_attachments.id"), unique=True, index=True
    )
    group_id: Mapped[int] = mapped_column(ForeignKey("wechat_groups.id"), index=True)
    status: Mapped[str] = mapped_column(String(30), default="pending", index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class DesktopBridgeClient(Base):
    """Last known health of a companion process in the user's desktop session."""

    __tablename__ = "desktop_bridge_clients"
    client_id: Mapped[str] = mapped_column(String(120), primary_key=True)
    version: Mapped[str] = mapped_column(String(40), default="")
    status: Mapped[str] = mapped_column(String(30), default="online")
    last_error: Mapped[str] = mapped_column(Text, default="")
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class MessageContext(Base):
    __tablename__ = "message_contexts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("wechat_groups.id"), index=True)
    trigger_customer_id: Mapped[str] = mapped_column(String(255), index=True)
    first_message_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    last_message_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    message_count: Mapped[int] = mapped_column(Integer, default=0)
    summary: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(30), default="open")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class GroupIngestionState(Base):
    """Durable per-group cursor advanced only after a message is persisted."""

    __tablename__ = "group_ingestion_states"
    group_id: Mapped[int] = mapped_column(ForeignKey("wechat_groups.id"), primary_key=True)
    last_saved_sort_seq: Mapped[int] = mapped_column(Integer, default=0)
    last_message_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_ingested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    backlog_count: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str] = mapped_column(Text, default="")
    max_capture_delay_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Requirement(Base):
    __tablename__ = "requirements"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticket_number: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    context_id: Mapped[int] = mapped_column(ForeignKey("message_contexts.id"), index=True)
    problem_description: Mapped[str] = mapped_column(Text)
    factory: Mapped[str] = mapped_column(String(255))
    department: Mapped[str] = mapped_column(String(255))
    user_name: Mapped[str] = mapped_column(String(255))
    requirement_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    confidence: Mapped[float] = mapped_column(default=0.0)
    requirement_type: Mapped[str] = mapped_column(String(30), default="requirement_candidate", index=True)
    category: Mapped[str] = mapped_column(String(30), default="new_requirement", index=True)
    jira_issue_type: Mapped[str] = mapped_column(String(40), default="New Feature")
    urgency: Mapped[str] = mapped_column(String(10), default="medium")
    missing_information: Mapped[str] = mapped_column(Text, default="")
    trigger_text: Mapped[str] = mapped_column(Text, default="")
    internal_reply_ids: Mapped[str] = mapped_column(Text, default="[]")
    merge_count: Mapped[int] = mapped_column(Integer, default=0)
    first_reported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    context_summary: Mapped[str] = mapped_column(Text, default="")
    merge_reason: Mapped[str] = mapped_column(Text, default="")
    decision_note: Mapped[str] = mapped_column(Text, default="")
    related_requirement_id: Mapped[int | None] = mapped_column(ForeignKey("requirements.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="detected")
    source_message_ids: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class RequirementJiraLink(Base):
    """The durable, one-to-one relationship between a collected requirement and Jira."""

    __tablename__ = "requirement_jira_links"
    __table_args__ = (UniqueConstraint("requirement_id", name="uq_requirement_jira_link"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    requirement_id: Mapped[int] = mapped_column(
        ForeignKey("requirements.id"), unique=True, index=True
    )
    project_key: Mapped[str] = mapped_column(String(40))
    jira_key: Mapped[str | None] = mapped_column(String(80), nullable=True, unique=True)
    jira_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    jira_status: Mapped[str] = mapped_column(String(120), default="", index=True)
    internal_replies_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sync_token: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    payload_hash: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(30), default="pending", index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str] = mapped_column(Text, default="")
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class RequirementObsidianLink(Base):
    """Durable staging state for an Obsidian note between capture and Jira."""

    __tablename__ = "requirement_obsidian_links"
    __table_args__ = (UniqueConstraint("requirement_id", name="uq_requirement_obsidian_link"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    requirement_id: Mapped[int] = mapped_column(
        ForeignKey("requirements.id"), unique=True, index=True
    )
    note_path: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(30), default="draft", index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str] = mapped_column(Text, default="")
    exported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class RequirementStatusUpdate(Base):
    """One durable, idempotent WeChat message → Jira transition decision."""

    __tablename__ = "requirement_status_updates"
    __table_args__ = (
        UniqueConstraint("requirement_id", "source_message_id", name="uq_requirement_status_message"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    requirement_id: Mapped[int] = mapped_column(ForeignKey("requirements.id"), index=True)
    source_message_id: Mapped[str] = mapped_column(String(255), index=True)
    jira_key: Mapped[str] = mapped_column(String(80), default="")
    status_key: Mapped[str] = mapped_column(String(80), index=True)
    jira_status_name: Mapped[str] = mapped_column(String(120))
    status_label: Mapped[str] = mapped_column(String(120))
    confidence: Mapped[float] = mapped_column(default=0.0)
    evidence: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text, default="")
    state: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str] = mapped_column(Text, default="")
    message_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class RequirementFeedback(Base):
    """试用/协作阶段的识别反馈：人工对需求识别结果的纠错标注。"""
    __tablename__ = "requirement_feedback"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    requirement_id: Mapped[int] = mapped_column(ForeignKey("requirements.id"), index=True)
    tag: Mapped[str] = mapped_column(String(30))  # split/merge/owner/attachment/other
    note: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(30), default="trial")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class RequirementAttachmentLink(Base):
    """Auditable evidence decision between one requirement and one attachment."""

    __tablename__ = "requirement_attachment_links"
    __table_args__ = (
        UniqueConstraint("requirement_id", "attachment_id", name="uq_requirement_attachment"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    requirement_id: Mapped[int] = mapped_column(ForeignKey("requirements.id"), index=True)
    attachment_id: Mapped[int] = mapped_column(ForeignKey("wechat_attachments.id"), index=True)
    state: Mapped[str] = mapped_column(String(20), default="candidate")
    confidence: Mapped[float] = mapped_column(default=0.0)
    reason: Mapped[str] = mapped_column(Text, default="")
    decision_source: Mapped[str] = mapped_column(String(20), default="rule")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class RequirementEmbedding(Base):
    """Cached semantic vector for one requirement description.

    Keeping vectors in a side table lets the similarity search skip the remote
    embedding service for unchanged requirements and detects stale vectors when
    the configured embedding model changes.
    """

    __tablename__ = "requirement_embeddings"
    __table_args__ = (UniqueConstraint("requirement_id", name="uq_requirement_embedding"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    requirement_id: Mapped[int] = mapped_column(
        ForeignKey("requirements.id"), unique=True, index=True
    )
    model: Mapped[str] = mapped_column(String(255))
    content_hash: Mapped[str] = mapped_column(String(64), index=True)
    embedding: Mapped[str] = mapped_column(Text)
    dim: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class RouteDecisionLog(Base):
    """讨论路由决策日志：每次路由判定全量落库，供统计与案例复用。"""

    __tablename__ = "discussion_route_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("wechat_groups.id"), index=True)
    requirement_id: Mapped[int | None] = mapped_column(
        ForeignKey("requirements.id"), nullable=True, index=True)
    source_message_id: Mapped[str] = mapped_column(String(120), index=True)
    message_excerpt: Mapped[str] = mapped_column(Text, default="")
    target: Mapped[str] = mapped_column(String(40), default="NEW")  # NEW/NOISE/<需求id>
    role: Mapped[str] = mapped_column(String(30), default="new_issue")
    confidence: Mapped[float] = mapped_column(default=0.0)
    reason: Mapped[str] = mapped_column(Text, default="")
    action: Mapped[str] = mapped_column(String(40), default="")  # supplement_attached/new_requirement/...
    entity_veto: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class UserErrorCase(Base):
    """操作问题判定案例：供提示词 few-shot 与规则沉淀使用。"""

    __tablename__ = "user_error_cases"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    requirement_id: Mapped[int] = mapped_column(ForeignKey("requirements.id"), index=True)
    problem_excerpt: Mapped[str] = mapped_column(Text, default="")
    internal_evidence: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(10), default="manual")  # auto/manual
    jira_key: Mapped[str | None] = mapped_column(String(80), nullable=True)
    jira_delete_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class LlmCall(Base):
    __tablename__ = "llm_calls"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    context_id: Mapped[int] = mapped_column(ForeignKey("message_contexts.id"), index=True)
    model_name: Mapped[str] = mapped_column(String(255), default="local-rules")
    request_message_count: Mapped[int] = mapped_column(Integer, default=0)
    response_status: Mapped[str] = mapped_column(String(30))
    response_json: Mapped[str] = mapped_column(Text, default="")
    error_message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
