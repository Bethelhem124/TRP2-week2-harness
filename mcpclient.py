"""A tiny MCP client over Streamable HTTP, written by hand so every step is visible.

MCP is JSON-RPC 2.0 over HTTP POST:
  1. "initialize" (the server may answer with an Mcp-Session-Id header we must send back),
  2. "notifications/initialized",
  3. "tools/list" and "tools/call".
A response is either plain JSON or a Server-Sent-Events stream whose "data:" lines hold the JSON.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import random

import httpx

PROTOCOL = "2025-06-18"


class MCPError(Exception):
    def __init__(self, message: str, status: int | None = None, data=None, retry_after: float | None = None):
        super().__init__(message)
        self.status, self.data, self.retry_after = status, data, retry_after


def backoff(attempt: int, err=None) -> float:
    """How long to wait before retry number `attempt` (1, 2, 3...): 1, 2, 4, 8, 16, 30 s plus a little randomness,
    or the server's Retry-After when it sends one (lead tutor's tip: no instant retry loops)."""
    ra = getattr(err, "retry_after", None)
    if ra:
        return min(float(ra), 60.0) + random.uniform(0, 1)
    return min(2 ** (attempt - 1), 30) * random.uniform(0.8, 1.3)


def run_is_over(err) -> bool:
    """A closed run: its token answers 401/403 or says expired. Stop calling with it."""
    msg = str(err).lower()
    return getattr(err, "status", None) in (401, 403) or any(s in msg for s in ("expired", "run_ended", "run ended",
                                                                                "run_closed", "run is closed", "unauthorized"))


class MCPClient:
    def __init__(self, url: str, token: str, timeout: float = 30.0, name: str = "bethelhem-harness"):
        self.url, self.token, self.name = url, token, name
        self.session_id: str | None = None
        self._ids = itertools.count(1)
        self._http = httpx.AsyncClient(timeout=timeout)
        self._init_lock = asyncio.Lock()
        self._ready = False

    def _headers(self) -> dict:
        h = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
             "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": PROTOCOL}
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        return h

    async def _post(self, payload: dict) -> dict | None:
        r = await self._http.post(self.url, json=payload, headers=self._headers())
        if "mcp-session-id" in r.headers:
            self.session_id = r.headers["mcp-session-id"]
        if r.status_code >= 400:
            ra = r.headers.get("retry-after")
            try:
                ra = float(ra) if ra else None
            except ValueError:
                ra = None
            raise MCPError(f"HTTP {r.status_code}: {r.text[:300]}", r.status_code, retry_after=ra)
        if "id" not in payload:            # a notification has no answer
            return None
        if r.headers.get("content-type", "").startswith("text/event-stream"):
            msg = None
            for line in r.text.splitlines():
                if line.startswith("data:"):
                    data = json.loads(line[5:].strip())
                    if data.get("id") == payload["id"]:
                        msg = data
            if msg is None:
                raise MCPError("no answer in event stream")
        else:
            msg = r.json()
        if "error" in msg:
            raise MCPError(msg["error"].get("message", "error"), data=msg["error"])
        return msg["result"]

    async def ensure_ready(self):
        async with self._init_lock:
            if self._ready:
                return
            await self._post({"jsonrpc": "2.0", "id": next(self._ids), "method": "initialize",
                              "params": {"protocolVersion": PROTOCOL, "capabilities": {},
                                         "clientInfo": {"name": self.name, "version": "0.1.0"}}})
            await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self._ready = True

    async def list_tools(self) -> list[dict]:
        await self.ensure_ready()
        res = await self._post({"jsonrpc": "2.0", "id": next(self._ids), "method": "tools/list", "params": {}})
        return res.get("tools", [])

    async def call(self, tool: str, args: dict | None = None):
        """Call a tool and return its result as Python data (structuredContent, else the JSON in its text)."""
        await self.ensure_ready()
        try:
            res = await self._post({"jsonrpc": "2.0", "id": next(self._ids), "method": "tools/call",
                                    "params": {"name": tool, "arguments": args or {}}})
        except MCPError as e:
            if e.status in (400, 404) and self.session_id:   # session expired: start a new one once
                self._ready, self.session_id = False, None
                await self.ensure_ready()
                res = await self._post({"jsonrpc": "2.0", "id": next(self._ids), "method": "tools/call",
                                        "params": {"name": tool, "arguments": args or {}}})
            else:
                raise
        data = res.get("structuredContent")
        if data is None:
            text = "".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
            try:
                data = json.loads(text) if text else {}
            except json.JSONDecodeError:
                data = {"text": text}
        if res.get("isError"):
            raise MCPError(f"{tool} failed: {json.dumps(data)[:300]}", data=data)
        return data

    async def close(self):
        await self._http.aclose()
