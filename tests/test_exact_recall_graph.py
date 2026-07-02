import pytest

from bucket_manager import BucketManager
from cooccurrence_graph import get_graph
from memory_edges import MemoryEdgeStore
from recall_engine import select_recall_candidates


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
