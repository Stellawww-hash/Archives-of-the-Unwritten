import pytest

from bucket_manager import BucketManager
from cooccurrence_graph import get_graph
from memory_edges import MemoryEdgeStore
from recall_engine import passes_evidence, recall_settings, select_recall_candidates


@pytest.mark.asyncio
async def test_exact_recall_requires_known_graph_node(test_config):
    bucket_mgr = BucketManager(test_config)
    bucket_id = await bucket_mgr.create(
        content="小橘把猫抓板推到门口，等Stella夸她。",
        name="小橘猫抓板",
        tags=["小橘", "猫抓板"],
        domain=["日常"],
    )
    buckets = await bucket_mgr.list_all(include_archive=False)
    graph = get_graph(test_config)

    scored, debug = select_recall_candidates(
        query="小橘猫抓板后来怎么样",
        buckets=buckets,
        bucket_mgr=bucket_mgr,
        graph=graph,
        config=test_config,
        limit=5,
    )

    assert scored
    assert scored[0]["bucket"]["id"] == bucket_id
    assert "小橘" in debug["matched_nodes"] or "猫抓板" in debug["matched_nodes"]
    # 查询直接命中 ≥2 个图节点 → 强证据
    assert scored[0]["evidence"] == "strong"
    assert passes_evidence(scored[0], "medium")

    empty, empty_debug = select_recall_candidates(
        query="今天怎么样呀",
        buckets=buckets,
        bucket_mgr=bucket_mgr,
        graph=graph,
        config=test_config,
        limit=5,
    )

    assert empty == []
    assert empty_debug["reason"] == "no_exact_node"


@pytest.mark.asyncio
async def test_exact_recall_matches_specific_entity_inside_long_node(test_config):
    bucket_mgr = BucketManager(test_config)
    bucket_id = await bucket_mgr.create(
        content="彩叶和辉夜姬的结局有首尾闭环。",
        name="接住断线的辉夜姬",
        tags=["超时空辉夜姬", "彩叶"],
        domain=["影视"],
    )
    buckets = await bucket_mgr.list_all(include_archive=False)
    graph = get_graph(test_config)

    scored, debug = select_recall_candidates(
        query="辉夜姬",
        buckets=buckets,
        bucket_mgr=bucket_mgr,
        graph=graph,
        config=test_config,
        limit=5,
    )

    assert scored
    assert scored[0]["bucket"]["id"] == bucket_id
    assert any("辉夜姬" in node for node in debug["matched_nodes"])


@pytest.mark.asyncio
async def test_archived_recall_matches_tags_only(test_config):
    bucket_mgr = BucketManager(test_config)
    bucket_id = await bucket_mgr.create(
        content="独有正文米线线索只放在正文里，归档后不能靠它召回。",
        name="相似旧标题",
        tags=["米线手动标签"],
        domain=["生活"],
    )
    assert await bucket_mgr.archive(bucket_id)

    buckets = await bucket_mgr.list_all(include_archive=True)
    graph = get_graph(test_config)

    body_hit, _body_debug = select_recall_candidates(
        query="独有正文米线线索",
        buckets=buckets,
        bucket_mgr=bucket_mgr,
        graph=graph,
        config=test_config,
        limit=5,
    )
    title_hit, _title_debug = select_recall_candidates(
        query="相似旧标题",
        buckets=buckets,
        bucket_mgr=bucket_mgr,
        graph=graph,
        config=test_config,
        limit=5,
    )
    tag_hit, tag_debug = select_recall_candidates(
        query="还记得米线手动标签吗",
        buckets=buckets,
        bucket_mgr=bucket_mgr,
        graph=graph,
        config=test_config,
        limit=5,
    )

    assert body_hit == []
    assert title_hit == []
    assert tag_hit
    assert tag_hit[0]["bucket"]["id"] == bucket_id
    assert tag_hit[0]["match_reason"] == "archive_tag"
    assert tag_hit[0]["matched_tags"] == ["米线手动标签"]
    assert tag_debug["archived_tag_matches"] == [{"id": bucket_id, "tags": ["米线手动标签"]}]


def test_auto_edges_wait_for_review_and_reject_blocks_revival(test_config):
    store = MemoryEdgeStore(test_config)

    auto = store.add_edge("a", "b", "relates_to", confidence=0.95, origin="auto")

    assert auto is not None
    assert store.related_edges(["a"], min_confidence=0.55) == []

    confirmed = store.confirm_edge("a", "b", "relates_to")

    assert confirmed["origin"] == "confirmed"
    assert {edge["target"] for edge in store.related_edges(["a"], min_confidence=0.55)} == {"b"}

    rejected = store.reject_edge("a", "b", "relates_to")

    assert rejected["origin"] == "rejected"
    assert store.related_edges(["a"], min_confidence=0.0) == []
    assert store.add_edge("b", "a", "relates_to", confidence=0.95, origin="auto") is None


@pytest.mark.asyncio
async def test_weak_single_common_node_is_flagged(test_config):
    """一个到处出现的词、且没有名字/标签作证 → 弱证据。
    归一化让头名 graph_score 恒为 1.0，所以分数本身分不出强弱，靠 evidence 分。"""
    bucket_mgr = BucketManager(test_config)
    for i, extra in enumerate(["晨跑", "打伞", "洗照片", "改闹钟"]):
        await bucket_mgr.create(
            content=f"今天{extra}之后顺路买了 latte 才回家。",
            name=f"随手记{i}",
            tags=[extra],
            domain=["日常"],
        )
    buckets = await bucket_mgr.list_all(include_archive=False)
    graph = get_graph(test_config)

    scored, debug = select_recall_candidates(
        query="latte",
        buckets=buckets,
        bucket_mgr=bucket_mgr,
        graph=graph,
        config=test_config,
        limit=5,
    )

    assert scored
    assert "latte" in debug["matched_nodes"]
    # 头名归一化满分 —— 这正是分数拦不住它的原因
    assert scored[0]["graph_score"] == 1.0
    for item in scored:
        if item["direct_nodes"] == ["latte"]:
            assert item["evidence"] == "weak"
    assert not passes_evidence(scored[0], "medium")
    assert passes_evidence(scored[0], "weak")


@pytest.mark.asyncio
async def test_single_node_corroborated_by_name_passes(test_config):
    """单节点命中，但词写进了名字/标签（关键词那路作证）→ 中证据，能过默认门槛。"""
    bucket_mgr = BucketManager(test_config)
    bucket_id = await bucket_mgr.create(
        content="moonriver 歌单是那晚一起收藏的。",
        name="moonriver 歌单",
        tags=["moonriver"],
        domain=["日常"],
    )
    buckets = await bucket_mgr.list_all(include_archive=False)
    graph = get_graph(test_config)

    scored, _debug = select_recall_candidates(
        query="moonriver",
        buckets=buckets,
        bucket_mgr=bucket_mgr,
        graph=graph,
        config=test_config,
        limit=5,
    )

    assert scored
    assert scored[0]["bucket"]["id"] == bucket_id
    assert scored[0]["direct_nodes"] == ["moonriver"]
    assert scored[0]["evidence"] == "medium"
    assert passes_evidence(scored[0], "medium")
    assert not passes_evidence(scored[0], "strong")


def test_recall_settings_min_evidence_whitelist():
    assert recall_settings({})["min_evidence"] == "medium"
    assert recall_settings({"recall": {"min_evidence": "strong"}})["min_evidence"] == "strong"
    # 非法值回落默认，不让配置错字放松门槛
    assert recall_settings({"recall": {"min_evidence": "banana"}})["min_evidence"] == "medium"
