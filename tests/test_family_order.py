"""问题族模式必须稳定地把根问题排在子问题前。"""
from datetime import datetime

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import get_settings
from app.db import Base, SessionLocal, engine
from app.main import app
from app.models import Group, MessageContext, Requirement


def setup_function():
    assert str(engine.url).endswith("test_wechat_requirements.db")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    get_settings.cache_clear()


def _seed_entity_cluster():
    """两条没有父链、但业务编号相同的需求：展示根必须是较早单。"""
    with SessionLocal() as db:
        db.add(Group(wechat_group_id="g1", group_name="客户群", enabled=True))
        db.flush()
        for index, (date, desc) in enumerate([
            (datetime(2026, 1, 1), "任务 ZSYNC_ORDER 系统同步失败，请排查根因"),
            (datetime(2026, 1, 2), "任务 ZSYNC_ORDER 同步仍失败，业务已阻塞"),
            (datetime(2026, 1, 3), "任务 ZSYNC_ORDER 已临时手工处理，但需修复自动同步"),
        ], start=1):
            context = MessageContext(
                group_id=1, trigger_customer_id=f"u{index}",
                first_message_time=date, last_message_time=date,
            )
            db.add(context)
            db.flush()
            db.add(Requirement(
                context_id=context.id,
                problem_description=desc,
                factory="工厂A", department="IT", user_name=f"客户{index}",
                requirement_date=date, ticket_number=index,
                source_message_ids="[]",
            ))
        db.commit()


def test_entity_family_uses_earliest_requirement_as_display_root():
    client = TestClient(app)
    _seed_entity_cluster()

    rows = client.get("/api/requirements?include_attachments=false&group_by_family=true").json()
    family = [r for r in rows if r["family_root_id"] == rows[0]["family_root_id"]]
    assert [r["ticket_number"] for r in family] == [1, 2, 3]
    assert family[0]["is_family_root"] is True
    assert family[1]["is_family_root"] is False
    assert family[2]["is_family_root"] is False
    assert family[0]["family_root_id"] == family[1]["family_root_id"] == family[2]["family_root_id"]
    assert family[0]["related_requirement_id"] is None


def test_related_family_uses_parent_as_display_root():
    client = TestClient(app)
    with SessionLocal() as db:
        db.add(Group(wechat_group_id="g1", group_name="客户群", enabled=True))
        db.flush()
        dates = [datetime(2026, 2, 1), datetime(2026, 2, 2)]
        for index, (date, related) in enumerate([(dates[0], None), (dates[1], 1)], start=1):
            context = MessageContext(
                group_id=1, trigger_customer_id=f"u{index}",
                first_message_time=date, last_message_time=date,
            )
            db.add(context)
            db.flush()
            db.add(Requirement(
                context_id=context.id,
                problem_description=f"根因问题 {index}",
                factory="工厂A", department="IT", user_name=f"客户{index}",
                requirement_date=date, ticket_number=index,
                source_message_ids="[]", related_requirement_id=related,
            ))
        db.commit()

    rows = client.get("/api/requirements?include_attachments=false&group_by_family=true").json()
    assert [r["ticket_number"] for r in rows] == [1, 2]
    assert rows[0]["is_family_root"] is True
    assert rows[1]["is_family_root"] is False
    assert rows[1]["related_requirement_id"] == 1


def test_normalize_related_links_flattens_chain_and_breaks_cycle():
    """连环挂载必须归一成子单→根单，不能形成双向环。"""
    from app.services import _normalize_related_links

    with SessionLocal() as db:
        db.add(Group(wechat_group_id="g-cycle", group_name="客户群", enabled=True))
        db.flush()
        rows = []
        specs = [
            (1, datetime(2026, 3, 1), None),
            (2, datetime(2026, 3, 2), 1),   # 正常链：2 -> 1
            (3, datetime(2026, 3, 3), 2),   # 旧数据可能形成链：3 -> 2
            (4, datetime(2026, 3, 4), 5),   # 旧 bug 造成的双向环
            (5, datetime(2026, 3, 5), 4),
        ]
        for ticket, date, related in specs:
            context = MessageContext(
                group_id=1, trigger_customer_id=f"u{ticket}",
                first_message_time=date, last_message_time=date,
            )
            db.add(context)
            db.flush()
            row = Requirement(
                context_id=context.id,
                problem_description=f"问题 {ticket}",
                factory="工厂A", department="IT", user_name=f"客户{ticket}",
                requirement_date=date, ticket_number=ticket,
                source_message_ids="[]", related_requirement_id=related,
            )
            db.add(row)
            rows.append(row)
        db.commit()

        _normalize_related_links(db)
        db.expire_all()

        by_ticket = {
            ticket: db.scalar(select(Requirement).where(Requirement.ticket_number == ticket))
            for ticket in range(1, 6)
        }
        assert by_ticket[1].related_requirement_id is None
        assert by_ticket[2].related_requirement_id == by_ticket[1].id
        assert by_ticket[3].related_requirement_id == by_ticket[1].id
        assert by_ticket[4].related_requirement_id is None
        assert by_ticket[5].related_requirement_id == by_ticket[4].id
