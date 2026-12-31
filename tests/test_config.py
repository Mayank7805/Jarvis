import pytest

from core.config import DEFAULT_CONFIG_PATH, ConfigError, load_config


def test_shipped_config_is_valid():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    assert cfg.llm.gemini_models and cfg.server.host == "127.0.0.1"
    assert cfg.audio.silence_threshold == "auto"


def test_invalid_values_are_reported(tmp_path):
    p = tmp_path / "bad.yaml"
    p.write_text("wake_word:\n  threshold: 3\naudio:\n  silence_duration: -1\nllm:\n  gemini_models: []\n", encoding="utf-8")
    with pytest.raises(ConfigError) as e:
        load_config(p)
    msg = str(e.value)
    assert "wake_word.threshold" in msg and "audio.silence_duration" in msg and "llm.gemini_models" in msg


def test_missing_and_malformed(tmp_path):
    with pytest.raises(ConfigError):
        load_config(tmp_path / "nope.yaml")
    p = tmp_path / "x.yaml"
    p.write_text("a: [unclosed", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(p)


def test_legacy_api_model_is_folded_into_chain(tmp_path):
    p = tmp_path / "legacy.yaml"
    p.write_text("llm:\n  api_model: gemini-old\n  gemini_models: [gemini-new]\n", encoding="utf-8")
    assert load_config(p).llm.gemini_models == ["gemini-old", "gemini-new"]
