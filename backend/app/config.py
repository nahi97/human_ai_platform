"""Experiment configuration: config.yml + env overrides, validated with Pydantic."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

ParticipantType = Literal["human", "ai"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _check_range(v: tuple[float, float]) -> tuple[float, float]:
    lo, hi = v
    if lo < 0 or hi < lo:
        raise ValueError(f"range must satisfy 0 <= min <= max, got {list(v)}")
    return v


class Durations(Strict):
    starting: float = Field(3, ge=0)
    chat: float = Field(60, gt=0)
    vote: float = Field(20, gt=0)
    round_result: float = Field(8, ge=0)
    waiting_grace: float = Field(5, ge=0)
    min_wait: tuple[float, float] = (6, 15)

    _v_min_wait = field_validator("min_wait")(_check_range)


class Pacing(Strict):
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
        _check_range(v)
        if v[1] > 1:
            raise ValueError("vote_window is a fraction of the vote phase; max must be <= 1")
        return v

    @field_validator("typing_cps")
    @classmethod
    def _v_cps(cls, v: tuple[float, float]) -> tuple[float, float]:
        if v[0] <= 0:
            raise ValueError("typing_cps must be > 0")
        return v


class Persona(Strict):
    name: str
    style: str


class AIConfig(Strict):
    provider: Literal["anthropic", "scripted"] = "anthropic"
    model: str = "claude-haiku-5-5"
    effort: Literal["low", "medium", "high"] = "medium"
    llm_timeout_cap: float = Field(8, gt=0)
    pacing: Pacing = Pacing()
    personas: list[Persona] = Field(min_length=1)


class Config(Strict):
    active_condition: str
    conditions: dict[str, list[ParticipantType]]
    rounds: int = Field(2, ge=1, le=10)
    durations: Durations = Durations()
    feedback: Literal["tally", "none"] = "tally"
    ai: AIConfig

    @model_validator(mode="after")
    def _check_conditions(self) -> "Config":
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
        return list(self.conditions[self.active_condition])

    @property
    def n_humans(self) -> int:
        return self.participant_types.count("human")


class ConfigError(Exception):
    pass


ENV_OVERRIDES = {
    "CONDITION": ("active_condition",),
    "CHAT_SECONDS": ("durations", "chat"),
    "VOTE_SECONDS": ("durations", "vote"),
    "MIN_WAIT_SECONDS": ("durations", "min_wait"),
}


def _apply_env(raw: dict, env: dict[str, str]) -> dict:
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
