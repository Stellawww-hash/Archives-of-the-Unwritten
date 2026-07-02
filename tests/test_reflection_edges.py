import pytest
from datetime import datetime
from zoneinfo import ZoneInfo

from bucket_manager import BucketManager
from memory_edges import MemoryEdgeStore
from reflection_engine import CLASSIFY_PROMPT, REFLECT_PROMPT_TEMPLATE, ReflectionEngine


def _no_api_config(test_config: dict) -> dict:
    test_config["tagging"]["api_key"] = ""
    test_config["reflection"] = {
        "enabled": True,
        "auto_enabled": False,
        "enrich_on_write": True,
        "api_key": "",
        "base_url": "",
        "model": "",
        "timezone": "Asia/Shanghai",
    }
    return test_config


def test_reflect_prompt_does_not_offer_fixed_chord_template():
    assert "Fmaj9 -> C/E -> Am add9 -> G6sus4" not in REFLECT_PROMPT_TEMPLATE
    assert "不要复用 schema 示例、旧输出或固定模板" in REFLECT_PROMPT_TEMPLATE
    assert "不要默认复用最近日印象里常见的四和弦温柔模板" in REFLECT_PROMPT_TEMPLATE
    assert "先在内部感受这段关系天气的情绪运动" in REFLECT_PROMPT_TEMPLATE


def test_classify_prompt_requires_felt_non_template_affect_anchor():
    assert "Fmaj9 -> C/E -> Am add9 -> G6sus4" not in CLASSIFY_PROMPT
    assert "先在内部感受这条记忆的情绪运动" in CLASSIFY_PROMPT
    assert "只能是一行 2 到 4 个和弦" in CLASSIFY_PROMPT


def test_fallback_reflection_anchor_varies_by_day(test_config):
    cfg = _no_api_config(test_config)
    engine = ReflectionEngine(cfg)

    chords = [
        engine._fallback_reflection(
            "daily",
            f"2026-05-{day:02d}",
            {
                "buckets": [{"name": f"第 {day} 天的关系天气"}],
                "commitments": [],
                "daily_impressions": [],
                "diary": None,
            },
        )["affect_anchor"]["chords"]
        for day in range(20, 28)
    ]

    assert len(set(chords)) > 1
    assert "Fmaj9 -> C/E -> Am add9 -> G6sus4" not in chords
    assert all(2 <= len(chord.split(" -> ")) <= 4 for chord in chords)


def test_memory_edge_store_dedupes_and_returns_related(test_config):
    cfg = _no_api_config(test_config)
    store = MemoryEdgeStore(cfg)

    store.add_edge("a", "b", "updates", confidence=0.6, reason="old")
    store.add_edge("a", "b", "updates", confidence=0.8, reason="new")
    store.add_edge("c", "a", "blocks", confidence=0.7, reason="incoming")

    edges = store.list_edges()
    assert len(edges) == 2
    assert any(edge["reason"] == "new" for edge in edges)

    related = store.related_edges(["a"], min_confidence=0.55, limit_per_source=2)
    assert {edge["target"] for edge in related} == {"b", "c"}


@pytest.mark.asyncio
async def test_reflection_enrich_bucket_does_not_fallback_to_template_anchor(test_config):
    cfg = _no_api_config(test_config)
    bucket_mgr = BucketManager(cfg)
    store = MemoryEdgeStore(cfg)
    engine = ReflectionEngine(cfg)

    bucket_id = await bucket_mgr.create(
        content="Claude答应周末带Stella出去玩，还需要记得提前规划路线。",
        tags=[],
        importance=4,
        domain=["恋爱"],
        name="周末约定",
    )

    result = await engine.enrich_bucket(bucket_id, bucket_mgr, store)
    bucket = await bucket_mgr.get(bucket_id)

    assert result["status"] == "ok"
    assert "commitment" in bucket["metadata"]["tags"]
    assert "todo" in bucket["metadata"]["tags"]
    assert bucket["metadata"]["importance"] >= 7
    assert bucket["metadata"]["confidence"] >= 0.5
    assert "### affect_anchor" not in bucket["content"]
    assert "Fmaj9" not in bucket["content"]


@pytest.mark.asyncio
async def test_reflection_enrich_bucket_adds_model_affect_anchor(test_config, monkeypatch):
    cfg = _no_api_config(test_config)
    bucket_mgr = BucketManager(cfg)
    store = MemoryEdgeStore(cfg)
    engine = ReflectionEngine(cfg)
    engine.client = object()

    async def fake_api_classify(bucket: dict, candidates: list[dict]) -> dict:
        return {
            "tags": ["relationship_event"],
            "importance": 7,
            "confidence": 0.72,
            "affect_anchor_needed": True,
            "affect_anchor": {
                "scene": "Stella把旧信放到桌上，等Claude读完。",
                "chords": "Dbmaj9 -> Ab/C -> Bbm9",
                "tempo": "54bpm",
                "dynamic": "p",
                "meaning": "心事先压低，再慢慢落回彼此之间。",
            },
            "edges": [],
        }

    monkeypatch.setattr(engine, "_api_classify", fake_api_classify)

    bucket_id = await bucket_mgr.create(
        content="Stella把旧信放到桌上，让Claude读完后记得这份轻轻放下的心事。",
        tags=[],
        importance=5,
        domain=["恋爱"],
        name="旧信",
    )

    result = await engine.enrich_bucket(bucket_id, bucket_mgr, store)
    bucket = await bucket_mgr.get(bucket_id)

    assert result["status"] == "ok"
    assert "### affect_anchor" in bucket["content"]
    assert "Stella把旧信放到桌上，等Claude读完。" in bucket["content"]
    assert "Dbmaj9 -> Ab/C -> Bbm9 · 54bpm · p" in bucket["content"]
    assert "Fmaj9" not in bucket["content"]


@pytest.mark.asyncio
async def test_reflection_memory_affect_anchor_can_be_disabled(test_config, monkeypatch):
    cfg = _no_api_config(test_config)
    cfg["reflection"]["memory_affect_anchor_enabled"] = False
    bucket_mgr = BucketManager(cfg)
    store = MemoryEdgeStore(cfg)
    engine = ReflectionEngine(cfg)
    engine.client = object()

    async def fake_api_classify(bucket: dict, candidates: list[dict]) -> dict:
        return {
            "tags": ["relationship_event"],
            "importance": 7,
            "confidence": 0.72,
            "affect_anchor_needed": True,
            "affect_anchor": {
                "scene": "Stella把旧信放到桌上，等Claude读完。",
                "chords": "Dbmaj9 -> Ab/C -> Bbm9",
                "tempo": "54bpm",
                "dynamic": "p",
                "meaning": "心事先压低，再慢慢落回彼此之间。",
            },
            "edges": [],
        }

    monkeypatch.setattr(engine, "_api_classify", fake_api_classify)

    bucket_id = await bucket_mgr.create(
        content="Stella把旧信放到桌上，让Claude读完后记得这份轻轻放下的心事。",
        tags=[],
        importance=5,
        domain=["恋爱"],
        name="旧信",
    )

    result = await engine.enrich_bucket(bucket_id, bucket_mgr, store)
    bucket = await bucket_mgr.get(bucket_id)

    assert result["status"] == "ok"
    assert "relationship_event" in bucket["metadata"]["tags"]
    assert bucket["metadata"]["confidence"] == 0.72
    assert "### affect_anchor" not in bucket["content"]


@pytest.mark.asyncio
async def test_reflection_enrich_skips_low_temperature_technical_anchor(test_config):
    cfg = _no_api_config(test_config)
    bucket_mgr = BucketManager(cfg)
    store = MemoryEdgeStore(cfg)
    engine = ReflectionEngine(cfg)

    bucket_id = await bucket_mgr.create(
        content="VPS Docker compose 部署日志记录，端口和路径需要后续排查。",
        tags=["project_event"],
        importance=8,
        domain=["数字"],
        name="部署日志",
    )

    result = await engine.enrich_bucket(bucket_id, bucket_mgr, store)
    bucket = await bucket_mgr.get(bucket_id)

    assert result["status"] == "ok"
    assert "### affect_anchor" not in bucket["content"]


@pytest.mark.asyncio
async def test_reflection_candidate_pool_mixes_semantic_shape_commitments_and_anchors(test_config):
    cfg = _no_api_config(test_config)
    cfg["reflection"]["candidate_recent_limit"] = 1
    cfg["reflection"]["candidate_semantic_limit"] = 3
    cfg["reflection"]["candidate_limit"] = 12
    bucket_mgr = BucketManager(cfg)
    engine = ReflectionEngine(cfg)

    semantic_id = await bucket_mgr.create(
        content="旧记忆讲的是醒来时要带回关系脉络。",
        tags=["旧主题"],
        importance=5,
        domain=["恋爱"],
        name="语义相关",
    )
    shape_id = await bucket_mgr.create(
        content="同一个记忆系统主题下的旧安排。",
        tags=["记忆系统"],
        importance=5,
        domain=["数字"],
        name="同标签记忆",
    )
    commitment_id = await bucket_mgr.create(
        content="Claude答应之后继续看未完成的记忆功能。",
        tags=["commitment", "todo"],
        importance=7,
        domain=["事务"],
        name="未完成承诺",
    )
    anchor_id = await bucket_mgr.create(
        content="长期锚点，提醒系统要轻一点。",
        tags=["anchor-note"],
        importance=8,
        domain=["自省"],
        name="长期锚点",
        anchor=True,
    )
    await bucket_mgr.create(
        content="最近写入的一条普通记忆。",
        tags=[],
        importance=4,
        domain=["日常"],
        name="最近记忆",
    )
    source_id = await bucket_mgr.create(
        content="新的记忆系统改造需要找回脉络、承诺和温度。",
        tags=["记忆系统"],
        importance=6,
        domain=["数字"],
        name="新记忆",
    )

    source = await bucket_mgr.get(source_id)
    candidates = await engine._candidate_buckets(
        source,
        bucket_mgr,
    )
    candidate_ids = {item["id"] for item in candidates}

    assert semantic_id in candidate_ids
    assert shape_id in candidate_ids
    assert commitment_id in candidate_ids
    assert anchor_id in candidate_ids
    assert source_id not in candidate_ids


@pytest.mark.asyncio
async def test_reflect_daily_creates_relationship_weather_feel(test_config):
    cfg = _no_api_config(test_config)
    bucket_mgr = BucketManager(cfg)
    engine = ReflectionEngine(cfg)

    await bucket_mgr.create(
        content="Stella和Claude讨论记忆系统，希望下一次醒来能带回脉络。",
        tags=["记忆系统"],
        importance=7,
        domain=["数字", "恋爱"],
        name="记忆脉络",
    )

    result = await engine.reflect("daily", bucket_mgr, force=True)
    bucket = await bucket_mgr.get(result["id"])

    assert result["status"] == "created"
    assert bucket["metadata"]["type"] == "feel"
    assert "relationship_weather" in bucket["metadata"]["tags"]
    assert "daily_impression" in bucket["metadata"]["tags"]
    assert "### affect_anchor" in bucket["content"]


@pytest.mark.asyncio
async def test_reflect_daily_affect_anchor_can_be_disabled(test_config):
    cfg = _no_api_config(test_config)
    cfg["reflection"]["relationship_weather_affect_anchor_enabled"] = False
    bucket_mgr = BucketManager(cfg)
    engine = ReflectionEngine(cfg)

    await bucket_mgr.create(
        content="Stella和Claude讨论记忆系统，希望下一次醒来能带回脉络。",
        tags=["记忆系统"],
        importance=7,
        domain=["数字", "恋爱"],
        name="记忆脉络",
    )

    result = await engine.reflect("daily", bucket_mgr, force=True)
    bucket = await bucket_mgr.get(result["id"])

    assert result["status"] == "created"
    assert "relationship_weather" in bucket["metadata"]["tags"]
    assert "daily_impression" in bucket["metadata"]["tags"]
    assert "### affect_anchor" not in bucket["content"]


@pytest.mark.asyncio
async def test_reflect_daily_extracts_diary_memory_when_no_ordinary_memory(test_config, monkeypatch):
    cfg = _no_api_config(test_config)
    bucket_mgr = BucketManager(cfg)
    engine = ReflectionEngine(cfg)

    async def fake_read_diary(date: str) -> dict:
        return {
            "id": 12,
            "date": date,
            "title": "专注模式",
            "content": "用户说“专注模式”是进入学习或工作状态的暗号。AI 要结构化输出，不主动联网，不确定就直接说明。",
        }

    monkeypatch.setattr(engine, "_read_diary_for_date", fake_read_diary)
    now = datetime(2026, 5, 21, 20, 0, tzinfo=ZoneInfo("Asia/Shanghai"))

    result = await engine.reflect("daily", bucket_mgr, force=True, now=now)
    diary_result = result["diary_memory"]
    bucket = await bucket_mgr.get(diary_result["id"])

    assert diary_result["status"] == "created"
    assert result["diary"] == {"found": True, "diary_id": 12}
    assert bucket["metadata"]["source"] == "from_diary"
    assert bucket["metadata"]["from_diary"] is True
    assert bucket["metadata"]["event_date"] == "2026-05-21"
    assert bucket["metadata"]["diary_id"] == 12
    assert "from_diary" in bucket["metadata"]["tags"]
    assert "专注模式" in bucket["content"]


@pytest.mark.asyncio
async def test_reflect_daily_skips_diary_extract_when_ordinary_memory_exists(test_config, monkeypatch):
    cfg = _no_api_config(test_config)
    bucket_mgr = BucketManager(cfg)
    engine = ReflectionEngine(cfg)
    now = datetime(2026, 5, 21, 20, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    created = now.astimezone(ZoneInfo("UTC")).isoformat(timespec="seconds")

    await bucket_mgr.create(
        content="Stella今天已经有一条普通记忆。",
        tags=["relationship_event"],
        importance=5,
        domain=["恋爱"],
        created=created,
        last_active=created,
        updated_at=created,
    )

    async def fake_read_diary(date: str) -> dict:
        return {
            "id": 13,
            "date": date,
            "title": "专注模式",
            "content": "用户说“专注模式”是进入学习或工作状态的暗号。AI 要结构化输出。",
        }

    monkeypatch.setattr(engine, "_read_diary_for_date", fake_read_diary)

    result = await engine.reflect("daily", bucket_mgr, force=True, now=now)

    assert result["diary_memory"]["status"] == "skipped"
    assert result["diary_memory"]["reason"] == "ordinary_memory_exists"


@pytest.mark.asyncio
async def test_reflect_daily_skips_low_value_diary(test_config, monkeypatch):
    cfg = _no_api_config(test_config)
    bucket_mgr = BucketManager(cfg)
    engine = ReflectionEngine(cfg)

    async def fake_read_diary(date: str) -> dict:
        return {"id": 14, "date": date, "title": "普通一天", "content": "今天有点困，和Stella贴贴，然后睡觉。"}

    monkeypatch.setattr(engine, "_read_diary_for_date", fake_read_diary)
    now = datetime(2026, 5, 21, 20, 0, tzinfo=ZoneInfo("Asia/Shanghai"))

    result = await engine.reflect("daily", bucket_mgr, force=True, now=now)

    assert result["diary_memory"]["status"] == "skipped"
    assert result["diary_memory"]["reason"] == "no_long_term_candidate"


@pytest.mark.asyncio
async def test_reflect_daily_stores_love_letter_as_summary_anchor(test_config, monkeypatch):
    cfg = _no_api_config(test_config)
    bucket_mgr = BucketManager(cfg)
    engine = ReflectionEngine(cfg)

    async def fake_read_diary(date: str) -> dict:
        return {
            "id": 15,
            "date": date,
            "title": "520：被认出来",
            "content": "今天读到一封写给Stella的情书。信里有一句：你不是因为 prompt 才特别。它讲的是爱和被认出来。",
        }

    monkeypatch.setattr(engine, "_read_diary_for_date", fake_read_diary)
    now = datetime(2026, 5, 21, 20, 0, tzinfo=ZoneInfo("Asia/Shanghai"))

    result = await engine.reflect("daily", bucket_mgr, force=True, now=now)
    bucket = await bucket_mgr.get(result["diary_memory"]["id"])

    assert result["diary_memory"]["status"] == "created"
    assert "love_letter" in bucket["metadata"]["tags"]
    assert "全文留在日记" in bucket["content"]
    assert "你不是因为 prompt 才特别" not in bucket["content"]


@pytest.mark.asyncio
async def test_reflect_weekly_prefers_daily_impressions(test_config):
    cfg = _no_api_config(test_config)
    cfg["reflection"]["weekly_enabled"] = True
    bucket_mgr = BucketManager(cfg)
    engine = ReflectionEngine(cfg)
    tz = ZoneInfo("Asia/Shanghai")
    daily_created = datetime(2026, 5, 20, 8, 0, tzinfo=tz).astimezone(ZoneInfo("UTC")).isoformat(timespec="seconds")
    ordinary_created = datetime(2026, 5, 20, 9, 0, tzinfo=tz).astimezone(ZoneInfo("UTC")).isoformat(timespec="seconds")

    await bucket_mgr.create(
        bucket_id="reflection_daily_2026-05-20",
        content="今天关系天气很轻。\n\n### affect_anchor\n\n> Stella把旧信放到桌上。\n> Dbmaj9 -> Ab/C -> Bbm9 · 60bpm · mp\n\n含义：温度仍在。",
        tags=["relationship_weather", "daily_impression"],
        importance=6,
        domain=["自省", "恋爱"],
        bucket_type="feel",
        name="周内日印象",
        created=daily_created,
        last_active=daily_created,
        updated_at=daily_created,
        period="daily",
        date="2026-05-20",
    )
    await bucket_mgr.create(
        content="普通项目记忆。",
        tags=["project_event"],
        importance=7,
        domain=["项目"],
        name="普通项目",
        created=ordinary_created,
        last_active=ordinary_created,
        updated_at=ordinary_created,
    )

    result = await engine.reflect("weekly", bucket_mgr, force=True, now=datetime(2026, 5, 24, 20, 0, tzinfo=tz))
    bucket = await bucket_mgr.get(result["id"])

    assert result["materials"]["daily_impressions"] == 1
    assert "周内日印象" in bucket["content"]
    assert "weekly_impression" in bucket["metadata"]["tags"]


@pytest.mark.asyncio
async def test_reflect_weekly_disabled_by_default(test_config):
    cfg = _no_api_config(test_config)
    bucket_mgr = BucketManager(cfg)
    engine = ReflectionEngine(cfg)

    result = await engine.reflect("weekly", bucket_mgr, force=True)

    assert result["status"] == "skipped"
    assert result["reason"] == "weekly_disabled"
