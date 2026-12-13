"""Factory for creating configured OpenBoxMiddleware instances.

Usage:
    middleware = create_openbox_middleware(
        api_url=os.environ["OPENBOX_URL"],
        api_key=os.environ["OPENBOX_API_KEY"],
        agent_name="ResearchBot",
        known_subagents=["researcher", "writer"],
    )
    agent = create_deep_agent(
        model=init_chat_model("openai:gpt-4o-mini"),
        middleware=[middleware],
        tools=[...],
    )
    result = await agent.ainvoke({"messages": [...]})
"""

from __future__ import annotations

import dataclasses
import logging
from typing import Any

from openbox_deepagent.middleware import OpenBoxMiddleware, OpenBoxMiddlewareOptions

_logger = logging.getLogger(__name__)


def create_openbox_middleware(
    *,
    api_url: str,
    api_key: str,
    agent_name: str | None = None,
    agent_did: str | None = None,
    agent_private_key: str | None = None,
    governance_timeout: float = 30.0,
    validate: bool = True,
    known_subagents: list[str] | None = None,
    sqlalchemy_engine: Any = None,
    **kwargs: Any,
) -> OpenBoxMiddleware:
    """Create a configured OpenBoxMiddleware for create_deep_agent(middleware=[...]).

    Validates the API key and sets up global config before returning the middleware.

    Args:
        api_url: Base URL of your OpenBox Core instance.
        api_key: API key in ``obx_live_*`` or ``obx_test_*`` format.
        agent_name: Agent name as configured in the dashboard.
        agent_did: Optional OpenBox agent DID. Falls back to ``OPENBOX_AGENT_DID``.
        agent_private_key: Optional raw Ed25519 private key seed. Falls back to
            ``OPENBOX_AGENT_PRIVATE_KEY``.
        governance_timeout: HTTP timeout in seconds for governance calls (default 30.0).
        validate: If True, validates the API key against the server on startup.
        known_subagents: Subagent names from ``create_deep_agent(subagents=[...])``.
            Defaults to ``["general-purpose"]``.
        sqlalchemy_engine: Accepted for compatibility; no longer needed. DB hook
            governance listens on every SQLAlchemy ``Engine``, including engines
            created before the middleware (e.g. ``SQLDatabase.from_uri()``).
        **kwargs: Additional keyword arguments forwarded to ``OpenBoxMiddlewareOptions``
            (e.g. ``hitl={"poll_interval_ms": 2000, "max_wait_ms": 600000}``). An
            unknown name is ignored with a WARNING.

    Returns:
        A configured ``OpenBoxMiddleware`` ready for injection into create_deep_agent.
    """
    from openbox_langgraph.config import initialize
    initialize(
        api_url=api_url,
        api_key=api_key,
        governance_timeout=governance_timeout,
        validate=validate,
        agent_did=agent_did,
        agent_private_key=agent_private_key,
    )

    valid_fields = {f.name for f in dataclasses.fields(OpenBoxMiddlewareOptions)}
    unknown = sorted(set(kwargs) - valid_fields)
    if unknown:
        _logger.warning("[OpenBox] ignoring unknown middleware options: %s", ", ".join(unknown))
    options = OpenBoxMiddlewareOptions(
        agent_name=agent_name,
        governance_timeout=governance_timeout,
        known_subagents=known_subagents or ["general-purpose"],
        sqlalchemy_engine=sqlalchemy_engine,
        **{k: v for k, v in kwargs.items() if k in valid_fields},
    )
    return OpenBoxMiddleware(options)
