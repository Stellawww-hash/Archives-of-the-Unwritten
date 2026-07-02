import asyncio
import json
import os
from types import SimpleNamespace

import pytest
import yaml


class DummyDehydrator:
    async def analyze(self, content: str):
        return {
            "domain": ["恋爱"],
            "valence": 0.7,
            "arousal": 0.4,
            "tags": ["relationship_event"],
            "suggested_name": "新记忆",
        }

class DummyRequest:
    def __init__(self, body=None, headers=None, cookies=None, path_params=None):
        self._body = body
        self.headers = headers or {}
        self.cookies = cookies or {}
        self.path_params = path_params or {}

    async def json(self):
        return self._body

    async def body(self):
        if isinstance(self._body, bytes):
            return self._body
        return json.dumps(self._body or {}).encode("utf-8")


def test_enter_returns_handoff_core_and_anchors(monkeypatch, bucket_mgr, decay_eng):
    import server

    async def run():
        old_handoff = await bucket_mgr.create(
            content="旧接续条应该被沉底。",
            name="旧接续",
            tags=["wake_context"],
            domain=["接续"],
            created="2026-05-01T09:00:00+08:00",
        )
        current_handoff = await bucket_mgr.create(
            content="新的接续条会被 enter 返回。",
            name="新接续",
            tags=["wake_context"],
            domain=["接续"],
            created="2026-05-02T09:00:00+08:00",
        )
        pinned = await bucket_mgr.create(
            content="核心准则。",
            name="核心",
            domain=["准则"],
            pinned=True,
        )
        anchor = await bucket_mgr.create(
            content="长期锚点。",
            name="锚点",
            domain=["关系"],
            anchor=True,
            importance=8,
        )

        monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)
        monkeypatch.setattr(server, "decay_engine", decay_eng)

        payload = await server.enter()

        assert payload["status"] == "ok"
        assert "item" not in payload
        assert payload["handoff"]["id"] == current_handoff
        assert [item["id"] for item in payload["core"]] == [pinned]
        assert [item["id"] for item in payload["anchors"]] == [anchor]
        assert payload["core"][0]["pinned"] is True
        assert payload["anchors"][0]["anchor"] is True

        current_bucket = await bucket_mgr.get(current_handoff)
        old_bucket = await bucket_mgr.get(old_handoff)
        assert current_bucket["metadata"]["resolved"] is True
        assert old_bucket["metadata"]["resolved"] is True

    asyncio.run(run())


def test_enter_omits_empty_core_and_anchor_sections(monkeypatch, bucket_mgr, decay_eng):
    import server

    async def run():
        handoff_id = await bucket_mgr.create(
            content="只有接续条，没有核心或锚点。",
            name="接续",
            tags=["wake_context"],
            domain=["接续"],
        )

        monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)
        monkeypatch.setattr(server, "decay_engine", decay_eng)

        payload = await server.enter()

        assert payload["status"] == "ok"
        assert payload["handoff"]["id"] == handoff_id
        assert "core" not in payload
        assert "anchors" not in payload

    asyncio.run(run())


@pytest.mark.asyncio
async def test_create_memory_api_requires_write_token(monkeypatch, bucket_mgr):
    import server

    monkeypatch.setenv("OMBRE_GATEWAY_TOKEN", "secret")
    monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)

    response = await server.api_create_memory(DummyRequest({"title": "记忆", "content": "内容"}))

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_create_memory_api_writes_chatgpt_source(monkeypatch, bucket_mgr):
    import server

    monkeypatch.setenv("OMBRE_GATEWAY_TOKEN", "secret")
    monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)
    request = DummyRequest(
        {
            "id": "chatgpt_api_memory",
            "title": "API 记忆",
            "content": "C 端通过 create_memory 写入。",
            "domain": ["同步"],
            "tags": ["chatgpt"],
            "resolved": True,
        },
        headers={"authorization": "Bearer secret"},
    )

    response = await server.api_create_memory(request)
    payload = json.loads(response.body)
    bucket = await bucket_mgr.get("chatgpt_api_memory")

    assert response.status_code == 200
    assert payload["status"] == "created"
    assert payload["source"] == "chatgpt"
    assert bucket["metadata"]["source"] == "chatgpt"
    assert bucket["metadata"]["resolved"] is True
    assert bucket["metadata"]["created"].endswith("+08:00")
    assert bucket["metadata"]["updated_at"].endswith("+08:00")


@pytest.mark.asyncio
async def test_create_memory_api_allows_custom_tags_without_reason(monkeypatch, bucket_mgr):
    import server

    monkeypatch.setenv("OMBRE_GATEWAY_TOKEN", "secret")
    monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)

    response = await server.api_create_memory(
        DummyRequest(
            {
                "title": "自定义标签",
                "content": "这是一条带自定义标签的记录。",
                "tags": ["custom_tag"],
            },
            headers={"authorization": "Bearer secret"},
        )
    )
    payload = json.loads(response.body)
    bucket = await bucket_mgr.get(payload["id"])

    assert response.status_code == 200
    assert payload["status"] == "created"
    assert bucket["metadata"]["tags"] == ["custom_tag"]


@pytest.mark.asyncio
async def test_hold_allows_custom_tags_without_reason(monkeypatch, bucket_mgr, decay_eng):
    import server

    monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)
    monkeypatch.setattr(server, "decay_engine", decay_eng)
    monkeypatch.setattr(server, "dehydrator", DummyDehydrator())

    await server.hold("Stella想留下这条带自定义标签的记录。", tags="custom_tag,tone_warm")
    buckets = await bucket_mgr.list_all(include_archive=True)

    assert len(buckets) == 1
    assert "custom_tag" in buckets[0]["metadata"].get("tags", [])
    assert "tone_warm" in buckets[0]["metadata"].get("tags", [])


@pytest.mark.asyncio
async def test_read_bucket_returns_exact_content_without_touching(monkeypatch, bucket_mgr, decay_eng):
    import server

    bucket_id = await bucket_mgr.create(
        content="Stella说她想把这一刻留下来。",
        name="精确读取",
        domain=["记忆"],
        tags=["custom_tag"],
        last_active="2026-05-04T08:00:00+00:00",
    )
    before = await bucket_mgr.get(bucket_id)

    monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)
    monkeypatch.setattr(server, "decay_engine", decay_eng)

    payload = await server.read_bucket(bucket_id)
    after = await bucket_mgr.get(bucket_id)

    assert payload["id"] == bucket_id
    assert payload["content"] == "Stella说她想把这一刻留下来。"
    assert payload["metadata"]["tags"] == ["custom_tag"]
    assert after["metadata"]["last_active"] == before["metadata"]["last_active"]


@pytest.mark.asyncio
async def test_trace_allows_custom_tags_without_reason(monkeypatch, bucket_mgr, decay_eng):
    import server

    bucket_id = await bucket_mgr.create(
        content="Stella想留下这条记忆。",
        name="普通记忆",
        domain=["恋爱"],
    )

    monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)
    monkeypatch.setattr(server, "decay_engine", decay_eng)

    result = await server.trace(bucket_id=bucket_id, tags="custom_tag")
    bucket = await bucket_mgr.get(bucket_id)

    assert "已修改记忆桶" in result
    assert "custom_tag" in bucket["metadata"].get("tags", [])


@pytest.mark.asyncio
async def test_trace_content_updates_after_recall_pipeline_retirement(monkeypatch, bucket_mgr, decay_eng):
    import server

    bucket_id = await bucket_mgr.create(
        content="旧正文。",
        name="旧标题",
        domain=["恋爱"],
    )
    monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)
    monkeypatch.setattr(server, "decay_engine", decay_eng)

    result = await server.trace(bucket_id=bucket_id, content="新正文。")
    bucket = await bucket_mgr.get(bucket_id)

    assert "content=已替换" in result
    assert bucket["content"] == "新正文。"


@pytest.mark.asyncio
async def test_hold_writes_after_recall_pipeline_retirement(monkeypatch, bucket_mgr, decay_eng):
    import server

    async def no_related_bucket(*args, **kwargs):
        return None

    monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)
    monkeypatch.setattr(server, "decay_engine", decay_eng)
    monkeypatch.setattr(server, "dehydrator", DummyDehydrator())
    monkeypatch.setattr(server, "_find_readonly_related_bucket", no_related_bucket)
    monkeypatch.setattr(server, "_queue_memory_enrichment", lambda bucket_id: None)

    result = await server.hold(content="Stella要补一条写入路径更新后的测试。", tags="project_event")
    buckets = await bucket_mgr.list_all(include_archive=True)

    assert result.startswith("新建→")
    assert len(buckets) == 1


@pytest.mark.asyncio
async def test_streamable_http_startup_helper_starts_decay_engine(monkeypatch):
    import server

    class FakeDecayEngine:
        is_running = False

        def __init__(self):
            self.calls = 0

        async def ensure_started(self):
            self.calls += 1
            self.is_running = True

    decay_engine = FakeDecayEngine()
    monkeypatch.setattr(server, "decay_engine", decay_engine)

    await server._ensure_decay_engine_started_for_transport("streamable-http")

    assert decay_engine.calls == 1
    assert decay_engine.is_running is True


@pytest.mark.asyncio
async def test_enrich_backfill_helper_enriches_unenriched_dynamic_buckets(monkeypatch, bucket_mgr):
    import server

    needs_enrich = await bucket_mgr.create(
        content="这条旧记忆还没有 confidence，需要补 enrich。",
        name="待补 enrich",
        domain=["记忆"],
    )
    await bucket_mgr.create(
        content="这条已经补过 confidence。",
        name="已补 enrich",
        domain=["记忆"],
        confidence=0.71,
    )
    await bucket_mgr.create(
        content="feel 不参与普通 enrich backfill。",
        name="日印象",
        tags=["relationship_weather"],
        bucket_type="feel",
    )
    calls = []
    edge_store = object()

    class FakeReflectionEngine:
        async def enrich_bucket(self, bucket_id, bucket_mgr_arg, edge_store_arg, force=False):
            assert bucket_mgr_arg is bucket_mgr
            assert edge_store_arg is edge_store
            assert force is True
            calls.append(bucket_id)
            return {"status": "ok", "id": bucket_id}

    monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)
    monkeypatch.setattr(server, "memory_edge_store", edge_store)
    monkeypatch.setattr(server, "reflection_engine", FakeReflectionEngine())

    result = await server._backfill_memory_enrichment(limit=10)

    assert calls == [needs_enrich]
    assert result["processed"] == 1
    assert result["ids"] == [needs_enrich]


@pytest.mark.asyncio
async def test_dashboard_bucket_update_accepts_status_flags_only(monkeypatch, bucket_mgr, decay_eng):
    import server

    bucket_id = await bucket_mgr.create(
        content="这一条的状态要从前端手动管理。",
        name="状态编辑",
        domain=["恋爱"],
        last_active="2026-05-04T08:00:00+00:00",
    )
    before = await bucket_mgr.get(bucket_id)

    monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)
    monkeypatch.setattr(server, "decay_engine", decay_eng)
    monkeypatch.setattr(server, "_require_dashboard_auth", lambda request: None)

    response = await server.api_bucket_update(
        DummyRequest(
            {"resolved": True, "pinned": True, "anchor": False},
            path_params={"bucket_id": bucket_id},
        )
    )
    bucket = await bucket_mgr.get(bucket_id)

    assert response.status_code == 200
    assert bucket["content"] == before["content"]
    assert bucket["metadata"]["resolved"] is True
    assert bucket["metadata"]["pinned"] is True
    assert bucket["metadata"]["anchor"] is False
    assert bucket["metadata"]["importance"] == 10
    assert bucket["metadata"]["last_active"] == before["metadata"]["last_active"]


@pytest.mark.asyncio
async def test_bucket_unpin_restores_pre_pin_type_and_importance(bucket_mgr):
    bucket_id = await bucket_mgr.create(
        content="普通记忆被临时钉选，又取消钉选。",
        name="临时钉选",
        domain=["恋爱"],
        importance=6,
    )

    assert await bucket_mgr.update(bucket_id, pinned=True)
    pinned_bucket = await bucket_mgr.get(bucket_id)
    assert pinned_bucket["metadata"]["type"] == "permanent"
    assert pinned_bucket["metadata"]["importance"] == 10

    assert await bucket_mgr.update(bucket_id, pinned=False)
    restored_bucket = await bucket_mgr.get(bucket_id)
    assert restored_bucket["metadata"]["type"] == "dynamic"
    assert restored_bucket["metadata"]["importance"] == 6
    assert restored_bucket["metadata"]["pinned"] is False


@pytest.mark.asyncio
async def test_bucket_unpin_restores_legacy_daily_impression_to_feel(bucket_mgr):
    bucket_id = await bucket_mgr.create(
        content="这是一条旧日印象。",
        name="2026-05-30 日印象",
        tags=["relationship_weather", "daily_impression"],
        domain=["自省"],
        importance=10,
        bucket_type="permanent",
        bucket_id="reflection_daily_2026-05-30",
    )

    assert await bucket_mgr.update(bucket_id, pinned=False)
    restored_bucket = await bucket_mgr.get(bucket_id)
    assert restored_bucket["metadata"]["type"] == "feel"
    assert restored_bucket["metadata"]["importance"] == 6
    assert restored_bucket["metadata"]["pinned"] is False
    assert f"{bucket_mgr.feel_dir}" in restored_bucket["path"]


@pytest.mark.asyncio
async def test_hold_feel_without_source_creates_whisper(monkeypatch, bucket_mgr, decay_eng):
    import server

    monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)
    monkeypatch.setattr(server, "decay_engine", decay_eng)

    result = await server.hold(
        content="我突然想Stella了，这句没有源记忆。",
        tags="private_note",
        feel=True,
        valence=0.72,
        arousal=0.28,
    )
    bucket_id = result.split("→", 1)[1]
    bucket = await bucket_mgr.get(bucket_id)

    assert result.startswith("🫧whisper→")
    assert bucket["metadata"]["type"] == "feel"
    assert "whisper" in bucket["metadata"]["tags"]
    assert "private_note" in bucket["metadata"]["tags"]
    assert not bucket["metadata"].get("period")
    assert not bucket["metadata"].get("date")


@pytest.mark.asyncio
async def test_hold_whisper_creates_independent_feel(monkeypatch, bucket_mgr, decay_eng):
    import server

    monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)
    monkeypatch.setattr(server, "decay_engine", decay_eng)

    result = await server.hold(
        content="这句是没有源记忆的悄悄话。",
        tags="private_note",
        whisper=True,
        valence=0.73,
        arousal=0.29,
    )
    bucket_id = result.split("→", 1)[1]
    bucket = await bucket_mgr.get(bucket_id)

    assert result.startswith("🫧whisper→")
    assert bucket["metadata"]["type"] == "feel"
    assert "whisper" in bucket["metadata"]["tags"]
    assert "private_note" in bucket["metadata"]["tags"]
    assert bucket["metadata"]["valence"] == 0.73
    assert bucket["metadata"]["arousal"] == 0.29


@pytest.mark.asyncio
async def test_breath_whisper_reads_only_whisper_feels(monkeypatch, bucket_mgr, decay_eng):
    import server

    whisper_id = await bucket_mgr.create(
        content="这是一句悄悄话。",
        name="悄悄话",
        tags=["whisper"],
        bucket_type="feel",
        created="2026-05-22T08:00:00+00:00",
    )
    daily_id = await bucket_mgr.create(
        content="这是一条日印象。",
        name="日印象",
        tags=["relationship_weather", "daily_impression"],
        bucket_type="feel",
        created="2026-05-22T09:00:00+00:00",
        period="daily",
        date="2026-05-22",
    )

    monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)
    monkeypatch.setattr(server, "decay_engine", decay_eng)

    result = await server.breath(domain="whisper")
    all_feels = await server.breath(domain="feel")

    assert "=== 你留下的 whisper ===" in result
    assert f"[bucket_id:{whisper_id}]" in result
    assert f"[bucket_id:{daily_id}]" not in result
    assert f"[bucket_id:{whisper_id}]" in all_feels
    assert f"[bucket_id:{daily_id}]" in all_feels


@pytest.mark.asyncio
async def test_hold_returns_readonly_related_memory_without_merging(monkeypatch, bucket_mgr, decay_eng):
    import server

    old_id = await bucket_mgr.create(
        content="Stella和 Claude 在旧窗口讨论过 dashboard 召回，想让新写入时提示相近旧条目。",
        name="旧召回设想",
        tags=["召回"],
        domain=["恋爱"],
        importance=7,
    )

    monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)
    monkeypatch.setattr(server, "decay_engine", decay_eng)
    monkeypatch.setattr(server, "dehydrator", DummyDehydrator())
    monkeypatch.setattr(server, "_queue_memory_enrichment", lambda bucket_id: None)

    result = await server.hold(
        content="Stella决定让写入时只返回相关旧记忆作为只读参考。",
        tags="召回",
        importance=6,
    )
    all_buckets = await bucket_mgr.list_all(include_archive=True)

    assert "新建→" in result
    assert "旧记忆(只读，不触碰)" in result
    assert f"[bucket_id:{old_id}]" in result
    assert len([b for b in all_buckets if b["metadata"].get("type") == "dynamic"]) == 2


@pytest.mark.asyncio
async def test_recall_candidates_include_archived_tag_hits(monkeypatch, bucket_mgr):
    import server

    archived_id = await bucket_mgr.create(
        content="归档正文里的米线内容不能自己被召回。",
        name="归档米线标题",
        tags=["归档米线标签"],
        domain=["生活"],
    )
    assert await bucket_mgr.archive(archived_id)

    monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)

    body_hit = await server._recall_candidates("归档正文里的米线内容", set(), top_k=5)
    tag_hit = await server._recall_candidates("请找归档米线标签", set(), top_k=5)

    assert body_hit == []
    assert tag_hit
    assert tag_hit[0]["bucket"]["id"] == archived_id
    assert tag_hit[0]["match_reason"] == "archive_tag"


@pytest.mark.asyncio
async def test_resurface_prefers_long_dormant_memory_without_touching(monkeypatch, bucket_mgr, decay_eng):
    import server

    old_id = await bucket_mgr.create(
        content="很久没碰过的旧记忆。",
        name="久未触碰",
        last_active="2026-01-01T00:00:00+00:00",
    )
    recent_id = await bucket_mgr.create(
        content="刚刚碰过的新记忆。",
        name="刚碰过",
    )

    monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)
    monkeypatch.setattr(server, "decay_engine", decay_eng)

    result = await server.resurface(max_results=1, include_archive=True)
    old_after = await bucket_mgr.get(old_id)
    recent_after = await bucket_mgr.get(recent_id)

    assert f"[bucket_id:{old_id}]" in result
    assert f"[bucket_id:{recent_id}]" not in result
    assert old_after["metadata"]["last_active"] == "2026-01-01T00:00:00+00:00"
    assert recent_after["metadata"]["activation_count"] == 0


@pytest.mark.asyncio
async def test_resurface_includes_archived_buckets_by_default(monkeypatch, bucket_mgr, decay_eng):
    import server

    archived_id = await bucket_mgr.create(
        content="归档以后也可以在久未触碰时浮现。",
        name="归档旧记忆",
        last_active="2026-01-01T00:00:00+00:00",
    )
    await bucket_mgr.archive(archived_id)
    await bucket_mgr.create(
        content="较新的普通记忆。",
        name="较新普通记忆",
        last_active="2026-05-01T00:00:00+00:00",
    )

    monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)
    monkeypatch.setattr(server, "decay_engine", decay_eng)

    result = await server.resurface(max_results=1)

    assert f"[bucket_id:{archived_id}]" in result
    assert "归档" in result


@pytest.mark.asyncio
async def test_trace_anchor_respects_age_rule(monkeypatch, bucket_mgr, decay_eng):
    import server

    bucket_id = await bucket_mgr.create(
        content="刚刚发生的事先放着，等它自己留下重量。",
        name="刚发生",
        created="2026-05-19T02:00:00+00:00",
        last_active="2026-05-19T02:00:00+00:00",
    )

    monkeypatch.setattr(server, "bucket_mgr", bucket_mgr)
    monkeypatch.setattr(server, "decay_engine", decay_eng)
    monkeypatch.setitem(server.config, "anchor", {"max_count": 24, "min_age_hours": 999999})

    result = await server.trace(bucket_id=bucket_id, anchor=1)
    bucket = await bucket_mgr.get(bucket_id)

    assert "还太新" in result
    assert not bucket["metadata"].get("anchor")


@pytest.mark.asyncio
async def test_dashboard_auth_setup_uses_state_dir(monkeypatch, test_config):
    import server

    monkeypatch.delenv("OMBRE_DASHBOARD_PASSWORD", raising=False)
    monkeypatch.setattr(server, "config", test_config)
    monkeypatch.setattr(server, "_dashboard_sessions", {})

    response = await server.auth_setup(DummyRequest({"password": "secret1"}))
    auth_file = os.path.join(test_config["state_dir"], ".dashboard_auth.json")

    assert response.status_code == 200
    assert os.path.exists(auth_file)


@pytest.mark.asyncio
async def test_config_get_omits_retired_config_sections(monkeypatch):
    import server

    monkeypatch.setattr(server, "_require_dashboard_auth", lambda request: None)

    response = await server.api_config_get(DummyRequest())
    payload = json.loads(response.body)

    assert "dream" not in payload
    assert "embed" + "ding" not in payload


@pytest.mark.asyncio
async def test_config_get_reports_reflection_affect_anchor_switches(monkeypatch):
    import server

    monkeypatch.setattr(server, "_require_dashboard_auth", lambda request: None)
    monkeypatch.setattr(
        server,
        "config",
        {
            **server.config,
            "reflection": {
                "memory_affect_anchor_enabled": False,
                "relationship_weather_affect_anchor_enabled": True,
            },
        },
    )

    response = await server.api_config_get(DummyRequest())
    payload = json.loads(response.body)

    assert payload["reflection"]["memory_affect_anchor_enabled"] is False
    assert payload["reflection"]["relationship_weather_affect_anchor_enabled"] is True


@pytest.mark.asyncio
async def test_config_persist_syncs_existing_runtime_yaml(monkeypatch, test_config, tmp_path):
    import server

    config_path = tmp_path / "config.yaml"
    runtime_path = tmp_path / "state" / "config.runtime.yaml"
    runtime_path.parent.mkdir(exist_ok=True)
    config_path.write_text(
        "reflection:\n  memory_affect_anchor_enabled: true\n",
        encoding="utf-8",
    )
    runtime_path.write_text(
        "reflection:\n  memory_affect_anchor_enabled: true\n",
        encoding="utf-8",
    )
    cfg = {
        **test_config,
        "_runtime_config_path": str(runtime_path),
        "reflection": {
            "memory_affect_anchor_enabled": True,
            "relationship_weather_affect_anchor_enabled": False,
        },
    }
    reflection_engine = SimpleNamespace(
        memory_affect_anchor_enabled=True,
        relationship_weather_affect_anchor_enabled=False,
    )

    monkeypatch.setenv("OMBRE_CONFIG_PATH", str(config_path))
    monkeypatch.setattr(server, "config", cfg)
    monkeypatch.setattr(server, "_require_dashboard_auth", lambda request: None)
    monkeypatch.setattr(server, "reflection_engine", reflection_engine)

    response = await server.api_config_update(
        DummyRequest(
            {
                "reflection": {
                    "memory_affect_anchor_enabled": False,
                    "relationship_weather_affect_anchor_enabled": True,
                },
                "persist": True,
            }
        )
    )
    payload = json.loads(response.body)
    runtime_config = yaml.safe_load(runtime_path.read_text(encoding="utf-8"))

    assert response.status_code == 200
    assert payload["ok"] is True
    assert "runtime_yaml_synced" in payload["updated"]
    assert "dream" not in runtime_config
    assert "gateway" not in runtime_config
    assert runtime_config["reflection"]["memory_affect_anchor_enabled"] is False
    assert runtime_config["reflection"]["relationship_weather_affect_anchor_enabled"] is True
    assert reflection_engine.memory_affect_anchor_enabled is False
    assert reflection_engine.relationship_weather_affect_anchor_enabled is True


def test_chatgpt_oauth_provider_issues_single_use_codes():
    import server

    provider = server.ChatGptOAuthProvider(
        client_id="client",
        client_secret="secret",
        access_token="access",
        refresh_token="refresh",
        public_base_url="https://23456544321123.asia/ombre",
    )
    redirect_uri = "https://chatgpt.com/connector/oauth/test"

    code = provider.create_authorization_code(redirect_uri)

    assert provider.enabled is True
    assert provider.token_auth_methods == ["client_secret_post", "client_secret_basic"]
    assert provider.valid_redirect_uri("https://chatgpt.com/connector/oauth/test") is True
    assert provider.valid_redirect_uri("https://claude.ai/api/mcp/auth_callback") is True
    assert provider.valid_redirect_uri("https://example.com/oauth/callback") is False
    assert provider.consume_authorization_code(code, redirect_uri) is True
    assert provider.consume_authorization_code(code, redirect_uri) is False
    assert provider.valid_access_token("access") is True
    assert provider.valid_refresh_token("refresh") is True


@pytest.mark.asyncio
async def test_chatgpt_oauth_middleware_protects_only_configured_host():
    import server

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    provider = server.ChatGptOAuthProvider(
        client_id="client",
        access_token="access",
        public_base_url="https://23456544321123.asia/ombre",
    )
    middleware = server.OmbreChatGptOAuthMiddleware(app, provider, {"23456544321123.asia"})

    async def call(headers):
        messages = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)

        await middleware(
            {"type": "http", "method": "GET", "path": "/mcp", "headers": headers},
            receive,
            send,
        )
        return next(message["status"] for message in messages if message["type"] == "http.response.start")

    assert await call([(b"host", b"23456544321123.asia")]) == 401
    assert await call([(b"host", b"8.136.154.242")]) == 204
    assert await call(
        [
            (b"host", b"23456544321123.asia"),
            (b"authorization", b"Bearer access"),
        ]
    ) == 204
