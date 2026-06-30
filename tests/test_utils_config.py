from utils import load_config


def test_load_config_defaults_relationship_weather_off(tmp_path):
    config = load_config(str(tmp_path / "missing-config.yaml"))

    assert "cooldown_hours" not in config["gateway"]
    assert "skip_recent_rounds" not in config["gateway"]
    assert "relationship_weather_interval_rounds" not in config["gateway"]
    assert "write_path" not in config
    assert config["reflection"]["enrich_backfill_enabled"] is False
    assert config["reflection"]["enrich_backfill_limit"] == 5
    assert config["reflection"]["memory_affect_anchor_enabled"] is True
    assert config["reflection"]["relationship_weather_affect_anchor_enabled"] is True


def test_load_config_reads_runtime_config_before_env_override(tmp_path, monkeypatch):
    runtime_path = tmp_path / "state" / "config.runtime.yaml"
    runtime_path.parent.mkdir()
    runtime_path.write_text("tagging:\n  base_url: https://runtime.example\n", encoding="utf-8")
    monkeypatch.setenv("OMBRE_STATE_DIR", str(runtime_path.parent))
    monkeypatch.setenv("OMBRE_TAGGING_BASE_URL", "https://env.example")

    config = load_config(str(tmp_path / "missing-config.yaml"))

    assert config["tagging"]["base_url"] == "https://env.example"
