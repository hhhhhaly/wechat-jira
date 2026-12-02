import json
import re
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from app.config import Settings
from sqlalchemy import select
from app.db import SessionLocal
from app.jira_client import jira_link_for_requirement, jira_sync_needed, sync_requirement_to_jira, wechat_internal_contacts
from app.models import Group, GroupMember, MessageContext, Requirement, RequirementJiraLink, RequirementObsidianLink, WechatMessage
import app.services
from app.obsidian_service import obsidian_link_for_requirement, process_ready_obsidian_notes, stage_requirement_for_obsidian
from app.ticket_title import build_ticket_title


class FakeJiraBridge:
    def __init__(self):
        self.created = []
        self.updated = []

    def find_issue_by_marker(self, project_key, marker):
        return None

    def create_issue(self, project_key, summary, description, issue_type, internal_contacts=None, requirement_department=None, requirement_issue_type=None, consultant_accounts=None):
        self.created.append((project_key, summary, description, issue_type, internal_contacts))
        return {"key": "OAS-42", "url": "https://jira.example/rest/api/3/issue/OAS-42"}

    def update_issue(self, jira_key, description, summary=None, internal_contacts=None, issue_type=None, requirement_department=None, requirement_issue_type=None, consultant_accounts=None):
        self.updated.append((jira_key, description, summary, internal_contacts))


def setup_function():
    from app.db import Base, SessionLocal, engine

    assert str(engine.url).endswith("test_wechat_requirements.db")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


def test_title_format_limits_problem_and_escapes_separators():
    title = build_ticket_title("  " + "很" * 55 + " /需要批量导出 ", "上海/苏州", "IT部", "王/伟", 50)
    problem, factory, department, user = title.split("/")
    assert len(problem) == 50
    assert factory == "上海／苏州"
    assert department == "IT部"
    assert user == "王／伟"


def test_obsidian_note_is_editable_before_jira_creation():
    bridge = FakeJiraBridge()
    with TemporaryDirectory() as vault:
        settings = Settings(
            jira_project_key="OAS",
            jira_issue_type="New Feature",
            obsidian_enabled=True,
            obsidian_jira_paused=False,
            obsidian_vault_dir=vault,
            obsidian_ticket_dir="Tickets",
            obsidian_auto_sync=True,
        )
        db = SessionLocal()
        try:
            group = Group(wechat_group_id="g-obsidian", group_name="Obsidian测试群", enabled=True)
            db.add(group)
            db.flush()
            db.add(GroupMember(
                group_id=group.id,
                wechat_member_id="openim-user",
                display_name="客户甲",
                role="customer",
            ))
            db.add(WechatMessage(
                source_message_id="m-obsidian-1",
                group_id=group.id,
                sender_id="openim-user",
                sender_name="openim-user",
                sender_role="customer",
                content="订单已完成但库存没有扣减",
                message_type="text",
                message_time=datetime(2026, 9, 4, 6, 38, tzinfo=timezone.utc),
                content_hash="m-obsidian-1",
            ))
            db.flush()
            requirement = Requirement(
                context_id=1,
                problem_description="订单已完成但库存没有扣减，请尽快排查原因并支持重试",
                factory="工厂A",
                department="MFG",
                user_name="openim-user",
                requirement_date=datetime(2026, 9, 4, 6, 38, tzinfo=timezone.utc),
                confidence=0.9,
                source_message_ids='["m-obsidian-1"]',
                missing_information="[]",
            )
            db.add(requirement)
            db.commit()

            staged = stage_requirement_for_obsidian(db, requirement, settings)
            note = Path(staged["note_path"])
            assert note.is_file()
            assert staged["status"] == "ready"
            assert staged["title"].endswith("/客户甲")
            text = note.read_text(encoding="utf-8")
            # 新契约：描述以正文“问题描述”行为准（完整文本），
            # 标题第一段受 50 字摘要上限截断，绝不能回写描述。
            edited_description = "订单完成后库存未扣减，涉及仓库A与仓库B两个站点以及KS01到KS05多个工作站，请优先排查原因并支持现场手动重试，影响当天发料任务下发"
            assert len(edited_description) > 50
            edited_title = f"{edited_description}/上海工厂/MFG/客户甲"
            text = re.sub(r"^# .+$", f"# {edited_title}", text, count=1, flags=re.MULTILINE)
            text = re.sub(r"^- 问题描述：.*$", f"- 问题描述：{edited_description}", text, count=1, flags=re.MULTILINE)
            note.write_text(text, encoding="utf-8")

            result = process_ready_obsidian_notes(db, settings, bridge=bridge)

            assert result["failed"] == 0
            # Jira 摘要按 50 字截断（既有设计）；描述本身必须保持全文不被截断
            expected_summary = f"{edited_description[:50]}/上海工厂/MFG/客户甲"
            assert bridge.created[0][1] == expected_summary
            assert bridge.updated[0][2] == expected_summary
            assert requirement.problem_description == edited_description
            assert len(requirement.problem_description) > 50
            assert requirement.factory == "上海工厂"
            assert requirement.department == "MFG"
            assert requirement.user_name == "客户甲"
            assert obsidian_link_for_requirement(db, requirement.id)["status"] == "synced"
            assert "jira_status: synced" in note.read_text(encoding="utf-8")
            assert "jira_key: OAS-42" in note.read_text(encoding="utf-8")
        finally:
            db.close()


def test_jira_sync_creates_one_link_and_writes_required_fields():
    db = SessionLocal()
    try:
        requirement = Requirement(
            context_id=1,
            problem_description="库存足够但分配提示库存不足",
            factory="工厂A",
            department="MFG",
            user_name="王伟",
            requirement_date=datetime(2026, 9, 4, 6, 38, tzinfo=timezone.utc),
            confidence=0.9,
            source_message_ids='["m-1"]',
        )
        db.add(requirement)
        db.commit()
        bridge = FakeJiraBridge()
        settings = Settings(jira_project_key="OAS", jira_issue_type="New Feature")

        synced = sync_requirement_to_jira(db, requirement, settings=settings, bridge=bridge)

        assert synced["jira_key"] == "OAS-42"
        assert len(bridge.created) == 1
        assert len(bridge.updated) == 1
        summary = bridge.created[0][1]
        description = bridge.updated[0][1]
        assert summary == "库存足够但分配提示库存不足/工厂A/MFG/王伟"
        assert bridge.created[0][4] == ""
        assert bridge.updated[0][3] == ""
        assert "JIRA号码: OAS-42" in description
        assert "问题描述: 库存足够但分配提示库存不足" in description
        assert "工厂: 工厂A" in description
        assert "部门: MFG" in description
        assert "用户: 王伟" in description
        assert "需求提出日期: 2026-09-04T14:38:00+08:00" in description
        assert jira_link_for_requirement(db, requirement.id)["status"] == "synced"
        assert not jira_sync_needed(db, requirement)

        sync_requirement_to_jira(db, requirement, settings=settings, bridge=bridge)
        assert len(bridge.created) == 1
        assert len(bridge.updated) == 1
    finally:
        db.close()



def test_internal_contacts_prefers_mention_then_group_internal_members():
    db = SessionLocal()
    try:
        group = Group(wechat_group_id="g-contacts", group_name="联系人测试群", enabled=True)
        db.add(group)
        db.flush()
        db.add(GroupMember(group_id=group.id, wechat_member_id="customer", display_name="客户甲", role="customer"))
        db.add(GroupMember(group_id=group.id, wechat_member_id="support-a", display_name="胡五亿", role="internal"))
        db.add(GroupMember(group_id=group.id, wechat_member_id="support-b", display_name="赵丹凤", role="internal"))
        moment = datetime(2026, 9, 4, 6, 38, tzinfo=timezone.utc)
        context = MessageContext(group_id=group.id, trigger_customer_id="customer", first_message_time=moment, last_message_time=moment)
        db.add(context)
        db.flush()
        db.add(WechatMessage(
            source_message_id="mention-message",
            group_id=group.id,
            sender_id="customer",
            sender_name="客户甲",
            sender_role="customer",
            content="@胡五亿 库存不足",
            message_type="text",
            message_time=moment,
            content_hash="mention-message",
            mentioned_names=json.dumps(["胡五亿"], ensure_ascii=False),
            mentioned_member_ids=json.dumps(["support-a"]),
            mentioned_roles=json.dumps(["internal"]),
        ))
        requirement = Requirement(
            context_id=context.id,
            problem_description="库存不足",
            factory="工厂A",
            department="MFG",
            user_name="客户甲",
            requirement_date=moment,
            source_message_ids='["mention-message"]',
        )
        db.add(requirement)
        db.commit()

        assert wechat_internal_contacts(db, requirement) == ["胡五亿"]
        requirement.source_message_ids = '["missing-message"]'
        db.commit()
        # The fallback is all enabled internal members in the same group.
        assert wechat_internal_contacts(db, requirement) == ["胡五亿", "赵丹凤"]
    finally:
        db.close()


def test_requirement_category_rules_and_jira_issue_type_mapping():
    from app.jira_client import _snapshot
    from app.requirement_categories import infer_requirement_category

    cases = {
        "客户反馈接口报错，任务没有生成": ("bug_fix", "Fault"),
        "客户希望优化打印逻辑，减少重复工单": ("enhancement", "Improvement"),
        "客户希望新增导出字段": ("new_requirement", "New Feature"),
        "客户询问这个功能的操作路径": ("operation_issue", "Normal Support"),
        "客户反馈系统权限或参数配置不对": ("configuration_issue", "Normal Support"),
        "客户反馈库存数据和SAP不一致": ("data_issue", "Normal Support"),
    }
    for text, (expected_category, expected_issue_type) in cases.items():
        assert infer_requirement_category(text) == expected_category

    db = SessionLocal()
    try:
        requirement = Requirement(
            context_id=1,
            problem_description="接口返回报错，WT没有生成",
            factory="工厂A",
            department="MFG",
            user_name="测试用户",
            requirement_date=datetime(2026, 10, 8, tzinfo=timezone.utc),
            source_message_ids="[]",
            category=infer_requirement_category("接口返回报错，WT没有生成"),
        )
        requirement.jira_issue_type = "Fault"
        db.add(requirement)
        db.commit()
        snapshot = _snapshot(requirement)
        assert snapshot["需求方向"] == "Bug修复"
        assert snapshot["Jira Issue Type"] == "Fault"
    finally:
        db.close()


def test_duplicate_same_source_with_different_factory_merges():
    from app.db import Base, engine
    from app.services import deduplicate_requirements

    assert str(engine.url).endswith("test_wechat_requirements.db")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        from app.models import MessageContext

        moment = datetime(2026, 10, 8, 3, 4, 39, tzinfo=timezone.utc)
        context = MessageContext(
            group_id=1,
            trigger_customer_id="customer",
            first_message_time=moment,
            last_message_time=moment,
        )
        db.add(context)
        db.flush()
        source_id = "wxkey:test:1"
        first = Requirement(
            context_id=context.id,
            problem_description="客户反馈转库任务混在一起，希望按工厂区分。",
            factory="临港工厂",
            department="MFG",
            user_name="祝金杰",
            requirement_date=moment,
            source_message_ids=f'["{source_id}"]',
        )
        second = Requirement(
            context_id=context.id,
            problem_description="客户反馈转库任务混在一起，希望按工厂区分。",
            factory="南昌工厂",
            department="MFG",
            user_name="祝金杰",
            requirement_date=moment,
            source_message_ids=f'["{source_id}"]',
        )
        db.add_all([first, second])
        db.commit()

        removed = deduplicate_requirements(db)
        rows = db.scalars(
            select(Requirement).where(Requirement.user_name == "祝金杰")
        ).all()

        assert removed == 1
        assert len(rows) == 1
        assert rows[0].id == second.id
        assert rows[0].source_message_ids == f'["{source_id}"]'
    finally:
        db.close()


def test_duplicate_requirements_with_existing_jira_issues_delete(monkeypatch):
    import app.jira_client as jira_client
    from app.db import Base, engine
    from app.services import deduplicate_requirements

    assert str(engine.url).endswith("test_wechat_requirements.db")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)

    class FakeDeleteBridge:
        def __init__(self, settings):
            self.deleted = []

        def delete_issue(self, jira_key):
            self.deleted.append(jira_key)

    fake_bridge = FakeDeleteBridge(None)
    monkeypatch.setattr(jira_client, "JiraBridgeClient", lambda settings: fake_bridge)
    db = SessionLocal()
    try:
        from app.models import MessageContext

        moment = datetime(2026, 10, 8, 3, 0, tzinfo=timezone.utc)
        context = MessageContext(group_id=1, trigger_customer_id="customer", first_message_time=moment, last_message_time=moment)
        db.add(context)
        db.flush()
        source_id = "wxkey:test:duplicate"
        first = Requirement(
            context_id=context.id,
            problem_description="接口返回报错，数据已执行过。",
            factory="工厂A",
            department="MFG",
            user_name="用户A",
            requirement_date=moment,
            source_message_ids=f'["{source_id}"]',
        )
        second = Requirement(
            context_id=context.id,
            problem_description="排查接口返回报错，数据已执行过导致任务未生成。",
            factory="工厂A",
            department="MFG",
            user_name="用户A",
            requirement_date=moment,
            source_message_ids=f'["{source_id}"]',
        )
        db.add_all([first, second])
        db.flush()
        db.add(RequirementJiraLink(
            requirement_id=first.id, project_key="OAS", jira_key="OAS-OLD",
            sync_token="OLD", status="synced", jira_status="Waiting for support",
        ))
        db.add(RequirementJiraLink(
            requirement_id=second.id, project_key="OAS", jira_key="OAS-KEEP",
            sync_token="KEEP", status="synced", jira_status="Waiting for support",
        ))
        db.commit()

        removed = deduplicate_requirements(db)
        db.commit()
        rows = db.scalars(select(Requirement)).all()
        links = db.scalars(select(RequirementJiraLink)).all()

        assert removed == 1
        assert len(rows) == 1 and rows[0].id == second.id
        assert len(links) == 1 and links[0].jira_key == "OAS-KEEP"
        assert fake_bridge.deleted == ["OAS-OLD"]
    finally:
        db.close()


def test_duplicate_merge_failures_commit_independently(monkeypatch):
    """2026-11-20 语义：Jira 撤销失败只告警不阻塞——失败对本地照常合并，
    且不影响其他对的合并（逐对独立提交）。"""

    import app.jira_client as jira_client
    from app.db import Base, engine
    from app.services import deduplicate_requirements

    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)

    class FlakyDeleteBridge:
        def __init__(self, settings):
            self.deleted = []

        def delete_issue(self, jira_key):
            if jira_key == "OAS-FAIL":
                from app.jira_client import JiraBridgeError
                raise JiraBridgeError("delete failed")
            self.deleted.append(jira_key)

    bridge_instance = FlakyDeleteBridge(None)
    bridge_deleted = bridge_instance.deleted
    monkeypatch.setattr(jira_client, "JiraBridgeClient", lambda settings: bridge_instance)
    db = SessionLocal()
    try:
        from app.models import MessageContext

        moment = datetime(2026, 10, 8, 3, 0, tzinfo=timezone.utc).replace(tzinfo=None)
        context = MessageContext(group_id=1, trigger_customer_id="customer", first_message_time=moment, last_message_time=moment)
        db.add(context)
        db.flush()
        specs = [
            ("good-a", "OAS-GOOD-A", "good b", None),
            ("fail-a", "OAS-FAIL", "fail b", None),
        ]
        for first_id, first_key, second_id, _ in specs:
            first = Requirement(
                context_id=context.id, problem_description=f"问题 {first_id}", factory="工厂A",
                department="", user_name="用户", requirement_date=moment,
                source_message_ids=f'["{first_id}"]',
            )
            second = Requirement(
                context_id=context.id, problem_description=f"问题 {first_id} 补充", factory="工厂A",
                department="", user_name="用户", requirement_date=moment,
                source_message_ids=f'["{second_id}"]',
            )
            db.add_all([first, second])
            db.flush()
            db.add(RequirementJiraLink(requirement_id=first.id, project_key="OAS", jira_key=first_key,
                                        sync_token=first_key, status="synced", jira_status="Waiting for support"))
            db.add(RequirementJiraLink(requirement_id=second.id, project_key="OAS",
                                        jira_key=f"OAS-KEEP-{first_key}", sync_token=f"KEEP-{first_key}",
                                        status="synced", jira_status="Waiting for support"))
        db.commit()

        removed = deduplicate_requirements(db)
        db.commit()
        keys = {row.jira_key for row in db.scalars(select(RequirementJiraLink)).all()}
        # 撤销失败不再阻塞合并：两对都完成本地合并（级联合并可能叠加）
        assert removed >= 2
        # 失败的远端撤销被容忍：未传播异常，也从未成功删除 OAS-FAIL
        assert "OAS-FAIL" not in bridge_deleted
        # 失败对的两条链接都随合并被清理，不残留候选态
        assert "OAS-FAIL" not in keys  # 撤销失败侧的链接已随合并清理
    finally:
        db.close()


def test_rewritten_same_incident_with_new_source_messages_merges():
    """A next-day supplement about the same RCS/SAP sync issue is not a new ticket."""
    from app.db import Base, engine
    from app.services import deduplicate_requirements

    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        from app.models import MessageContext

        first_time = datetime(2026, 9, 23, 9, 31, tzinfo=timezone.utc).replace(tzinfo=None)
        second_time = datetime(2026, 9, 24, 8, 29, tzinfo=timezone.utc).replace(tzinfo=None)
        context = MessageContext(group_id=1, trigger_customer_id="customer", first_message_time=first_time, last_message_time=second_time)
        db.add(context)
        db.flush()
        first = Requirement(
            context_id=context.id,
            problem_description="客户反馈RCS中KS01-KS05工作站的货架位置未从SAP同步，确认是网络问题，手动绑定后恢复正常。",
            factory="工厂A", department="", user_name="李泉", requirement_date=first_time,
            source_message_ids='["rcs-source-1"]',
        )
        second = Requirement(
            context_id=context.id,
            problem_description="客户反馈RCS与SAP之间位置未同步，需要排查同步失败的原因。",
            factory="工厂A", department="", user_name="李泉", requirement_date=second_time,
            source_message_ids='["rcs-source-2"]',
        )
        db.add_all([first, second])
        db.commit()

        removed = deduplicate_requirements(db)
        rows = db.scalars(select(Requirement)).all()
        assert removed == 1
        assert len(rows) == 1 and rows[0].id == second.id
        assert set(json.loads(rows[0].source_message_ids)) == {"rcs-source-1", "rcs-source-2"}
    finally:
        db.close()
