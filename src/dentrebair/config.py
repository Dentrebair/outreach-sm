"""Settings (secrets from the environment) and policy configuration (config/default.yaml).

Mandatory ceilings are enforced here, at load time, so a misconfigured environment fails
to start rather than silently sending more than allowed.
"""
from __future__ import annotations

import copy
import os
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / "config" / "default.yaml"
PROMPTS_DIR = ROOT / "prompts"

HARD_MAX_PER_MAILBOX = 20
HARD_MAX_GLOBAL = 60
MIN_AUTOMATION_THRESHOLD = 50.0


class OutreachMode(StrEnum):
    DRY_RUN = "DRY_RUN"
    APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
    AUTO_SEND = "AUTO_SEND"

    @property
    def rank(self) -> int:
        return {"DRY_RUN": 0, "APPROVAL_REQUIRED": 1, "AUTO_SEND": 2}[self.value]


class Settings(BaseSettings):
    # Later files win: .env.local overrides .env; real environment variables override both.
    model_config = SettingsConfigDict(env_file=(ROOT / ".env", ROOT / ".env.local"), env_file_encoding="utf-8", extra="ignore")

    openrouter_api_key: SecretStr | None = None
    openrouter_app_url: str | None = None
    openrouter_app_title: str = "Dentrebair Agent"

    search_provider: str = "fixture"
    search_api_key: SecretStr | None = None
    search_fixture_dir: str = "evals/fixtures/sources"

    database_url: str = "postgresql://localhost/dentrebair"

    # New pipeline providers (D-040, D-039). Sent as headers only, never in URLs.
    apify_token: SecretStr | None = None
    dataforseo_login: str | None = None
    dataforseo_password: SecretStr | None = None

    # Email enrichment: disabled | reachhunt | mock (mock is for development and never eligible for live sending)
    enrichment_provider: str = "disabled"
    reachhunt_api_key: SecretStr | None = None
    reachhunt_account_id: str | None = None       # LinkedIn account that runs imports; first connected one if unset
    reachhunt_enrich_list_id: str | None = None   # created automatically if unset
    reachhunt_dm_list_id: str | None = None       # created automatically if unset
    fullenrich_api_key: SecretStr | None = None    # D-120: email finding for people ReachHunt could not find

    # Email finding before ReachHunt: guess the common address patterns and verify them with Reacher (port 25).
    email_finder: str = "disabled"                 # reacher | disabled
    reacher_binary: str = "~/.local/opt/reacher/check_if_email_exists"
    reacher_hello_name: str = "dentrebair.in"      # EHLO name: a domain you own
    reacher_from_email: str = "info@dentrebair.in" # MAIL FROM used for the check (no email is sent)

    hostinger_mail_api_token: SecretStr | None = None
    hostinger_info_mailbox_id: str | None = None
    hostinger_deepak_mailbox_id: str | None = None
    hostinger_outcome_mailbox_id: str | None = None

    otel_exporter_otlp_endpoint: str | None = None
    phoenix_project_name: str = "dentrebair"
    phoenix_ui_url: str = "http://localhost:6006"
    telemetry_log_payloads: bool = False

    outreach_mode: OutreachMode = OutreachMode.APPROVAL_REQUIRED
    live_sending_enabled: bool = False
    daily_limit_per_mailbox: int = HARD_MAX_PER_MAILBOX
    daily_global_email_limit: int = 50               # D-106; never above HARD_MAX_GLOBAL
    sending_timezone: str = "Asia/Kolkata"
    automation_threshold: float = MIN_AUTOMATION_THRESHOLD

    max_research_cost_per_prospect: float = 1.50
    max_campaign_cost: float = 40.0

    operator_username: str = "operator"
    operator_password_hash: str = ""   # D-065: set (from `dentrebair hash-password`) to serve the UI beyond this machine
    session_secret: str = ""           # optional; without it sessions end when the app restarts
    public_hostname: str = ""          # the address the UI is served at; RAILWAY_PUBLIC_DOMAIN is used when empty
    sender_postal_address: str = ""
    sender_company_name: str = "Dentrebair"

    @field_validator("daily_limit_per_mailbox")
    @classmethod
    def _mailbox_ceiling(cls, v: int) -> int:
        if not 0 <= v <= HARD_MAX_PER_MAILBOX:
            raise ValueError(f"DAILY_LIMIT_PER_MAILBOX must be between 0 and {HARD_MAX_PER_MAILBOX}")
        return v

    @field_validator("daily_global_email_limit")
    @classmethod
    def _global_ceiling(cls, v: int) -> int:
        if not 0 <= v <= HARD_MAX_GLOBAL:
            raise ValueError(f"DAILY_GLOBAL_EMAIL_LIMIT must be between 0 and {HARD_MAX_GLOBAL}")
        return v

    @field_validator("automation_threshold")
    @classmethod
    def _threshold_floor(cls, v: float) -> float:
        if v < MIN_AUTOMATION_THRESHOLD or v >= 100:
            raise ValueError("AUTOMATION_THRESHOLD must be >= 50 and < 100")
        return v

    @field_validator("enrichment_provider", "search_provider")
    @classmethod
    def _lower(cls, v: str) -> str:
        return v.strip().lower()

    def mailbox_provider_ref(self, env_id: str) -> str | None:
        return getattr(self, env_id.lower(), None)


class PolicyConfig:
    """Thin accessor over config/default.yaml with dotted-path lookup."""

    def __init__(self, data: dict[str, Any]):
        self._data = data

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> "PolicyConfig":
        with open(path, encoding="utf-8") as fh:
            return cls(yaml.safe_load(fh))

    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self._data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    @property
    def raw(self) -> dict[str, Any]:
        return copy.deepcopy(self._data)

    def with_overrides(self, overrides: dict[str, Any]) -> "PolicyConfig":
        data = self.raw
        for dotted, value in overrides.items():
            node = data
            parts = dotted.split(".")
            for p in parts[:-1]:
                node = node.setdefault(p, {})
            node[parts[-1]] = value
        return PolicyConfig(data)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


@lru_cache(maxsize=1)
def get_policy() -> PolicyConfig:
    return PolicyConfig.load(Path(os.environ.get("DENTREBAIR_CONFIG", CONFIG_PATH)))


def automation_threshold(settings: Settings | None = None, policy: PolicyConfig | None = None) -> float:
    """Effective threshold: the stricter of env and YAML, never below 50."""
    s = settings or get_settings()
    p = policy or get_policy()
    return max(MIN_AUTOMATION_THRESHOLD, float(s.automation_threshold), float(p.get("qualification.automation_threshold", 50)))
