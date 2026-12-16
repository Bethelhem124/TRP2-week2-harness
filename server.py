"""Front door of the delivery harness: an MCP server implementing Sim Hours' Factory contract v1.

Tools: describe, submit_order, order_status, deliver.
Every call from Sim Hours is checked: Authorization: Bearer <secret> and
X-SimHours-Signature: t=<unix>,v1=<hex HMAC-SHA256 of "<t>.<raw body>"> (keyed with the secret).

Run:  SIMHOURS_SECRET=... uv run python server.py      (listens on $PORT, default 8000)
"""
import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

SECRET = os.environ.get("SIMHOURS_SECRET", "")  # empty = no auth (local testing only)
DB_PATH = os.environ.get("HARNESS_DB", "data/harness.db")
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

# ---------- storage (sqlite: survives restarts; one lock = one writer at a time) ----------
_lock = threading.Lock()
_db = sqlite3.connect(DB_PATH, check_same_thread=False)
_db.executescript("""
CREATE TABLE IF NOT EXISTS orders (order_id TEXT PRIMARY KEY, product_id TEXT, state TEXT, stage TEXT,
                                   note TEXT, release TEXT, body TEXT, created REAL);
CREATE TABLE IF NOT EXISTS deliveries (product_id TEXT, request_id TEXT, result TEXT, served_at REAL,
                                       PRIMARY KEY (product_id, request_id));
""")


def _q(sql, args=()):
    with _lock:
        cur = _db.execute(sql, args)
        _db.commit()
        return cur.fetchall()


# ---------- the MCP server and its four tools ----------
mcp = MCPServer(name="bethelhem-delivery-harness", version="0.1.0")


@mcp.tool()
def describe() -> dict:
    """Who this harness is (Factory contract v1)."""
    return {
        "contract_version": "1",
        "name": "bethelhem-delivery-harness",
        "version": "0.1.0",
        "repo_url": os.environ.get("HARNESS_REPO_URL", ""),
        "harnesses": ["pi"],
        "models": ["google/gemini-3.1-flash-lite"],
    }


@mcp.tool()
def submit_order(order_id: str, run_id: str, kind: str, client_name: str, request_text: str,
                 world: dict, virtual_now: str, product_id: str | None = None,
                 model_gateway: dict | None = None) -> dict:
    """Accept an order (new_product or change). Same order_id twice = one order. Work continues in the background."""
    existing = _q("SELECT product_id FROM orders WHERE order_id=?", (order_id,))
    if existing:
        return {"accepted": True, "product_id": existing[0][0], "message": "already accepted"}
    pid = product_id or f"prod-{order_id}"
    body = json.dumps({"order_id": order_id, "run_id": run_id, "kind": kind, "client_name": client_name,
                       "request_text": request_text, "world": world, "virtual_now": virtual_now,
                       "product_id": pid, "model_gateway": model_gateway})
    _q("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?)",
       (order_id, pid, "queued", "accepted", "", None, body, time.time()))
    # Step 2 will start the background work here (discovery -> build -> deploy).
    return {"accepted": True, "product_id": pid, "message": "order queued"}


@mcp.tool()
def order_status(order_id: str) -> dict:
    """State of an order: queued, discovering, building, testing, deploying, live, failed."""
    rows = _q("SELECT state, stage, note, release FROM orders WHERE order_id=?", (order_id,))
    if not rows:
        return {"state": "failed", "stage": "unknown", "note": "no such order", "release": None}
    state, stage, note, release = rows[0]
    return {"state": state, "stage": stage, "note": note, "release": json.loads(release) if release else None}


@mcp.tool()
def deliver(product_id: str, request_id: str, kind: str, virtual_now: str, payload: dict) -> dict:
    """Pass one live request to the product's live version. Same request_id twice returns the first result."""
    first = _q("SELECT result FROM deliveries WHERE product_id=? AND request_id=?", (product_id, request_id))
    if first:
        return json.loads(first[0][0])
    # Step 3 will route this to the app's live version. For now: answer, and remember the answer.
    result = {"request_id": request_id, "status": "rejected", "served_by_version": "none",
              "summary": "no app is live yet"}
    _q("INSERT OR IGNORE INTO deliveries VALUES (?,?,?,?)", (product_id, request_id, json.dumps(result), time.time()))
    return json.loads(_q("SELECT result FROM deliveries WHERE product_id=? AND request_id=?",
                         (product_id, request_id))[0][0])


# ---------- auth: bearer + HMAC signature over the raw body ----------
class SimHoursAuth:
    """ASGI middleware: rejects calls without the right bearer token and a fresh, valid signature."""

    def __init__(self, app, secret: str, max_age_s: int = 300):
        self.app, self.secret, self.max_age_s = app, secret, max_age_s

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.secret or scope.get("path") == "/healthz":
            return await self.app(scope, receive, send)
        body, more = b"", True
        while more:
            msg = await receive()
            body += msg.get("body", b"")
            more = msg.get("more_body", False)
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        if not self._ok(headers, body):
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json")]})
            return await send({"type": "http.response.body", "body": b'{"error":"unauthorized"}'})
        sent = False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        return await self.app(scope, replay, send)

    def _ok(self, h: dict, body: bytes) -> bool:
        if h.get("authorization", "") != f"Bearer {self.secret}":
            return False
        sig = h.get("x-simhours-signature", "")
        if not sig:  # GET/DELETE session calls may carry no body signature
            return not body
        parts = dict(p.split("=", 1) for p in sig.split(",") if "=" in p)
        try:
            t = int(parts.get("t", "0"))
        except ValueError:
            return False
        if abs(time.time() - t) > self.max_age_s:
            return False
        want = hmac.new(self.secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(want, parts.get("v1", ""))


# ---------- the web app ----------
def build_app():
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

    from starlette.responses import PlainTextResponse
    from starlette.routing import Route
    app.router.routes.append(Route("/healthz", lambda r: PlainTextResponse("ok")))
    return SimHoursAuth(app, SECRET)


if __name__ == "__main__":
    uvicorn.run(build_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
