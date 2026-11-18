import pytest

from app.config import ConfigError, load_config
from conftest import REPO_CONFIG


def write(tmp_path, text):
    p = tmp_path / "config.yml"
    p.write_text(text, encoding="utf-8")
    return p


def test_repo_config_is_valid():
    cfg = load_config(REPO_CONFIG, env={})
    assert cfg.rounds == 2
    assert cfg.durations.chat == 60 and cfg.durations.vote == 20
    assert set(cfg.conditions) == {"3h", "2h1ai", "1h2ai"}
    assert cfg.ai.model == "claude-haiku-5-5"


@pytest.mark.parametrize("cond,humans", [("3h", 3), ("2h1ai", 2), ("1h2ai", 1)])
def test_env_overrides(cond, humans):
    cfg = load_config(REPO_CONFIG, env={"CONDITION": cond, "CHAT_SECONDS": "5",
                                         "VOTE_SECONDS": "3", "MIN_WAIT_SECONDS": "0"})
    assert cfg.active_condition == cond and cfg.n_humans == humans
    assert cfg.durations.chat == 5 and cfg.durations.vote == 3
    assert cfg.durations.min_wait == (0, 0)


def test_empty_env_values_are_ignored():
    cfg = load_config(REPO_CONFIG, env={"CONDITION": "", "CHAT_SECONDS": ""})
    assert cfg.active_condition == "2h1ai" and cfg.durations.chat == 60


@pytest.mark.parametrize("patch,expect", [
    (("active_condition: 2h1ai", "active_condition: nope"), "active_condition 'nope'"),
    (("3h: [human, human, human]", "3h: [human, human]"), "exactly 3 participants"),
    (("3h: [human, human, human]", "3h: [human, human, robot]"), "conditions.3h"),
    (("1h2ai: [human, ai, ai]", "1h2ai: [ai, ai, ai]"), "at least one human"),
    (("min_wait: [6, 15]", "min_wait: [15, 6]"), "min_wait"),
    (("rounds: 2", "rounds: 0"), "rounds"),
    (("feedback: tally", "feedback: loud"), "feedback"),
    (("rounds: 2", "rounds: 2\ntypo_key: 1"), "typo_key"),
])
def test_invalid_configs_fail_with_clear_message(tmp_path, patch, expect):
    text = REPO_CONFIG.read_text(encoding="utf-8")
    assert patch[0] in text
    p = write(tmp_path, text.replace(patch[0], patch[1], 1))
    with pytest.raises(ConfigError) as e:
        load_config(p, env={})
    assert expect in str(e.value)


def test_bad_yaml_and_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="not valid YAML"):
        load_config(write(tmp_path, "rounds: [1,"), env={})
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "missing.yml", env={})


def test_bad_env_override():
    with pytest.raises(ConfigError, match="CHAT_SECONDS|invalid env|could not convert"):
        load_config(REPO_CONFIG, env={"CHAT_SECONDS": "fast"})
