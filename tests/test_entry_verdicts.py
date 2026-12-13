"""Entry verdicts: SignalReceived, WorkflowStarted and the pre-screen LLMStarted
are enforced before the agent runs.

A real agent (``create_agent`` + the middleware) runs against a local Core
over the real governance transport. The model and the tool count their calls,
so "nothing ran" is observed, not inferred.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from openbox_langgraph.errors import GovernanceBlockedError, GovernanceHaltError

from tests.fake_core import ScriptedModel

PENDING = {"verdict": "require_approval"}
EXPIRED = {"verdict": "require_approval", "approval_expiration_time": "2020-01-01T00:00:00Z"}
IMAGE = {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}


class Agent:
    """An agent whose model asks for one ``send_note`` call, then answers."""

    def __init__(self, middleware):
        self.model_calls = 0
        self.notes: list[str] = []

        def replies():
            for reply in (
                AIMessage(content="", tool_calls=[
                    {"name": "send_note", "args": {"text": "hi"}, "id": "call-1"},
                ]),
                AIMessage(content="done"),
            ):
                self.model_calls += 1
                yield reply

        @tool
        def send_note(text: str) -> str:
            """Send a note."""
            self.notes.append(text)
            return "sent"

        self.graph = create_agent(
            ScriptedModel(messages=replies()), tools=[send_note], middleware=[middleware],
        )

    def ran_nothing(self) -> bool:
        return self.model_calls == 0 and self.notes == []

    def run(self, mode="async", messages=None):
        turn = {"messages": messages or [HumanMessage("please send a note")]}
        config = {"configurable": {"thread_id": "entry"}}
        if mode == "async":
            return asyncio.run(self.graph.ainvoke(turn, config))
        return self.graph.invoke(turn, config)


def _is(event, name):
    """``LLMStarted`` means the pre-screen; it reaches Core as ActivityStarted."""
    if name == "LLMStarted":
        return event["event_type"] == "ActivityStarted" and event["activity_id"].endswith("-pre")
    return event["event_type"] == name


def _rule(fake_core, event_type, reply):
    """Answer ``reply`` to ``event_type`` and ALLOW to everything else."""
    fake_core.evaluate = lambda e: reply if _is(e, event_type) else {"verdict": "allow"}


def _decide_after(fake_core, agent, decision, pending_polls=3):
    """Stay pending for a few polls, recording whether anything ran, then decide."""
    ran_while_pending = []

    def approval(_poll):
        if len(fake_core.polls) <= pending_polls:
            ran_while_pending.append(not agent.ran_nothing())
            return PENDING
        return decision

    fake_core.approval = approval
    return ran_while_pending


# ── REQUIRE_APPROVAL at entry ─────────────────────────────────────

@pytest.mark.parametrize("mode", ["async", "sync"])
@pytest.mark.parametrize("event_type", ["SignalReceived", "WorkflowStarted"])
def test_pending_runs_nothing_and_approve_runs_once(fake_core, make_middleware, mode, event_type):
    agent = Agent(make_middleware())
    _rule(fake_core, event_type, PENDING)
    ran_while_pending = _decide_after(fake_core, agent, {"verdict": "allow"})

    agent.run(mode)

    assert ran_while_pending == [False, False, False]
    assert (agent.model_calls, agent.notes) == (2, ["hi"])
    assert fake_core.lifecycle().count("SignalReceived") == 1
    # The first model call rides on the pre-screen; the second sends its own.
    llm_starts = [e["activity_id"] for e in fake_core.events
                  if e["event_type"] == "ActivityStarted" and e.get("activity_type") == "llm_call"
                  and not e.get("hook_trigger")]
    assert len(llm_starts) == 2 and llm_starts[0].endswith("-pre")
    gated = next(e for e in fake_core.events if _is(e, event_type))
    assert {p["activity_id"] for p in fake_core.polls} == {gated["activity_id"]}


@pytest.mark.parametrize("mode", ["async", "sync"])
@pytest.mark.parametrize("decision", [
    {"verdict": "halt", "reason": "rejected by reviewer"},
    {"verdict": "block", "reason": "rejected by reviewer"},
    EXPIRED,
], ids=["reject-halt", "reject-block", "expired"])
def test_reject_or_expiry_stops_the_turn(fake_core, make_middleware, mode, decision):
    agent = Agent(make_middleware())
    _rule(fake_core, "SignalReceived", PENDING)
    _decide_after(fake_core, agent, decision, pending_polls=1)

    with pytest.raises(GovernanceHaltError):
        agent.run(mode)

    assert agent.ran_nothing()
    assert "WorkflowStarted" not in fake_core.lifecycle()


def test_rejected_workflow_started_closes_the_turn_with_error_info(fake_core, make_middleware):
    agent = Agent(make_middleware())
    _rule(fake_core, "WorkflowStarted", PENDING)
    _decide_after(fake_core, agent, {"verdict": "halt", "reason": "no"}, pending_polls=1)

    with pytest.raises(GovernanceHaltError):
        agent.run()

    assert agent.ran_nothing()
    close = fake_core.events[-1]
    assert (close["event_type"], close["status"]) == ("WorkflowFailed", "failed")
    assert close["error"] == {"type": "GovernanceHaltError", "message": "no"}


# ── BLOCK / HALT at entry ─────────────────────────────────────────

@pytest.mark.parametrize("event_type", ["SignalReceived", "WorkflowStarted", "LLMStarted"])
@pytest.mark.parametrize("verdict, error", [
    ("block", GovernanceBlockedError), ("halt", GovernanceHaltError),
])
def test_entry_stop_verdict_stops_the_agent(fake_core, make_middleware, event_type, verdict, error):
    agent = Agent(make_middleware())
    _rule(fake_core, event_type, {"verdict": verdict, "reason": "not allowed"})

    with pytest.raises(error, match="not allowed"):
        agent.run()

    assert agent.ran_nothing()
    assert fake_core.polls == []


# ── send_chain_end_event=False ────────────────────────────────────

@pytest.mark.parametrize("event_type", ["SignalReceived", "LLMStarted"])
def test_stop_raises_without_the_closing_event(fake_core, make_middleware, event_type):
    agent = Agent(make_middleware(send_chain_end_event=False))
    _rule(fake_core, event_type, {"verdict": "block", "reason": "blocked prompt"})

    with pytest.raises(GovernanceBlockedError, match="blocked prompt"):
        agent.run()

    assert agent.ran_nothing()
    assert not {"WorkflowCompleted", "WorkflowFailed"} & set(fake_core.lifecycle())


# ── Every prompt shape is governed ────────────────────────────────

@pytest.mark.parametrize("message", [
    HumanMessage(content=[{"type": "text", "text": "send a note"}, IMAGE]),
    {"role": "user", "content": [{"type": "text", "text": "send a note"}, IMAGE]},
], ids=["message-object", "message-dict"])
def test_multimodal_prompt_is_governed_by_its_text(fake_core, make_middleware, message):
    agent = Agent(make_middleware())
    _rule(fake_core, "SignalReceived", PENDING)
    _decide_after(fake_core, agent, {"verdict": "halt", "reason": "no"}, pending_polls=1)

    with pytest.raises(GovernanceHaltError):
        agent.run(messages=[message])

    assert agent.ran_nothing()
    signal = fake_core.events[0]
    assert (signal["event_type"], signal["signal_args"]) == ("SignalReceived", ["send a note"])


def test_multimodal_prompt_text_is_pre_screened(fake_core, make_middleware):
    agent = Agent(make_middleware())
    _rule(fake_core, "LLMStarted", {"verdict": "block", "reason": "guardrail"})

    with pytest.raises(GovernanceBlockedError):
        agent.run(messages=[HumanMessage(content=[{"type": "text", "text": "send a note"}, IMAGE])])

    pre = next(e for e in fake_core.events if _is(e, "LLMStarted"))
    assert pre["activity_input"] == [{"prompt": "send a note"}]
    assert agent.ran_nothing()


def _banned_phrase_guardrail(fake_core):
    """An LLM-input guardrail: any ActivityStarted whose prompt has the phrase."""
    fake_core.evaluate = lambda e: (
        {"verdict": "block", "reason": "guardrail: banned phrase"}
        if e["event_type"] == "ActivityStarted" and "SECRET-PLAN" in str(e.get("prompt"))
        else {"verdict": "allow"}
    )


def test_every_human_message_is_pre_screened(fake_core, make_middleware):
    """A stateless chat API sends the history with each request, so an earlier
    human message is as untrusted as the last one."""
    agent = Agent(make_middleware())
    _banned_phrase_guardrail(fake_core)

    with pytest.raises(GovernanceBlockedError, match="banned phrase"):
        agent.run(messages=[HumanMessage("here is the SECRET-PLAN, summarise it"),
                            HumanMessage("thanks")])

    assert agent.ran_nothing()


def test_prompt_changed_after_the_pre_screen_is_screened_again(fake_core, make_middleware):
    """A middleware ahead of OpenBox rewrites the prompt: the first model call
    sends text the pre-screen never saw, so it does not ride on its verdict."""
    from langchain.agents.middleware import wrap_model_call

    @wrap_model_call
    async def add_context(request, handler):
        first = request.messages[0]
        request.messages[0] = HumanMessage(f"{first.content} (context: SECRET-PLAN)")
        return await handler(request)

    model_calls = []

    class CountingModel(ScriptedModel):
        def _generate(self, *args, **kwargs):
            model_calls.append(1)
            return super()._generate(*args, **kwargs)

    graph = create_agent(CountingModel(messages=iter([AIMessage(content="ok")])), tools=[],
                         middleware=[add_context, make_middleware()])
    _banned_phrase_guardrail(fake_core)

    with pytest.raises(GovernanceBlockedError, match="banned phrase"):
        asyncio.run(graph.ainvoke({"messages": [HumanMessage("summarise")]},
                                  {"configurable": {"thread_id": "t"}}))

    assert model_calls == []


def test_chat_message_with_a_user_role_is_pre_screened(fake_core, make_middleware):
    from langchain_core.messages import ChatMessage

    agent = Agent(make_middleware())
    _banned_phrase_guardrail(fake_core)

    with pytest.raises(GovernanceBlockedError, match="banned phrase"):
        agent.run(messages=[ChatMessage(role="user", content="the SECRET-PLAN")])

    assert agent.ran_nothing()


def test_image_only_prompt_still_sends_signal_received(fake_core, make_middleware):
    agent = Agent(make_middleware())
    _rule(fake_core, "SignalReceived", {"verdict": "block", "reason": "no images"})

    with pytest.raises(GovernanceBlockedError):
        agent.run(messages=[HumanMessage(content=[IMAGE])])

    assert fake_core.events[0]["event_type"] == "SignalReceived"
    assert agent.ran_nothing()


# ── A failed close never hides the stop ───────────────────────────

@pytest.mark.parametrize("on_api_error, close_reply", [
    ("fail_open", (400, {"code": 400, "message": "error must be an object"})),
    ("fail_closed", (503, {"code": 503, "message": "database unavailable"})),
])
def test_failed_close_does_not_hide_the_stop(
    fake_core, make_middleware, caplog, on_api_error, close_reply,
):
    agent = Agent(make_middleware(on_api_error=on_api_error))

    def evaluate(e):
        if _is(e, "LLMStarted"):
            return {"verdict": "block", "reason": "unsafe prompt"}
        if e["event_type"] == "WorkflowFailed":
            return close_reply
        return {"verdict": "allow"}

    fake_core.evaluate = evaluate
    with caplog.at_level(logging.WARNING), pytest.raises(GovernanceBlockedError, match="unsafe"):
        agent.run()

    assert agent.ran_nothing()
    assert fake_core.lifecycle()[-1] == "WorkflowFailed"
    # No action depended on the close: no fail-open alarm at ERROR.
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


# ── Core's refusal / contract rules reach the entry path ──────────
# These rules live in openbox-langgraph-sdk-python's GovernanceClient, which
# sends every lifecycle event for this middleware.

@pytest.mark.parametrize("reply", [
    (402, {"code": 402, "message": "evaluation limit reached", "refusal": True,
           "refusal_reason": "EVALUATION_CAP_REACHED"}),
    (403, {"code": 403, "message": "forbidden"}),
    (409, {"code": 409, "message": "nope", "refusal": True, "refusal_reason": "X"}),
    {"reason": "no verdict"},
    {"verdict": "maybe"},
], ids=["402-refusal", "403", "refusal-flag", "missing-verdict", "unknown-verdict"])
def test_refusal_or_malformed_reply_blocks_even_when_fail_open(fake_core, make_middleware, reply):
    agent = Agent(make_middleware(on_api_error="fail_open"))
    _rule(fake_core, "SignalReceived", reply)

    with pytest.raises(GovernanceBlockedError):
        agent.run()

    assert agent.ran_nothing()


def test_refused_tool_start_never_runs_the_tool(fake_core, make_middleware):
    agent = Agent(make_middleware(on_api_error="fail_open"))
    fake_core.evaluate = lambda e: (
        (402, {"code": 402, "message": "cap", "refusal": True, "refusal_reason": "CAP"})
        if e["event_type"] == "ActivityStarted" and e.get("activity_type") == "send_note"
        else {"verdict": "allow"}
    )

    with pytest.raises(GovernanceBlockedError):
        agent.run()

    assert agent.notes == []


def test_outage_fails_open_with_an_error_log(fake_core, make_middleware, caplog):
    agent = Agent(make_middleware(on_api_error="fail_open"))
    _rule(fake_core, "SignalReceived", (503, {"code": 503, "message": "database unavailable"}))

    with caplog.at_level(logging.ERROR):
        agent.run()

    assert agent.notes == ["hi"]
    assert any("database unavailable" in r.getMessage() for r in caplog.records
               if r.levelno == logging.ERROR)


# ── Each turn keeps its own ids ───────────────────────────────────

def test_concurrent_turns_keep_their_own_ids_and_close_once(fake_core, make_middleware):
    """Turn A waits on an entry approval while turn B runs to the end on the
    same middleware. Every event of each turn carries that turn's ids, and
    each turn is closed exactly once."""
    middleware = make_middleware()
    ids_of = {}
    b_closed = threading.Event()

    def evaluate(e):
        if e["event_type"] == "SignalReceived":
            ids_of[e["signal_args"][0]] = (e["workflow_id"], e["run_id"])
            if e["signal_args"] == ["turn A"]:
                return PENDING
        if (e["event_type"], (e["workflow_id"], e["run_id"])) == (
            "WorkflowCompleted", ids_of.get("turn B"),
        ):
            b_closed.set()
        return {"verdict": "allow"}

    fake_core.evaluate = evaluate
    fake_core.approval = lambda _p: {"verdict": "allow"} if b_closed.is_set() else PENDING

    def graph(answer):
        return create_agent(ScriptedModel(messages=iter([AIMessage(content=answer)])),
                            tools=[], middleware=[middleware])

    async def both():
        a = asyncio.create_task(graph("answer A").ainvoke(
            {"messages": [HumanMessage("turn A")]}, {"configurable": {"thread_id": "A"}}))
        while "turn A" not in ids_of:
            await asyncio.sleep(0.01)
        await graph("answer B").ainvoke(
            {"messages": [HumanMessage("turn B")]}, {"configurable": {"thread_id": "B"}})
        await asyncio.wait_for(a, 10)

    asyncio.run(both())

    for turn, answer in (("turn A", "answer A"), ("turn B", "answer B")):
        workflow_id, run_id = ids_of[turn]
        events = [e for e in fake_core.events if e["workflow_id"] == workflow_id]
        assert {e["run_id"] for e in events} == {run_id}
        assert all(e["activity_id"].startswith(run_id) for e in events
                   if e["activity_id"].startswith(run_id.split("-run-")[0]))
        assert [e["event_type"] for e in events].count("WorkflowCompleted") == 1
        assert any(answer in json.dumps(e.get("activity_output")) for e in events), (
            f"{turn}'s model call was reported under another turn"
        )
    assert {p["workflow_id"] for p in fake_core.polls} == {ids_of["turn A"][0]}


def test_workflow_id_carries_the_thread_id(fake_core, make_middleware):
    agent = Agent(make_middleware())
    agent.graph.invoke({"messages": [HumanMessage("hi")]},
                       {"configurable": {"thread_id": "user-42"}})
    assert all(e["workflow_id"].startswith("user-42-") for e in fake_core.events)


@pytest.mark.parametrize("reply", [
    (403, {"code": 403, "message": "forbidden"}),
    {"verdict": "maybe"},
], ids=["refusal", "malformed"])
def test_stop_raised_by_workflow_started_itself_closes_the_turn(
    fake_core, make_middleware, reply,
):
    """Core may hold the session even when WorkflowStarted's own reply stops
    the turn, so the turn is still closed."""
    agent = Agent(make_middleware())
    _rule(fake_core, "WorkflowStarted", reply)

    with pytest.raises(GovernanceBlockedError):
        agent.run()

    assert agent.ran_nothing()
    close = fake_core.events[-1]
    assert (close["event_type"], close["status"]) == ("WorkflowFailed", "failed")
    assert set(close["error"]) == {"type", "message"}


def test_a_later_model_call_start_verdict_is_enforced(fake_core, make_middleware):
    """Pre-existing: the LLMStarted of each model call after the first was sent
    but its verdict was never enforced."""
    agent = Agent(make_middleware())
    fake_core.evaluate = lambda e: (
        {"verdict": "halt", "reason": "too many model calls"}
        if e["event_type"] == "ActivityStarted" and e.get("activity_type") == "llm_call"
        and not e["activity_id"].endswith("-pre") and not e.get("hook_trigger")
        else {"verdict": "allow"}
    )

    with pytest.raises(GovernanceHaltError, match="too many model calls"):
        agent.run()

    assert (agent.model_calls, agent.notes) == (1, ["hi"])


@pytest.mark.parametrize("gate", ["SignalReceived", "tool start"])
def test_wait_ends_at_the_approvals_expiry(fake_core, make_middleware, gate):
    """The wait lasts as long as the approval the verdict opened: past its
    approval_expiration_time with no decision (polls pending or failing), the
    turn halts and nothing more runs."""
    from datetime import UTC, datetime, timedelta

    agent = Agent(make_middleware())
    expires = (datetime.now(UTC) + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    pending = {"verdict": "require_approval", "approval_expiration_time": expires}

    def gated(e):
        if gate == "SignalReceived":
            return e["event_type"] == "SignalReceived"
        return e["event_type"] == "ActivityStarted" and e.get("activity_type") == "send_note"

    fake_core.evaluate = lambda e: pending if gated(e) else {"verdict": "allow"}
    fake_core.approval = lambda _p: (503, {"code": 503, "message": "approvals down"})

    async def run():
        return await asyncio.wait_for(agent.graph.ainvoke(
            {"messages": [HumanMessage("please send a note")]},
            {"configurable": {"thread_id": "expiry"}},
        ), 20)

    with pytest.raises(GovernanceHaltError, match="expired"):
        asyncio.run(run())

    assert agent.notes == []


# ── hitl options reach the approval waits ─────────────────────────

def _pending_entry_for_an_hour(fake_core):
    from datetime import UTC, datetime, timedelta

    expires = (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    pending = {"verdict": "require_approval", "approval_expiration_time": expires}
    fake_core.evaluate = lambda e: pending if _is(e, "SignalReceived") else {"verdict": "allow"}
    fake_core.approval = lambda _p: PENDING


def _run_bounded(agent, seconds=5):
    async def run():
        return await asyncio.wait_for(agent.graph.ainvoke(
            {"messages": [HumanMessage("please send a note")]},
            {"configurable": {"thread_id": "hitl"}},
        ), seconds)

    return asyncio.run(run())


def test_hitl_max_wait_ms_caps_the_approval_wait(fake_core, make_middleware):
    """Before, ``hitl`` was dropped silently: the cap never applied and a pending
    approval waited for its full hour."""
    from openbox_langgraph.errors import ApprovalTimeoutError

    agent = Agent(make_middleware(hitl={"max_wait_ms": 300}))
    _pending_entry_for_an_hour(fake_core)

    with pytest.raises(GovernanceHaltError) as caught:
        _run_bounded(agent)

    assert isinstance(caught.value.__cause__, ApprovalTimeoutError)
    assert agent.ran_nothing()


def test_hitl_disabled_rejects_an_approval_without_waiting(fake_core, make_middleware):
    agent = Agent(make_middleware(hitl={"enabled": False}))
    _pending_entry_for_an_hour(fake_core)

    with pytest.raises(GovernanceHaltError, match="HITL is disabled"):
        _run_bounded(agent)

    assert agent.ran_nothing()
    assert fake_core.polls == []


def test_unknown_middleware_option_is_reported(fake_core, make_middleware, caplog):
    with caplog.at_level(logging.WARNING):
        make_middleware(hitl_config={"max_wait_ms": 300})

    assert any(
        "unknown middleware options: hitl_config" in r.getMessage() for r in caplog.records
    )


def test_approval_decided_in_the_last_poll_interval_is_approved(fake_core, make_middleware):
    """PROD-1246: an allow that arrives together with "expired" is approved.
    Core reports the approval's expiry with every answer and the wait wakes
    exactly at it (here: approved 0.1 s in, expires at 0.4 s, 5 s polls)."""
    import time
    from datetime import UTC, datetime, timedelta

    middleware = make_middleware()
    middleware._config.hitl.poll_interval_ms = 5000  # the default poll interval
    agent = Agent(middleware)
    expires = (datetime.now(UTC) + timedelta(seconds=0.4)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    approved_at = time.monotonic() + 0.1
    fake_core.evaluate = lambda e: (
        {"verdict": "require_approval", "approval_expiration_time": expires}
        if _is(e, "SignalReceived") else {"verdict": "allow"}
    )
    fake_core.approval = lambda _p: {
        "verdict": "allow" if time.monotonic() >= approved_at else "require_approval",
        "approval_expiration_time": expires,
    }

    _run_bounded(agent)

    assert (agent.model_calls, agent.notes) == (2, ["hi"])
