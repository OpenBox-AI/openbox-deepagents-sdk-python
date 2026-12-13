"""A DeepAgents graph governed by the re-exported LangGraph handler.

``create_openbox_graph_handler(..., resolve_subagent_name=resolve_deepagent_subagent_name)``
is a subagent-gated handler: it has no activity bridge, so
openbox-langgraph-sdk-python holds each tool until its start verdict is
enforced, and gives ToolNode's sync tools an async body to make that hold
possible. These tests check that a real ``create_deep_agent`` graph still
runs its sync and async tools exactly once under it, and that a pending or
refused start keeps the tool from running.
"""

from __future__ import annotations

import asyncio

import pytest
from deepagents import create_deep_agent
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool
from openbox_langgraph.errors import GovernanceBlockedError

from openbox_deepagent import create_openbox_graph_handler
from openbox_deepagent.subagent_resolver import resolve_deepagent_subagent_name
from tests.fake_core import tool_call_then_answer


@pytest.fixture
def governed(fake_core):
    built = []

    def build(kind):
        runs = []

        if kind == "sync":
            @tool
            def send_note(text: str) -> str:
                """Send a note."""
                runs.append((text, fake_core.polls[:]))
                return "sent"
        else:
            @tool
            async def send_note(text: str) -> str:
                """Send a note."""
                runs.append((text, fake_core.polls[:]))
                return "sent"

        graph = create_deep_agent(
            model=tool_call_then_answer("send_note", {"text": "hi"}), tools=[send_note],
        )
        handler = create_openbox_graph_handler(
            graph, api_url=fake_core.url, api_key="obx_test_fakecore", validate=False,
            agent_name="DeepTest", resolve_subagent_name=resolve_deepagent_subagent_name,
        )
        handler._config.hitl.poll_interval_ms = 10
        built.append(handler)

        def run():
            return asyncio.run(handler.ainvoke(
                {"messages": [HumanMessage("send a note")]},
                config={"configurable": {"thread_id": f"gate-{kind}"}},
            ))

        return run, runs

    yield build
    for handler in built:
        handler._core_runtime.close()


def _tool_start(event):
    return (event["event_type"] == "ActivityStarted" and event.get("activity_type") == "send_note"
            and not event.get("hook_trigger"))


@pytest.mark.parametrize("kind", ["sync", "async"])
def test_allowed_tool_runs_once(fake_core, governed, kind):
    run, runs = governed(kind)
    run()
    assert [text for text, _ in runs] == ["hi"]


@pytest.mark.parametrize("kind", ["sync", "async"])
def test_pending_tool_start_holds_the_tool_until_approved(fake_core, governed, kind):
    run, runs = governed(kind)
    fake_core.evaluate = lambda e: (
        {"verdict": "require_approval"} if _tool_start(e) else {"verdict": "allow"}
    )
    fake_core.approval = lambda _p: (
        {"verdict": "allow"} if len(fake_core.polls) > 2 else {"verdict": "require_approval"}
    )

    run()

    assert len(runs) == 1
    text, polls_before_run = runs[0]
    assert text == "hi"
    assert len(polls_before_run) == 3  # ran only after the approving poll


@pytest.mark.parametrize("kind", ["sync", "async"])
def test_refused_tool_start_never_runs_the_tool(fake_core, governed, kind):
    run, runs = governed(kind)
    fake_core.evaluate = lambda e: (
        (402, {"code": 402, "message": "cap", "refusal": True, "refusal_reason": "CAP"})
        if _tool_start(e) else {"verdict": "allow"}
    )

    with pytest.raises(GovernanceBlockedError):
        run()

    assert runs == []
