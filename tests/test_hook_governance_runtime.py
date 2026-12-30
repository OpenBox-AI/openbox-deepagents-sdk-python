"""Hook governance inside tools, on the base SDK's instrumentation.

A real agent runs a real tool that makes an HTTP call. The call's hook must
reach Core as part of that tool's activity, and a hook BLOCK must stop the
call before the request leaves the process.
"""

from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from openbox_langgraph.errors import GovernanceBlockedError

from tests.fake_core import tool_call_then_answer


@pytest.fixture
def target():
    """An HTTP endpoint the tool calls; counts the requests that reach it."""
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", hits
    server.shutdown()
    server.server_close()


def _fetch_tools(url):
    @tool
    async def fetch_async(path: str) -> str:
        """Fetch a path."""
        async with httpx.AsyncClient() as client:
            return (await client.get(f"{url}{path}")).text

    @tool
    def fetch_sync(path: str) -> str:
        """Fetch a path."""
        with httpx.Client() as client:
            return client.get(f"{url}{path}").text

    return {"async": fetch_async, "sync": fetch_sync}


def _run(agent, mode, message=None):
    turn = {"messages": [message or HumanMessage("fetch it")]}
    config = {"configurable": {"thread_id": f"hooks-{mode}"}}
    if mode == "async":
        return asyncio.run(agent.ainvoke(turn, config))
    return agent.invoke(turn, config)


@pytest.mark.parametrize("mode", ["async", "sync"])
def test_hook_inside_a_tool_is_governed_as_that_tool(fake_core, make_middleware, target, mode):
    url, hits = target
    fetch = _fetch_tools(url)[mode]
    agent = create_agent(
        tool_call_then_answer(fetch.name, {"path": "/allowed"}),
        tools=[fetch],
        middleware=[make_middleware()],
    )

    _run(agent, mode)

    assert hits == ["/allowed"]
    tool_start = next(
        e for e in fake_core.events
        if e["event_type"] == "ActivityStarted" and e.get("activity_type") == fetch.name
        and not e.get("hook_trigger")
    )
    hooks = [e for e in fake_core.events if e.get("hook_trigger")]
    assert hooks, "the tool's HTTP call reached Core as no hook at all"
    assert {h["activity_id"] for h in hooks} == {tool_start["activity_id"]}
    assert hooks[0]["activity_input"] == tool_start["activity_input"]


@pytest.mark.parametrize("mode", ["async", "sync"])
def test_hook_block_stops_the_call_before_it_is_sent(fake_core, make_middleware, target, mode):
    url, hits = target
    fake_core.evaluate = lambda e: (
        {"verdict": "block", "reason": "no egress"} if e.get("hook_trigger")
        else {"verdict": "allow"}
    )
    fetch = _fetch_tools(url)[mode]
    agent = create_agent(
        tool_call_then_answer(fetch.name, {"path": "/forbidden"}),
        tools=[fetch],
        middleware=[make_middleware()],
    )

    with pytest.raises(GovernanceBlockedError):
        _run(agent, mode)

    assert hits == []


@pytest.mark.parametrize("verdict", ["allow", "block"])
def test_hook_inside_a_subagent_is_governed_as_the_task_call(fake_core, make_middleware, target,
                                                             verdict):
    """A subagent runs inside the ``task`` tool body, so its HTTP calls are
    hooks of that ``task`` activity, and a hook BLOCK stops them."""
    from deepagents import create_deep_agent

    from tests.fake_core import ScriptedModel

    url, hits = target
    if verdict == "block":
        fake_core.evaluate = lambda e: (
            {"verdict": "block", "reason": "no egress"} if e.get("hook_trigger")
            else {"verdict": "allow"}
        )
    # One scripted model serves the outer agent and the general-purpose subagent.
    model = ScriptedModel(messages=iter([
        AIMessage(content="", tool_calls=[{"name": "task", "id": "c1", "args": {
            "description": "fetch /sub", "subagent_type": "general-purpose"}}]),
        AIMessage(content="", tool_calls=[{"name": "fetch_async", "id": "c2",
                                           "args": {"path": "/sub"}}]),
        AIMessage(content="sub done"),
        AIMessage(content="done"),
    ]))
    agent = create_deep_agent(
        model=model, tools=[_fetch_tools(url)["async"]], middleware=[make_middleware()],
    )

    if verdict == "block":
        with pytest.raises(GovernanceBlockedError):
            _run(agent, "async")
        assert hits == []
    else:
        _run(agent, "async")
        assert hits == ["/sub"]

    task_start = next(
        e for e in fake_core.events
        if e.get("activity_type") == "task" and not e.get("hook_trigger")
    )
    hooks = [e for e in fake_core.events if e.get("hook_trigger")]
    assert hooks
    assert {h["activity_id"] for h in hooks} == {task_start["activity_id"]}


class HttpModel(BaseChatModel):
    """A chat model whose call is an HTTP request, as every provider's is."""

    url: str

    @property
    def _llm_type(self) -> str:
        return "http-model"

    def bind_tools(self, tools, **_kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        raise NotImplementedError

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        async with httpx.AsyncClient() as client:
            await client.get(f"{self.url}/llm")
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])


IMAGE = {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}


def test_image_only_prompt_model_provider_call_is_governed(fake_core, make_middleware, target):
    """Pre-existing: a model call with no human text ran outside any activity,
    so its provider request was never a hook."""
    url, hits = target
    fake_core.evaluate = lambda e: (
        {"verdict": "block", "reason": "no egress"} if e.get("hook_trigger")
        else {"verdict": "allow"}
    )
    agent = create_agent(HttpModel(url=url), tools=[], middleware=[make_middleware()])

    with pytest.raises(GovernanceBlockedError):
        _run(agent, "async", HumanMessage(content=[IMAGE]))

    assert hits == []
    llm_start = next(e for e in fake_core.events if e.get("activity_type") == "llm_call"
                     and e["event_type"] == "ActivityStarted" and not e.get("hook_trigger"))
    hooks = [e for e in fake_core.events if e.get("hook_trigger")]
    assert {h["activity_id"] for h in hooks} == {llm_start["activity_id"]}


def test_http_call_offloaded_with_run_in_executor_is_governed(fake_core, make_middleware, target):
    """Regression from the old OTel path, whose single-activity fallback
    governed a call made in a run_in_executor thread."""
    url, hits = target
    fake_core.evaluate = lambda e: (
        {"verdict": "block", "reason": "no egress"} if e.get("hook_trigger")
        else {"verdict": "allow"}
    )

    def get(path):
        with httpx.Client() as client:
            return client.get(f"{url}{path}").text

    @tool
    async def fetch(path: str) -> str:
        """Fetch a path."""
        return await asyncio.get_running_loop().run_in_executor(None, get, path)

    agent = create_agent(tool_call_then_answer("fetch", {"path": "/forbidden"}),
                         tools=[fetch], middleware=[make_middleware()])

    with pytest.raises(GovernanceBlockedError):
        _run(agent, "async")

    assert hits == []


def test_a_second_middleware_does_not_disarm_the_first(fake_core, make_middleware, target):
    """Pre-existing: each middleware armed its own hook runtime, and the base
    SDK keeps one per process, so building a second one silently disarmed the
    first one's hooks."""
    url, hits = target
    fake_core.evaluate = lambda e: (
        {"verdict": "block", "reason": "no egress"} if e.get("hook_trigger")
        else {"verdict": "allow"}
    )
    fetch = _fetch_tools(url)["async"]
    first = make_middleware()
    agent = create_agent(tool_call_then_answer(fetch.name, {"path": "/forbidden"}),
                         tools=[fetch], middleware=[first])
    second = make_middleware()  # another agent, a per-request factory, ...

    with pytest.raises(GovernanceBlockedError):
        _run(agent, "async")

    assert hits == []
    assert second._core_runtime is first._core_runtime


def test_a_middleware_that_cannot_share_the_hook_runtime_is_refused(fake_core, make_middleware):
    """Its hooks would be evaluated with the other middleware's settings."""
    from openbox_langgraph.errors import OpenBoxConfigError

    make_middleware(on_api_error="fail_open")

    with pytest.raises(OpenBoxConfigError, match="already armed"):
        make_middleware(on_api_error="fail_closed")


@pytest.mark.parametrize("mode", ["async", "sync"])
def test_hook_approval_resumes_the_tool_once(fake_core, make_middleware, target, mode):
    """Pre-existing: an approved hook re-ran the whole tool, so its work before
    the gated call (a payment written to a database, say) ran twice. The call
    now waits in place, and a rejection halts it before it is sent."""
    from openbox_langgraph.errors import GovernanceHaltError

    url, hits = target
    payments = []

    def pay_sync(amount: int) -> str:
        """Record a payment, then notify."""
        payments.append(amount)
        with httpx.Client() as client:
            return client.get(f"{url}/notify").text

    async def pay_async(amount: int) -> str:
        """Record a payment, then notify."""
        payments.append(amount)
        async with httpx.AsyncClient() as client:
            return (await client.get(f"{url}/notify")).text

    pay = tool("pay")(pay_sync if mode == "sync" else pay_async)

    def run(decision):
        payments.clear()
        hits.clear()
        fake_core.polls.clear()
        gated = []

        def evaluate(e):
            # The first start of the gated call needs approval; a re-run would
            # be allowed (Core caches the grant), so it would run the tool twice.
            if e.get("hook_trigger") and e["spans"][0].get("stage") != "completed":
                gated.append(e)
                if len(gated) == 1:
                    return {"verdict": "require_approval", "reason": "notify needs approval"}
            return {"verdict": "allow"}

        fake_core.evaluate = evaluate
        fake_core.approval = lambda _p: (
            decision if len(fake_core.polls) > 1 else {"verdict": "require_approval"}
        )
        agent = create_agent(tool_call_then_answer("pay", {"amount": 100}), tools=[pay],
                             middleware=[make_middleware()])
        _run(agent, mode)

    run({"verdict": "allow"})
    assert (payments, hits) == ([100], ["/notify"])

    with pytest.raises(GovernanceHaltError):
        run({"verdict": "halt", "reason": "no"})
    assert (payments, hits) == ([100], [])


@pytest.mark.parametrize("mode", ["async", "sync"])
def test_hook_approval_wait_ends_at_its_expiry(fake_core, make_middleware, target, mode):
    """A held call waits only as long as its approval lives: past the hook
    verdict's approval_expiration_time with no decision (the approval endpoint
    is down), the turn halts and the gated request is never sent."""
    from datetime import UTC, datetime, timedelta

    from openbox_langgraph.errors import GovernanceHaltError

    url, hits = target
    expires = (datetime.now(UTC) + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    fake_core.evaluate = lambda e: (
        {"verdict": "require_approval", "approval_expiration_time": expires}
        if e.get("hook_trigger") and e["spans"][0].get("stage") != "completed"
        else {"verdict": "allow"}
    )
    fake_core.approval = lambda _p: (503, {"code": 503, "message": "approvals down"})
    fetch = _fetch_tools(url)[mode]
    agent = create_agent(tool_call_then_answer(fetch.name, {"path": "/held"}), tools=[fetch],
                         middleware=[make_middleware()])

    def run():
        if mode == "async":
            return asyncio.run(asyncio.wait_for(agent.ainvoke(
                {"messages": [HumanMessage("fetch it")]},
                {"configurable": {"thread_id": "hook-expiry"}}), 20))
        return agent.invoke({"messages": [HumanMessage("fetch it")]},
                            {"configurable": {"thread_id": "hook-expiry"}})

    with pytest.raises(GovernanceHaltError, match="expired"):
        run()

    assert hits == []
