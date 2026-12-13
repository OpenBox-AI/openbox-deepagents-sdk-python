"""A thread with saved history (a checkpointer): the guardrail's redacted prompt
is written back per message, and history is never joined or duplicated.

The prompt sent to Core is every human message of the state joined, history
included, and Core returns it as ``guardrails_result.redacted_input`` for
every guarded call, redacted or not. Each turn's model call must see each
human message once, with only its own text (redacted when Core redacted it).
"""

from __future__ import annotations

import asyncio
from typing import ClassVar

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from openbox_langgraph.errors import GovernanceBlockedError

from tests.fake_core import ScriptedModel


class SeenModel(ScriptedModel):
    """Records the human message texts of every model call."""

    seen: ClassVar[list[list[str]]] = []

    def _generate(self, messages, *args, **kwargs):
        type(self).seen.append([m.content for m in messages if m.type == "human"])
        return super()._generate(messages, *args, **kwargs)


def _threaded_agent(middleware, turns: int):
    SeenModel.seen = []
    replies = iter([AIMessage(content=f"reply {i}") for i in range(turns)])
    return create_agent(
        SeenModel(messages=replies), tools=[], middleware=[middleware],
        checkpointer=InMemorySaver(),
    )


def _turn(graph, text: str, thread: str = "t1"):
    return asyncio.run(graph.ainvoke(
        {"messages": [HumanMessage(text)]}, {"configurable": {"thread_id": thread}}
    ))


def _guardrail(redact=lambda prompt: prompt):
    """Core with a guardrail: every prompt-carrying ActivityStarted gets back
    ``redacted_input`` (Core deep-copies the input even when nothing matched)."""

    def evaluate(e):
        if e["event_type"] == "ActivityStarted" and e.get("prompt") is not None:
            return {"verdict": "allow", "guardrails_result": {
                "input_type": "activity_input",
                "redacted_input": [{"prompt": redact(e["prompt"])}],
                "validation_passed": True, "reasons": []}}
        return {"verdict": "allow"}

    return evaluate


def test_guardrail_echo_never_rewrites_the_thread(fake_core, make_middleware):
    fake_core.evaluate = _guardrail()
    graph = _threaded_agent(make_middleware(), 3)

    for text in ("alpha", "bravo", "charlie"):
        _turn(graph, text)

    assert SeenModel.seen == [
        ["alpha"], ["alpha", "bravo"], ["alpha", "bravo", "charlie"],
    ]


def test_redaction_on_a_later_turn_rewrites_only_that_turns_message(fake_core, make_middleware):
    fake_core.evaluate = _guardrail(lambda p: p.replace("123-45-6789", "[SSN]"))
    graph = _threaded_agent(make_middleware(), 3)

    _turn(graph, "hello there")
    _turn(graph, "my ssn is 123-45-6789")
    _turn(graph, "thanks")

    assert SeenModel.seen == [
        ["hello there"],
        ["hello there", "my ssn is [SSN]"],
        ["hello there", "my ssn is [SSN]", "thanks"],
    ]


def test_redaction_in_several_messages_rewrites_each_one(fake_core, make_middleware):
    """PII in an earlier message and the new one: each gets its own redacted text."""
    fake_core.evaluate = _guardrail(lambda p: p.replace("bob@example.com", "[EMAIL]"))
    graph = _threaded_agent(make_middleware(), 1)

    asyncio.run(graph.ainvoke({"messages": [
        HumanMessage("mail bob@example.com\nabout lunch"),
        AIMessage(content="sure"),
        HumanMessage("and cc bob@example.com"),
    ]}, {"configurable": {"thread_id": "multi"}}))

    assert SeenModel.seen == [["mail [EMAIL]\nabout lunch", "and cc [EMAIL]"]]


def test_redaction_that_removes_line_breaks_rewrites_only_the_new_message(
    fake_core, make_middleware
):
    """A multi-line secret redacted to one token changes the line count: the
    unchanged history is peeled off and only the new message is rewritten."""
    key = "-----BEGIN KEY-----\nAAAA\n-----END KEY-----"
    fake_core.evaluate = _guardrail(lambda p: p.replace(key, "[SECRET]"))
    graph = _threaded_agent(make_middleware(), 2)

    _turn(graph, "hello")
    _turn(graph, f"use this key\n{key}")

    assert SeenModel.seen[-1] == ["hello", "use this key\n[SECRET]"]


def test_redaction_that_cannot_be_mapped_back_blocks_the_call(fake_core, make_middleware):
    """Two messages changed and the line count changed: the redacted text cannot
    be split back per message, so the model is never called with the original."""
    fake_core.evaluate = _guardrail(lambda p: p.replace("a\nb", "X").replace("c\nd", "Y"))
    graph = _threaded_agent(make_middleware(), 1)

    with pytest.raises(GovernanceBlockedError, match="redacted prompt"):
        asyncio.run(graph.ainvoke({"messages": [
            HumanMessage("a\nb"), AIMessage(content="ok"), HumanMessage("c\nd"),
        ]}, {"configurable": {"thread_id": "unmappable"}}))

    assert SeenModel.seen == []



def test_a_blocked_prompt_keeps_blocking_its_thread(fake_core, make_middleware):
    """Fail-closed by design: the blocked prompt stays in the saved thread and the
    pre-screen reads every human message, so a later turn on that thread is
    blocked too (the model would receive the blocked text again)."""
    fake_core.evaluate = lambda e: (
        {"verdict": "block", "reason": "guardrail: banned phrase"}
        if e["event_type"] == "ActivityStarted" and "SECRET-PLAN" in str(e.get("prompt"))
        else {"verdict": "allow"}
    )
    graph = _threaded_agent(make_middleware(), 1)

    with pytest.raises(GovernanceBlockedError):
        _turn(graph, "here is the SECRET-PLAN")
    with pytest.raises(GovernanceBlockedError):
        _turn(graph, "what is the weather?")
    _turn(graph, "what is the weather?", thread="fresh")

    assert SeenModel.seen == [["what is the weather?"]]
