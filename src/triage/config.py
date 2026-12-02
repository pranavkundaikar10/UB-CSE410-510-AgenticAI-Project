"""Configuration loaded from environment variables."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from triage.errors import ConfigError
from triage.paths import REPO_ROOT

# v1 budgets (docs/architecture.md sections 3 and 4). Kept so v1 can still be run and compared.
MAX_MODEL_TURNS = 6
MAX_TOOL_CALLS = 7  # read-tool attempts; export is deferred in this checkpoint


class AgentBudget(BaseModel):
    """Per-run limits for one agent version.

    v1: the report deadline lives only in the system prompt.
    v2: code enforces it. Tools are allowed through turn `tool_turns`, the report is due on the
    next turn, and the last turn is reserved for one repair.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str
    max_model_turns: int = Field(gt=0)
    max_tool_calls: int = Field(gt=0)
    enforce_schedule: bool

    @property
    def tool_turns(self) -> int:
        return self.max_model_turns - 2


AGENT_BUDGETS = {
    "v1": AgentBudget(version="v1", max_model_turns=MAX_MODEL_TURNS, max_tool_calls=MAX_TOOL_CALLS,
                      enforce_schedule=False),
    "v2": AgentBudget(version="v2", max_model_turns=10, max_tool_calls=8, enforce_schedule=True),
}
DEFAULT_AGENT_VERSION = "v2"
AGENT_VERSION_VAR = "TRIAGE_AGENT_VERSION"


# Graceful degradation (Week 13): a data source can be switched off for a run, by flag or env.
SOURCES = {"logs": "query_logs", "metrics": "query_metrics", "runbooks": "search_runbooks"}
DISABLE_SOURCES_VAR = "TRIAGE_DISABLE_SOURCES"


def get_disabled_sources(names: list[str] | None = None) -> list[str]:
    """Sources to switch off: `names`, else TRIAGE_DISABLE_SOURCES (comma-separated), else none."""
    if names is None:
        names = [n for n in os.environ.get(DISABLE_SOURCES_VAR, "").split(",") if n.strip()]
    cleaned = sorted({n.strip().lower() for n in names})
    unknown = [n for n in cleaned if n not in SOURCES]
    if unknown:
        raise ConfigError(f"unknown data source(s) {', '.join(unknown)}; choose from {', '.join(SOURCES)}")
    return cleaned


def get_budget(version: str | None = None) -> AgentBudget:
    """Budget for `version`, else TRIAGE_AGENT_VERSION, else the default (v2)."""
    name = (version or os.environ.get(AGENT_VERSION_VAR, "").strip() or DEFAULT_AGENT_VERSION).lower()
    if name not in AGENT_BUDGETS:
        raise ConfigError(f"unknown agent version {name!r}; choose one of {', '.join(AGENT_BUDGETS)}")
    return AGENT_BUDGETS[name]
MAX_LOG_RESULTS = 50
MAX_MESSAGE_CHARS = 300

DEFAULT_ENV_FILE = REPO_ROOT / ".env"
LLM_VARS = ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL")

ENV_ALIASES = {
    "LLM_BASE_URL": "OPENAI_BASE_URL",
    "LLM_API_KEY": "OPENAI_API_KEY",
    "LLM_MODEL": "OPENAI_MODEL",
}


class Settings(BaseModel):
    """LLM settings. Values may be missing until require_llm_settings() is called."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    LLM_BASE_URL: str | None = None
    LLM_API_KEY: str | None = Field(default=None, repr=False)
    LLM_MODEL: str | None = None
    LLM_TIMEOUT_S: float = Field(default=60.0, gt=0)
    # On by default: sends response_format={"type": "json_object"}. "0" turns it off.
    LLM_JSON_MODE: bool = True


OPTIONAL_VARS = ("LLM_TIMEOUT_S", "LLM_JSON_MODE")


def load_settings(env_file: Path | None = DEFAULT_ENV_FILE) -> Settings:
    """Read settings from the environment, loading `env_file` first if it exists.

    Existing environment variables always win over values in the file.
    """
    if env_file is not None and env_file.is_file():
        load_dotenv(env_file, override=False)
    values: dict[str, str] = {}
    for name in (*LLM_VARS, *OPTIONAL_VARS):
        value = os.environ.get(name, "").strip()
        if not value and name in ENV_ALIASES:
            value = os.environ.get(ENV_ALIASES[name], "").strip()
        if value:
            values[name] = value
    try:
        return Settings.model_validate(values)
    except ValidationError as exc:
        # Name the fields only; never echo values (one of them is the API key).
        bad = sorted({str(err["loc"][0]) for err in exc.errors() if err["loc"]})
        raise ConfigError("invalid LLM configuration for: " + ", ".join(bad)) from None


def require_llm_settings(env_file: Path | None = DEFAULT_ENV_FILE) -> Settings:
    """Return settings, raising ConfigError that names every missing LLM variable."""
    settings = load_settings(env_file)
    missing = [name for name in LLM_VARS if not getattr(settings, name)]
    if missing:
        hint = ("copy .env.example to .env and fill them in"
                if env_file is None or not env_file.is_file()
                else f"set them in {env_file.name} or the environment")
        raise ConfigError(f"missing required environment variables: {', '.join(missing)} ({hint})")
    return settings
