"""Settings and per-agent model registry.

Every agent has its own provider, model ID, API key env var, reasoning mode and
fallback list. Nothing is assumed to exist: `ai-dev-team config-check` reports
missing keys / binaries before anything calls a model.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from .domain import AgentRole

DEFAULT_CONFIG = Path("config/agents.yaml")


class ProviderConfig(BaseModel):
    api_key_env: str
    api_base: str | None = None
    # LiteLLM route when the config prefix is not a LiteLLM provider name. Example: Zhipu
    # BigModel uses the prefix "zhipuai" (OpenCode's provider id, so Developers need no
    # model_map) and litellm_provider "openai" (OpenAI-compatible API at api_base), so
    # "zhipuai/glm-4.7-flash" is called as "openai/glm-4.7-flash".
    litellm_provider: str | None = None
    # Where to create a key; shown when the key is missing.
    key_url: str | None = None
    # Web console of the provider (e.g. a local router's admin page). When unset, the
    # settings page derives it from api_base for local providers.
    console_url: str | None = None
    max_concurrency: int | None = Field(default=None, ge=1)
    # Set for endpoints on the local machine: the system proxy (macOS HTTPProxy) applies
    # to 127.0.0.1 too unless it is excluded, and a proxied loopback call just times out.
    no_proxy: bool = False
    # Prepended to the model id after the route is stripped. A router may require its own
    # namespace ("cbai/deepseek-v4.1-flash" while the agent says "9router/deepseek-...").
    model_prefix: str = ""

    def litellm_model(self, model: str) -> str:
        route = self.litellm_provider
        if not route and self.api_base and "/" in model:
            # A provider added on the settings page with only an API Base (e.g. "nvidia" at
            # integrate.api.nvidia.com/v1): if LiteLLM doesn't know the prefix, call the
            # base as an OpenAI-compatible API.
            import litellm

            known = getattr(litellm, "provider_list", None)
            if known is not None and model.split("/", 1)[0] not in known:
                route = "openai"
        if not route:
            return model
        rest = model.split('/', 1)[1]
        return f"{route}/{self.model_prefix}{rest}"

    def api_key(self) -> str | None:
        from .secrets import get_secret

        return get_secret(self.api_key_env)


class AgentConfig(BaseModel):
    id: str
    # Optional display name; the UI falls back to the id when empty.
    name: str = ""
    role: AgentRole
    provider: str
    model: str
    reasoning: Literal["low", "medium", "high"] = "medium"
    fallbacks: list[str] = Field(default_factory=list)
    executor: Literal["opencode", "llm", "omp", "direct"] = "llm"
    independent: bool = False

    @field_validator("model")
    @classmethod
    def model_has_provider_prefix(cls, v: str) -> str:
        if "/" not in v:
            raise ValueError(f"model '{v}' must use '<provider>/<model-id>' (LiteLLM format)")
        return v


class Defaults(BaseModel):
    timeout_s: int = 180
    max_retries: int = Field(default=3, ge=0, le=3)
    max_concurrency: int = Field(default=2, ge=1)
    lease_seconds: int = Field(default=900, ge=30)
    # 429 / 5xx / timeouts: retry the same model this many times before its fallback.
    # Waits double from retry_backoff_s, but the whole retry loop waits at most
    # retry_budget_s (60 s) in total: a sick provider must cost seconds, not a lease.
    transient_retries: int = Field(default=5, ge=0, le=10)
    retry_backoff_s: float = Field(default=5.0, ge=0)
    retry_budget_s: float = Field(default=60.0, ge=0)


class OpenCodeConfig(BaseModel):
    auto_approve: bool = True        # `--auto`: no human at the terminal; worktree only
    # LiteLLM model id -> OpenCode model id, when the two spell a model differently.
    # Check `opencode models` for OpenCode's ids. Unmapped ids are passed through as-is.
    model_map: dict[str, str] = Field(default_factory=dict)


class OmpConfig(BaseModel):
    auto_approve: bool = True        # approve-flag when the omp build offers one
    # LiteLLM model id -> omp model id, when the two spell a model differently.
    # omp reads its own providers from ~/.omp/agent/models.yml; unmapped ids
    # are passed through as-is.
    model_map: dict[str, str] = Field(default_factory=dict)


class ModelPrice(BaseModel):
    input: float = 0.0    # USD per 1M input tokens
    output: float = 0.0   # USD per 1M output tokens


class ModelRegistry(BaseModel):
    defaults: Defaults = Field(default_factory=Defaults)
    opencode: OpenCodeConfig = Field(default_factory=OpenCodeConfig)
    omp: OmpConfig = Field(default_factory=OmpConfig)
    providers: dict[str, ProviderConfig] = Field(default_factory=dict)
    agents: dict[str, AgentConfig] = Field(default_factory=dict)
    developer_routing: dict[str, str] = Field(default_factory=dict)
    # User price overrides (model-id substring -> price), see pricing.py.
    prices: dict[str, ModelPrice] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def inject_agent_ids(cls, data):
        if isinstance(data, dict):
            for agent_id, cfg in (data.get("agents") or {}).items():
                if isinstance(cfg, dict):
                    cfg.setdefault("id", agent_id)
        return data

    @model_validator(mode="after")
    def check_rules(self) -> ModelRegistry:
        for a in self.agents.values():
            # A CLI executor resolves its provider itself (OpenCode from
            # opencode.json + its built-in `opencode` provider, omp from
            # models.yml), so the app's provider list does not have to
            # contain its namespace. Only direct agents need a configured
            # provider with a key and base URL.
            if a.executor in ("opencode", "omp"):
                continue
            if a.provider not in self.providers:
                raise ValueError(f"agent '{a.id}' uses unknown provider '{a.provider}'")
        managers = self.by_role(AgentRole.MANAGER)
        reviewers = self.by_role(AgentRole.REVIEWER)
        if len(managers) != 1 or len(reviewers) != 1:
            raise ValueError("exactly one MANAGER and one REVIEWER are required")
        # Rule: Manager and Reviewer must not share the same provider AND model.
        m, r = managers[0], reviewers[0]
        if m.provider == r.provider and m.model == r.model:
            raise ValueError("Manager and Reviewer must not use the same provider and model")
        if r.fallbacks and any(fb == m.model for fb in r.fallbacks):
            raise ValueError("Reviewer must not fall back to the Manager's model")
        return self

    def by_role(self, role: AgentRole) -> list[AgentConfig]:
        return [a for a in self.agents.values() if a.role == role]

    def get(self, agent_id: str) -> AgentConfig:
        try:
            return self.agents[agent_id]
        except KeyError as exc:
            raise KeyError(f"agent '{agent_id}' not configured") from exc

    def provider_for(self, agent_id: str) -> ProviderConfig:
        return self.providers[self.get(agent_id).provider]

    def key_env(self) -> dict[str, str]:
        """Provider API keys (env or secrets file) to hand to child processes like OpenCode."""
        out = {}
        for p in self.providers.values():
            key = p.api_key()
            if key:
                out[p.api_key_env] = key
        return out

    def provider_of_model(self, model: str) -> ProviderConfig | None:
        return self.providers.get(model.split("/", 1)[0])

    def effective_concurrency(self) -> tuple[int, int | None]:
        """Effective developer concurrency = min(defaults, developers, provider caps)."""
        devs = self.by_role(AgentRole.DEVELOPER)
        dev_count = len(devs) or 1
        used_providers = {a.provider for a in devs}
        caps = [self.providers[p].max_concurrency for p in used_providers
                if p in self.providers and self.providers[p].max_concurrency is not None]
        provider_cap = (sum(caps) if len(caps) == len(used_providers) and caps
                        else min(caps) if caps else None)
        parts = [self.defaults.max_concurrency, dev_count]
        if provider_cap is not None:
            parts.append(provider_cap)
        return max(1, min(parts)), provider_cap

    @classmethod
    def load(cls, path: Path | None = None) -> ModelRegistry:
        path = Path(path or os.getenv("AI_DEV_TEAM_CONFIG", DEFAULT_CONFIG))
        if not path.exists():
            raise FileNotFoundError(f"model config not found: {path}")
        return cls.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


class Settings(BaseModel):
    app_name: str = "AI Dev Team"
    database_path: Path = Field(
        default_factory=lambda: Path(os.getenv("AI_DEV_TEAM_DB", "data/ai-dev-team.sqlite3"))
    )
    config_path: Path = Field(
        default_factory=lambda: Path(os.getenv("AI_DEV_TEAM_CONFIG", str(DEFAULT_CONFIG)))
    )
    opencode_bin: str = Field(default_factory=lambda: os.getenv("OPENCODE_BIN", "opencode"))
    omp_bin: str = Field(default_factory=lambda: os.getenv("OMP_BIN", "omp"))
    command_timeout_seconds: int = 1800
    default_branch: str = "main"

    @classmethod
    def load(cls) -> Settings:
        return cls()

    def registry(self) -> ModelRegistry:
        return ModelRegistry.load(self.config_path)

    def config_problems(self) -> list[str]:
        """Human-readable list of what is missing before a real run."""
        problems: list[str] = []
        try:
            reg = self.registry()
        except Exception as exc:  # noqa: BLE001
            return [f"config invalid: {exc}"]
        needed: set[str] = set()
        cli_names: set[str] = set()
        for a in reg.agents.values():
            if a.executor in ("opencode", "omp"):
                # Namespaces a CLI executor resolves itself: its provider
                # and its fallbacks' prefixes.
                cli_names.add(a.provider)
                cli_names.update(fb.split("/", 1)[0] for fb in a.fallbacks)
            needed.add(a.provider)
            for fb in a.fallbacks:
                needed.add(fb.split("/", 1)[0])
        for name in sorted(needed):
            p = reg.providers.get(name)
            if p is None:
                # A namespace a CLI executor resolves itself (OpenCode's
                # built-in `opencode` provider, omp's own providers) is not
                # a missing app provider.
                if name not in cli_names:
                    problems.append(f"provider '{name}' referenced but not defined")
            elif not p.api_key():
                msg = (f"{p.api_key_env} not set (provider '{name}'): export it or "
                       "add it in `ai-dev-team ui`")
                if p.key_url:
                    msg += f"; get a key at {p.key_url}"
                problems.append(msg)
        if shutil.which(self.opencode_bin) is None:
            problems.append(f"OpenCode binary '{self.opencode_bin}' not found on PATH")
        omp_users = [a.id for a in reg.by_role(AgentRole.DEVELOPER) if a.executor == "omp"]
        if omp_users and shutil.which(self.omp_bin) is None:
            problems.append(f"omp binary '{self.omp_bin}' not found on PATH "
                            f"(needed by {', '.join(omp_users)})")
        if not reg.by_role(AgentRole.DEVELOPER):
            problems.append("no DEVELOPER configured: nobody is assigned to write code")
        return problems
