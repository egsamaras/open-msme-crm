import re
from decimal import Decimal
from functools import lru_cache
from typing import Literal

from pydantic import Field, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

_GIT_SHA = re.compile(r"[0-9a-f]{7,40}")
_DEV_SECRET = "dev-only-change-me-0123456789abcdef0123456789"
# LOG_LEVEL / LOG_FORMAT are names other tools share: the values they commonly leave behind map to
# the nearest of ours instead of stopping the app (anything else is still refused).
_LOG_LEVEL_ALIASES = {"WARN": "WARNING", "CRITICAL": "ERROR", "FATAL": "ERROR", "TRACE": "DEBUG"}
_LOG_FORMAT_ALIASES = {"console": "text", "plain": "text", "pretty": "text"}
# libpq's connection keywords (PostgreSQL 17 docs, 32.1.2): the only query keys a plain
# postgresql:// DSN may carry (`plain_url`).
_LIBPQ_KEYWORDS = frozenset(
    {
        "host", "hostaddr", "port", "dbname", "user", "password", "passfile", "require_auth",
        "channel_binding", "connect_timeout", "client_encoding", "options", "application_name",
        "fallback_application_name", "keepalives", "keepalives_idle", "keepalives_interval",
        "keepalives_count", "tcp_user_timeout", "replication", "gssencmode", "sslmode",
        "requiressl", "sslnegotiation", "sslcompression", "sslcert", "sslkey", "sslpassword",
        "sslcertmode", "sslrootcert", "sslcrl", "sslcrldir", "sslsni", "requirepeer",
        "ssl_min_protocol_version", "ssl_max_protocol_version", "krbsrvname", "gsslib",
        "gssdelegation", "service", "target_session_attrs", "load_balance_hosts",
    }
)  # fmt: skip


class Settings(BaseSettings):
    # hide_input_in_errors: a ValidationError's text would otherwise quote the settings it was
    # given (the API keys, JWT_SECRET, database passwords), cut short but often still readable.
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"), extra="ignore", hide_input_in_errors=True
    )

    environment: Literal["development", "test", "production"] = "development"

    database_url: str = "postgresql+asyncpg://crm:crm@localhost:5432/crm"
    # psycopg 3 (LangGraph's checkpoints) wants a plain postgresql:// URL. Empty (the default)
    # means DATABASE_URL in that form (`plain_url`), so one setting is enough for one database.
    checkpoint_database_url: str = ""

    jwt_secret: str = _DEV_SECRET
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 8 * 60
    cookie_name: str = "crm_session"
    cookie_secure: bool = False

    cors_origins: list[str] = ["http://localhost:5173"]

    # Logs (`core/logging.py`): one line per event on stderr. auto is text in development and
    # JSON otherwise. Any case; WARN, CRITICAL, FATAL and TRACE (and console, plain, pretty for
    # the format) are taken as the nearest value (`_LOG_LEVEL_ALIASES`).
    log_format: Literal["auto", "json", "text"] = "auto"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Failed sign-ins (`services/login_throttle.py`): this many failures for one email, or from
    # one client address, within the window lock it for the lockout. In memory and per worker, so
    # with N workers each limit is about N times higher, and a restart clears them.
    login_throttle_enabled: bool = True
    login_max_failures_per_email: int = Field(default=5, ge=1, le=100)
    login_max_failures_per_ip: int = Field(default=20, ge=1, le=1000)
    login_failure_window_seconds: int = Field(default=900, ge=1, le=86400)
    login_lockout_seconds: int = Field(default=900, ge=1, le=86400)

    # The commit the running code was built from, shown in /api/info (first 12 characters). The
    # Docker image sets it from the GIT_SHA build argument; empty means not known.
    git_sha: str | None = None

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

    @field_validator("log_level", mode="before")
    @classmethod
    def _log_level_any_case(cls, v: object) -> object:
        if not isinstance(v, str):
            return v
        v = v.strip().upper()
        return _LOG_LEVEL_ALIASES.get(v, v)

    @field_validator("log_format", mode="before")
    @classmethod
    def _log_format_any_case(cls, v: object) -> object:
        if not isinstance(v, str):
            return v
        v = v.strip().lower()
        return _LOG_FORMAT_ALIASES.get(v, v)

    @field_validator("git_sha", mode="before")
    @classmethod
    def _git_sha_is_a_commit_id(cls, v: object) -> object:
        if not isinstance(v, str):
            return v
        v = v.strip().lower()
        if not v:
            return None
        if not _GIT_SHA.fullmatch(v):
            raise ValueError("GIT_SHA must be a hex commit id")
        return v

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
    def _checkpoints_default_to_the_app_database(self) -> "Settings":
        self.checkpoint_database_url = self.checkpoint_database_url.strip()
        if not self.checkpoint_database_url:
            try:
                self.checkpoint_database_url = plain_url(self.database_url)
            except ArgumentError:
                # The message names the setting, never the URL (it holds the password).
                raise ValueError(
                    "DATABASE_URL is not a database URL (postgresql+asyncpg://user:pass@host/db)"
                ) from None
        return self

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


def plain_url(url: str, database: str | None = None) -> str:
    """The SQLAlchemy URL as a plain postgresql:// libpq DSN (for asyncpg and psycopg), optionally
    for another database.

    SQLAlchemy's asyncpg dialect takes TLS as `?ssl=require`, but in a DSN asyncpg and libpq read
    only `sslmode` (asyncpg would send `ssl` to the server as a setting, libpq refuses it), so it
    is renamed (`true` meaning `require`).

    Every other query key that is not a libpq connection keyword is dropped: the asyncpg dialect
    takes driver arguments in the URL (`prepared_statement_cache_size=0` behind PgBouncer,
    `command_timeout=30`), which psycopg refuses outright and asyncpg would send to the server as
    settings, so the derived URL would stop the app from starting."""
    u = make_url(url).set(drivername="postgresql")
    if database is not None:
        u = u.set(database=database)
    query = dict(u.query)
    if "ssl" in query:
        ssl = query.pop("ssl")
        if "sslmode" not in query:
            value = ssl[-1] if isinstance(ssl, tuple) else ssl
            query["sslmode"] = "require" if value.lower() == "true" else value
    query = {k: v for k, v in query.items() if k in _LIBPQ_KEYWORDS}
    u = u.set(query=query)
    return u.render_as_string(hide_password=False)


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
