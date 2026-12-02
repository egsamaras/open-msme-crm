"""Command line for the eval harness: `uv run python -m app.evals --help`.

    uv run python -m app.evals --provider mock                   # mock provider, every case
    uv run python -m app.evals --provider anthropic --yes        # a real model (costs money)
    uv run python -m app.evals --provider openai_compatible --record cassettes/ --yes
    LLM_RECORD_CASSETTES=cassettes/ uv run python -m app.evals --provider anthropic --yes
    uv run python -m app.evals --provider replay --cassettes cassettes/
    uv run python -m app.evals --validate evals-out/scorecard.json

Exit codes: 0 every case passed; 1 a case failed (the scorecard is still written); 2 nothing ran
(a setting is missing, a real provider without --yes, an unknown task, an invalid scorecard).
Only a summary table is printed: prompts and answers go to the traces folder, never to stdout.
"""

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from app.agents.llm import LLMConfigError, build_provider, checked_provider, get_llm
from app.core.config import Settings, SettingsError, get_settings
from app.evals import harness, scorecard
from app.evals.cases import Case, all_cases
from app.evals.tasks import BUILDERS

PROVIDERS = ("mock", "anthropic", "openai_compatible", "replay")
PAID = ("anthropic", "openai_compatible")
DEFAULT_OUT = Path(__file__).resolve().parents[2] / "evals-out"  # backend/evals-out


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="python -m app.evals",
        description="Run the LLM eval cases through the agents' own generate path and write a "
        "scorecard. Needs no database.",
    )
    p.add_argument(
        "--provider",
        choices=PROVIDERS,
        help="overrides LLM_PROVIDER for this run (default: the configured LLM_PROVIDER)",
    )
    p.add_argument("--cassettes", metavar="DIR", help="replay only: the cassette folder")
    p.add_argument(
        "--record",
        metavar="DIR",
        help="real providers only: write a cassette per call here (default: LLM_RECORD_CASSETTES "
        "from the environment or .env, as the app uses it)",
    )
    p.add_argument("--task", help="run only this task's cases, e.g. kyb_intake.extract")
    p.add_argument(
        "--out", metavar="DIR", type=Path, default=DEFAULT_OUT, help="default: backend/evals-out"
    )
    p.add_argument("--yes", action="store_true", help="confirm a real provider's calls (cost)")
    p.add_argument(
        "--validate", metavar="FILE", type=Path, help="only validate an existing scorecard.json"
    )
    return p.parse_args(argv)


def _rebuilt() -> Settings:
    get_settings.cache_clear()
    get_llm.cache_clear()
    return get_settings()


def _settings(args: argparse.Namespace) -> Settings:
    """The settings for this run: the flags override the environment for this process only, and
    the cached settings and provider are rebuilt so every part of the run sees the same ones.
    Raises SettingsError when a provider is missing a setting.

    Recording: `--record DIR` wins. Without it a real provider records where
    LLM_RECORD_CASSETTES (from the environment or .env) says, as the app does, so following
    the missing-cassette message records what the paid run sent. The mock and replay providers
    never record (the setting is refused with them), so it is cleared for those."""
    if args.provider:
        os.environ["LLM_PROVIDER"] = args.provider
    if args.cassettes:
        os.environ["LLM_CASSETTE_DIR"] = args.cassettes
    os.environ["MOCK_LLM_LATENCY_MS"] = "0"  # a demo's pacing has no place in an eval
    if args.record:
        os.environ["LLM_RECORD_CASSETTES"] = args.record
        return _rebuilt()
    configured = os.environ.get("LLM_RECORD_CASSETTES")  # None: unset here, .env may set it
    os.environ["LLM_RECORD_CASSETTES"] = ""
    settings = _rebuilt()
    if settings.llm_provider not in PAID:
        return settings
    if configured is None:
        del os.environ["LLM_RECORD_CASSETTES"]  # let .env's value through
    else:
        os.environ["LLM_RECORD_CASSETTES"] = configured
    return _rebuilt()


def _recording(s: Settings) -> str:
    """Whether a real provider's run writes cassettes, and where (as the scorecard shows it)."""
    if s.llm_record_cassettes:
        return (
            f"Each answer is also saved as a cassette in "
            f"{harness.folder_label(s.llm_record_cassettes)} (--record or LLM_RECORD_CASSETTES)."
        )
    return "No cassettes are recorded (set --record DIR or LLM_RECORD_CASSETTES to record)."


def select_cases(task: str | None) -> list[Case]:
    """Every case, or one task's. Raises LookupError for a task the harness doesn't know."""
    cases = all_cases()
    if task is None:
        return cases
    if task not in BUILDERS:
        raise LookupError(f"Unknown task {task!r}; the tasks are: {', '.join(sorted(BUILDERS))}")
    return [c for c in cases if c.task == task]


def summary(card: scorecard.Scorecard) -> str:
    """The table printed after a run: results only, never prompts or answers."""
    rows = [("Case", "Result", "Outcome", "Guards", "Expect", "Repairs", "ms", "Tokens")]
    for c in card.cases:
        met = sum(e.met for e in c.expectations)
        rows.append(
            (
                c.id,
                "PASS" if c.passed else "FAIL",
                scorecard.outcome_label(c),
                c.guard_status,
                f"{met}/{len(c.expectations)}",
                str(c.repair_attempts_used),
                str(c.latency_ms),
                scorecard.tokens_label(c),
            )
        )
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines = ["  ".join(v.ljust(w) for v, w in zip(r, widths, strict=True)) for r in rows]
    t = card.totals
    lines.append(
        f"\nPassed {t.passed} of {t.cases} ({t.caught} of them caught by a check). "
        f"{t.calls} model call attempts, {t.input_tokens} input and {t.output_tokens} output "
        "tokens."
    )
    if t.unmetered_calls:
        lines.append(
            f"Tokens unknown for {t.unmetered_calls} call(s) (answered or timed out with no count "
            "reported): "
            "the token totals are a lower bound."
        )
    return "\n".join(lines)


def validate(path: Path) -> int:
    """`--validate`: check a scorecard.json against the Scorecard model, and every total against
    the cases it sums. The exit code comes from the cases themselves (1 when any failed), never
    from `totals.failed` alone, so an edited or miscounted total can't turn a failure into 0."""
    try:
        card = scorecard.load(path)
    except (OSError, ValueError) as e:  # ValidationError is a ValueError
        print(f"{path} is not a valid scorecard: {e}", file=sys.stderr)
        return 2
    t, cases = card.totals, card.cases
    expected = {
        "cases": len(cases),
        "passed": sum(c.passed for c in cases),
        "failed": sum(not c.passed for c in cases),
        "caught": sum(c.caught and c.passed for c in cases),
        "calls": sum(c.attempts for c in cases),
        "input_tokens": sum(c.input_tokens for c in cases),
        "output_tokens": sum(c.output_tokens for c in cases),
        "unmetered_calls": sum(c.unmetered_calls for c in cases),
        "latency_ms": sum(c.latency_ms for c in cases),
    }
    wrong = [name for name, value in expected.items() if getattr(t, name) != value]
    if wrong:
        print(f"{path}: the totals do not match the cases ({', '.join(wrong)})", file=sys.stderr)
        return 2
    print(f"{path} is a valid scorecard: {card.provider}, passed {t.passed} of {t.cases}.")
    return 0 if all(c.passed for c in cases) else 1


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if args.validate:
        return validate(args.validate)
    try:
        cases = select_cases(args.task)
        settings = _settings(args)
    except LookupError as e:
        print(e, file=sys.stderr)
        return 2
    except SettingsError as e:
        print(str(e).removeprefix("Invalid settings: "), file=sys.stderr)
        return 2
    attempts = 1 + settings.llm_repair_attempts
    requests = 1 + settings.llm_max_retries
    if settings.llm_provider in PAID and not args.yes:
        print(
            f"This run would call LLM_PROVIDER={settings.llm_provider} "
            f"(model {settings.llm_model}) for {len(cases)} cases: at least {len(cases)} and at "
            f"most {len(cases) * attempts} model calls ({attempts} per case with "
            f"LLM_REPAIR_ATTEMPTS={settings.llm_repair_attempts}). The client retries a failed "
            f"request (timeout, rate limit, 5xx) up to LLM_MAX_RETRIES={settings.llm_max_retries} "
            f"more times, so at most {len(cases) * attempts * requests} requests can go out, and "
            "a timed-out request can still be billed. A real model costs money and sees the "
            f"synthetic case data. {_recording(settings)} Run again with --yes to go ahead.",
            file=sys.stderr,
        )
        return 2
    try:  # a client constructor's error as a message only, never its input (the API key)
        provider = checked_provider(settings, build_provider)
    except LLMConfigError as e:
        print(e, file=sys.stderr)
        return 2
    if provider.name == "mock":
        print(scorecard.MOCK_NOTICE + "\n")
    if settings.llm_provider in PAID:
        print(_recording(settings) + "\n")
    card, traces = asyncio.run(harness.run_suite(cases, provider, settings))
    json_path, md_path = scorecard.write(card, args.out)
    folder = scorecard.write_traces(traces, args.out)
    print(summary(card))
    print(f"Scorecard: {json_path} and {md_path}")
    print(f"Traces, with the prompts and answers: {folder}")
    return 0 if card.totals.failed == 0 else 1
