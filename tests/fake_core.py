"""A local stand-in for OpenBox Core, plus a scripted chat model.

The middleware talks to it over real HTTP, through the real governance
client and the real base-SDK hook instrumentation, so tests see what a
customer's agent would do against Core.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

Reply = dict[str, Any] | tuple[int, Any]


class FakeCore:
    """``evaluate`` and ``approval`` decide each reply from the request body.

    A reply is a JSON body (HTTP 200) or ``(status, body)``; a ``str`` body is
    sent as is, so a test can send a malformed one.
    """

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.polls: list[dict[str, Any]] = []
        self.evaluate: Callable[[dict[str, Any]], Reply] = lambda _e: {"verdict": "allow"}
        self.approval: Callable[[dict[str, Any]], Reply] = lambda _p: {"verdict": "allow"}
        core = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                pass

            def do_GET(self) -> None:
                self._send(200, {})

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path.endswith("/governance/evaluate"):
                    core.events.append(body)
                    reply = core.evaluate(body)
                else:
                    core.polls.append(body)
                    reply = core.approval(body)
                status, payload = reply if isinstance(reply, tuple) else (200, reply)
                self._send(status, payload)

            def _send(self, status: int, payload: Any) -> None:
                raw = payload if isinstance(payload, str) else json.dumps(payload)
                data = raw.encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def lifecycle(self) -> list[str]:
        """Event types sent, hook evaluations left out."""
        return [e["event_type"] for e in self.events if not e.get("hook_trigger")]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class ScriptedModel(GenericFakeChatModel):
    """Replies with the given messages in turn; ``bind_tools`` is a no-op.
    Never streams, so a tool-call reply with no text survives event streaming."""

    disable_streaming: bool = True

    def bind_tools(self, tools: Any, **_kwargs: Any) -> ScriptedModel:
        return self


def tool_call_then_answer(tool_name: str, args: dict[str, Any]) -> ScriptedModel:
    return ScriptedModel(messages=iter([
        AIMessage(content="", tool_calls=[{"name": tool_name, "args": args, "id": "call-1"}]),
        AIMessage(content="done"),
    ]))
