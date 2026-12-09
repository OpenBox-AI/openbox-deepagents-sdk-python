"""Hook implementations for OpenBoxMiddleware.

Each function implements one middleware hook, mapping to governance events:
- handle_before_agent  → SignalReceived + WorkflowStarted + pre-screen LLMStarted,
                         each verdict enforced before the agent runs
- handle_after_agent   → WorkflowCompleted + cleanup
- handle_wrap_model_call → LLMStarted (PII redaction) → Model → LLMCompleted
- handle_wrap_tool_call  → ToolStarted → Tool (OTel spans) → ToolCompleted
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
import weakref
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from openbox_core.context import activity_scope
from openbox_core.otel.propagation import install_context_propagating_executor
from openbox_langgraph.activity_context_binding import build_activity_context
from openbox_langgraph.client import telemetry_only
from openbox_langgraph.errors import (
    ApprovalExpiredError,
    ApprovalRejectedError,
    ApprovalTimeoutError,
    GovernanceBlockedError,
    GovernanceHaltError,
    OpenBoxConfigError,
)
from openbox_langgraph.hitl import HITLPollParams, poll_until_decision
from openbox_langgraph.types import (
    LangChainGovernanceEvent,
    rfc3339_now,
    safe_serialize,
)
from openbox_langgraph.verdict_handler import VerdictContext, enforce_verdict

from openbox_deepagent.subagent_resolver import (
    resolve_subagent_from_tool_call,
)

_logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from openbox_deepagent.middleware import OpenBoxMiddleware

# Agent-state key holding the current turn's ids. Every hook reads them from the
# state of its own invocation, so concurrent turns on one middleware never share
# them. Shape: {"workflow_id", "run_id", "pre_screen": {"prompt", "redacted_input"} | None}
TURN_STATE_KEY = "openbox_turn"

# True while a sync hook (invoke/stream) runs through the middleware's sync
# bridge: those sends use the sync client. Per call, never per middleware.
SYNC_BRIDGE: ContextVar[bool] = ContextVar("openbox_deepagent_sync_bridge", default=False)


def _extract_governance_blocked(exc: Exception) -> GovernanceBlockedError | None:
    """Walk exception chain to find a wrapped GovernanceBlockedError.

    LLM SDKs (OpenAI, Anthropic) wrap httpx errors. When an OTel hook raises
    GovernanceBlockedError inside httpx, the LLM SDK wraps it as APIConnectionError.
    This function unwraps the chain via __cause__ / __context__ to recover it.
    """
    cause: BaseException | None = exc
    seen: set[int] = set()
    while cause is not None:
        if id(cause) in seen:
            break
        seen.add(id(cause))
        if isinstance(cause, GovernanceBlockedError):
            return cause
        cause = getattr(cause, '__cause__', None) or getattr(cause, '__context__', None)
    return None


# ═══════════════════════════════════════════════════════════════════
# Helper: evaluate event (sync or async based on mode)
# ═══════════════════════════════════════════════════════════════════

async def _evaluate(mw: OpenBoxMiddleware, event: Any) -> Any:
    """Send governance event using sync httpx.Client when in sync mode,
    async httpx.AsyncClient otherwise. Prevents context cancellation
    caused by asyncio.run() teardown in sync-to-async bridge."""
    if SYNC_BRIDGE.get():
        return mw._client.evaluate_event_sync(event)
    return await mw._client.evaluate_event(event)


async def _poll_approval_or_halt(
    mw: OpenBoxMiddleware,
    turn: dict[str, Any],
    activity_id: str,
    activity_type: str,
) -> None:
    """Poll for HITL approval.

    On rejection, expiry or timeout raises GovernanceHaltError (cause chained).
    A failed wait (e.g. a refusal) propagates as is. On approval, returns
    normally so the caller can continue (or retry the activity).
    """
    try:
        await poll_until_decision(
            mw._client,
            HITLPollParams(
                workflow_id=turn["workflow_id"], run_id=turn["run_id"],
                activity_id=activity_id, activity_type=activity_type,
            ),
            mw._config.hitl,
        )
    except (ApprovalRejectedError, ApprovalExpiredError, ApprovalTimeoutError) as e:
        raise GovernanceHaltError(str(e)) from e


async def _enforce_entry_verdict(
    mw: OpenBoxMiddleware,
    response: Any,
    event: LangChainGovernanceEvent,
    context: VerdictContext,
) -> None:
    """Raise on a stop verdict; wait in place on REQUIRE_APPROVAL.

    BLOCK/HALT/failed guardrails raise. REQUIRE_APPROVAL waits here, before
    the next entry event and before any model or tool call; an approval
    resumes this same turn, so nothing is re-sent and no second approval is
    requested.
    """
    if response is not None and enforce_verdict(response, context).requires_hitl:
        # The event's own ids: the approval Core opened belongs to this event.
        turn = {"workflow_id": event.workflow_id, "run_id": event.run_id}
        await _poll_approval_or_halt(
            mw, turn, event.activity_id or "", event.activity_type or ""
        )


async def _close_stopped_turn(
    mw: OpenBoxMiddleware, turn: dict[str, Any], error: Exception,
) -> None:
    """Best-effort WorkflowCompleted(failed) for a turn stopped before the agent ran.

    Core may already have closed the session (a HALT does) and reject this
    event; that must never replace the stop the caller is owed.
    """
    wf_end = LangChainGovernanceEvent(
        **_base_event_fields(mw, turn),
        event_type="WorkflowCompleted",
        activity_id=f"{turn['run_id']}-wf",
        activity_type=mw._config.agent_name or "LangGraphRun",
        status="failed",
        # Core decodes ErrorInfo here; a bare string is rejected (HTTP 400).
        error={"type": type(error).__name__, "message": str(error)},
    )
    try:
        # The turn already stopped: a failed close lets no action run.
        with telemetry_only():
            await _evaluate(mw, wf_end)
    except Exception:
        _logger.warning(
            "[OpenBox] could not close stopped turn %s", turn["workflow_id"], exc_info=True
        )


# ═══════════════════════════════════════════════════════════════════
# Helper: build base governance event fields
# ═══════════════════════════════════════════════════════════════════

def _base_event_fields(mw: OpenBoxMiddleware, turn: dict[str, Any]) -> dict[str, Any]:
    """Return common fields for all governance events of ``turn``."""
    return {
        "source": "workflow-telemetry",
        "workflow_id": turn["workflow_id"],
        "run_id": turn["run_id"],
        "workflow_type": mw._config.agent_name or "LangGraphRun",
        "task_queue": mw._config.task_queue,
        "timestamp": rfc3339_now(),
        "session_id": mw._config.session_id,
    }


# ═══════════════════════════════════════════════════════════════════
# Helper: extract last user message from state
# ═══════════════════════════════════════════════════════════════════

def _content_text(content: Any) -> str:
    """Text of message content, read as ``BaseMessage.text`` reads it: a string,
    or the joined text blocks of multimodal (list) content."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(
        block if isinstance(block, str) else block["text"]
        for block in content
        if isinstance(block, str)
        or (isinstance(block, dict) and block.get("type") == "text"
            and isinstance(block.get("text"), str))
    )


def _is_human(msg: Any) -> bool:
    """A user prompt: a human message, a ``ChatMessage`` with a user role, or a
    ``{"role": "user"}`` dict."""
    if isinstance(msg, dict):
        return (msg.get("role") or msg.get("type")) in ("user", "human")
    kind = getattr(msg, "type", None)
    if kind == "chat":
        return getattr(msg, "role", None) in ("user", "human")
    return kind in ("human", "generic")


def _message_content(msg: Any) -> Any:
    return msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", None)


def _extract_last_user_message(messages: list[Any]) -> str | None:
    """Text of the last human/user message ("" when it has no text, e.g. an
    image-only prompt); None when there is no human message."""
    for msg in reversed(messages):
        if _is_human(msg):
            return _content_text(_message_content(msg))
    return None


# ═══════════════════════════════════════════════════════════════════
# Helper: extract prompt from LangChain messages
# ═══════════════════════════════════════════════════════════════════

def _extract_prompt_from_messages(messages: Any) -> str:
    """Extract human/user message text from a messages list."""
    if not isinstance(messages, (list, tuple)):
        return ""
    parts: list[str] = []
    for msg in messages:
        # Nested list of messages
        if isinstance(msg, (list, tuple)):
            for inner in msg:
                _append_human_content(inner, parts)
        else:
            _append_human_content(msg, parts)
    return "\n".join(parts)


def _append_human_content(msg: Any, parts: list[str]) -> None:
    """Append human message content to parts list."""
    if not _is_human(msg):
        return
    text = _content_text(_message_content(msg))
    if text:
        parts.append(text)


# ═══════════════════════════════════════════════════════════════════
# Helper: PII redaction
# ═══════════════════════════════════════════════════════════════════

def _apply_pii_redaction(messages: list[Any], redacted_input: Any) -> None:
    """Apply PII redaction to messages in-place from guardrails response."""
    # Extract redacted text from Core's format: [{"prompt": "..."}] or string
    redacted_text = None
    if isinstance(redacted_input, list) and redacted_input:
        first = redacted_input[0]
        if isinstance(first, dict):
            redacted_text = first.get("prompt")
        elif isinstance(first, str):
            redacted_text = first
    elif isinstance(redacted_input, str):
        redacted_text = redacted_input

    if not redacted_text:
        return

    # Replace the last human message in the list
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if not _is_human(msg):
            continue
        if isinstance(msg, dict):
            msg["content"] = redacted_text
        else:
            msg.content = redacted_text
        break


# ═══════════════════════════════════════════════════════════════════
# Helper: extract token usage from model response
# ═══════════════════════════════════════════════════════════════════

def _extract_response_metadata(response: Any) -> dict[str, Any]:
    """Extract tokens, model name, completion, tool_calls from model response."""
    result: dict[str, Any] = {}

    # Try to get the AIMessage from ModelResponse or directly
    ai_msg = response
    if hasattr(response, "message"):
        ai_msg = response.message

    # Model name
    if hasattr(ai_msg, "response_metadata"):
        meta = ai_msg.response_metadata or {}
        result["llm_model"] = meta.get("model_name") or meta.get("model")

    # Token usage
    usage = getattr(ai_msg, "usage_metadata", None) or {}
    if isinstance(usage, dict):
        result["input_tokens"] = usage.get("input_tokens") or usage.get("prompt_tokens")
        result["output_tokens"] = usage.get("output_tokens") or usage.get("completion_tokens")
        inp = result.get("input_tokens") or 0
        out = result.get("output_tokens") or 0
        result["total_tokens"] = inp + out if (inp or out) else None

    # Completion text
    content = getattr(ai_msg, "content", None)
    if isinstance(content, str):
        result["completion"] = content
    elif isinstance(content, list):
        parts = [
            p.get("text", "") for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        ]
        result["completion"] = " ".join(parts) if parts else None

    # Tool calls
    tool_calls = getattr(ai_msg, "tool_calls", None) or []
    result["has_tool_calls"] = bool(tool_calls)

    return result


# ═══════════════════════════════════════════════════════════════════
# Helper: the turn this invocation belongs to
# ═══════════════════════════════════════════════════════════════════

def _state_messages(state: Any) -> list[Any]:
    if isinstance(state, dict):
        return state.get("messages", []) or []
    return getattr(state, "messages", []) or []


def _state_turn(state: Any) -> dict[str, Any] | None:
    turn = (
        state.get(TURN_STATE_KEY) if isinstance(state, dict)
        else getattr(state, TURN_STATE_KEY, None)
    )
    if isinstance(turn, dict) and turn.get("workflow_id") and turn.get("run_id"):
        return turn
    return None


def _require_turn(state: Any) -> dict[str, Any]:
    """The turn ``before_agent`` started for this invocation. Without it an
    action cannot be attributed to a governed turn, so it does not run."""
    turn = _state_turn(state)
    if turn is None:
        raise OpenBoxConfigError(
            "OpenBox turn ids are missing from the agent state: "
            "OpenBoxMiddleware.before_agent did not run for this invocation"
        )
    return turn


def _thread_id(runtime: Any) -> str:
    """The invocation's ``configurable.thread_id`` ("deepagents" when unset).

    A middleware ``Runtime`` carries no config, so the running graph's config
    is read instead.
    """
    config = getattr(runtime, "config", None)
    if not isinstance(config, dict):
        try:
            from langgraph.config import get_config

            config = get_config()
        except RuntimeError:  # outside a running graph
            config = {}
    configurable = config.get("configurable") or {}
    return str(configurable.get("thread_id") or "deepagents")


def _is_ai(msg: Any) -> bool:
    if isinstance(msg, dict):
        return msg.get("role") in ("assistant", "ai")
    return getattr(msg, "type", None) == "ai"


def _first_call_for_prompt(messages: Any) -> bool:
    """True while the model has not answered the latest human message yet:
    no AI message follows it."""
    for msg in reversed(list(messages or [])):
        if _is_ai(msg):
            return False
        if _is_human(msg):
            return True
    return True


# ═══════════════════════════════════════════════════════════════════
# Helper: bind the activity for hook governance inside the call
# ═══════════════════════════════════════════════════════════════════

_propagating_loops: weakref.WeakSet[asyncio.AbstractEventLoop] = weakref.WeakSet()
_propagating_loops_lock = threading.Lock()


def _propagate_context_into_default_executor() -> None:
    """Make ``loop.run_in_executor(None, ...)`` threads see the bound activity.

    A tool that offloads a blocking call to the loop's default executor runs
    it in a thread that copies no ContextVars, so its hook would find no
    activity and be skipped. The base SDK installs a context-propagating
    default executor only on a loop running when instrumentation is installed,
    which a middleware built at import time never has: install it once per
    loop here. It replaces the loop's default executor.
    """
    loop = asyncio.get_running_loop()
    with _propagating_loops_lock:
        try:
            if loop in _propagating_loops:
                return
            install_context_propagating_executor()
            _propagating_loops.add(loop)
        except TypeError:  # ponytail: a loop without weak references is not tracked
            _logger.warning(
                "[OpenBox] cannot track %r: run_in_executor(None, ...) calls inside tools "
                "may not be governed; use asyncio.to_thread", type(loop).__name__,
            )

async def _run_in_activity(
    mw: OpenBoxMiddleware,
    turn: dict[str, Any],
    activity_id: str,
    activity_type: str,
    activity_input: Any,
    handler: Any,
    request: Any,
) -> Any:
    """Run ``handler(request)`` with this activity bound for hook governance.

    The base SDK's instrumentation (HTTP/DB/file hooks) resolves the activity a
    hook belongs to from the runtime's ContextVar. Binding here, around the
    call, reaches the tool or model body: an awaited coroutine, the tasks it
    spawns and the executor thread of a sync tool all copy the ContextVar.
    Hooks get the same ``activity_input`` as the ActivityStarted they belong
    to, so an ``activity_input[0]`` rule reads the same value in both.

    A hook stop marks the activity aborted (later hooks of the same call stop
    too); the mark is dropped when the call returns, so an approved retry
    starts clean.
    """
    store = mw._context_store
    if store is None:
        return await handler(request)
    _propagate_context_into_default_executor()
    ctx = build_activity_context(
        config=mw._config,
        workflow_id=turn["workflow_id"],
        run_id=turn["run_id"],
        activity_id=activity_id,
        activity_type=activity_type,
        activity_input=activity_input,
    )
    try:
        with activity_scope(ctx, store=store):
            return await handler(request)
    finally:
        store.clear_activity_aborted(ctx.workflow_id, ctx.activity_id)


# ═══════════════════════════════════════════════════════════════════
# Hook: abefore_agent
# ═══════════════════════════════════════════════════════════════════

def _redacted_input(response: Any) -> Any:
    """Core's redacted prompt from a guardrail result, or None."""
    gr = getattr(response, "guardrails_result", None) if response is not None else None
    if gr is not None and gr.input_type == "activity_input":
        return gr.redacted_input
    return None


async def handle_before_agent(
    mw: OpenBoxMiddleware, state: Any, runtime: Any,
) -> dict[str, Any] | None:
    """Send and enforce the turn's entry events before the agent runs.

    Order: SignalReceived (the user prompt), WorkflowStarted, then the
    LLMStarted pre-screen. Each verdict is enforced as soon as it arrives,
    before the next event is sent and before any model or tool call runs:
    BLOCK/HALT/failed guardrails raise, REQUIRE_APPROVAL waits here. A
    rejection, expiry or failed wait raises. When the turn stops after
    WorkflowStarted went out, a best-effort WorkflowCompleted(failed) closes
    it first. Fires once per invoke().

    Returns the turn's ids (and the pre-screen) as a state update: every later
    hook of this invocation reads them from its own state.
    """
    thread_id = _thread_id(runtime)
    hex_id = uuid.uuid4().hex
    turn: dict[str, Any] = {
        "workflow_id": f"{thread_id}-{hex_id[:8]}",
        "run_id": f"{thread_id}-run-{hex_id[8:16]}",
    }
    run_id = turn["run_id"]

    base = _base_event_fields(mw, turn)
    messages = _state_messages(state)
    user_prompt = _extract_last_user_message(messages)
    # The pre-screen reads every human message, as the model call does: a
    # guardrail on any of them stops the turn before the model sees it.
    prompt_text = _extract_prompt_from_messages(messages)
    workflow_started_sent = False
    pre_screen: dict[str, Any] | None = None
    try:
        # 2. SignalReceived — the user prompt as the trigger. Without a text
        # prompt (image-only content, no human message) the state stands in,
        # so a SignalReceived rule still applies.
        signal_input = user_prompt or safe_serialize(state)
        if signal_input in (None, "", {}, []):
            _logger.warning(
                "[OpenBox] entry governance skipped for %s: the turn has no input "
                "to send as SignalReceived",
                turn["workflow_id"],
            )
        else:
            sig_event = LangChainGovernanceEvent(
                **base,
                event_type="SignalReceived",
                activity_id=f"{run_id}-sig",
                activity_type="user_prompt",
                signal_name="user_prompt",
                signal_args=[signal_input],
            )
            await _enforce_entry_verdict(
                mw, await _evaluate(mw, sig_event), sig_event, "graph_root_start"
            )

        # 3. WorkflowStarted
        if mw._config.send_chain_start_event:
            wf_event = LangChainGovernanceEvent(
                **base,
                event_type="WorkflowStarted",
                activity_id=f"{run_id}-wf",
                activity_type=mw._config.agent_name or "LangGraphRun",
                activity_input=[safe_serialize(state)],
            )
            # Core may have opened the session even when this send fails (a
            # refusal, a malformed reply, a timeout), so any stop from here on
            # closes the turn.
            workflow_started_sent = True
            wf_response = await _evaluate(mw, wf_event)
            await _enforce_entry_verdict(mw, wf_response, wf_event, "graph_root_start")

        # 4. Pre-screen LLMStarted (guardrails on the human messages)
        if mw._config.send_llm_start_event and prompt_text.strip():
            gov = LangChainGovernanceEvent(
                **base,
                event_type="LLMStarted",
                activity_id=f"{run_id}-pre",
                activity_type="llm_call",
                activity_input=[{"prompt": prompt_text}],
                prompt=prompt_text,
            )
            response = await _evaluate(mw, gov)
            await _enforce_entry_verdict(mw, response, gov, "llm_start")
            if response is not None:
                pre_screen = {"prompt": prompt_text, "redacted_input": _redacted_input(response)}
    except Exception as exc:
        if workflow_started_sent and mw._config.send_chain_end_event:
            await _close_stopped_turn(mw, turn, exc)
        raise

    return {TURN_STATE_KEY: {**turn, "pre_screen": pre_screen}}


# ═══════════════════════════════════════════════════════════════════
# Hook: aafter_agent
# ═══════════════════════════════════════════════════════════════════

async def handle_after_agent(
    mw: OpenBoxMiddleware, state: Any, runtime: Any,
) -> dict[str, Any] | None:
    """Session close: WorkflowCompleted + cleanup.

    Fires once per invoke() after agent completes.
    """
    turn = _state_turn(state)
    if turn is None:
        _logger.error(
            "[OpenBox] cannot close the turn: its ids are missing from the agent state"
        )
        return None
    if mw._config.send_chain_end_event:
        messages = _state_messages(state)
        last_content = None
        if messages:
            last_msg = messages[-1]
            last_content = getattr(last_msg, "content", None) if hasattr(last_msg, "content") else (
                last_msg.get("content") if isinstance(last_msg, dict) else None
            )

        wf_event = LangChainGovernanceEvent(
            **_base_event_fields(mw, turn),
            event_type="WorkflowCompleted",
            activity_id=f"{turn['run_id']}-wf",
            activity_type=mw._config.agent_name or "LangGraphRun",
            workflow_output=safe_serialize({"result": last_content}),
            status="completed",
        )
        await _evaluate(mw, wf_event)

    return None


# ═══════════════════════════════════════════════════════════════════
# Hook: awrap_model_call
# ═══════════════════════════════════════════════════════════════════

async def handle_wrap_model_call(mw: OpenBoxMiddleware, request: Any, handler: Any) -> Any:
    """LLM governance: LLMStarted → PII redaction → Model → LLMCompleted.

    Wraps each LLM call within the agent loop.
    """
    # 1. Extract prompt from request messages. A call with no human text (an
    # image-only prompt, no human message) is governed too, with an empty prompt.
    prompt_text = _extract_prompt_from_messages(request.messages)

    turn = _require_turn(request.state)
    base = _base_event_fields(mw, turn)
    activity_id = str(uuid.uuid4())

    # 2. LLMStarted — the first call for the prompt reuses the pre-screen only
    # when it sends exactly the text that was pre-screened
    pre_screen = turn.get("pre_screen")
    redacted_input = None
    if (
        pre_screen is not None
        and pre_screen.get("prompt") == prompt_text
        and _first_call_for_prompt(request.messages)
    ):
        activity_id = f"{turn['run_id']}-pre"
        redacted_input = pre_screen.get("redacted_input")
    else:
        if mw._config.send_llm_start_event:
            model_name = (
                str(request.model)
                if hasattr(request, "model") and request.model
                else "LLM"
            )
            gov = LangChainGovernanceEvent(
                **base,
                event_type="LLMStarted",
                activity_id=activity_id,
                activity_type="llm_call",
                activity_input=[{"prompt": prompt_text}],
                llm_model=model_name,
                prompt=prompt_text,
            )
            response = await _evaluate(mw, gov)
            # Enforced like every other start: BLOCK/HALT/failed guardrails
            # raise, REQUIRE_APPROVAL waits before the model is called.
            if response is not None and enforce_verdict(response, "llm_start").requires_hitl:
                await _poll_approval_or_halt(mw, turn, activity_id, "llm_call")
            redacted_input = _redacted_input(response)

    # 3. Apply PII redaction to request messages
    if redacted_input is not None:
        _apply_pii_redaction(request.messages, redacted_input)

    # 4. Execute model call with the activity bound for hook governance
    #    Retry loop: hooks may return REQUIRE_APPROVAL multiple times (different
    #    span types). Each approval triggers a retry. No client-side deadline.
    start = time.monotonic()
    while True:
        try:
            model_response = await _run_in_activity(
                mw, turn, activity_id, "llm_call", [{"prompt": prompt_text}], handler, request,
            )
            break  # success
        except GovernanceBlockedError as hook_err:
            if hook_err.verdict != "require_approval":
                raise
            _logger.info("[OpenBox] Hook REQUIRE_APPROVAL during activity=llm_call, polling")
            await _poll_approval_or_halt(mw, turn, activity_id, "llm_call")
            _logger.info("[OpenBox] Approval granted, retrying activity=llm_call")
        except Exception as exc:
            hook_err = _extract_governance_blocked(exc)
            if hook_err is None or hook_err.verdict != "require_approval":
                raise
            _logger.info(
                "[OpenBox] Hook REQUIRE_APPROVAL (wrapped) "
                "during activity=llm_call, polling",
            )
            await _poll_approval_or_halt(mw, turn, activity_id, "llm_call")
            _logger.info("[OpenBox] Approval granted, retrying activity=llm_call")
    duration_ms = (time.monotonic() - start) * 1000

    # 5. Send LLMCompleted
    _logger.debug(
        "[OpenBox] wrap_model_call AFTER: activity_id=%s "
        "duration=%.0fms send_llm_end=%s",
        activity_id, duration_ms, mw._config.send_llm_end_event,
    )
    if mw._config.send_llm_end_event:
        meta = _extract_response_metadata(model_response)
        completed = LangChainGovernanceEvent(
            **_base_event_fields(mw, turn),
            event_type="LLMCompleted",
            activity_id=f"{activity_id}-c",
            activity_type="llm_call",
            activity_output=(
                safe_serialize(model_response)
                if hasattr(model_response, "__dict__") else None
            ),
            status="completed",
            duration_ms=duration_ms,
            llm_model=meta.get("llm_model"),
            input_tokens=meta.get("input_tokens"),
            output_tokens=meta.get("output_tokens"),
            total_tokens=meta.get("total_tokens"),
            has_tool_calls=meta.get("has_tool_calls"),
            completion=meta.get("completion"),
        )
        _logger.debug("[OpenBox] LLMCompleted SENDING: activity_id=%s-c", activity_id)
        resp = await _evaluate(mw,completed)
        _logger.debug("[OpenBox] LLMCompleted SENT: activity_id=%s-c resp=%s", activity_id, resp)
        if resp is not None:
            enforce_verdict(resp, "llm_end")

    return model_response


# ═══════════════════════════════════════════════════════════════════
# Hook: awrap_tool_call (Process 2 — core of diagram)
# ═══════════════════════════════════════════════════════════════════

async def handle_wrap_tool_call(mw: OpenBoxMiddleware, request: Any, handler: Any) -> Any:
    """Tool governance: ToolStarted → Tool (OTel spans) → ToolCompleted.

    Wraps each tool execution. Binds the activity around the tool body so
    HTTP/DB/file hooks inside it (subagents included) are governed as part
    of this tool call.
    """
    tool_name = request.tool_call["name"]
    tool_args = request.tool_call.get("args", {})

    # 1. Skip if in skip_tool_types
    if tool_name in (mw._config.skip_tool_types or set()):
        return await handler(request)

    turn = _require_turn(request.state)

    # 2. Detect subagent
    subagent_name = resolve_subagent_from_tool_call(tool_name, tool_args)

    # 3. Classify tool and build enriched input
    activity_id = str(uuid.uuid4())
    tool_type = mw._resolve_tool_type(tool_name, subagent_name)
    enriched_input = mw._enrich_activity_input(
        [safe_serialize(tool_args)], tool_type, subagent_name
    )

    base = _base_event_fields(mw, turn)

    # === BEFORE TOOL CALL ===

    # 4. Send ToolStarted + enforce verdict
    _logger.debug("[OpenBox] ToolStarted SENDING: tool=%s activity_id=%s tool_type=%s subagent=%s",
                  tool_name, activity_id, tool_type, subagent_name)
    if mw._config.send_tool_start_event:
        gov = LangChainGovernanceEvent(
            **base,
            event_type="ToolStarted",
            activity_id=activity_id,
            activity_type=tool_name,
            activity_input=enriched_input,
            tool_name=tool_name,
            tool_type=tool_type,
            tool_input=safe_serialize(tool_args),
            subagent_name=subagent_name,
        )
        response = await _evaluate(mw,gov)
        if response is not None:
            result = enforce_verdict(response, "tool_start")
            if result.requires_hitl:
                await _poll_approval_or_halt(mw, turn, activity_id, tool_name)

    # === TOOL CALL (activity bound for hook governance) ===
    # Retry loop: if a hook returns REQUIRE_APPROVAL, poll for approval and retry.
    # Loops until the tool succeeds or a non-approval error occurs.
    # poll_until_decision has no deadline — OpenBox server controls expiration.

    start = time.monotonic()
    while True:
        try:
            tool_result = await _run_in_activity(
                mw, turn, activity_id, tool_name, enriched_input, handler, request,
            )
            break  # success — exit retry loop
        except GovernanceBlockedError as hook_err:
            if hook_err.verdict != "require_approval":
                _logger.warning(
                    "[OpenBox] Hook BLOCKED tool=%s verdict=%s",
                    tool_name, hook_err.verdict,
                )
                duration_ms = (time.monotonic() - start) * 1000
                if mw._config.send_tool_end_event:
                    failed_event = LangChainGovernanceEvent(
                        **_base_event_fields(mw, turn),
                        event_type="ToolCompleted",
                        activity_id=f"{activity_id}-c",
                        activity_type=tool_name,
                        activity_output=safe_serialize({"error": str(hook_err)}),
                        tool_name=tool_name,
                        tool_type=tool_type,
                        subagent_name=subagent_name,
                        status="failed",
                        duration_ms=duration_ms,
                    )
                    await _evaluate(mw, failed_event)
                raise

            _logger.info("[OpenBox] Hook REQUIRE_APPROVAL during activity=%s, polling", tool_name)
            await _poll_approval_or_halt(mw, turn, activity_id, tool_name)
            _logger.info("[OpenBox] Approval granted, retrying activity=%s", tool_name)

        except Exception as exc:
            hook_err = _extract_governance_blocked(exc)
            if hook_err is not None and hook_err.verdict == "require_approval":
                _logger.info(
                    "[OpenBox] Hook REQUIRE_APPROVAL (wrapped) "
                    "during activity=%s, polling", tool_name,
                )
                await _poll_approval_or_halt(mw, turn, activity_id, tool_name)
                _logger.info("[OpenBox] Approval granted, retrying activity=%s", tool_name)
            else:
                _logger.warning(
                    "[OpenBox] wrap_tool_call EXCEPTION: "
                    "tool=%s activity_id=%s error=%s",
                    tool_name, activity_id, exc,
                )
                duration_ms = (time.monotonic() - start) * 1000
                if mw._config.send_tool_end_event:
                    failed_event = LangChainGovernanceEvent(
                        **_base_event_fields(mw, turn),
                        event_type="ToolCompleted",
                        activity_id=f"{activity_id}-c",
                        activity_type=tool_name,
                        activity_output=safe_serialize({"error": str(exc)}),
                        tool_name=tool_name,
                        tool_type=tool_type,
                        subagent_name=subagent_name,
                        status="failed",
                        duration_ms=duration_ms,
                    )
                    await _evaluate(mw, failed_event)
                raise
    duration_ms = (time.monotonic() - start) * 1000
    _logger.debug(
        "[OpenBox] wrap_tool_call AFTER: tool=%s activity_id=%s "
        "duration=%.0fms send_tool_end=%s",
        tool_name, activity_id, duration_ms,
        mw._config.send_tool_end_event,
    )

    # === AFTER TOOL CALL ===

    # 5. Send ToolCompleted + enforce verdict
    _logger.debug(
        "[OpenBox] ToolCompleted PREPARING: tool=%s activity_id=%s-c",
        tool_name, activity_id,
    )
    if mw._config.send_tool_end_event:
        try:
            serialized_output = (
                safe_serialize({"result": tool_result})
                if isinstance(tool_result, str)
                else safe_serialize(tool_result)
            )
        except Exception:
            serialized_output = {"result": str(tool_result)}
        completed = LangChainGovernanceEvent(
            **_base_event_fields(mw, turn),
            event_type="ToolCompleted",
            activity_id=f"{activity_id}-c",
            activity_type=tool_name,
            activity_output=serialized_output,
            tool_name=tool_name,
            tool_type=tool_type,
            subagent_name=subagent_name,
            status="completed",
            duration_ms=duration_ms,
        )
        _logger.debug(
            "[OpenBox] ToolCompleted SENDING: tool=%s activity_id=%s-c",
            tool_name, activity_id,
        )
        resp = await _evaluate(mw, completed)
        _logger.debug(
            "[OpenBox] ToolCompleted SENT: tool=%s activity_id=%s-c resp=%s",
            tool_name, activity_id, resp,
        )
        if resp is not None:
            result = enforce_verdict(resp, "tool_end")
            if result.requires_hitl:
                await _poll_approval_or_halt(mw, turn, f"{activity_id}-c", tool_name)

    return tool_result
