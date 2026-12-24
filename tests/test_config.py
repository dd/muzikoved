from pathlib import Path

import pytest

from muzikoved.config import ConfigError, load_settings


def test_defaults():
    s = load_settings(env={})
    assert s.paths.library == Path("/library")
    assert s.prepare.convert_to_flac is True


def test_yaml_then_env(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "paths:\n  library: /music\n  inbox: /in\nprepare:\n  cue_length_tolerance: 5\n",
        encoding="utf-8",
    )
    s = load_settings(
        cfg, env={"MUZIKOVED_PATHS__LIBRARY": "/other", "MUZIKOVED_PREPARE__CONVERT_TO_FLAC": "no"}
    )
    assert s.paths.library == Path("/other")
    assert s.paths.inbox == Path("/in")
    assert s.prepare.cue_length_tolerance == 5.0
    assert s.prepare.convert_to_flac is False


def test_config_from_env_var(tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text("paths:\n  work: /tmp/w\n", encoding="utf-8")
    s = load_settings(env={"MUZIKOVED_CONFIG": str(cfg)})
    assert s.paths.work == Path("/tmp/w")


@pytest.mark.parametrize(
    "text",
    ["nope:\n  a: 1\n", "paths:\n  nope: /x\n", "prepare:\n  convert_to_flac: maybe\n", "- 1\n"],
)
def test_bad_yaml(tmp_path, text):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_settings(cfg, env={})


def test_default_config_file_is_optional(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    monkeypatch.setattr("muzikoved.config.DEFAULT_CONFIG", cfg)
    assert load_settings(env={}).paths.library == Path("/library")
    cfg.write_text("paths:\n  library: /music\n", encoding="utf-8")
    assert load_settings(env={}).paths.library == Path("/music")


def test_missing_file():
    with pytest.raises(ConfigError):
        load_settings("/nonexistent.yaml", env={})


def test_example_config_is_valid():
    example = Path(__file__).parent.parent / "config.example.yaml"
    load_settings(example, env={})
