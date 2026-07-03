# ============================================================
# Mid-frequency subword tag matching / 中频子词开长标签测试
# 拍板决策项 #2："利息"能打开"利息面议"，命中权重打对折
# ============================================================

import pytest

from bucket_manager import BucketManager
from cooccurrence_graph import get_graph
from recall_engine import select_recall_candidates


@pytest.mark.asyncio
async def test_midfreq_subword_opens_long_tag(test_config):
    """中频词"利息"（jieba freq≈1400，此前被 _RARE_NAME_MAX_GF=500 拒之门外）
    现在能打开"利息面议"长标签节点。"""
    bucket_mgr = BucketManager(test_config)
    bucket_id = await bucket_mgr.create(
        content="上次说好的欠账要分期偿还。",
        name="旧案欠账",
        tags=["利息面议", "旧案"],
        domain=["日常"],
    )
    buckets = await bucket_mgr.list_all(include_archive=False)
    graph = get_graph(test_config)

    scored, debug = select_recall_candidates(
        query="利息什么时候结",
        buckets=buckets,
        bucket_mgr=bucket_mgr,
        graph=graph,
        config=test_config,
        limit=5,
    )

    assert "利息面议" in debug["matched_nodes"]
    assert scored and scored[0]["bucket"]["id"] == bucket_id


@pytest.mark.asyncio
async def test_subword_hit_is_discounted(test_config):
    """子词开门的节点权重打对折：单独一个中频子词命中不该冒出 medium 证据。"""
    bucket_mgr = BucketManager(test_config)
    await bucket_mgr.create(
        content="上次说好的欠账要分期偿还。",
        name="旧案欠账",
        tags=["利息面议"],
        domain=["日常"],
    )
    buckets = await bucket_mgr.list_all(include_archive=False)
    graph = get_graph(test_config)

    graph_scores, debug = graph.recall_scores("利息什么时候结", eligible_ids=None)
    evidence = debug.get("bucket_evidence") or {}
    for item in evidence.values():
        if "利息面议" in (item.get("direct_nodes") or []):
            # IDF 半价后必须低于 strong_node_weight(3.0) 的单节点 medium 线
            assert item["max_direct_weight"] < 3.0
            break
    else:
        pytest.fail("利息面议 未作为 direct node 命中")
