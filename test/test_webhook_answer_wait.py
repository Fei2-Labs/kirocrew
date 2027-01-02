"""``wait`` on ``POST /api/hooks/agent``: a caller may hold its request for the answer.

Opt-in behind ``hooks.return_answer`` (off by default). With it off, or with a
value that cannot be honoured, the call keeps the plain accept receipt and the
response names what was dropped. With it on, a run that ends inside the wait
answers with its outcome and the turn's final answer, after the same redaction.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from chat_test_helpers import _make_state
from webhooks_api_helpers import wired_fixture  # noqa: F401
from webhooks_api_helpers import _payload, _req

from kiro_crew import webhooks
from kiro_crew.acp.engine_fallback import ModelFallbackNotice
from kiro_crew.acp.types import (
    EVENT_COMPLETE,
    EVENT_MODEL_FALLBACK,
    EVENT_TEXT_CHUNK,
    EVENT_TOOL_CALL,
    AcpEvent,
)
from kiro_crew.dashboard.handlers import hooks as H
from kiro_crew.dashboard.handlers import usage
from kiro_crew.execution_context import ExecutionContext, MemoryStoreRef
from kiro_crew.metrics.turns import turn_outcome
from kiro_crew.testing.synthetic_credentials import github_classic

pytestmark = pytest.mark.asyncio

KEY = "hook:ci:build-42"


def _post(body: dict, raw: str):
    return _req("POST", "/api/hooks/agent", body=body, headers={"Authorization": f"Bearer {raw}"})


def _bearer_source() -> str:
    raw, _secret, _entry = webhooks.token_store().create("CI", require_signature=False)
    return raw


def _hook_state(tmp_path, monkeypatch, answer: str):
    state = _make_state(tmp_path)
    state.sessions.record_failure = AsyncMock()
    state.sessions.release = MagicMock()
    state.sessions.reset = AsyncMock()
    state.notify = MagicMock()
    state.slack_client = None
    state.memory_startup_task = None
    state._background_tasks = set()

    async def inner(*_a, **_k):
        return answer

    monkeypatch.setattr(H, "_run_hook_inner", inner)
    monkeypatch.setattr(H, "_load_hook_execution", lambda _key: None)
    return state


async def _drain(state) -> None:
    await asyncio.gather(*state._background_tasks)


async def test_a_call_without_wait_keeps_the_accept_receipt(wired, tmp_path, monkeypatch):
    state = _hook_state(tmp_path, monkeypatch, "done")
    req = _post({"message": "build 42 failed", "sessionKey": KEY}, _bearer_source())
    req.app["state"] = state

    resp = await H.api_hooks_agent(req)
    await _drain(state)

    assert resp.status == 200
    assert await _payload(resp) == {"status": "accepted", "sessionKey": KEY}


async def test_wait_is_dropped_with_a_warning_while_the_setting_is_off(
    wired, tmp_path, monkeypatch
):
    state = _hook_state(tmp_path, monkeypatch, "done")
    monkeypatch.setattr(H, "_answer_return_enabled", lambda: False)
    req = _post({"message": "build 42 failed", "sessionKey": KEY, "wait": 30}, _bearer_source())
    req.app["state"] = state

    resp = await H.api_hooks_agent(req)
    await _drain(state)

    assert resp.status == 200
    assert await _payload(resp) == {
        "status": "accepted",
        "sessionKey": KEY,
        "warning": "wait ignored: hooks.return_answer is off",
    }


async def test_wait_returns_the_runs_redacted_answer(wired, tmp_path, monkeypatch):
    secret = github_classic()
    state = _hook_state(tmp_path, monkeypatch, f"Build 42 fixed. Token was {secret}")
    monkeypatch.setattr(H, "_answer_return_enabled", lambda: True)
    body = {"message": "build 42 failed", "sessionKey": KEY, "wait": 30, "deliver": False}
    req = _post(body, _bearer_source())
    req.app["state"] = state

    resp = await H.api_hooks_agent(req)
    payload = await _payload(resp)

    assert resp.status == 200
    assert (payload["status"], payload["outcome"]) == ("completed", "completed")
    assert payload["answer"].startswith("Build 42 fixed. Token was ")
    assert secret not in payload["answer"]


async def test_a_run_that_failed_answers_its_outcome_without_the_error_text(
    wired, tmp_path, monkeypatch
):
    state = _hook_state(tmp_path, monkeypatch, "unused")

    async def inner(*_a, **_k):
        raise RuntimeError("memory store unavailable: owner detail")

    monkeypatch.setattr(H, "_run_hook_inner", inner)
    monkeypatch.setattr(H, "_answer_return_enabled", lambda: True)
    body = {"message": "build 42 failed", "sessionKey": KEY, "wait": 30, "deliver": False}
    req = _post(body, _bearer_source())
    req.app["state"] = state

    resp = await H.api_hooks_agent(req)
    payload = await _payload(resp)

    assert resp.status == 200
    assert payload == {"status": "completed", "sessionKey": KEY, "outcome": "error"}


class _Scripted:
    """A session whose turn streams one line, then ends with *completion*'s fields."""

    def __init__(self, **completion) -> None:
        self._completion = completion

    async def stream(self, _message: str):
        yield AcpEvent(kind=EVENT_TEXT_CHUNK, text="Rolled back the mig")
        yield AcpEvent(kind=EVENT_COMPLETE, **self._completion)


class _ScriptedEvents:
    """A session whose turn streams exactly *events*."""

    def __init__(self, *events: AcpEvent) -> None:
        self._events = events

    async def stream(self, _message: str):
        for event in self._events:
            yield event


async def _run_stream(events, tmp_path, monkeypatch, **body_fields):
    """Post one ``wait`` call whose real turn streams *events*."""
    real_inner = H._run_hook_inner
    state = _hook_state(tmp_path, monkeypatch, "unused")
    monkeypatch.setattr(H, "_run_hook_inner", real_inner)
    execution = ExecutionContext(None, MemoryStoreRef("default"), "template", "kirocrew")
    monkeypatch.setattr(H, "_load_hook_execution", lambda _key: execution)
    monkeypatch.setattr(H, "_answer_return_enabled", lambda: True)
    usage_row = AsyncMock()
    monkeypatch.setattr(usage, "persist_token_record_async", usage_row)
    state.context_builder = None
    client = _ScriptedEvents(*events)
    state.sessions.get_or_create = AsyncMock(return_value=(client, False, False))
    state.sessions.record_success = MagicMock()
    body = {"message": "deploy failed", "sessionKey": KEY, "wait": 30, "deliver": False}
    body.update(body_fields)
    req = _post(body, _bearer_source())
    req.app["state"] = state
    payload = await _payload(await H.api_hooks_agent(req))
    await _drain(state)
    usage_row.assert_awaited_once()
    return state, payload


def _text(text: str) -> AcpEvent:
    return AcpEvent(kind=EVENT_TEXT_CHUNK, text=text)


def _tool(call_id: str = "tc-1") -> AcpEvent:
    return AcpEvent(kind=EVENT_TOOL_CALL, tool_call_id=call_id, title="Read a file")


async def _run_ending_with(stop_reason: str, tmp_path, monkeypatch, **completion):
    """Post one ``wait`` call whose real turn ends with *stop_reason*."""
    real_inner = H._run_hook_inner
    state = _hook_state(tmp_path, monkeypatch, "unused")
    monkeypatch.setattr(H, "_run_hook_inner", real_inner)
    execution = ExecutionContext(None, MemoryStoreRef("default"), "template", "kirocrew")
    monkeypatch.setattr(H, "_load_hook_execution", lambda _key: execution)
    monkeypatch.setattr(H, "_answer_return_enabled", lambda: True)
    usage_row = AsyncMock()
    monkeypatch.setattr(usage, "persist_token_record_async", usage_row)
    state.context_builder = None
    client = _Scripted(stop_reason=stop_reason, **completion)
    state.sessions.get_or_create = AsyncMock(return_value=(client, False, False))
    state.sessions.record_success = MagicMock()
    req = _post({"message": "deploy failed", "sessionKey": KEY, "wait": 30}, _bearer_source())
    req.app["state"] = state
    payload = await _payload(await H.api_hooks_agent(req))
    await _drain(state)
    usage_row.assert_awaited_once()
    run = webhooks.run_store().list_runs()[0]
    # The fault rate reads the usage row's event, so it must agree with the run history.
    clean = turn_outcome(usage_row.await_args.args[2].stop_reason) in ("ok", "cancelled")
    assert clean == (run["outcome"] == "completed")
    return state, payload, run


@pytest.mark.parametrize(
    "stop_reason",
    [
        "max_tokens",
        "max_turn_requests",
        "timeout",
        "stale_recover",
        "error: compaction failed",
        "error: tool stall",
        "refusal",
    ],
)
async def test_a_turn_cut_before_it_finished_is_an_error_without_an_answer(
    stop_reason, wired, tmp_path, monkeypatch
):
    state, payload, run = await _run_ending_with(stop_reason, tmp_path, monkeypatch)

    assert payload == {"status": "completed", "sessionKey": KEY, "outcome": "error"}
    reason = f"Stopped early: the turn did not finish (stop reason: {stop_reason})"
    assert (run["outcome"], run["detail"]) == ("error", reason)
    # The owner reads the reason first, then what the turn had written.
    assert state.notify.call_args.args[2] == f"{reason}\n\nRolled back the mig"
    state.sessions.record_failure.assert_awaited_once_with(KEY)
    state.sessions.record_success.assert_not_called()


async def test_a_turn_whose_tools_were_interrupted_is_an_error_without_an_answer(
    wired, tmp_path, monkeypatch
):
    state, payload, run = await _run_ending_with("", tmp_path, monkeypatch, tool_interrupted=True)

    assert payload == {"status": "completed", "sessionKey": KEY, "outcome": "error"}
    assert run["outcome"] == "error"
    assert "(stop reason: error: tool uses interrupted)" in run["detail"]
    state.sessions.record_failure.assert_awaited_once_with(KEY)
    state.sessions.record_success.assert_not_called()


async def test_a_credential_in_the_stop_reason_is_redacted_before_it_is_clipped(
    wired, tmp_path, monkeypatch, caplog
):
    secret = github_classic()
    # The clip at 60 characters falls inside the token, so its head would survive.
    stop_reason = f"error: the upstream service refused token {secret}"
    state, _, run = await _run_ending_with(stop_reason, tmp_path, monkeypatch)

    assert "error: the upstream service refused token" in run["detail"]
    for text in (run["detail"], state.notify.call_args.args[2], caplog.text):
        assert secret[:12] not in text


@pytest.mark.parametrize("stop_reason", ["end_turn", "", "cancelled"])
async def test_a_turn_that_was_not_cut_keeps_its_answer(stop_reason, wired, tmp_path, monkeypatch):
    state, payload, run = await _run_ending_with(stop_reason, tmp_path, monkeypatch)

    assert (payload["outcome"], payload["answer"]) == ("completed", "Rolled back the mig")
    assert (run["outcome"], run["detail"]) == ("completed", "Delivered to notifications")
    state.sessions.record_success.assert_called_once_with(KEY)
    state.sessions.record_failure.assert_not_awaited()


async def test_only_the_text_after_the_last_tool_call_is_the_answer(wired, tmp_path, monkeypatch):
    state, payload = await _run_stream(
        [
            _text("Let me check the build log first."),
            _tool("tc-1"),
            _text("Now the tests."),
            _tool("tc-2"),
            _text("All "),
            _text("checks "),
            _text("passed."),
            AcpEvent(kind=EVENT_COMPLETE, stop_reason="end_turn"),
        ],
        tmp_path,
        monkeypatch,
    )

    assert payload["answer"] == "All checks passed."
    assert state.notify.call_count == 0


async def test_inline_thinking_is_not_part_of_the_answer(wired, tmp_path, monkeypatch):
    _, payload = await _run_stream(
        [
            _text("<think"),
            _text("ing>Answer in one short line.</thinking>\n\nAll checks passed."),
            AcpEvent(kind=EVENT_COMPLETE, stop_reason="end_turn"),
        ],
        tmp_path,
        monkeypatch,
    )

    assert payload["answer"] == "All checks passed."


async def test_a_turn_with_only_thinking_has_an_empty_answer(wired, tmp_path, monkeypatch):
    _, payload = await _run_stream(
        [
            _text("<thinking>Only a draft, no answer yet.</thinking>"),
            AcpEvent(kind=EVENT_COMPLETE, stop_reason="end_turn"),
        ],
        tmp_path,
        monkeypatch,
        deliver=True,
    )

    assert payload["answer"] == ""
    run = webhooks.run_store().list_runs()[0]
    assert (run["outcome"], run["detail"], run["result_chars"]) == (
        "completed",
        "No result to deliver",
        0,
    )


async def test_an_unclosed_thinking_block_leaves_no_answer(wired, tmp_path, monkeypatch):
    _, payload = await _run_stream(
        [
            _text("<thinking>A reasoning block that never closes. The answer may follow."),
            AcpEvent(kind=EVENT_COMPLETE, stop_reason="end_turn"),
        ],
        tmp_path,
        monkeypatch,
    )

    assert payload["answer"] == ""


async def test_the_last_text_is_the_answer_when_a_turn_ends_on_a_tool_call(
    wired, tmp_path, monkeypatch
):
    _, payload = await _run_stream(
        [
            _text("Let me check the log."),
            _tool(),
            AcpEvent(kind=EVENT_COMPLETE, stop_reason="end_turn"),
        ],
        tmp_path,
        monkeypatch,
    )

    assert payload["answer"] == "Let me check the log."


async def test_whitespace_only_text_after_a_tool_call_has_an_empty_answer(
    wired, tmp_path, monkeypatch
):
    state, payload = await _run_stream(
        [
            _text("Let me check the log."),
            _tool(),
            _text("  \n"),
            AcpEvent(kind=EVENT_COMPLETE, stop_reason="end_turn"),
        ],
        tmp_path,
        monkeypatch,
        deliver=True,
    )

    assert payload["answer"] == ""
    state.notify.assert_not_called()
    run = webhooks.run_store().list_runs()[0]
    assert (run["outcome"], run["detail"], run["result_chars"]) == (
        "completed",
        "No result to deliver",
        0,
    )


async def test_a_notification_carries_only_the_final_answer(wired, tmp_path, monkeypatch):
    state, payload = await _run_stream(
        [
            _text("Let me check the log."),
            _tool(),
            _text("<thinking>Still reasoning, not an answer.</thinking>\n"),
            _text("Final answer."),
            AcpEvent(kind=EVENT_COMPLETE, stop_reason="end_turn"),
        ],
        tmp_path,
        monkeypatch,
        deliver=True,
    )

    assert payload["answer"] == "Final answer."
    state.notify.assert_called_once()
    assert state.notify.call_args.args[2] == "Final answer."
    run = webhooks.run_store().list_runs()[0]
    assert (run["detail"], run["result_chars"], run["delivered"]) == (
        "Delivered to notifications",
        13,
        True,
    )


async def test_a_refusal_hop_after_a_tool_call_keeps_only_the_fallback_answer(
    wired, tmp_path, monkeypatch
):
    _, payload = await _run_stream(
        [
            _text("Let me read the log."),
            _tool(),
            _text("I can't help with that."),
            AcpEvent(
                kind=EVENT_MODEL_FALLBACK,
                model_fallback=ModelFallbackNotice("model-a", "model-b", "refused"),  # type: ignore[arg-type]
            ),
            _text("Here is the answer."),
            AcpEvent(kind=EVENT_COMPLETE, stop_reason="end_turn"),
        ],
        tmp_path,
        monkeypatch,
    )

    assert payload["answer"] == "Here is the answer."


async def test_a_timeout_run_answers_with_its_outcome_alone(wired, tmp_path, monkeypatch):
    state = _hook_state(tmp_path, monkeypatch, "unused")

    async def _slow(*_args, **_kwargs):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(H, "_run_hook_inner", _slow)
    monkeypatch.setattr(H, "_answer_return_enabled", lambda: True)
    req = _post(
        {"message": "deploy failed", "sessionKey": KEY, "wait": 30, "deliver": False},
        _bearer_source(),
    )
    req.app["state"] = state

    payload = await _payload(await H.api_hooks_agent(req))
    await _drain(state)

    assert payload == {"status": "completed", "sessionKey": KEY, "outcome": "timeout"}
    state.notify.assert_not_called()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("soon", (0, "wait ignored: not a whole number of seconds")),
        (True, (0, "wait ignored: not a whole number of seconds")),
        (0, (0, "")),
        (10**9, (300, "wait capped at 300 seconds")),
        (45, (45, "")),
    ],
)
async def test_wait_values_are_bounded_and_never_refused(raw, expected):
    assert H._answer_wait(raw, True) == expected


async def test_a_run_still_going_is_left_running():
    release = asyncio.Event()

    async def run() -> tuple[str, str]:
        await release.wait()
        return "completed", "late"

    task = asyncio.create_task(run())
    assert await H._wait_for_answer(task, 0) is None
    assert not task.done()
    release.set()
    assert await task == ("completed", "late")
