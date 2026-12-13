"""OpenBox DeepAgents Middleware — LangChain AgentMiddleware for governance.

Replaces the astream_events-based handler with clean middleware hooks that fire
at exact execution points in the agent lifecycle:

    abefore_agent  → SignalReceived + WorkflowStarted + pre-screen guardrails
    awrap_model_call → LLMStarted (PII redaction) → Model → LLMCompleted
    awrap_tool_call  → ToolStarted → Tool (hook governance) → ToolCompleted
    aafter_agent   → WorkflowCompleted + cleanup

Usage:
    from openbox_deepagent import create_openbox_middleware
    middleware = create_openbox_middleware(api_url=..., api_key=..., agent_name="Bot")
    agent = create_deep_agent(model="gpt-4o-mini", middleware=[middleware])
    result = await agent.ainvoke({"messages": [...]})
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import logging
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Annotated, Any, NotRequired

from langchain.agents.middleware.types import (
    AgentMiddleware,
    AgentState,
    ModelRequest,
    PrivateStateAttr,
)
from langgraph.prebuilt.tool_node import ToolCallRequest
from openbox_core.instrumentation.shared import get_hook_runtime
from openbox_langgraph.activity_approval import ActivityApprovalWaiter
from openbox_langgraph.client import GovernanceClient
from openbox_langgraph.config import GovernanceConfig, get_global_config, merge_config
from openbox_langgraph.core_runtime import create_core_runtime
from openbox_langgraph.errors import OpenBoxConfigError

from openbox_deepagent.middleware_hooks import SYNC_BRIDGE

if TYPE_CHECKING:
    from openbox_core.context import ContextStore
    from openbox_core.runtime import OpenBoxRuntime

_logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════════
# Options
# ═══════════════════════════════════════════════════════════════════

@dataclass
class OpenBoxMiddlewareOptions:
    """Configuration for OpenBoxMiddleware."""

    agent_name: str | None = None
    session_id: str | None = None
    task_queue: str = "langgraph"
    on_api_error: str = "fail_open"
    governance_timeout: float = 30.0
    known_subagents: list[str] = field(default_factory=lambda: ["general-purpose"])
    tool_type_map: dict[str, str] = field(default_factory=dict)
    skip_tool_types: set[str] = field(default_factory=set)
    sqlalchemy_engine: Any = None  # compatibility only: every Engine is instrumented
    send_chain_start_event: bool = True
    send_chain_end_event: bool = True
    send_llm_start_event: bool = True
    send_llm_end_event: bool = True
    send_tool_start_event: bool = True
    send_tool_end_event: bool = True
    # HITLConfig or a dict of its fields (poll_interval_ms, max_wait_ms, enabled).
    hitl: Any = None


class OpenBoxTurnState(AgentState):
    """Agent state with the current turn's governance ids.

    ``before_agent`` writes them; every later hook of the same invocation reads
    them from its own state, so concurrent turns never share ids. Private: it
    is kept out of the graph's input/output and never passed to or from a
    DeepAgents subagent.
    """

    openbox_turn: NotRequired[Annotated[dict[str, Any], PrivateStateAttr]]


# ═══════════════════════════════════════════════════════════════════
# The process's hook runtime
# ═══════════════════════════════════════════════════════════════════

_shared_runtime_lock = threading.Lock()
# (connection settings, runtime, the hook runtime it published)
_shared_runtime: tuple[tuple[Any, ...], OpenBoxRuntime, object] | None = None


def _process_core_runtime(config: GovernanceConfig, gc: Any) -> OpenBoxRuntime:
    """The one hook runtime every middleware in the process shares.

    The base SDK publishes a single active hook runtime per process. With a
    runtime per middleware, the latest one disarmed every earlier one: their
    tools' HTTP, DB and file calls went ungoverned without a log. A middleware
    with other connection settings cannot share it (its hooks would be
    evaluated with another key or policy), so it is refused. A new runtime is
    built only when none is armed (none yet, or it was closed or replaced).
    """
    global _shared_runtime
    settings = (
        gc.api_url, gc.api_key, gc.governance_timeout, config.on_api_error,
        gc.agent_did, gc.agent_private_key, gc.workload_private_key,
    )
    with _shared_runtime_lock:
        if _shared_runtime is not None:
            shared_settings, runtime, published = _shared_runtime
            if published is not None and get_hook_runtime() is published:
                if shared_settings != settings:
                    raise OpenBoxConfigError(
                        "OpenBox hook governance is already armed in this process with a "
                        "different Core URL, API key, timeout, identity or on_api_error. "
                        "Build every OpenBoxMiddleware in a process with the same settings."
                    )
                return runtime
        before = get_hook_runtime()
        runtime: OpenBoxRuntime = create_core_runtime(
            config,
            api_url=gc.api_url,
            api_key=gc.api_key,
            governance_timeout=gc.governance_timeout,
            agent_did=gc.agent_did,
            agent_private_key=gc.agent_private_key,
            workload_private_key=gc.workload_private_key,
            extra_ignored_urls={gc.api_url},
        )
        # A hook's REQUIRE_APPROVAL waits in place, inside the governed call, as
        # in the LangGraph handler: an approved call is resumed, never re-run.
        # ponytail: the waiter polls at the hitl interval of the middleware that
        # built the runtime.
        runtime.adapter.approval_waiter = ActivityApprovalWaiter(runtime.client, config.hitl)
        published = get_hook_runtime()
        _shared_runtime = (settings, runtime, published if published is not before else None)
        return runtime


# ponytail: a turn whose run raised past the middleware never reaches
# after_agent, so its approval turn is ended when this many newer turns began.
_MAX_OPEN_TURNS = 10_000


# ═══════════════════════════════════════════════════════════════════
# OpenBoxMiddleware
# ═══════════════════════════════════════════════════════════════════

class OpenBoxMiddleware(AgentMiddleware):
    """LangChain AgentMiddleware implementing OpenBox governance for DeepAgents.

    Hooks map directly to the governance event lifecycle:
    - abefore_agent: session setup (WorkflowStarted, SignalReceived, pre-screen)
    - awrap_model_call: LLM governance (LLMStarted/Completed, PII redaction)
    - awrap_tool_call: tool governance (ToolStarted/Completed, hook governance)
    - aafter_agent: session close (WorkflowCompleted, cleanup)
    """

    state_schema = OpenBoxTurnState

    def __init__(self, options: OpenBoxMiddlewareOptions | None = None) -> None:
        opts = options or OpenBoxMiddlewareOptions()
        self._options = opts

        # Build GovernanceConfig from options
        self._config: GovernanceConfig = merge_config({
            "on_api_error": opts.on_api_error,
            "api_timeout": opts.governance_timeout,
            "send_chain_start_event": opts.send_chain_start_event,
            "send_chain_end_event": opts.send_chain_end_event,
            "send_tool_start_event": opts.send_tool_start_event,
            "send_tool_end_event": opts.send_tool_end_event,
            "send_llm_start_event": opts.send_llm_start_event,
            "send_llm_end_event": opts.send_llm_end_event,
            "skip_tool_types": opts.skip_tool_types,
            "session_id": opts.session_id,
            "agent_name": opts.agent_name,
            "task_queue": opts.task_queue,
            "tool_type_map": opts.tool_type_map or {},
            "hitl": opts.hitl,
        })

        # Governance client
        gc = get_global_config()
        self._client = GovernanceClient(
            api_url=gc.api_url,
            api_key=gc.api_key,
            timeout=gc.governance_timeout,
            on_api_error=self._config.on_api_error,
            agent_did=gc.agent_did,
            agent_private_key=gc.agent_private_key,
            workload_private_key=gc.workload_private_key,
        )

        # Hook governance (HTTP/DB/file calls inside tools and model calls)
        # runs on the base SDK's instrumentation, built exactly as the
        # LangGraph handler builds it, once per process. The hooks find their
        # activity through the runtime's context store, bound around each call
        # in middleware_hooks._run_in_activity.
        self._core_runtime: OpenBoxRuntime | None = None
        self._context_store: ContextStore | None = None
        if gc.api_url and gc.api_key:
            self._core_runtime = _process_core_runtime(self._config, gc)
            self._context_store = self._core_runtime.context_store

        self._known_subagents: frozenset[str] = frozenset(opts.known_subagents)

        # Reusable thread pool for sync-to-async bridge (avoids per-call overhead).
        # Per-turn state lives in the agent state (OpenBoxTurnState), never here.
        self._sync_executor: concurrent.futures.ThreadPoolExecutor | None = None

        # Workflow ids with an open approval turn, oldest first.
        self._open_turns: OrderedDict[str, None] = OrderedDict()
        self._open_turns_lock = threading.Lock()

    # ─────────────────────────────────────────────────────────────
    # Approval turns (hook approvals wait in place)
    # ─────────────────────────────────────────────────────────────

    def _approval_waiter(self) -> ActivityApprovalWaiter | None:
        adapter = getattr(self._core_runtime, "adapter", None)
        return getattr(adapter, "approval_waiter", None)

    def _begin_turn(self, workflow_id: str, run_id: str) -> None:
        """Hook approvals of this turn may wait from now on."""
        waiter = self._approval_waiter()
        if waiter is None:
            return
        waiter.begin_turn(workflow_id, run_id)
        with self._open_turns_lock:
            self._open_turns[workflow_id] = None
            stale = []
            while len(self._open_turns) > _MAX_OPEN_TURNS:
                stale.append(self._open_turns.popitem(last=False)[0])
        for old in stale:
            waiter.end_turn(old)

    def _end_turn(self, workflow_id: str) -> None:
        """Wake and refuse any approval wait still open in this turn."""
        waiter = self._approval_waiter()
        if waiter is None:
            return
        with self._open_turns_lock:
            self._open_turns.pop(workflow_id, None)
        waiter.end_turn(workflow_id)

    # ─────────────────────────────────────────────────────────────
    # Tool classification (ported from langgraph_handler.py)
    # ─────────────────────────────────────────────────────────────

    def _resolve_tool_type(self, tool_name: str, subagent_name: str | None) -> str | None:
        """Resolve semantic tool_type for a given tool.

        Priority: 1) explicit tool_type_map, 2) "a2a" if subagent, 3) None
        """
        if tool_name in self._config.tool_type_map:
            return self._config.tool_type_map[tool_name]
        if subagent_name:
            return "a2a"
        return None

    def _enrich_activity_input(
        self,
        base_input: list[Any] | None,
        tool_type: str | None,
        subagent_name: str | None,
    ) -> list[Any] | None:
        """Append __openbox metadata to activity_input for Rego policy use."""
        if tool_type is None and subagent_name is None:
            return base_input
        meta: dict[str, Any] = {}
        if tool_type is not None:
            meta["tool_type"] = tool_type
        if subagent_name is not None:
            meta["subagent_name"] = subagent_name
        result = list(base_input) if base_input else []
        result.append({"__openbox": meta})
        return result

    # ─────────────────────────────────────────────────────────────
    # Subagent introspection
    # ─────────────────────────────────────────────────────────────

    def get_known_subagents(self) -> list[str]:
        """Return the known subagent names registered with this middleware."""
        return sorted(self._known_subagents)

    # ─────────────────────────────────────────────────────────────
    # Async-to-sync bridge
    # ─────────────────────────────────────────────────────────────

    def _run_async(self, coro):
        """Run an async coroutine from sync context.

        Its sends use the sync client (``SYNC_BRIDGE``). When LangGraph calls
        sync hooks from inside its event loop, it runs in a thread pool with a
        copy of the caller's context (the graph config and the OTel context
        included).
        """

        def _bridge() -> Any:
            token = SYNC_BRIDGE.set(True)
            try:
                return asyncio.run(coro)
            finally:
                SYNC_BRIDGE.reset(token)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop and loop.is_running():
            # ponytail: one worker, so a sync turn waiting on an approval here
            # blocks the caller's loop and every other sync turn of this
            # middleware until the decision; known, see README.
            if self._sync_executor is None:
                self._sync_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            ctx = contextvars.copy_context()
            return self._sync_executor.submit(ctx.run, _bridge).result()
        return _bridge()

    # ─────────────────────────────────────────────────────────────
    # Sync middleware hooks — for invoke()/stream() callers
    # ─────────────────────────────────────────────────────────────

    def before_agent(self, state, runtime) -> dict[str, Any] | None:
        """Sync session setup: delegates to async via _run_async."""
        from openbox_deepagent.middleware_hooks import handle_before_agent
        return self._run_async(handle_before_agent(self, state, runtime))

    def after_agent(self, state, runtime) -> dict[str, Any] | None:
        """Sync session close: send WorkflowCompleted via sync httpx."""
        from openbox_deepagent.middleware_hooks import handle_after_agent
        self._run_async(handle_after_agent(self, state, runtime))
        return None

    def wrap_model_call(self, request: ModelRequest, handler) -> Any:
        """Sync LLM governance. The sync model call runs inside the async
        governance handler, so the activity it binds reaches the call's hooks.
        It runs in a worker thread with a copy of that context: a hook approval
        inside it waits there, off the bridge's event-loop thread."""
        from openbox_deepagent.middleware_hooks import handle_wrap_model_call

        async def async_handler(req):
            return await asyncio.to_thread(handler, req)

        return self._run_async(handle_wrap_model_call(self, request, async_handler))

    def wrap_tool_call(self, request: ToolCallRequest, handler) -> Any:
        """Sync tool governance. The sync tool runs inside the async governance
        handler, so the activity it binds reaches the tool's hooks. It runs in
        a worker thread with a copy of that context: a hook approval inside it
        waits there, off the bridge's event-loop thread."""
        from openbox_deepagent.middleware_hooks import handle_wrap_tool_call

        async def async_handler(req):
            return await asyncio.to_thread(handler, req)

        return self._run_async(handle_wrap_tool_call(self, request, async_handler))

    # ─────────────────────────────────────────────────────────────
    # Async middleware hooks — for ainvoke()/astream() callers
    # ─────────────────────────────────────────────────────────────

    async def abefore_agent(self, state, runtime) -> dict[str, Any] | None:
        """Session setup: WorkflowStarted + SignalReceived + pre-screen guardrails."""
        from openbox_deepagent.middleware_hooks import handle_before_agent
        return await handle_before_agent(self, state, runtime)

    async def aafter_agent(self, state, runtime) -> dict[str, Any] | None:
        """Session close: WorkflowCompleted + cleanup."""
        from openbox_deepagent.middleware_hooks import handle_after_agent
        return await handle_after_agent(self, state, runtime)

    async def awrap_model_call(self, request: ModelRequest, handler) -> Any:
        """LLM governance: LLMStarted → PII redaction → Model → LLMCompleted."""
        from openbox_deepagent.middleware_hooks import handle_wrap_model_call
        return await handle_wrap_model_call(self, request, handler)

    async def awrap_tool_call(self, request: ToolCallRequest, handler) -> Any:
        """Tool governance: ToolStarted → Tool (OTel spans) → ToolCompleted."""
        from openbox_deepagent.middleware_hooks import handle_wrap_tool_call
        return await handle_wrap_tool_call(self, request, handler)
