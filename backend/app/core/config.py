from decimal import Decimal
from functools import lru_cache
from typing import Literal

from pydantic import Field, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEV_SECRET = "dev-only-change-me-0123456789abcdef0123456789"


class Settings(BaseSettings):
    # hide_input_in_errors: a ValidationError's text would otherwise quote the settings it was
    # given (the API keys, JWT_SECRET, database passwords), cut short but often still readable.
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"), extra="ignore", hide_input_in_errors=True
    )

    environment: Literal["development", "test", "production"] = "development"

    database_url: str = "postgresql+asyncpg://crm:crm@localhost:5432/crm"
    checkpoint_database_url: str = "postgresql://crm:crm@localhost:5432/crm"

    jwt_secret: str = _DEV_SECRET
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 8 * 60
    cookie_name: str = "crm_session"
    cookie_secure: bool = False

    cors_origins: list[str] = ["http://localhost:5173"]

    llm_provider: Literal["mock", "anthropic", "openai_compatible", "replay"] = "mock"
    llm_model: str = "claude-sonnet-5-5"
    llm_base_url: str | None = None
    anthropic_api_key: str | None = None
    openai_api_key: str | None = None
    # replay only: the folder of cassettes (recorded answers) to answer from, with no model call.
    llm_cassette_dir: str | None = None
    # anthropic / openai_compatible only: write a cassette for each answer into this folder, so
    # the same calls can be replayed later with LLM_PROVIDER=replay. Empty (the default) records
    # nothing.
    llm_record_cassettes: str | None = None
    # Mock mode only: wait this long before each fake model answer, so the live trace visibly
    # streams in a demo. Tests, e2e and screenshots keep 0.
    mock_llm_latency_ms: int = Field(default=0, ge=0)
    # A schema or parse failure, or a citation of a record the model was
    # not given, gets this many repair calls (the same prompts plus a note saying what was
    # wrong); 0 turns repair off. Anything else (a blocking guard, a provider error) is never
    # repaired. Mock mode follows the same rule but its answers never need it.
    llm_repair_attempts: int = Field(default=1, ge=0, le=3)
    # Passed to the LangChain client: seconds before one request gives up, and how many times the
    # client itself retries a failed request (connection errors, rate limits, 5xx). Answers are
    # not streamed, so the timeout covers the whole answer being written, not only the wait for
    # its first byte: the default is the SDKs' own non-streaming default (10 minutes), since a
    # timed-out answer is retried and can be billed again. A long answer (the credit memo, a
    # slow local server) needs that much. openai_compatible keeps the OpenAI SDK's own connect
    # limit of 5 seconds (`llm.CONNECT_TIMEOUT_SECONDS`, or this timeout if it is shorter), so an
    # unreachable host fails fast; ChatAnthropic takes one float, so for anthropic this timeout
    # covers connecting too. A float also keeps the Anthropic SDK from refusing a non-streamed
    # call above about 21,333 max_tokens, which it does only when the timeout is its default.
    llm_timeout_seconds: float = Field(default=600, gt=0)
    llm_max_retries: int = Field(default=2, ge=0)
    # Most output tokens per call; a prompt file's `max_tokens:` front matter overrides it for
    # that task (the credit memo asks for more).
    llm_max_tokens: int = Field(default=8192, ge=1)
    # How LangChain asks for structured output. None means json_schema: for anthropic, Claude's
    # structured outputs (`output_config.format`; current Claude models can't be forced to call
    # a tool, so function_calling can come back as prose); for openai_compatible, the server's
    # JSON schema support. function_calling for either; json_mode (openai_compatible only) for
    # servers with neither, with the schema written into the system prompt.
    llm_structured_method: Literal["json_schema", "function_calling", "json_mode"] | None = None
    # openai_compatible only: the request field that carries each call's token limit. LangChain
    # sends max_completion_tokens (what OpenAI and recent vLLM read); max_tokens for a server
    # that reads only the older field (it would otherwise apply its own limit).
    llm_max_tokens_field: Literal["max_completion_tokens", "max_tokens"] = "max_completion_tokens"

    default_currency: str = "BHD"
    ubo_threshold_pct: Decimal = Decimal("25")
    kyb_max_validity_years: int = 5
    # Owner screening against the fictional test list: a name scoring this or more (0 to 100)
    # is a possible match for compliance to resolve.
    screening_match_score: Decimal = Field(default=Decimal("85"), gt=0, le=100)
    # Booking a facility sets the account's next credit review this many months ahead (never
    # later than a review already due).
    credit_review_interval_months: int = Field(default=12, ge=1, le=60)
    # Reviews and renewals due (SPEC 5): a facility maturing within this many days, overdue
    # included, and an annual credit review falling within this many days.
    renewal_window_days: int = Field(default=90, ge=1, le=730)
    credit_review_window_days: int = Field(default=60, ge=1, le=365)
    # Portfolio view (SPEC 5): an industry, country or product above this share of the sanctioned
    # limits you can see is flagged, and so is a single account above the obligor share.
    # Descriptive reference levels only; nothing is blocked by them.
    portfolio_segment_limit_pct: Decimal = Field(default=Decimal("25"), gt=0, le=100)
    portfolio_obligor_limit_pct: Decimal = Field(default=Decimal("10"), gt=0, le=100)

    ews_balance_drop_pct: Decimal = Decimal("25")
    ews_utilization_pct: Decimal = Decimal("90")
    ews_utilization_days: int = 30
    ews_doc_expiry_days: int = 30
    # VALUATION_STALE: a real-estate or receivables valuation older than this many months alerts
    # (MEDIUM; HIGH past twice this); an undated one alerts too.
    collateral_valuation_max_months: int = Field(default=12, ge=1, le=120)
    # A covenant waiver may run at most this many days from the day it is asked for.
    covenant_waiver_max_days: int = Field(default=180, ge=1, le=730)
    # Watchlist (SPEC 4.2, graph 3): a HIGH or CRITICAL alert open this long is a reason to propose
    # the watchlist; the scan sets an entry's first review this many days after the day it
    # proposes it (not the day it is approved: an entry whose date has passed while it waited
    # can't be approved until the reviewer moves the date on); the scan does not propose the same
    # account and level again within this many days.
    watchlist_persist_days: int = Field(default=30, ge=1, le=365)
    watchlist_review_days: int = Field(default=30, ge=1, le=365)
    watchlist_repropose_days: int = Field(default=30, ge=1, le=365)

    seed_password: str = "demo1234"

    # Governance page only: an ILLUSTRATIVE price per 1,000 LLM tokens, to show what a token count
    # might cost. Not a real price; unset (the default) shows no cost at all.
    governance_cost_per_1k_tokens: Decimal | None = Field(default=None, ge=0)

    @field_validator("jwt_secret", mode="before")
    @classmethod
    def _blank_secret_means_dev_default(cls, v: object) -> object:
        # `JWT_SECRET=` in .env must never mean "sign with an empty key".
        return _DEV_SECRET if v in (None, "") else v

    @field_validator(
        "llm_base_url",
        "anthropic_api_key",
        "openai_api_key",
        "governance_cost_per_1k_tokens",
        "llm_structured_method",
        "llm_cassette_dir",
        "llm_record_cassettes",
        mode="before",
    )
    @classmethod
    def _blank_is_none(cls, v: object) -> object:
        return None if v == "" else v

    @property
    def is_dev(self) -> bool:
        return self.environment == "development"

    @model_validator(mode="after")
    def _refuse_dev_secret_in_production(self) -> "Settings":
        if self.environment == "production" and (
            self.jwt_secret == _DEV_SECRET or len(self.jwt_secret) < 32
        ):
            raise ValueError("Set JWT_SECRET (32+ characters) before running in production")
        return self

    @model_validator(mode="after")
    def _real_provider_needs_its_settings(self) -> "Settings":
        # Fail at boot, naming the variable, rather than at the first agent run.
        problem = llm_config_problem(self)
        if problem:
            raise ValueError(problem)
        return self


def llm_config_problem(s: Settings) -> str | None:
    """What a real LLM provider is missing, as a sentence naming the variable to set; None when
    the configuration is complete (mock mode always is)."""
    if s.llm_provider == "anthropic" and not s.anthropic_api_key:
        return "LLM_PROVIDER=anthropic needs ANTHROPIC_API_KEY: set it, or use LLM_PROVIDER=mock"
    if s.llm_provider == "openai_compatible" and not s.llm_base_url:
        return (
            "LLM_PROVIDER=openai_compatible needs LLM_BASE_URL (the server's /v1 address): "
            "set it, or use LLM_PROVIDER=mock"
        )
    if s.llm_provider == "openai_compatible" and "llm_model" not in s.model_fields_set:
        # The default is an Anthropic model name: no OpenAI-compatible server knows it, so every
        # run would fail. Only Anthropic falls back to it.
        return (
            "LLM_PROVIDER=openai_compatible needs LLM_MODEL: set it to the name the server knows "
            "the model by"
        )
    if s.llm_provider == "replay" and not s.llm_cassette_dir:
        return (
            "LLM_PROVIDER=replay needs LLM_CASSETTE_DIR (the folder of recorded cassettes): "
            "set it, or use LLM_PROVIDER=mock"
        )
    if s.llm_record_cassettes and s.llm_provider not in ("anthropic", "openai_compatible"):
        return (
            "LLM_RECORD_CASSETTES records a real model's answers: use it with "
            "LLM_PROVIDER=anthropic or openai_compatible, or leave it empty"
        )
    if s.llm_record_cassettes and s.environment == "production":
        # A cassette keeps the model's answer, which restates the customer facts it was given;
        # cassettes are for synthetic data (the eval cases) only.
        return (
            "LLM_RECORD_CASSETTES writes every model answer to disk and is for synthetic data "
            "only: leave it empty when ENVIRONMENT=production"
        )
    if s.llm_provider == "anthropic" and s.llm_structured_method == "json_mode":
        return (
            "LLM_STRUCTURED_METHOD=json_mode is for openai_compatible servers only: use "
            "json_schema (the default) or function_calling with LLM_PROVIDER=anthropic"
        )
    if s.llm_provider in ("anthropic", "openai_compatible") and not s.llm_model.strip():
        return f"LLM_PROVIDER={s.llm_provider} needs LLM_MODEL: set it to the model's name"
    return None


class SettingsError(ValueError):
    """The settings are invalid. Its message names each setting and what is wrong with it, and
    never a value: it is printed at startup, into server and CI logs."""


def settings_problems(error: ValidationError) -> str:
    """Each error of a Settings ValidationError as `SETTING: message`, without input values."""
    parts = []
    for err in error.errors(include_url=False, include_input=False, include_context=False):
        where = ".".join(str(p) for p in err.get("loc", ())).upper()
        message = str(err.get("msg", "invalid")).removeprefix("Value error, ")
        parts.append(f"{where}: {message}" if where else message)
    return "; ".join(parts)


@lru_cache
def get_settings() -> Settings:
    """The settings, read once. Raises SettingsError (no pydantic dump, no values, and no
    chained ValidationError to print) when they are invalid."""
    try:
        return Settings()
    except ValidationError as e:
        problems = settings_problems(e)
    raise SettingsError(f"Invalid settings: {problems}")
