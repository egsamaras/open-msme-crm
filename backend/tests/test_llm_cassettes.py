"""Record and replay cassettes. Every cassette here is written by `RecordingProvider` around a
scripted test fake in a temporary folder and then replayed; none is a real model recording, and
no real model or network is ever used."""

import json
import logging
import os
import shutil
import subprocess
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from pydantic import BaseModel, ValidationError, field_validator

from app.agents import cassettes, llm
from app.agents.graphs import demo_followup
from app.core.config import Settings, get_settings
from app.models.enums import AgentRunStatus
from app.services import governance
from tests.test_llm_repair import COMPANY, Scripted, _bad_schema, _ctx, _draft, _events, _generate

SOURCE = "written by a test fake in tests/test_llm_cassettes.py, not a model"


def _recorder(tmp_path: Path, *steps: BaseModel | BaseException) -> cassettes.RecordingProvider:
    return cassettes.RecordingProvider(Scripted(*steps), tmp_path, source=SOURCE)


class Reply(BaseModel):
    text: str


async def _ask(
    provider: llm.LLMProvider, schema: type[BaseModel] = Reply, **kw: Any
) -> llm.LLMResult:
    return await provider.structured(
        task="demo_followup.draft",
        system="System prompt.",
        prompt="User prompt.",
        schema=schema,
        context={},
        **kw,
    )


def _cassettes(directory: Path) -> list[dict[str, Any]]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(directory.glob("*.json"))]


def _only_cassette(directory: Path) -> dict[str, Any]:
    (cassette,) = _cassettes(directory)
    return cassette


def _only_cassette_bytes(directory: Path) -> bytes:
    (path,) = directory.glob("*.json")
    return path.read_bytes()


def _overwrite_only_cassette(directory: Path, text: str) -> None:
    (path,) = directory.glob("*.json")
    path.write_text(text, encoding="utf-8")


# ---------- round trip ----------


async def test_a_recorded_answer_replays_as_the_original(tmp_path: Path) -> None:
    recorded = await _ask(_recorder(tmp_path, Reply(text="Hello")))
    cassette = _only_cassette(tmp_path)
    assert cassette["source"] == SOURCE
    assert cassette["outcome"] == "ok" and cassette["parsed"] == {"text": "Hello"}
    assert cassette["model"] == "scripted-1" and cassette["recorded_at"]
    key = cassettes.cassette_key("demo_followup.draft", "System prompt.", Reply, "User prompt.")
    assert cassette["key"] == key
    assert set(cassette) >= {"task", "prompt_hash", "schema_hash", "user_prompt_hash"}
    assert (cassette["max_tokens"], cassette["attempt"]) == (None, 1)
    assert "User prompt." not in json.dumps(cassette)  # hashes of the prompts, never the text

    replayed = await _ask(cassettes.ReplayProvider(tmp_path))
    assert replayed.output == recorded.output
    assert replayed.model == "replay:scripted-1"
    assert (replayed.raw_text, replayed.stop_reason) == (recorded.raw_text, recorded.stop_reason)
    assert (replayed.input_tokens, replayed.output_tokens) == (100, 20)
    assert cassette["ms"] == recorded.ms == replayed.ms == 5  # the recording's time, not the read


async def test_a_replayed_bad_answer_reports_the_recorded_time(tmp_path: Path) -> None:
    slow = _bad_schema("title: Field required")
    slow.ms = 41_000
    with pytest.raises(llm.ModelOutputError):
        await _ask(_recorder(tmp_path, slow))
    assert _only_cassette(tmp_path)["ms"] == 41_000
    with pytest.raises(llm.ModelOutputError) as caught:
        await _ask(cassettes.ReplayProvider(tmp_path))
    assert caught.value.ms == 41_000


async def test_a_cassette_written_before_ms_was_stored_still_replays(tmp_path: Path) -> None:
    await _ask(_recorder(tmp_path, Reply(text="Hello")))
    old = _only_cassette(tmp_path)
    del old["ms"]
    _overwrite_only_cassette(tmp_path, json.dumps(old))
    replayed = await _ask(cassettes.ReplayProvider(tmp_path))
    assert replayed.output == Reply(text="Hello")
    assert 0 <= replayed.ms < 1000  # the time it took to read the cassette


async def test_the_recorded_time_reaches_the_replay_trace(tmp_path: Path) -> None:
    recorder = _recorder(tmp_path, _draft(COMPANY))
    await _generate(_ctx(recorder, demo_followup.AGENT))
    replay_ctx = _ctx(cassettes.ReplayProvider(tmp_path), demo_followup.AGENT)
    await _generate(replay_ctx)
    (event,) = _events(replay_ctx)
    assert event["ms"] == 5


async def test_the_recorder_passes_the_answer_through_and_names_the_real_provider(
    tmp_path: Path,
) -> None:
    inner = Scripted(Reply(text="Hi"))
    recorder = cassettes.RecordingProvider(inner, tmp_path)
    assert (recorder.name, recorder.params) == ("scripted", inner.params)
    assert (await _ask(recorder)).output == Reply(text="Hi")
    assert _only_cassette(tmp_path)["source"] == "recorded from LLM_PROVIDER=scripted"


async def test_a_provider_error_is_not_recorded(tmp_path: Path) -> None:
    with pytest.raises(TimeoutError):
        await _ask(_recorder(tmp_path, TimeoutError("no answer")))
    assert _cassettes(tmp_path) == []


async def test_a_changed_prompt_gets_its_own_cassette(tmp_path: Path) -> None:
    recorder = _recorder(tmp_path, Reply(text="one"), Reply(text="two"))
    await _ask(recorder)
    await recorder.structured(
        task="demo_followup.draft",
        system="System prompt.",
        prompt="Other.",
        schema=Reply,
        context={},
    )
    assert [c["task"] for c in _cassettes(tmp_path)] == ["demo_followup.draft"] * 2


# ---------- the repair path replays too ----------


async def test_a_repaired_call_replays_the_bad_answer_then_the_good_one(tmp_path: Path) -> None:
    recorder = _recorder(tmp_path, _bad_schema("title: Field required"), _draft(COMPANY))
    recorded_ctx = _ctx(recorder, demo_followup.AGENT)
    recorded = await _generate(recorded_ctx)
    outcomes = sorted(c["outcome"] for c in _cassettes(tmp_path))
    assert outcomes == ["model_output_error", "ok"]  # the repaired prompt has its own key

    replay_ctx = _ctx(cassettes.ReplayProvider(tmp_path), demo_followup.AGENT)
    assert await _generate(replay_ctx) == recorded
    first, second = _events(replay_ctx)
    assert first["outcome"] == "repaired" and second["outcome"] == "ok"
    assert first["error"] == {"type": "ModelOutputError", "message": "title: Field required"}
    assert first["response"] == '{"due_in_days": 3}'  # the recorded raw text
    assert first["model"] == second["model"] == "replay:scripted-1"
    assert first["provider"] == "replay"
    assert [e["prompt"] for e in _events(replay_ctx)] == [
        e["prompt"] for e in _events(recorded_ctx)
    ]


# ---------- the key: token limit and attempt ----------


async def test_a_call_under_another_token_limit_is_not_replayed(tmp_path: Path) -> None:
    cut = _bad_schema("cut off", stop="max_tokens")
    with pytest.raises(llm.ModelOutputError):
        await _ask(_recorder(tmp_path, cut), max_tokens=8192)
    assert _only_cassette(tmp_path)["max_tokens"] == 8192
    replay = cassettes.ReplayProvider(tmp_path)
    with pytest.raises(llm.ModelOutputError):  # same limit: the cut-off replays
        await _ask(replay, max_tokens=8192)
    # A bigger limit is another question: a real model might not have been cut off.
    with pytest.raises(cassettes.CassetteError, match="token limit"):
        await _ask(replay, max_tokens=16000)


async def test_a_repair_that_fails_the_same_way_twice_replays_both_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Attempts 2 and 3 get the same repair note, so their prompts are identical.
    monkeypatch.setattr(get_settings(), "llm_repair_attempts", 2)
    same = "title: Field required"
    recorder = _recorder(tmp_path, _bad_schema(same), _bad_schema(same), _draft(COMPANY))
    recorded_ctx = _ctx(recorder, demo_followup.AGENT)
    recorded = await _generate(recorded_ctx)
    prompts_sent = [c["prompt"] for c in recorder.inner.calls]  # type: ignore[attr-defined]
    assert prompts_sent[1] == prompts_sent[2]
    assert sorted(c["attempt"] for c in _cassettes(tmp_path)) == [1, 2, 3]  # none overwritten

    replay_ctx = _ctx(cassettes.ReplayProvider(tmp_path), demo_followup.AGENT)
    assert await _generate(replay_ctx) == recorded
    assert [e["outcome"] for e in _events(replay_ctx)] == ["repaired", "repaired", "ok"]
    assert [e["outcome"] for e in _events(recorded_ctx)] == ["repaired", "repaired", "ok"]


# ---------- a cassette that can't be written never costs the answer ----------


@pytest.fixture
def _read_only(tmp_path: Path) -> Any:
    folder = tmp_path / "ro"
    folder.mkdir()
    folder.chmod(0o500)
    if os.access(folder, os.W_OK):  # e.g. running as root
        folder.chmod(0o700)
        pytest.skip("can't make a read-only folder here")
    yield folder
    folder.chmod(0o700)


async def test_an_answer_comes_back_when_its_cassette_cant_be_written(
    _read_only: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger=cassettes.__name__):
        result = await _ask(_recorder(_read_only, Reply(text="Paid for")))
    assert result.output == Reply(text="Paid for")
    assert os.listdir(_read_only) == []
    assert "was not written" in caplog.text


async def test_a_bad_answer_is_still_repaired_when_its_cassette_cant_be_written(
    _read_only: Path,
) -> None:
    recorder = _recorder(_read_only, _bad_schema("title: Field required"), _draft(COMPANY))
    ctx = _ctx(recorder, demo_followup.AGENT)
    assert await _generate(ctx) == _draft(COMPANY)
    first, second = _events(ctx)
    assert first["outcome"] == "repaired"
    assert first["error"] == {"type": "ModelOutputError", "message": "title: Field required"}
    assert second["outcome"] == "ok"


async def test_a_failed_write_leaves_no_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(src: str, dst: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(cassettes.os, "replace", refuse)
    assert (await _ask(_recorder(tmp_path, Reply(text="Hi")))).output == Reply(text="Hi")
    assert os.listdir(tmp_path) == []


class _LoneSurrogate:
    """A provider whose answer holds a lone surrogate, as `json.loads` makes of a provider's
    tool-call JSON with an unpaired `\\ud83d` escape: valid Python text, not valid UTF-8."""

    name = "lone-surrogate"

    def __init__(self, step: BaseModel | BaseException) -> None:
        self.step = step
        self.params: dict[str, Any] = {}

    async def structured(self, **kw: Any) -> llm.LLMResult:
        if isinstance(self.step, BaseException):
            raise self.step
        return llm.LLMResult(
            output=self.step,
            model="scripted-1",
            input_tokens=100,
            output_tokens=20,
            ms=5,
            raw_text='{"text": "hi \ud83d"}',
            stop_reason="end_turn",
        )


LONE = "hi \ud83d"


async def test_an_answer_with_a_lone_surrogate_is_returned_recorded_and_replayed(
    tmp_path: Path,
) -> None:
    recorder = cassettes.RecordingProvider(_LoneSurrogate(Reply(text=LONE)), tmp_path, SOURCE)
    result = await _ask(recorder)
    assert result.output == Reply(text=LONE)
    _only_cassette_bytes(tmp_path).decode("ascii")  # written as escapes: valid UTF-8 too
    replayed = await _ask(cassettes.ReplayProvider(tmp_path))
    assert replayed.output == Reply(text=LONE)
    assert replayed.raw_text == result.raw_text


async def test_a_bad_answer_with_a_lone_surrogate_is_still_a_model_output_error(
    tmp_path: Path,
) -> None:
    bad = _bad_schema(f"text: {LONE}", raw=f'{{"text": "{LONE}"}}')
    recorder = cassettes.RecordingProvider(_LoneSurrogate(bad), tmp_path, SOURCE)
    with pytest.raises(llm.ModelOutputError) as caught:
        await _ask(recorder)
    assert caught.value is bad  # repairable, not a UnicodeEncodeError
    with pytest.raises(llm.ModelOutputError) as replayed:
        await _ask(cassettes.ReplayProvider(tmp_path))
    assert (replayed.value.raw_text, replayed.value.detail) == (bad.raw_text, bad.detail)


async def test_any_failure_writing_a_cassette_never_fails_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(path: Path, cassette: dict[str, Any]) -> None:
        raise UnicodeEncodeError("utf-8", "\ud83d", 0, 1, "surrogates not allowed")

    monkeypatch.setattr(cassettes, "_write", broken)
    with caplog.at_level(logging.WARNING, logger=cassettes.__name__):
        assert (await _ask(_recorder(tmp_path, Reply(text="Hi")))).output == Reply(text="Hi")
        bad = _bad_schema("title: Field required")
        with pytest.raises(llm.ModelOutputError) as caught:
            await _ask(_recorder(tmp_path, bad))
    assert caught.value is bad
    assert os.listdir(tmp_path) == []
    assert caplog.text.count("UnicodeEncodeError") == 2


# ---------- a replayed call costs nothing ----------


async def test_governance_counts_no_calls_tokens_or_cost_for_a_replayed_run(
    tmp_path: Path,
) -> None:
    recorder = _recorder(tmp_path, _bad_schema("title: Field required"), _draft(COMPANY))
    recorded_ctx = _ctx(recorder, demo_followup.AGENT)
    await _generate(recorded_ctx)
    replay_ctx = _ctx(cassettes.ReplayProvider(tmp_path), demo_followup.AGENT)
    await _generate(replay_ctx)
    assert {e["provider"] for e in _events(replay_ctx)} == {"replay"}
    assert _events(replay_ctx)[1]["input_tokens"] == 100  # the recording's count, for reference

    def usage(ctx: Any) -> Any:
        row = governance.RunRow(
            uuid.uuid4(), demo_followup.AGENT, AgentRunStatus.COMPLETED, ctx.tracer.events
        )
        return governance.run_stats([row], [], {}, set(), Decimal("1.00")).llm

    live = usage(recorded_ctx)
    assert (live.calls, live.total_tokens) == (2, 180) and live.illustrative_cost
    replayed = usage(replay_ctx)
    assert (replayed.calls, replayed.total_tokens, replayed.total_ms) == (0, 0, 0)
    assert replayed.illustrative_cost == Decimal("0.0000")
    assert replayed.avg_tokens_per_call is None and replayed.avg_ms_per_call is None


# ---------- clear errors ----------


async def test_a_missing_cassette_names_the_task_and_key_and_how_to_record(tmp_path: Path) -> None:
    key = cassettes.cassette_key("demo_followup.draft", "System prompt.", Reply, "User prompt.")
    with pytest.raises(cassettes.CassetteError) as caught:
        await _ask(cassettes.ReplayProvider(tmp_path))
    message = str(caught.value)
    assert "'demo_followup.draft'" in message and key in message
    assert f"LLM_RECORD_CASSETTES={tmp_path}" in message


def _stricter_reply() -> type[BaseModel]:
    """`Reply` again, same name and JSON schema (so the same key), but with stricter validation,
    which a schema hash can't see."""

    class Reply(BaseModel):
        text: str

        @field_validator("text")
        @classmethod
        def _long_enough(cls, v: str) -> str:
            if len(v) < 10:
                raise ValueError("text is too short")
            return v

    return Reply


Strict = _stricter_reply()


async def test_a_replayed_answer_that_fails_todays_schema_is_a_clear_error(tmp_path: Path) -> None:
    await _ask(_recorder(tmp_path, Reply(text="Hello")))
    with pytest.raises(cassettes.CassetteError, match="no longer matches Reply") as caught:
        await _ask(cassettes.ReplayProvider(tmp_path), Strict)
    assert "text is too short" in str(caught.value)
    assert "record it again" in str(caught.value)


async def test_an_edited_cassette_that_breaks_the_schema_is_a_clear_error(tmp_path: Path) -> None:
    await _ask(_recorder(tmp_path, Reply(text="Hello")))
    cassette = _only_cassette(tmp_path)
    _overwrite_only_cassette(tmp_path, json.dumps({**cassette, "parsed": {"words": "Hello"}}))
    with pytest.raises(cassettes.CassetteError, match="no longer matches Reply"):
        await _ask(cassettes.ReplayProvider(tmp_path))


async def test_a_cassette_for_another_call_or_format_is_refused(tmp_path: Path) -> None:
    await _ask(_recorder(tmp_path, Reply(text="Hello")))
    cassette = _only_cassette(tmp_path)
    _overwrite_only_cassette(tmp_path, json.dumps({**cassette, "key": "0" * 64}))
    with pytest.raises(cassettes.CassetteError, match="recorded for another call"):
        await _ask(cassettes.ReplayProvider(tmp_path))
    _overwrite_only_cassette(tmp_path, json.dumps({**cassette, "format": 99}))
    with pytest.raises(cassettes.CassetteError, match=f"not a format {cassettes.FORMAT} cassette"):
        await _ask(cassettes.ReplayProvider(tmp_path))
    _overwrite_only_cassette(tmp_path, "not json")
    with pytest.raises(cassettes.CassetteError, match="can't be read"):
        await _ask(cassettes.ReplayProvider(tmp_path))


def test_a_task_name_is_never_a_path(tmp_path: Path) -> None:
    for task in ("../x", "a/b", ".hidden", ""):
        with pytest.raises(ValueError, match="cassette file name"):
            cassettes.cassette_path(tmp_path, task, "k")


# ---------- settings and build_provider ----------


@pytest.fixture
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("LLM_CASSETTE_DIR", "LLM_RECORD_CASSETTES", "ANTHROPIC_API_KEY", "LLM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


def _settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


@pytest.mark.usefixtures("_clean_env")
def test_replay_needs_a_cassette_folder() -> None:
    with pytest.raises(ValidationError, match="LLM_PROVIDER=replay needs LLM_CASSETTE_DIR"):
        _settings(llm_provider="replay")
    with pytest.raises(ValidationError, match="LLM_CASSETTE_DIR"):
        _settings(llm_provider="replay", llm_cassette_dir="")
    s = _settings(llm_provider="replay", llm_cassette_dir="cassettes", llm_model="")
    assert s.llm_cassette_dir == "cassettes"  # replay needs no model name


@pytest.mark.usefixtures("_clean_env")
@pytest.mark.parametrize("provider", ["mock", "replay"])
def test_recording_needs_a_real_provider(provider: str) -> None:
    with pytest.raises(ValidationError, match="LLM_RECORD_CASSETTES records a real model"):
        _settings(llm_provider=provider, llm_cassette_dir="c", llm_record_cassettes="out")


@pytest.mark.usefixtures("_clean_env")
@pytest.mark.parametrize("provider", ["anthropic", "openai_compatible"])
def test_recording_is_refused_in_production(provider: str) -> None:
    # A cassette keeps the model's answer, which restates customer facts: synthetic data only.
    values: dict[str, Any] = {
        "llm_provider": provider,
        "anthropic_api_key": "test-key",
        "llm_base_url": "http://127.0.0.1:1/v1",
        "llm_model": "m",
        "llm_record_cassettes": "out",
        "jwt_secret": "x" * 40,
    }
    with pytest.raises(ValidationError, match="leave it empty when ENVIRONMENT=production"):
        _settings(environment="production", **values)
    assert _settings(environment="test", **values).llm_record_cassettes == "out"
    assert _settings(environment="production", **{**values, "llm_record_cassettes": ""})
    s = get_settings().model_copy(update={**values, "environment": "production"})
    with pytest.raises(llm.LLMConfigError, match="ENVIRONMENT=production"):
        llm.build_provider(s)  # a copied Settings is checked again


def test_build_provider_refuses_a_cassette_folder_that_does_not_exist(tmp_path: Path) -> None:
    s = get_settings().model_copy(
        update={"llm_provider": "replay", "llm_cassette_dir": str(tmp_path / "missing")}
    )
    with pytest.raises(llm.LLMConfigError, match="is not a folder"):
        llm.build_provider(s)
    s = s.model_copy(update={"llm_cassette_dir": str(tmp_path)})
    assert isinstance(llm.build_provider(s), cassettes.ReplayProvider)
    # model_copy skips the validators, so build_provider checks the settings again.
    with pytest.raises(llm.LLMConfigError, match="needs LLM_CASSETTE_DIR"):
        llm.build_provider(s.model_copy(update={"llm_cassette_dir": None}))


@pytest.mark.usefixtures("_clean_env")
def test_record_mode_wraps_the_real_provider(tmp_path: Path) -> None:
    out = tmp_path / "new" / "cassettes"
    s = _settings(
        llm_provider="anthropic",
        anthropic_api_key="test-key",
        llm_model="m",
        llm_record_cassettes=str(out),
    )
    provider = llm.build_provider(s)  # builds the client only: no network call
    assert isinstance(provider, cassettes.RecordingProvider)
    assert isinstance(provider.inner, llm.ChatModelProvider)
    assert provider.name == "anthropic" and out.is_dir()
    assert provider.source == "recorded from LLM_PROVIDER=anthropic"


async def test_info_reports_no_model_in_replay_mode(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "llm_provider", "replay")
    info = (await client.get("/api/info")).json()
    assert (info["llm_provider"], info["llm_model"]) == ("replay", None)


@pytest.mark.parametrize(
    "path",
    [
        "cassettes/claude/0a1b.json",  # docs/real-models.md records to ../cassettes/<name>
        "backend/cassettes/0a1b.json",  # the CLI's own example, run from backend/
        "backend/evals-out/cassettes/0a1b.json",
    ],
)
def test_recorded_cassettes_are_never_committed_by_accident(path: str) -> None:
    """A real recording holds a model's raw answers: git must ignore the folders we document."""
    git = shutil.which("git")
    root = Path(__file__).resolve().parents[2]
    if git is None or not (root / ".git").exists():
        pytest.skip("needs a git checkout")
    ignored = subprocess.run(
        [git, "check-ignore", "--no-index", "-q", path], cwd=root, check=False
    ).returncode
    assert ignored == 0, f"{path} is not gitignored"
    module = "backend/app/agents/cassettes.py"
    assert subprocess.run([git, "check-ignore", "--no-index", "-q", module], cwd=root).returncode
