# ============================================================
# Second-tier semantic fallback tests / 二梯队语义兜底测试
#
# All engine calls are stubbed — no network, no real embeddings.
# 引擎全部打桩，不碰网络不打真 API。
# ============================================================

import pytest

from bucket_manager import BucketManager
from cooccurrence_graph import get_graph
from recall_engine import (
    recall_with_fallback,
    select_recall_candidates,
    semantic_settings,
)


class FakeEngine:
    """Stub engine returning canned similarities. 记录调用次数供零稀释断言。"""

    def __init__(self, sims: dict, enabled: bool = True):
        self.sims = sims
        self.enabled = enabled
        self.search_calls = 0

    async def search_similar(self, query, top_k=10, eligible_ids=None):
        self.search_calls += 1
        items = [
            (bucket_id, sim)
            for bucket_id, sim in self.sims.items()
            if eligible_ids is None or bucket_id in eligible_ids
        ]
        items.sort(key=lambda x: x[1], reverse=True)
        return items[:top_k]


def _with_semantic(config: dict, **overrides) -> dict:
    cfg = dict(config)
    recall_cfg = dict(cfg.get("recall") or {})
    sem = {"enabled": True, "min_cosine": 0.70, "top_k": 3, "corroborate_ratio": 40}
    sem.update(overrides)
    recall_cfg["semantic"] = sem
    cfg["recall"] = recall_cfg
    return cfg


@pytest.mark.asyncio
async def test_first_tier_hit_never_calls_semantic(test_config):
    """一梯队有货时向量绝不出场（零稀释）。"""
    bucket_mgr = BucketManager(test_config)
    bucket_id = await bucket_mgr.create(
        content="小橘把猫抓板推到门口，等Stella夸她。",
        name="小橘猫抓板",
        tags=["小橘", "猫抓板"],
        domain=["日常"],
    )
    buckets = await bucket_mgr.list_all(include_archive=False)
    graph = get_graph(test_config)
    config = _with_semantic(test_config)
    engine = FakeEngine({bucket_id: 0.99})

    scored, debug = await recall_with_fallback(
        query="小橘猫抓板后来怎么样",
        buckets=buckets,
        bucket_mgr=bucket_mgr,
        graph=graph,
        config=config,
        limit=5,
        engine=engine,
    )

    assert scored and scored[0]["bucket"]["id"] == bucket_id
    assert engine.search_calls == 0
    assert "source" not in scored[0]
    assert debug["first_tier_reason"] == "ok"


@pytest.mark.asyncio
async def test_fallback_injects_corroborated_hit_and_recalls_feel(test_config):
    """一梯队白卷 + 高 cosine + 字面佐证 → medium 注入；feel 桶只能从这条路浮上来。"""
    bucket_mgr = BucketManager(test_config)
    feel_id = await bucket_mgr.create(
        content="被亲一口的旧案，回函三段，定性欺人太甚。",
        name="亲一口旧案",
        tags=["旧案"],
        domain=["感受"],
        bucket_type="feel",
    )
    buckets = await bucket_mgr.list_all(include_archive=False)
    graph = get_graph(test_config)
    config = _with_semantic(test_config)
    engine = FakeEngine({feel_id: 0.85})

    # 一梯队：feel 桶设计上永不出现
    first, first_debug = select_recall_candidates(
        query="亲一口",
        buckets=buckets,
        bucket_mgr=bucket_mgr,
        graph=graph,
        config=config,
        limit=5,
    )
    assert first == []

    scored, debug = await recall_with_fallback(
        query="亲一口",
        buckets=buckets,
        bucket_mgr=bucket_mgr,
        graph=graph,
        config=config,
        limit=5,
        engine=engine,
    )

    assert engine.search_calls == 1
    assert scored and scored[0]["bucket"]["id"] == feel_id
    assert scored[0]["source"] == "semantic"
    assert scored[0]["evidence"] == "medium"
    assert scored[0]["score"] == pytest.approx(0.85)
    assert debug["reason"] == "semantic_fallback"
    assert debug["semantic_debug"]["injected"] == 1


@pytest.mark.asyncio
async def test_fallback_rejects_pure_semantic_drift(test_config):
    """cosine 高但字面零交集 = 语义漂移，只进 debug 不注入（宁缺毋滥）。"""
    bucket_mgr = BucketManager(test_config)
    bucket_id = await bucket_mgr.create(
        content="今天猫在窗台晒太阳，很可爱。",
        name="猫晒太阳",
        tags=["猫"],
        domain=["日常"],
    )
    buckets = await bucket_mgr.list_all(include_archive=False)
    graph = get_graph(test_config)
    config = _with_semantic(test_config)
    engine = FakeEngine({bucket_id: 0.92})

    scored, debug = await recall_with_fallback(
        query="量子场论期末考试成绩",
        buckets=buckets,
        bucket_mgr=bucket_mgr,
        graph=graph,
        config=config,
        limit=5,
        engine=engine,
    )

    assert scored == []
    sem = debug["semantic_debug"]
    assert sem["injected"] == 0
    assert sem["rejected_weak"] and sem["rejected_weak"][0]["id"] == bucket_id


@pytest.mark.asyncio
async def test_noise_bucket_stays_buried(test_config):
    """噪声桶（settled + importance=1）是用户亲手标的垃圾，fallback 不捞。
    用 feel 型确保一梯队必 miss，纯测二梯队的噪声排除。"""
    bucket_mgr = BucketManager(test_config)
    noise_id = await bucket_mgr.create(
        content="被亲一口的旧案存根。",
        name="亲一口存根",
        tags=[],
        domain=["感受"],
        bucket_type="feel",
        settled=True,
        importance=1,
    )
    buckets = await bucket_mgr.list_all(include_archive=False)
    graph = get_graph(test_config)
    config = _with_semantic(test_config)
    engine = FakeEngine({noise_id: 0.95})

    scored, debug = await recall_with_fallback(
        query="亲一口",
        buckets=buckets,
        bucket_mgr=bucket_mgr,
        graph=graph,
        config=config,
        limit=5,
        engine=engine,
    )

    assert scored == []
    assert debug["semantic_debug"]["reason"] in ("no_eligible_buckets", "below_threshold")


@pytest.mark.asyncio
async def test_disabled_behaves_bitwise_like_first_tier(test_config):
    """semantic.enabled=false（默认）时与现役一梯队 bit 级一致（回归门）。"""
    bucket_mgr = BucketManager(test_config)
    feel_id = await bucket_mgr.create(
        content="被亲一口的旧案。",
        name="亲一口旧案",
        tags=["旧案"],
        domain=["感受"],
        bucket_type="feel",
    )
    buckets = await bucket_mgr.list_all(include_archive=False)
    graph = get_graph(test_config)
    engine = FakeEngine({feel_id: 0.99})

    # 不加 semantic 段 = 出厂默认关闭
    assert semantic_settings(test_config)["enabled"] is False

    baseline, baseline_debug = select_recall_candidates(
        query="亲一口",
        buckets=buckets,
        bucket_mgr=bucket_mgr,
        graph=graph,
        config=test_config,
        limit=5,
    )
    scored, debug = await recall_with_fallback(
        query="亲一口",
        buckets=buckets,
        bucket_mgr=bucket_mgr,
        graph=graph,
        config=test_config,
        limit=5,
        engine=engine,
    )

    assert engine.search_calls == 0
    assert scored == baseline
    assert debug.get("reason") == baseline_debug.get("reason")
    assert "semantic_debug" not in debug
