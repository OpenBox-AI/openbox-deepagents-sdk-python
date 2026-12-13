# openbox-deepagents-sdk-python

[![PyPI](https://img.shields.io/pypi/v/openbox-deepagent-sdk-python)](https://pypi.org/project/openbox-deepagent-sdk-python/)
[![Python](https://img.shields.io/pypi/pyversions/openbox-deepagent-sdk-python)](https://pypi.org/project/openbox-deepagent-sdk-python/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Add real-time governance to any [DeepAgents](https://github.com/langchain-ai/deepagents) application — powered by [OpenBox](https://openbox.ai).

This package extends [`openbox-langgraph-sdk-python`](https://pypi.org/project/openbox-langgraph-sdk-python/) with three things DeepAgents specifically needs: **per-subagent policy targeting** (govern the `writer` subagent differently from `researcher`), **HITL conflict detection** (prevent clashes with DeepAgents' own `interrupt_on`), and **built-in `a2a` tool classification** for subagent dispatches.

> **New to OpenBox?** Start with the [`openbox-langgraph-sdk-python` README](https://github.com/OpenBox-AI/openbox-langgraph-sdk-python). It covers policies, guardrails, HITL, error handling, and debugging. This document covers only what's different or additional for DeepAgents.

---

## Table of Contents

- [Architecture](#architecture)
- [How DeepAgents governance works](#how-deepagents-governance-works)
- [Installation](#installation)
- [Quickstart](#quickstart)
- [Configuration reference](#configuration-reference)
- [Governance features](#governance-features)
  - [Policies (OPA / Rego)](#policies-opa--rego)
  - [Per-subagent policies](#per-subagent-policies)
  - [Guardrails](#guardrails)
  - [Human-in-the-loop (HITL)](#human-in-the-loop-hitl)
  - [Behavior Rules (AGE)](#behavior-rules-age)
  - [Tool classification](#tool-classification)
- [Error handling](#error-handling)
- [Advanced usage](#advanced-usage)
- [Known limitations](#known-limitations)
- [Debugging](#debugging)
- [Contributing](#contributing)

---

## Architecture

The SDK implements LangChain's `AgentMiddleware` interface, hooking into the agent lifecycle at four points:

```
invoke() → abefore_agent  (SignalReceived → WorkflowStarted → pre-screen guardrails,
                             each verdict enforced before the agent runs)
         → awrap_model_call (LLMStarted → PII redaction → model → LLMCompleted)
         → awrap_tool_call  (ToolStarted → tool execution, hooks governed → ToolCompleted)
         → aafter_agent     (WorkflowCompleted)
```

### Core modules

| Module | Purpose |
|---|---|
| `middleware_factory.py` | `create_openbox_middleware()` factory — validates API key, sets global config, returns `OpenBoxMiddleware` |
| `middleware.py` | `OpenBoxMiddleware` class — sync/async hooks, hook runtime setup, sync-to-async bridge |
| `middleware_hooks.py` | Stateless hook implementations — governance event construction, PII redaction, approval waits |
| `subagent_resolver.py` | Subagent detection — extracts `subagent_type` from `task` tool args, HITL conflict detection |

### Key design decisions

- **Per-turn state**: `abefore_agent` writes the turn's `workflow_id`, `run_id` and pre-screen into a private agent-state key (`openbox_turn`). Every later hook reads them from the state of its own invocation, so concurrent turns on one compiled agent never share them. The key never goes to or comes back from a DeepAgents subagent.
- **Pre-screen optimization**: The first `LLMStarted` fires in `abefore_agent` on the text of every human message. `awrap_model_call` reuses its verdict for the first LLM call only when that call sends exactly the pre-screened text; any other call sends, and enforces, its own `LLMStarted`.
- **Tool classification**: `_resolve_tool_type()` checks `tool_type_map` first, falls back to `"a2a"` for subagent tools, and appends an `__openbox` sentinel to `activity_input` for Rego policy targeting.
- **Hook governance**: HTTP, database and file calls are governed by the base SDK's (`openbox-sdk-python`) instrumentation, set up the same way as in the LangGraph handler, once per process (see [Known limitations](#one-hook-runtime-per-process)). Each tool and model call runs with its activity bound, so a hook inside it (including inside a subagent's `task` call) is evaluated as part of that activity, with the same `activity_input` as its `ToolStarted`. A hook's `REQUIRE_APPROVAL` waits inside the call, which then continues: the tool is never re-run.
- **Sync mode**: When `invoke()` (not `ainvoke()`) is used, governance calls switch to sync `httpx.Client` via `evaluate_event_sync()` to avoid context cancellation from `asyncio.run()` teardown.

### Dependency on openbox-langgraph-sdk-python

Heavy dependency — imports `GovernanceClient`, `GovernanceConfig`, `create_core_runtime`, `build_activity_context`, `telemetry_only`, `enforce_verdict`, `poll_until_decision`, all error types, and `LangChainGovernanceEvent`, plus `activity_scope` from `openbox-sdk-python`. Changes to that package's internals directly affect this one. Lifecycle events (`SignalReceived`, `WorkflowStarted`, tool and LLM starts and completions, approval polls) go through its `GovernanceClient`; hook evaluations go through `openbox-sdk-python`'s `EvaluationClient`. Both apply Core's refusal, retry and verdict rules (see [Error handling](#error-handling)).

---

## How DeepAgents governance works

DeepAgents dispatches subagents through the built-in `task` tool:

```python
task(description="Research quantum computing", subagent_type="researcher")
task(description="Write a technical report", subagent_type="writer")
```

The problem: subagents execute *inside* the `task` tool body, so their internal events are invisible to the outer LangGraph event stream. Only the `task` tool's start event is observable.

The SDK solves this by reading `subagent_type` from the `task` input before the call executes and embedding it as `__openbox` metadata in the governance event. Your Rego policy then has a clean, explicit handle to target specific subagent types:

```
Your agent                    SDK                           OpenBox Core
──────────                    ───                           ───────────
task(subagent_type="writer")
  │
  └─ wrap_tool_call ────────► ToolStarted                   Policy engine
                              activity_type="task"    ───► input.activity_type == "task"
                              activity_input=[                some item in input.activity_input
                                {description, subagent_type},  item["__openbox"].subagent_name
                                {__openbox: {                    == "writer"
                                  tool_type: "a2a",         ◄─── REQUIRE_APPROVAL
                                  subagent_name: "writer"
                                }}
                              ]
                                    ↑
                              enforce verdict
                              (block / pause for HITL approval)
```

Your graph code is untouched.

---

## Installation

```bash
pip install openbox-deepagent-sdk-python
```

**Requirements:** Python 3.11+, `openbox-langgraph-sdk-python >= 1.3.0`, `openbox-sdk-python >= 1.5.0`, `langchain >= 0.3.0`, `langgraph >= 0.2`

---

## Quickstart

### 1. Create an agent in the dashboard

Sign in to [platform.openbox.ai](https://platform.openbox.ai), create an agent named `"ResearchBot"`, and copy your API key plus DID credentials.

### 2. Export credentials

```bash
export OPENBOX_URL="https://core.openbox.ai"
export OPENBOX_API_KEY="obx_live_..."
export OPENBOX_AGENT_DID="did:aip:..."
export OPENBOX_AGENT_PRIVATE_KEY="..."
```

### 3. Add OpenBox middleware to your agent

```python
import os
import asyncio
from deepagents import create_deep_agent
from langchain.chat_models import init_chat_model
from openbox_deepagent import create_openbox_middleware

# Create governance middleware
middleware = create_openbox_middleware(
    api_url=os.environ["OPENBOX_URL"],
    api_key=os.environ["OPENBOX_API_KEY"],
    agent_did=os.environ["OPENBOX_AGENT_DID"],
    agent_private_key=os.environ["OPENBOX_AGENT_PRIVATE_KEY"],
    agent_name="ResearchBot",       # must match the agent name in your dashboard
    known_subagents=["researcher", "analyst", "writer", "general-purpose"],
    tool_type_map={"search_web": "http", "export_data": "http"},
)

# Inject middleware into your DeepAgents graph — no wrapper needed
# IMPORTANT: do NOT pass interrupt_on if using OpenBox HITL (see HITL section)
agent = create_deep_agent(
    model=init_chat_model("openai:gpt-4o-mini", temperature=0),
    tools=[search_web, write_report, export_data],
    subagents=[
        {"name": "researcher", "description": "Web research.",
         "system_prompt": "You are a research assistant.", "tools": [search_web]},
        {"name": "writer", "description": "Drafting reports.",
         "system_prompt": "You are a professional writer.", "tools": [write_report]},
    ],
    middleware=[middleware],  # <-- governance injected here
)

async def main():
    result = await agent.ainvoke(
        {"messages": [{"role": "user", "content": "Research recent LangGraph papers"}]},
        config={"configurable": {"thread_id": "session-001"}},
    )
    print(result["messages"][-1].content)

asyncio.run(main())
```

---

## Configuration reference

`create_openbox_middleware()` accepts the following keyword arguments (an unknown one is ignored with a warning):

| Parameter | Type | Default | Description |
|---|---|---|---|
| `api_url` | `str` | **required** | Base URL of your OpenBox Core instance |
| `api_key` | `str` | **required** | API key (`obx_live_*` or `obx_test_*`) |
| `agent_did` | `str` | `OPENBOX_AGENT_DID` | Agent DID used to sign governance requests |
| `agent_private_key` | `str` | `OPENBOX_AGENT_PRIVATE_KEY` | Base64 raw Ed25519 private key seed for the agent DID |
| `agent_name` | `str` | `None` | Agent name as configured in the dashboard. Used as `workflow_type` on all governance events — **must match exactly** for policies and Behavior Rules to fire |
| `known_subagents` | `list[str]` | `["general-purpose"]` | Subagent names from `create_deep_agent(subagents=[...])`. Always include `"general-purpose"` if the default subagent is active |
| `validate` | `bool` | `True` | Validate API key against server on startup |
| `on_api_error` | `str` | `"fail_open"` | `"fail_open"` (allow on error) or `"fail_closed"` (block on error) |
| `governance_timeout` | `float` | `30.0` | HTTP timeout in seconds for governance calls |
| `session_id` | `str` | `None` | Optional session identifier |
| `send_chain_start_event` | `bool` | `True` | Send `WorkflowStarted` event |
| `send_chain_end_event` | `bool` | `True` | Send `WorkflowCompleted` event (`WorkflowFailed` for a turn stopped before the agent ran; a governance stop is raised either way) |
| `send_llm_start_event` | `bool` | `True` | Send `LLMStarted` event (enables prompt guardrails + PII redaction) |
| `send_llm_end_event` | `bool` | `True` | Send `LLMCompleted` event |
| `send_tool_start_event` | `bool` | `True` | Send `ToolStarted` event |
| `send_tool_end_event` | `bool` | `True` | Send `ToolCompleted` event |
| `tool_type_map` | `dict[str, str]` | `{}` | Map tool names to semantic types for classification |
| `skip_tool_types` | `set[str]` | `set()` | Tool names to skip governance for entirely, including the HTTP, database and file calls they make |
| `sqlalchemy_engine` | `Engine` | `None` | Accepted for compatibility; no longer needed (see [Database governance](#database-governance)) |
| `hitl` | `dict \| HITLConfig` | `None` | Approval waits: `poll_interval_ms` (default `5000`), `max_wait_ms` (optional hard cap; ends the wait fail-closed), `enabled` (default `True`; `False` rejects every `REQUIRE_APPROVAL` without waiting) |

---

## Governance features

### Policies (OPA / Rego)

Policies live in the OpenBox dashboard and are written in [Rego](https://www.openpolicyagent.org/docs/latest/policy-language/). Before every tool call the SDK sends a `ToolStarted` event — your policy evaluates the payload and returns a decision.

**Fields available in `input`:**

| Field | Type | Description |
|---|---|---|
| `input.event_type` | `string` | `"ToolStarted"`, `"ToolCompleted"`, `"LLMStarted"`, etc. |
| `input.activity_type` | `string` | Tool name (e.g. `"search_web"`, `"task"`) |
| `input.activity_input` | `array` | Tool arguments + optional `__openbox` metadata |
| `input.workflow_type` | `string` | Your `agent_name` |
| `input.workflow_id` | `string` | Session workflow ID |
| `input.trust_tier` | `int` | Agent trust tier (1–4) from dashboard |
| `input.hook_trigger` | `bool` | `true` when event is triggered by an outbound HTTP span |

**Example — block a restricted research topic:**

```rego
package org.openboxai.policy

import future.keywords.if
import future.keywords.in

default result = {"decision": "CONTINUE", "reason": null}

restricted_terms := {"nuclear weapon", "bioweapon", "chemical weapon", "malware synthesis"}

result := {"decision": "BLOCK", "reason": "Search blocked: restricted research topic."} if {
    input.event_type == "ToolStarted"
    input.activity_type == "search_web"
    not input.hook_trigger
    count(input.activity_input) > 0
    entry := input.activity_input[0]
    is_object(entry)
    query := entry.query
    is_string(query)
    some term in restricted_terms
    contains(lower(query), term)
}
```

**Possible decisions:**

| Decision | Effect |
|---|---|
| `CONTINUE` | Tool executes normally |
| `BLOCK` | `GovernanceBlockedError` raised — tool does not execute |
| `REQUIRE_APPROVAL` | Agent pauses; human must approve or reject in dashboard |
| `HALT` | `GovernanceHaltError` raised — session terminated |

> **Always include `not input.hook_trigger`** in `BLOCK` and `REQUIRE_APPROVAL` rules. When a tool makes an outbound HTTP call, the SDK fires a second event with `hook_trigger: true`. Without this guard, the rule fires once for the tool call and once for every HTTP request it makes.

---

### Per-subagent policies

All subagent dispatches share the same `activity_type: "task"` — so a rule matching on `activity_type` can't distinguish a `writer` dispatch from a `researcher` one. The SDK appends a `__openbox` sentinel to `activity_input` to give your Rego policy that handle:

```json
"activity_input": [
  {
    "description": "Write a report on AI safety",
    "subagent_type": "writer"
  },
  {
    "__openbox": {
      "tool_type": "a2a",
      "subagent_name": "writer"
    }
  }
]
```

OpenBox Core forwards `activity_input` to OPA unchanged — **no Core changes needed**.

**Target a specific subagent:**

```rego
# All tasks dispatched to the writer subagent require human approval
result := {"decision": "REQUIRE_APPROVAL", "reason": "Writer subagent tasks require approval."} if {
    input.event_type == "ToolStarted"
    input.activity_type == "task"
    not input.hook_trigger
    some item in input.activity_input
    meta := item["__openbox"]
    meta.subagent_name == "writer"
}
```

**Target all subagent dispatches (any type):**

```rego
result := {"decision": "BLOCK", "reason": "Subagent calls disabled outside business hours."} if {
    input.event_type == "ToolStarted"
    input.activity_type == "task"
    not input.hook_trigger
    some item in input.activity_input
    item["__openbox"].tool_type == "a2a"
    # ... add time-based condition
}
```

> `subagent_name` is extracted from the `task` tool's `subagent_type` field automatically. If it's missing, the SDK falls back to `"general-purpose"` and logs a warning when `OPENBOX_DEBUG=1` is set.

---

### Guardrails

Guardrails screen LLM prompts before the model sees them. Configure them per agent in the dashboard.

Before each `ainvoke`, the SDK sends the user's message as an `LLMStarted` event to Core:

- **PII redaction** — matched fields are redacted in-place. The original text never reaches the model.
- **Content block** — `GuardrailsValidationError` is raised and the session halts before the graph starts.

Supported guardrail types:

| Type | ID | What it detects |
|---|---|---|
| PII detection | `1` | Names, emails, phone numbers, SSNs, credit cards |
| Content filter | `2` | Harmful or unsafe content categories |
| Toxicity | `3` | Toxic language |
| Ban words | `4` | Custom word/phrase blocklist |

> The SDK automatically skips governance for LLM calls with empty prompts (e.g. subagent-internal LLM calls with only system/tool messages), preventing guardrail parse errors.

---

### Human-in-the-loop (HITL)

When a policy returns `REQUIRE_APPROVAL`, the agent pauses and polls OpenBox until a human approves or rejects from the dashboard. The SDK handles this automatically — no additional configuration needed beyond the policy.

**On approval:** tool or subagent execution continues normally.
**On rejection:** `ApprovalRejectedError` is raised → re-raised as `GovernanceHaltError`.
**On expiry:** `ApprovalExpiredError` is raised → re-raised as `GovernanceHaltError`.

**At the start of a turn:** the `SignalReceived` (the user prompt), `WorkflowStarted` and pre-screen `LLMStarted` verdicts are enforced before the agent runs. `BLOCK` and `HALT` stop the turn. A `REQUIRE_APPROVAL` waits there, before any model or tool call; an approval resumes the same turn once, and a rejection or expiry raises `GovernanceHaltError`. The pre-screen reads every human message of the turn's state, not only the last one. On a thread with saved history (a checkpointer) that includes earlier turns, so a prompt that was blocked stays in the thread and blocks every later turn on it: fail-closed by design, since the model would otherwise receive the blocked text again with the history. Continue on a new thread, or remove the blocked message from the thread's history. The prompt's text is read from multimodal content and from a `ChatMessage` with a `user` role too; a prompt with no text (an image only) sends the agent state as the `SignalReceived` input instead. When a turn stops at or after `WorkflowStarted` (including a refusal of `WorkflowStarted` itself), the SDK sends a closing `WorkflowFailed` (so Core records the session as failed, blocked or halted, not completed); if Core cannot take it, a warning is logged and the stop is still raised.

**During the turn:** each model call's `LLMStarted` is enforced before the model is called, including a call with no human text (it is sent with an empty prompt). A hook's `REQUIRE_APPROVAL` (an HTTP, database or file call inside a tool, a model call or a subagent's `task` call) waits inside that call and continues it after the approval, so work the tool did before the gated call is not repeated. Each hook that needs approval gets its own approval cycle. A rejection or expiry raises `GovernanceHaltError`. A blocking HTTP call made directly inside an `async` tool cannot wait on the event loop: it fails closed with `OpenBoxConfigError`; use the client's async API or `asyncio.to_thread`.

#### Conflict with DeepAgents `interrupt_on`

DeepAgents has its own interrupt mechanism via `interrupt_on` (`HumanInTheLoopMiddleware`). Using both OpenBox HITL and `interrupt_on` simultaneously causes double-pausing and unpredictable execution.

If you want OpenBox to own HITL (which gives you the full dashboard + audit trail), remove `interrupt_on`:

```python
# OpenBox owns HITL
agent = create_deep_agent(model="gpt-4o-mini", tools=[...], subagents=[...])

# conflict — don't do this
agent = create_deep_agent(model="gpt-4o-mini", tools=[...], interrupt_on=["task"])
```

---

### Behavior Rules (AGE)

> **Read [Known Limitations — Behavior Rules](#behavior-rules-count-task-dispatches-not-subagent-internal-tool-calls) before setting these up.** The semantics are materially different from the Temporal SDK, especially for DeepAgents.

Behavior Rules detect patterns across tool call sequences within a session — rate limits, unusual sequences, repeated high-risk dispatches. They're configured in the dashboard and enforced by the OpenBox Activity Governance Engine (AGE).

The SDK instruments HTTP clients when the first middleware in the process is created. An HTTP call made inside a tool call, a model call or a subagent's `task` call is sent to Core as a hook evaluation of that activity, including a call the tool offloads with `asyncio.to_thread` or `loop.run_in_executor(None, ...)`. These are **not** governed: calls in a thread the tool starts itself (`threading.Thread`, its own `ThreadPoolExecutor`), calls in a tool listed in `skip_tool_types`, and calls made outside any tool or model call.

---

### Tool classification

Map your non-subagent tools to semantic types so your Rego policies can target whole categories instead of listing every tool name.

```python
middleware = create_openbox_middleware(
    api_url=os.environ["OPENBOX_URL"],
    api_key=os.environ["OPENBOX_API_KEY"],
    agent_name="ResearchBot",
    known_subagents=["researcher", "writer", "general-purpose"],
    tool_type_map={
        "search_web": "http",
        "export_data": "http",
        "query_db":    "database",
    },
)
```

**Supported `tool_type` values:** `"http"`, `"database"`, `"builtin"`, `"a2a"`

> `"a2a"` is set automatically on every `task` call when `subagent_name` is resolved. Don't add `"task"` to `tool_type_map`.

When a type is set, the SDK appends an `__openbox` sentinel to `activity_input`:

```json
{"__openbox": {"tool_type": "http"}}
```

Rego can match on it:

```rego
result := {"decision": "REQUIRE_APPROVAL", "reason": "HTTP calls require approval."} if {
    input.event_type == "ToolStarted"
    not input.hook_trigger
    some item in input.activity_input
    item["__openbox"].tool_type == "http"
}
```

---

### Database governance

The SDK instruments database operations via automatic tracing. Supported libraries: psycopg2, asyncpg, mysql, pymysql, sqlite3, pymongo, redis, sqlalchemy.

Install the instrumentation package for your database:

```bash
pip install opentelemetry-instrumentation-sqlite3      # SQLite
pip install opentelemetry-instrumentation-psycopg2     # PostgreSQL
pip install opentelemetry-instrumentation-sqlalchemy    # SQLAlchemy ORM
```

SQLAlchemy is governed for every `Engine`, including engines created **before** `create_openbox_middleware()` (for example `SQLDatabase.from_uri()`), so the order does not matter. The `sqlalchemy_engine=` option is still accepted but no longer needed.

---

## Error handling

All governance exceptions are importable from `openbox_deepagent`:

```python
from openbox_deepagent import (
    GovernanceBlockedError,
    GovernanceHaltError,
    GuardrailsValidationError,
    ApprovalRejectedError,
    ApprovalExpiredError,
)

try:
    result = await agent.ainvoke({"messages": [...]}, config=...)
except GovernanceBlockedError as e:
    # Policy returned BLOCK — tool or subagent dispatch did not execute
    print(f"Blocked: {e}")
except GovernanceHaltError as e:
    # Policy returned HALT, or a HITL decision was rejected/expired
    print(f"Session halted: {e}")
except GuardrailsValidationError as e:
    # Guardrail fired on the user prompt — graph never started
    print(f"Guardrail: {e}")
except ApprovalRejectedError as e:
    print(f"Rejected by reviewer: {e}")
except ApprovalExpiredError as e:
    print(f"HITL expired: {e}")
```

| Exception | Raised when |
|---|---|
| `GovernanceBlockedError` | Policy returned `BLOCK` |
| `GovernanceHaltError` | Policy returned `HALT`, or a HITL decision was rejected or expired |
| `GuardrailsValidationError` | A guardrail fired on the user prompt |
| `ApprovalRejectedError` | A human explicitly rejected a `REQUIRE_APPROVAL` decision |
| `ApprovalExpiredError` | HITL approval expired server-side |
| `OpenBoxAuthError` | API key is invalid or unauthorized |

**When Core refuses or cannot answer.** These rules come from `openbox-langgraph-sdk-python` (lifecycle events) and `openbox-sdk-python` (hook evaluations), which send every governance request:
- A refusal (HTTP 401, 402 or 403, or a body with `refusal: true`) always blocks with `GovernanceBlockedError`, whatever `on_api_error` says, and is not retried. The error carries Core's message and reason, and the upgrade link when Core sends one.
- A 2xx reply with no valid verdict blocks under every `on_api_error`.
- A failure to obtain or attach credentials blocks.
- An outage (5xx, timeout, network error) is retried within the timeout, then follows `on_api_error`. Every `fail_open` continuation is logged at ERROR.

---

## Advanced usage

### Multi-turn sessions

Use a stable `thread_id` across turns. The SDK generates a fresh `workflow_id` per call internally (`<thread_id>-<8 hex>`) — your code just passes the same `thread_id`:

```python
config = {"configurable": {"thread_id": "user-42-session-7"}}

await agent.ainvoke(
    {"messages": [{"role": "user", "content": "Research LangGraph"}]},
    config=config,
)
await agent.ainvoke(
    {"messages": [{"role": "user", "content": "Now write a report on it"}]},
    config=config,
)
```

### Inspecting registered subagents

```python
print(middleware.get_known_subagents())
# ['analyst', 'general-purpose', 'researcher', 'writer']
```

### `fail_closed` mode

```python
middleware = create_openbox_middleware(
    api_url=os.environ["OPENBOX_URL"],
    api_key=os.environ["OPENBOX_API_KEY"],
    agent_name="ResearchBot",
    on_api_error="fail_closed",
)
```

### Sync mode

The middleware supports both `ainvoke()` (async) and `invoke()` (sync). When using sync mode, governance calls automatically use sync `httpx.Client` and a cached thread pool to avoid `asyncio.run()` teardown issues. Sync tools and model calls run in a worker thread with a copy of the caller's context, so a hook approval inside them can wait. See [Sync mode inside a running event loop](#sync-mode-inside-a-running-event-loop).

```python
# Async (preferred)
result = await agent.ainvoke({"messages": [...]}, config=config)

# Sync (also supported)
result = agent.invoke({"messages": [...]}, config=config)
```

---

## Known limitations

These constraints come from how DeepAgents and LangGraph work at runtime. The base limitations are covered in the [openbox-langgraph-sdk-python README](https://github.com/OpenBox-AI/openbox-langgraph-sdk-python). These are the DeepAgents-specific additions.

### Subagent internals are invisible to governance

Subagents execute *inside* the `task` tool body via `subagent.invoke()`. Their internal tool calls and LLM calls are not surfaced in the outer event stream. From the governance layer, the `task` call is a single atomic unit.

**What this means concretely:**
- A `search_web` call made by the `researcher` subagent is not a separate `ToolStarted` event — you cannot write a Rego policy that targets it
- You cannot apply HITL to a tool call a subagent makes — only to the `task` dispatch itself
- The `ToolCompleted` for `task` carries the final output, but not a breakdown of what the subagent did internally

**What you can govern:**
- Whether a specific subagent type is dispatched at all (`BLOCK` / `REQUIRE_APPROVAL` on `activity_type == "task"` with `subagent_name` matching)
- Patterns in how many times each subagent type is dispatched per session

**Workaround:** If you need to govern a specific tool call regardless of which subagent triggers it, add it to the outer agent's tool list as well. The outer agent's tool calls are fully governed.

---

### Behavior Rules count task dispatches, not subagent-internal tool calls

The AGE sees `task(subagent_type="researcher")` as one `ToolStarted` + one `ToolCompleted`. The researcher then calling `search_web` five times internally is invisible.

A rule like "block if `search_web` exceeds 10 calls per session" only counts direct `search_web` calls from the outer agent — not from subagents.

**What works reliably for DeepAgents:**
- Rate-limiting `task` dispatches per subagent type (e.g. researcher called more than 5 times)
- Rate-limiting total subagent dispatches
- Detecting unusual outer-agent tool sequences

---

### Behavior Rules don't span `ainvoke` calls

Each `ainvoke` is a separate governance session with a new `workflow_id`. Behavior Rules track patterns **within a single invocation only**. Cross-turn pattern detection is not yet supported.

---

### One hook runtime per process

The base SDK keeps a single active hook runtime per process, so every `OpenBoxMiddleware` in a process shares one. Building a middleware whose Core URL, API key, timeout, identity or `on_api_error` differs from the one already armed raises `OpenBoxConfigError`: its hooks would otherwise be evaluated with the other middleware's settings. `create_openbox_graph_handler` arms its own runtime, so do not use it and the middleware in the same process. Hook approvals poll at the `hitl` interval of the middleware that built the runtime.

---

### Sync mode inside a running event loop

When `invoke()` is called from a thread that already runs an event loop (a notebook, an async web framework), the middleware runs each governance step on a one-worker thread pool and blocks the caller until it returns. An entry `REQUIRE_APPROVAL` therefore blocks that event loop, and every other sync turn of the same middleware, until the decision. Use `ainvoke()` there.

---

### PII redaction with several human messages

A model call's prompt is the text of every human message it sends, joined with newlines; on a thread with saved history (a checkpointer) that includes the earlier turns. A guardrail's redacted prompt is split back per message and each message whose text changed is rewritten with its own redacted text, in place (so a checkpointed thread keeps the redacted text). Messages Core did not change are left as they are, and history is never joined into one message. When the redacted prompt cannot be split back (several messages changed and the redaction removed or added line breaks), the model call is blocked with `GovernanceBlockedError` rather than sent unredacted.

---

## Debugging

```bash
OPENBOX_DEBUG=1 python agent.py
```

This enables debug logging:

```
[OpenBox Debug] governance request: {
  "event_type": "ToolStarted",
  "activity_type": "task",
  "workflow_type": "ResearchBot",
  "activity_input": [
    {"description": "Write a report on AI safety", "subagent_type": "writer"},
    {"__openbox": {"tool_type": "a2a", "subagent_name": "writer"}}
  ],
  "hook_trigger": false
}
[OpenBox Debug] governance response: { "verdict": "require_approval", "reason": "Writer tasks require approval." }
```

**If things aren't working, check for these:**

- `workflow_type` doesn't match your dashboard agent name → policies never fire
- `subagent_name` is `"general-purpose"` when you expected something else → `subagent_type` was missing from the `task` input; look for a `task tool_call missing subagent_type` warning in the debug output
- A rule is double-triggering → you're missing `not input.hook_trigger` in your Rego
- Warning at startup about `known_subagents` → you passed an empty list; include at least `["general-purpose"]`

---

## Contributing

Contributions are welcome! Please open an issue before submitting a large pull request.

```bash
git clone https://github.com/OpenBox-AI/openbox-deepagents-sdk-python
cd openbox-deepagents-sdk-python
uv sync --extra dev
uv run pytest tests/ -v
uv run ruff check openbox_deepagent/ tests/
```
