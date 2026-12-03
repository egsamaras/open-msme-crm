"""Structured logs: one line per event, JSON in production and test, short text in development.

Log ids and counts only. Never document text, prompt or answer text, payloads, trace events,
query strings, passwords, tokens or settings values. Exception text goes through `safe_text` or
`error_fields`: capped, on one line, with SQLAlchemy's `[SQL: ...]` and `[parameters: ...]`
removed (the engine also hides parameters, `db/session.py`).

`request_context` holds the current request's id and user id; `RequestContextMiddleware`
(`core/middleware.py`) sets it, and every record logged while it is set carries the request id,
background tasks and agent runs started from the request included (contextvars are copied).
"""

import asyncio
import json
import logging
import re
import sys
from collections.abc import Callable, Coroutine
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TextIO

from pydantic import ValidationError

if TYPE_CHECKING:
    from app.core.config import Settings

# {"request_id": ..., "user_id": ...}: one fresh dict per request, filled in place (the user id
# by `api.deps.get_optional_user`), so the middleware sees the user when the response ends.
request_context: ContextVar[dict[str, Any] | None] = ContextVar("request_context", default=None)

LOG_TEXT_CAP = 300
LOG_TRACEBACK_CAP = 8000

# SQLAlchemy appends the statement and its bound values to a DBAPIError's text, after the
# driver's message; the values can be document text or a password hash. Each such block is
# dropped up to SQLAlchemy's help link, or up to the next exception of a chained traceback (the
# "The above exception..." / "During handling..." line), or the end: never the outer exception
# a traceback prints after it. A value's repr can't start a line (its newlines are escaped), so
# it can't fake either end. Postgres's DETAIL line can quote a row's values too
# ("Key (email)=(...) already exists").
_SQL_BLOCK = re.compile(
    r"\[(?:SQL|parameters): .*?"
    r"(?:^\(Background on this error at: [^\n]*\)[ \t]*$"
    r"|(?=^(?:The above exception|During handling of the above exception))"
    r"|\Z)",
    re.DOTALL | re.MULTILINE,
)
_DETAIL = re.compile(r"^\s*DETAIL:.*$", re.MULTILINE)
# A pydantic ValidationError quotes the value it refused (`input_value='...'`): model output,
# a payload built from a document. Only its type stays.
_INPUT_VALUE = re.compile(r"input_value=.*?(?=, input_type=)", re.DOTALL)


def safe_text(text: str, cap: int = LOG_TEXT_CAP, *, one_line: bool = True) -> str:
    """`text` fit for a log or a run trace: SQL statements and parameters and pydantic's
    `input_value` removed, newlines collapsed (unless `one_line` is False, for a traceback), at
    most `cap` characters."""
    out = _INPUT_VALUE.sub("input_value=…", _DETAIL.sub("", _SQL_BLOCK.sub("", text)))
    out = " ".join(out.split()) if one_line else out.strip()
    return out if len(out) <= cap else out[: cap - 1] + "…"


def error_fields(e: BaseException) -> dict[str, str]:
    """`error_type` and a safe `error`. A pydantic ValidationError is described by where and
    how each value failed (`loc` and `type`), never by the values."""
    if isinstance(e, ValidationError):
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or '(root)'}: {err['type']}"
            for err in e.errors(include_url=False, include_input=False, include_context=False)
        )
        text = f"{e.error_count()} validation error(s) for {e.title}: {problems}"
        return {"error_type": type(e).__name__, "error": safe_text(text)}
    return {"error_type": type(e).__name__, "error": safe_text(str(e))}


def log_event(logger: logging.Logger, level: int, event: str, **fields: Any) -> None:
    """One structured event: `event` is the message, `fields` its values (ids and counts)."""
    logger.log(level, event, extra={"fields": fields})


def _fields(record: logging.LogRecord) -> dict[str, Any]:
    fields = getattr(record, "fields", None)
    return dict(fields) if isinstance(fields, dict) else {}


def _request_id() -> str | None:
    ctx = request_context.get()
    return ctx.get("request_id") if ctx else None


def _exception(formatter: logging.Formatter, record: logging.LogRecord) -> str | None:
    if not record.exc_info:
        return None
    return safe_text(formatter.formatException(record.exc_info), LOG_TRACEBACK_CAP, one_line=False)


class JsonFormatter(logging.Formatter):
    """One JSON object per line: ts, level, logger, msg, request_id, the record's fields, exc."""

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": safe_text(record.getMessage(), LOG_TRACEBACK_CAP),
        }
        request_id = _request_id()
        if request_id:
            out["request_id"] = request_id
        for key, value in _fields(record).items():
            out.setdefault(key, value)
        exc = _exception(self, record)
        if exc:
            out["exc"] = exc
        return json.dumps(out, default=str, ensure_ascii=False)


def _quote(value: Any) -> str:
    text = " ".join(str(value).split()) if value is not None else "-"
    if text == "" or any(c in text for c in ' "='):
        return json.dumps(text, ensure_ascii=False)
    return text


class TextFormatter(logging.Formatter):
    """For development: `12:01:02 INFO app.request GET /api/accounts 200 12ms request_id=…`."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created).astimezone().strftime("%H:%M:%S")
        parts = [
            ts,
            record.levelname,
            record.name,
            safe_text(record.getMessage(), LOG_TRACEBACK_CAP),
        ]
        fields = _fields(record)
        shown = getattr(record, "text_fields", None)
        if shown is not None:
            fields = {k: v for k, v in fields.items() if k in shown}
        request_id = _request_id()
        if request_id:
            fields.setdefault("request_id", request_id)
        parts += [f"{key}={_quote(value)}" for key, value in fields.items()]
        line = " ".join(parts)
        exc = _exception(self, record)
        return f"{line}\n{exc}" if exc else line


# Third-party loggers held at WARNING (`configure_logging`).
QUIET_LOGGERS = (
    "httpx",
    "httpcore",
    "httpx2",
    "anthropic",
    "openai",
    "langchain",
    "langchain_core",
    "langchain_anthropic",
    "langchain_openai",
    "langsmith",
    # Logs every Server-Sent Event it sends at DEBUG: on the trace stream those are the run's
    # trace events (tool inputs and outputs, guard findings).
    "sse_starlette",
)


class _StderrHandler(logging.StreamHandler[TextIO]):
    """Marks the one handler `configure_logging` owns."""


_handler: _StderrHandler | None = None


def configure_logging(settings: "Settings") -> None:
    """Send every log record to stderr, one line each, at LOG_LEVEL in LOG_FORMAT (`auto`: text in
    development, JSON otherwise). Idempotent: called again, it updates its own handler and leaves
    any other handler (pytest's) alone. Uvicorn's loggers go through it too, and its access log is
    off: `RequestContextMiddleware` writes one line per request instead. Called by `create_app`
    and by the cron jobs, never at import."""
    global _handler
    fmt = settings.log_format
    if fmt == "auto":
        fmt = "text" if settings.is_dev else "json"
    root = logging.getLogger()
    if _handler is None:
        _handler = _StderrHandler(sys.stderr)
    _handler.setFormatter(TextFormatter() if fmt == "text" else JsonFormatter())
    if _handler not in root.handlers:
        root.addHandler(_handler)
    root.setLevel(settings.log_level)
    for name in ("uvicorn", "uvicorn.error"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True
        # Uvicorn's own config set INFO; a propagated record is filtered by its logger's level
        # only, so without this LOG_LEVEL would neither hide its INFO lines nor show its DEBUG.
        lg.setLevel(logging.NOTSET)
    access = logging.getLogger("uvicorn.access")
    access.handlers = []
    access.propagate = False
    access.setLevel(logging.WARNING)
    # Never below WARNING, whatever LOG_LEVEL says, but as high as it when it is higher (ERROR):
    # a propagated record is filtered by its own logger's level only, never again by the root's.
    # The HTTP clients' INFO lines name every outgoing request (the model provider's URL): noise,
    # not events; the provider SDKs log whole requests at DEBUG (the prompt, with document text),
    # and sse_starlette every event it streams, neither of which may ever be logged.
    quiet_level = max(logging.WARNING, logging.getLevelNamesMapping()[settings.log_level])
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(quiet_level)


def configure_job_logging(settings: "Settings", job_logger: logging.Logger) -> None:
    """`configure_logging` for a cron job, whose own logger stays at INFO or below: its summary
    is the job's output, shown whatever LOG_LEVEL hides of everything else."""
    configure_logging(settings)
    job_logger.setLevel(min(logging.INFO, logging.getLevelName(settings.log_level)))


def run_cron_job(
    main: Callable[[], Coroutine[Any, Any, None]],
    settings: "Settings",
    job_logger: logging.Logger,
    name: str,
) -> None:
    """A cron job's entry point: `configure_job_logging`, then `main()`. An exception `main`
    does not handle itself (the database unreachable, say) is logged as one ERROR line, its
    traceback through `safe_text` like any other, and the job exits with status 1, never with
    Python's raw multi-line traceback. `SystemExit` (the job's own exit status) passes through."""
    configure_job_logging(settings, job_logger)
    try:
        asyncio.run(main())
    except Exception as e:
        job_logger.exception(f"{name} failed.", extra={"fields": error_fields(e)})
        raise SystemExit(1) from None
