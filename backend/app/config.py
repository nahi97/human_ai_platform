"""Experiment configuration: config.yml + env overrides, validated with Pydantic."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

ParticipantType = Literal["human", "ai"]


class Strict(BaseModel):
    """Base model that rejects unknown keys, so a typo in config.yml is an error, not silently ignored."""

    model_config = ConfigDict(extra="forbid")


def _check_range(v: tuple[float, float]) -> tuple[float, float]:
    """Validate a `[min, max]` pair: both non-negative and min <= max."""
    lo, hi = v
    if lo < 0 or hi < lo:
        raise ValueError(f"range must satisfy 0 <= min <= max, got {list(v)}")
    return v


class Durations(Strict):
    """Phase lengths and waiting-room timings, in seconds."""

    starting: float = Field(3, ge=0)
    chat: float = Field(60, gt=0)
    vote: float = Field(20, gt=0)
    round_result: float = Field(8, ge=0)
    waiting_grace: float = Field(5, ge=0)
    min_wait: tuple[float, float] = (6, 15)
    # A finished session stays in memory this long (a refresh still shows the results), then is dropped.
    results_keep: float = Field(600, ge=0)
    # Several workers: a worker whose heartbeat is older than this is declared dead and its sessions are
    # marked interrupted. Too short wrongly kills a worker that merely stalls (see shared.py).
    worker_timeout: float = Field(15, gt=0)

    _v_min_wait = field_validator("min_wait")(_check_range)


class Pacing(Strict):
    """Human-like timing for AI seats: delays and windows in seconds, `typing_cps` in characters per second,
    `vote_window` as a fraction of the vote phase."""

    first_msg: tuple[float, float] = (4, 12)
    stagger: tuple[float, float] = (3, 7)
    min_gap: float = Field(8, ge=0)
    max_msgs_per_round: int = Field(3, ge=0)
    reaction: tuple[float, float] = (1.5, 4)
    typing_cps: tuple[float, float] = (4, 7)
    vote_window: tuple[float, float] = (0.25, 0.85)

    _v_ranges = field_validator("first_msg", "stagger", "reaction", "typing_cps")(_check_range)

    @field_validator("vote_window")
    @classmethod
    def _v_vote_window(cls, v: tuple[float, float]) -> tuple[float, float]:
        """The vote window is a fraction of the vote phase, so its max must be <= 1."""
        _check_range(v)
        if v[1] > 1:
            raise ValueError("vote_window is a fraction of the vote phase; max must be <= 1")
        return v

    @field_validator("typing_cps")
    @classmethod
    def _v_cps(cls, v: tuple[float, float]) -> tuple[float, float]:
        """Typing speed divides message length, so it must be positive."""
        if v[0] <= 0:
            raise ValueError("typing_cps must be > 0")
        return v


class Persona(Strict):
    """A persona variant for an AI seat; `style` is inserted into the LLM system prompt."""

    name: str
    style: str


class AIConfig(Strict):
    """AI participant settings: LLM provider/model, per-call time cap, pacing and personas."""

    provider: Literal["anthropic", "scripted"] = "anthropic"
    model: str = "claude-haiku-5-5"
    effort: Literal["low", "medium", "high"] = "medium"
    llm_timeout_cap: float = Field(8, gt=0)
    pacing: Pacing = Pacing()
    personas: list[Persona] = Field(min_length=1)


class Config(Strict):
    """The whole experiment configuration (config.yml after env overrides)."""

    active_condition: str
    conditions: dict[str, list[ParticipantType]]
    rounds: int = Field(2, ge=1, le=10)
    durations: Durations = Durations()
    feedback: Literal["tally", "none"] = "tally"
    ai: AIConfig

    @model_validator(mode="after")
    def _check_conditions(self) -> "Config":
        """Each condition has exactly 3 seats with at least one human, and the active one exists."""
        for name, types in self.conditions.items():
            if len(types) != 3:
                raise ValueError(f"condition '{name}' must list exactly 3 participants, got {len(types)}")
            if "human" not in types:
                raise ValueError(f"condition '{name}' needs at least one human")
        if self.active_condition not in self.conditions:
            raise ValueError(
                f"active_condition '{self.active_condition}' is not one of {sorted(self.conditions)}"
            )
        return self

    @property
    def participant_types(self) -> list[ParticipantType]:
        """Seat types of the active condition, e.g. `["human", "human", "ai"]`."""
        return list(self.conditions[self.active_condition])

    @property
    def n_humans(self) -> int:
        """Number of human seats in the active condition."""
        return self.participant_types.count("human")


class ConfigError(Exception):
    """Config file missing, unreadable or invalid; the message is meant to be shown as is."""


ENV_OVERRIDES = {
    "CONDITION": ("active_condition",),
    "CHAT_SECONDS": ("durations", "chat"),
    "VOTE_SECONDS": ("durations", "vote"),
    "MIN_WAIT_SECONDS": ("durations", "min_wait"),
    "RESULTS_KEEP_SECONDS": ("durations", "results_keep"),
    "WORKER_TIMEOUT_SECONDS": ("durations", "worker_timeout"),
}


def _apply_env(raw: dict, env: dict[str, str]) -> dict:
    """Write the env overrides in ENV_OVERRIDES into the raw config dict; empty values are ignored."""
    for var, path in ENV_OVERRIDES.items():
        val = env.get(var)
        if val is None or val.strip() == "":
            continue
        val = val.strip()
        if var == "CONDITION":
            parsed: object = val
        else:
            try:
                num = float(val)
            except ValueError:
                raise ValueError(f"{var}={val!r} is not a number") from None
            parsed = [num, num] if var == "MIN_WAIT_SECONDS" else num
        node = raw
        for key in path[:-1]:
            node = node.setdefault(key, {})
        node[path[-1]] = parsed
    return raw


def load_config(path: str | Path | None = None, env: dict[str, str] | None = None) -> Config:
    """Load and validate the config.

    Args:
        path: config file; defaults to $CONFIG_PATH, then `config.yml`.
        env: environment for the overrides; defaults to `os.environ`.

    Raises:
        ConfigError: with a readable message naming the offending field.
    """
    path = Path(path or os.environ.get("CONFIG_PATH", "config.yml"))
    env = dict(os.environ) if env is None else env
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError as e:
        raise ConfigError(f"config file not found: {path}") from e
    except yaml.YAMLError as e:
        raise ConfigError(f"config file {path} is not valid YAML: {e}") from e
    if not isinstance(raw, dict):
        raise ConfigError(f"config file {path} must contain a mapping at the top level")
    try:
        raw = _apply_env(raw, env)
    except ValueError as e:
        raise ConfigError(f"invalid env override: {e}") from e
    try:
        return Config.model_validate(raw)
    except ValidationError as e:
        lines = [f"  - {'.'.join(str(p) for p in err['loc']) or '(root)'}: {err['msg']}" for err in e.errors()]
        raise ConfigError(f"invalid config in {path}:\n" + "\n".join(lines)) from e
