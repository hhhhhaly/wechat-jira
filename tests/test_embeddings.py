"""Vector similarity deduplication tests (all offline, mocked embeddings)."""

from datetime import datetime, timedelta, timezone

import pytest

from app.config import get_settings
from app.db import Base, SessionLocal, engine
from app.embeddings import EmbeddingClient, cosine_similarity
from app.models import Group, MessageContext, Requirement


def setup_function():
    EmbeddingClient._disabled_until = 0.0
    assert str(engine.url).endswith("test_wechat_requirements.db")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    get_settings.cache_clear()


def _enable_embeddings(monkeypatch):
    monkeypatch.setenv("EMBEDDING_MODEL", "test-embedding")
    monkeypatch.setenv("EMBEDDING_BASE_URL", "http://embedding.test")
    get_settings.cache_clear()


def _seed_requirement(db, group, context, description, message_id, minute=0):
    moment = datetime(2026, 9, 3, 1, 10, tzinfo=timezone.utc) + timedelta(minutes=minute)
    return Requirement(
        context_id=context.id,
        problem_description=description,
        factory="工厂A",
        department="",
        user_name="客户A",
        requirement_date=moment,
        source_message_ids=f'["{message_id}"]',
    )


def _seed_world(db):
    group = Group(wechat_group_id="g1", group_name="客户群", enabled=True)
    db.add(group)
    db.flush()
    moment = datetime(2026, 9, 3, 1, 10, tzinfo=timezone.utc)
    context = MessageContext(
        group_id=group.id,
        trigger_customer_id="u1",
        first_message_time=moment,
        last_message_time=moment,
        message_count=1,
    )
    db.add(context)
    db.flush()
    return group, context


def test_cosine_similarity_math():
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert cosine_similarity([1.0, 0.0], [-1.0, 0.0]) == pytest.approx(-1.0)
    assert cosine_similarity([], [1.0]) == 0.0
    assert cosine_similarity([0.0, 0.0], [1.0, 1.0]) == 0.0


def test_find_semantic_candidate_merges_paraphrase_with_vectors(monkeypatch):
    from app.services import _find_semantic_candidate

    _enable_embeddings(monkeypatch)
    monkeypatch.setattr(
        "app.services._vector_for_texts",
        lambda texts: [[0.99, 0.12] for _ in texts],
    )
    with SessionLocal() as db:
        group, context = _seed_world(db)
        existing = _seed_requirement(db, group, context, "希望可以把报表一次性下载下来", "m1")
        db.add(existing)
        db.commit()
        candidate, score, reason, _veto = _find_semantic_candidate(
            db, group, "数据表格能不能打包保存", "客户A"
        )
        assert candidate is not None
        assert candidate.id == existing.id
        assert score >= 0.75
        assert "向量相似度" in reason
        # The comparison must also prime the vector cache for the existing row.
        from app.models import RequirementEmbedding

        db.flush()
        cached = (
            db.query(RequirementEmbedding)
            .filter_by(requirement_id=existing.id)
            .one_or_none()
        )
        assert cached is not None
        assert cached.model == "test-embedding"


def test_embedding_failure_falls_back_to_keyword_scoring(monkeypatch):
    from app.services import _find_semantic_candidate

    _enable_embeddings(monkeypatch)
    monkeypatch.setattr("app.services._vector_for_texts", lambda texts: None)
    with SessionLocal() as db:
        group, context = _seed_world(db)
        db.add(_seed_requirement(db, group, context, "希望可以把报表一次性下载下来", "m1"))
        db.commit()
        candidate, score, reason, _veto = _find_semantic_candidate(
            db, group, "数据表格能不能打包保存", "客户A"
        )
        # Without vectors, no shared keyword proves these are the same need.
        assert score < 0.55


def test_durable_dedup_merges_rewritten_duplicate_with_vectors(monkeypatch):
    from app.services import deduplicate_requirements

    _enable_embeddings(monkeypatch)
    monkeypatch.setattr(
        "app.services._vector_for_texts", lambda texts: [[0.95, 0.28]] * len(texts)
    )
    with SessionLocal() as db:
        group, context = _seed_world(db)
        first = _seed_requirement(db, group, context, "希望可以把报表一次性下载下来", "m1", 0)
        second = _seed_requirement(
            db, group, context, "数据表格能不能打包保存", "m2", 5
        )
        db.add_all([first, second])
        db.commit()
        removed = deduplicate_requirements(db)
        assert removed == 1
        remaining = db.query(Requirement).all()
        assert len(remaining) == 1
        assert "向量相似度" in remaining[0].merge_reason


def test_durable_dedup_keeps_distinct_topics_with_low_similarity(monkeypatch):
    from app.services import deduplicate_requirements

    _enable_embeddings(monkeypatch)

    def orthogonal_vectors(texts):
        return [[1.0, 0.0] if i % 2 == 0 else [0.0, 1.0] for i, _ in enumerate(texts)]

    monkeypatch.setattr("app.services._vector_for_texts", orthogonal_vectors)
    with SessionLocal() as db:
        group, context = _seed_world(db)
        first = _seed_requirement(db, group, context, "希望可以把报表一次性下载下来", "m1", 0)
        second = _seed_requirement(db, group, context, "拣货标签缺少SN", "m2", 5)
        db.add_all([first, second])
        db.commit()
        assert deduplicate_requirements(db) == 0
        assert db.query(Requirement).count() == 2


def test_same_customer_vector_below_merge_threshold_not_auto_merged(monkeypatch):
    """回归（生产库 #8/#4/#6 实证）：同客户向量 0.68~0.79 不得自动合并。

    旧逻辑对同客户向量 +0.08 后再过 0.75 硬门，等效把 0.82 的配置阈值
    降到了 0.67；本用例 cosine=0.78 必须停留在复查区间。
    """
    from app.services import _find_semantic_candidate

    _enable_embeddings(monkeypatch)

    def vectors(texts):
        # 新文本方向 [0.78, 0.62]，旧文本 [1, 0]，cosine≈0.78
        return [[0.78, 0.62] if "上传" in t else [1.0, 0.0] for t in texts]

    monkeypatch.setattr("app.services._vector_for_texts", vectors)
    with SessionLocal() as db:
        group, context = _seed_world(db)
        db.add(_seed_requirement(db, group, context, "PDA 转库任务没有生成", "m1"))
        db.commit()
        candidate, score, reason, _veto = _find_semantic_candidate(
            db, group, "转库上传成功后 PDA 没有任务", "客户A")
        assert candidate is not None
        settings = get_settings()
        assert score >= settings.embedding_review_threshold
        assert score < settings.embedding_merge_threshold
        assert score == pytest.approx(0.78, abs=0.01)
        assert "向量相似度 0.78" in reason


def test_two_shared_topic_words_do_not_auto_merge(monkeypatch):
    """回归（生产库 #4/#5 实证）：两个共同领域词 + 同客户不得自动合并。

    旧算术：2 词 +0.65 + 同客户 0.1 = 0.75，恰好触发硬编码自动合并门。
    """
    from app.services import _find_semantic_candidate

    monkeypatch.setattr("app.services._vector_for_texts", lambda texts: None)
    with SessionLocal() as db:
        group, context = _seed_world(db)
        db.add(_seed_requirement(db, group, context, "订单导出报错", "m1"))
        db.commit()
        candidate, score, _reason, _veto = _find_semantic_candidate(
            db, group, "订单上传报错", "客户A")
        assert candidate is not None
        settings = get_settings()
        assert settings.embedding_review_threshold <= score < settings.embedding_merge_threshold


def test_durable_dedup_entity_veto_keeps_different_orders(monkeypatch):
    """回归：向量高度相似但业务单号不同 → 持久去重必须保留两条。

    旧逻辑 deduplicate_requirements 没有 entity_veto，相同表述的不同
    工单会被删行合并。
    """
    from app.services import deduplicate_requirements

    _enable_embeddings(monkeypatch)
    monkeypatch.setattr(
        "app.services._vector_for_texts", lambda texts: [[0.95, 0.28]] * len(texts)
    )
    with SessionLocal() as db:
        group, context = _seed_world(db)
        first = _seed_requirement(db, group, context, "TSP20260001 导出失败", "m1", 0)
        second = _seed_requirement(db, group, context, "TSP20260002 导出失败", "m2", 5)
        db.add_all([first, second])
        db.commit()
        removed = deduplicate_requirements(db)
        assert removed == 0
        assert db.query(Requirement).count() == 2


def test_semantic_candidate_window_excludes_old_rows_without_business_id(monkeypatch):
    """回归：无共同业务编号的候选只在 72h 窗口内比较，数月前同域需求不再吸新消息。"""
    from app.services import _find_semantic_candidate

    monkeypatch.setattr("app.services._vector_for_texts", lambda texts: None)
    with SessionLocal() as db:
        group, context = _seed_world(db)
        db.add(_seed_requirement(db, group, context, "导出报错的问题", "m1", 0))
        db.commit()
        base = datetime(2026, 9, 3, 1, 10, tzinfo=timezone.utc).replace(tzinfo=None)
        candidate, score, _reason, _veto = _find_semantic_candidate(
            db, group, "导出又报错了", "客户A", now=base + timedelta(days=4))
        assert candidate is None
        assert score == 0.0


def test_business_id_recurrence_bypasses_window(monkeypatch):
    """回归：相同业务编号的复发不受 72h 窗口限制（同对象数周后仍同一族问题）。"""
    from app.services import _find_semantic_candidate

    monkeypatch.setattr("app.services._vector_for_texts", lambda texts: None)
    with SessionLocal() as db:
        group, context = _seed_world(db)
        db.add(_seed_requirement(db, group, context, "订单 6000222157 库存没有扣减", "m1", 0))
        db.commit()
        base = datetime(2026, 9, 3, 1, 10, tzinfo=timezone.utc).replace(tzinfo=None)
        candidate, score, reason, _veto = _find_semantic_candidate(
            db, group, "6000222157 库存还是没有扣减", "客户A", now=base + timedelta(days=5))
        assert candidate is not None
        assert score >= get_settings().embedding_merge_threshold
        assert "相同业务编号" in reason
