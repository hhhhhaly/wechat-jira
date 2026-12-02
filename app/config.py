from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_env: str = "development"
    database_url: str = "sqlite:///./wechat_requirements.db"
    default_factory: str = "工厂A"
    default_department: str = ""
    context_max_days: int = 10
    context_max_messages: int = 100
    history_backfill_days: int = 60
    history_backfill_limit: int = 10000
    desktop_bridge_token: str = ""
    desktop_bridge_online_seconds: int = 20
    desktop_bridge_poll_seconds: float = 2.0
    chatlog_base_url: str = "http://127.0.0.1:5030"
    chatlog_poll_seconds: float = 2.0
    wxkey_decrypted_dir: str = "./storage/wxkey/decrypted"
    wxkey_self_wxid: str = ""
    wxkey_poll_seconds: float = 3.0
    wxkey_refresh_seconds: float = 30.0
    # Retained for database/API compatibility with pre-text-only records.
    # The text bridge never reads or processes attachments.
    attachment_storage_dir: str = "./storage/attachments"
    manual_attachment_dir: str = "./storage/manual_attachments"
    # 额外的扁平附件扫描目录（逗号分隔，如 ~/Downloads）：保存到这些目录的
    # 文件按卡片原名精确匹配 pending 附件后自动归档到各自群文件夹。
    extra_attachment_scan_dirs: str = ""
    attachment_retrieval_max_scrolls: int = 120
    attachment_retrieval_wait_seconds: int = 20
    desktop_bridge_inbox_dir: str = "./storage/bridge_inbox"
    desktop_bridge_lease_seconds: int = 90
    desktop_bridge_max_attempts: int = 5
    desktop_bridge_max_file_bytes: int = 524288000
    desktop_bridge_min_image_long_edge: int = 800
    desktop_bridge_min_image_pixels: int = 400000
    ocr_enabled: bool = False
    multimodal_enabled: bool = False
    attachment_autosync_enabled: bool = True
    wechat_local_cache_scan: bool = True
    attachment_notifications_enabled: bool = True
    attachment_notification_recent_minutes: int = 15
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_api_style: str = "responses"
    llm_model: str = ""
    llm_timeout_seconds: int = 60
    llm_failure_cooldown_seconds: int = 300
    # Semantic dedup vectors. When EMBEDDING_MODEL is empty the collector
    # keeps the previous keyword-based similarity scoring as a safe fallback.
    embedding_provider: str = "api"
    embedding_base_url: str = ""
    embedding_api_key: str = ""
    embedding_model: str = ""
    embedding_timeout_seconds: int = 20
    embedding_failure_cooldown_seconds: int = 300
    discussion_route_enabled: bool = True
    discussion_route_confidence: float = 0.75
    embedding_merge_threshold: float = 0.82
    embedding_review_threshold: float = 0.68
    # 语义候选只在该时间窗内比较（小时）。此前无窗口，数月前的同域需求
    # 也会持续吸收新消息，放大误合并。
    semantic_dedup_window_hours: int = 72
    # JIRA-main starts its FastAPI backend on 8311. Credentials remain owned
    # by that project; the collector only talks to its local API.
    jira_bridge_url: str = "http://127.0.0.1:8311"
    jira_project_key: str = "OAS"
    jira_issue_type: str = "New Feature"
    jira_timeout_seconds: int = 30
    jira_wechat_internal_contacts_field_id: str = "customfield_10965"
    obsidian_enabled: bool = False
    obsidian_vault_dir: str = ""
    obsidian_ticket_dir: str = "Tickets"
    obsidian_poll_seconds: float = 5.0
    obsidian_auto_sync: bool = True
    # 试用期建单暂停：true 时 ready 笔记停留不建 Jira（草稿流继续），恢复 false 自动补建
    obsidian_jira_paused: bool = False
    # 内部试用访问码：两个都留空 = 不启用认证（本机模式）。
    # 启用后：operator 全功能；trial 只读+提交反馈。
    # 确认案例 few-shot 注入（Prompt/案例优化）
    case_injection_enabled: bool = True
    access_operator_code: str = ""
    access_trial_code: str = ""
    obsidian_title_problem_max_chars: int = 50
    ticket_status_auto_update: bool = True
    ticket_status_confidence_threshold: float = 0.72
    ticket_status_recent_hours: int = 72
    department_confidence_threshold: float = 0.70

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


@lru_cache
def get_settings() -> Settings:
    return Settings()
