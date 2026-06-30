from pathlib import Path


def test_dashboard_uses_archive_name():
    html = Path("dashboard.html").read_text(encoding="utf-8")

    assert "<title>Archives of the Unwritten</title>" in html
    assert "<h1>Archives of the Unwritten</h1>" in html
    assert ">Archives of the Unwritten</h2>" in html
    assert "Ombre Brain" not in html


def test_dashboard_fixed_filters_are_always_rendered():
    html = Path("dashboard.html").read_text(encoding="utf-8")

    for key in [
        "type:dynamic",
        "type:permanent",
        "tag:todo",
        "tag:whisper",
        "tag:sourced_feeling",
    ]:
        assert "{ key: '" + key + "'" in html

    assert "{ key: 'tag:followup'" not in html
    assert "permanent（常驻）" in html
    assert "if (currentFilter.startsWith('type:'))" in html
    assert "if (currentFilter.startsWith('tag:'))" in html
    assert "if (tag === 'todo') return tags.includes('todo') || tags.includes('followup');" in html


def test_dashboard_removes_retired_bucket_ui():
    html = Path("dashboard.html").read_text(encoding="utf-8")

    assert "var " + "comm" + "entsHtml" not in html
    assert "var " + "commentFormHtml" not in html
    assert "/com" + "ments" not in html
    assert "function " + "commentAuthorName" not in html
    assert "handle" + "CommentKeydown" not in html
    assert "comment" + "-edit-form" not in html
    assert "comment-send-button" not in html


def test_dashboard_keeps_recall_simulation_without_gateway_injection_settings():
    html = Path("dashboard.html").read_text(encoding="utf-8")

    assert 'data-tab="breath">召回模拟</div>' in html
    assert "BASE + '/api/recall?q='" in html
    assert "async function saveRecallCfg()" in html
    assert "<h3>记忆浮现</h3>" not in html
    assert 'id="cfg-gateway-cooldown"' not in html
    assert 'id="cfg-gateway-rounds"' not in html
    assert "cfg.gateway.cooldown_hours" not in html
    assert "cfg.gateway.skip_recent_rounds" not in html


def test_dashboard_separates_daily_impressions_from_regular_bucket_list():
    html = Path("dashboard.html").read_text(encoding="utf-8")

    assert "function isDailyImpressionBucket" in html
    assert "function regularListBuckets" in html
    daily_block = html.split("function isDailyImpressionBucket", 1)[1].split("function regularListBuckets", 1)[0]
    assert "tags.includes('daily_impression')" in daily_block
    assert "bucket.type === 'feel'" not in daily_block
    assert "{ key: 'daily_impression', label: '日印象' }" in html
    assert "if (currentFilter === 'daily_impression') return buckets.filter(isDailyImpressionBucket);" in html
    assert "if (currentFilter === 'all') return regularBuckets;" in html
    assert "if (currentFilter === 'feel') return regularBuckets.filter(function(b) { return b.type === 'feel'; });" in html
    assert "regularListBuckets(allBuckets).forEach" in html


def test_dashboard_exposes_reflection_affect_anchor_switches():
    html = Path("dashboard.html").read_text(encoding="utf-8")
    load_block = html.split("async function loadConfig()", 1)[1].split("async function saveConfig", 1)[0]
    save_block = html.split("async function saveConfig", 1)[1].split("var keyVal =", 1)[0]

    assert "<h3>记忆关系整理</h3>" in html
    assert 'id="cfg-reflection-memory-anchor"' in html
    assert 'id="cfg-reflection-weather-anchor"' in html
    assert "cfg.reflection.memory_affect_anchor_enabled" in load_block
    assert "cfg.reflection.relationship_weather_affect_anchor_enabled" in load_block
    assert "memory_affect_anchor_enabled: document.getElementById('cfg-reflection-memory-anchor').value === 'true'," in save_block
    assert "relationship_weather_affect_anchor_enabled: document.getElementById('cfg-reflection-weather-anchor').value === 'true'," in save_block


def test_dashboard_removes_retired_controls():
    html = Path("dashboard.html").read_text(encoding="utf-8")
    load_block = html.split("async function loadConfig()", 1)[1].split("async function saveConfig", 1)[0]
    save_block = html.split("async function saveConfig", 1)[1].split("var keyVal =", 1)[0]

    assert 'data-tab="dreams"' not in html
    assert 'id="dreams-view"' not in html
    assert "/api/" + "dreams" not in html
    assert "load" + "Dr" + "eams" not in html
    assert "cfg-" + "dream" not in html
    assert "cfg-" + "emb" not in html
    assert "cfg.dream" not in load_block
    assert "cfg." + "embed" + "ding" not in load_block
    assert "dream:" not in save_block
    assert "embed" + "ding:" not in save_block


def test_dashboard_config_number_zero_values_are_preserved():
    html = Path("dashboard.html").read_text(encoding="utf-8")
    load_block = html.split("async function loadConfig()", 1)[1].split("async function saveConfig", 1)[0]
    save_block = html.split("async function saveConfig", 1)[1].split("var keyVal =", 1)[0]

    assert "document.getElementById('cfg-tagging-temp').value = tagging.temperature ?? 0.1;" in load_block
    assert "document.getElementById('cfg-merge').value = cfg.merge_threshold ?? 75;" in load_block
    assert "temperature: floatValue('cfg-tagging-temp', 0.1)," in save_block
    assert "merge_threshold: numberValue('cfg-merge', 75)," in save_block
    assert "tagging.temperature || 0.1" not in load_block
    assert "cfg.merge_threshold || 75" not in load_block
    assert "parseFloat(document.getElementById('cfg-tagging-temp').value) || 0.1" not in save_block
    assert "parseInt(document.getElementById('cfg-merge').value) || 75" not in save_block


def test_dashboard_bucket_state_flags_are_editable_true_false_toggles():
    html = Path("dashboard.html").read_text(encoding="utf-8")

    assert "function bucketStateField" in html
    assert "function toggleBucketState" in html
    assert "bucket-state-toggle" in html
    assert "'resolved', '已解决'" in html
    assert "'di" + "gested', '已" + "消" + "化'" not in html
    assert "'pinned', '钉选'" in html
    assert "'anchor', 'Anchor'" in html
    assert 'data-state="' in html
    assert 'aria-pressed="' in html
    assert "buttonEl.dataset.state !== 'true'" in html
    assert "bucket-state-select" not in html
    assert '<select class="bucket-state' not in html
    assert "meta.resolved ? '✓' : '—'" not in html
    assert "meta.pinned ? '✓' : '—'" not in html
    assert "meta.anchor ? '✓' : '—'" not in html


def test_dashboard_removes_history_import_controls():
    html = Path("dashboard.html").read_text(encoding="utf-8")

    assert 'data-tab="' + "import" + '"' not in html
    assert 'id="' + "import" + "-view" + '"' not in html
    assert "历史对话" + "导入" not in html
    assert "高频" + "模式" + "检测" not in html
    assert "/api/" + "import/" not in html
    assert "startImport" not in html
    assert "detect" + "Patterns" not in html
