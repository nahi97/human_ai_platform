"""Config loading: the repo's config.yml, env overrides, and clear errors for invalid files."""
import pytest
from conftest import REPO_CONFIG

from app.config import ConfigError, load_config


def write(tmp_path, text):
    """Write `text` as config.yml in `tmp_path` and return its path."""
    p = tmp_path / "config.yml"
    p.write_text(text, encoding="utf-8")
    return p


def test_repo_config_is_valid():
    """The committed config.yml loads with the documented defaults."""
    cfg = load_config(REPO_CONFIG, env={})
    assert cfg.rounds == 2
    assert cfg.durations.chat == 60 and cfg.durations.vote == 20
    assert set(cfg.conditions) == {"3h", "2h1ai", "1h2ai"}
    assert cfg.ai.model == "claude-haiku-5-5"


@pytest.mark.parametrize("cond,humans", [("3h", 3), ("2h1ai", 2), ("1h2ai", 1)])
def test_env_overrides(cond, humans):
    """CONDITION, CHAT_SECONDS, VOTE_SECONDS and MIN_WAIT_SECONDS override config.yml."""
    cfg = load_config(REPO_CONFIG, env={"CONDITION": cond, "CHAT_SECONDS": "5",
                                         "VOTE_SECONDS": "3", "MIN_WAIT_SECONDS": "0"})
    assert cfg.active_condition == cond and cfg.n_humans == humans
    assert cfg.durations.chat == 5 and cfg.durations.vote == 3
    assert cfg.durations.min_wait == (0, 0)


def test_worker_timeout_env_override():
    """WORKER_TIMEOUT_SECONDS sets after how long a silent worker counts as dead (default 15)."""
    assert load_config(REPO_CONFIG, env={}).durations.worker_timeout == 15
    assert load_config(REPO_CONFIG, env={"WORKER_TIMEOUT_SECONDS": "30"}).durations.worker_timeout == 30


def test_results_keep_env_override():
    """RESULTS_KEEP_SECONDS overrides how long a finished session stays in memory (default 600)."""
    assert load_config(REPO_CONFIG, env={}).durations.results_keep == 600
    assert load_config(REPO_CONFIG, env={"RESULTS_KEEP_SECONDS": "5"}).durations.results_keep == 5


def test_empty_env_values_are_ignored():
    """An empty variable (e.g. `CONDITION=` passed through by compose) keeps the config.yml value."""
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
    """Each broken variant of config.yml raises ConfigError naming the offending field."""
    text = REPO_CONFIG.read_text(encoding="utf-8")
    assert patch[0] in text
    p = write(tmp_path, text.replace(patch[0], patch[1], 1))
    with pytest.raises(ConfigError) as e:
        load_config(p, env={})
    assert expect in str(e.value)


def test_bad_yaml_and_missing_file(tmp_path):
    """Unparseable YAML and a missing file give a ConfigError, not a traceback."""
    with pytest.raises(ConfigError, match="not valid YAML"):
        load_config(write(tmp_path, "rounds: [1,"), env={})
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "missing.yml", env={})


def test_bad_env_override():
    """A non-numeric duration override is rejected with a clear message."""
    with pytest.raises(ConfigError, match="CHAT_SECONDS|invalid env|could not convert"):
        load_config(REPO_CONFIG, env={"CHAT_SECONDS": "fast"})
