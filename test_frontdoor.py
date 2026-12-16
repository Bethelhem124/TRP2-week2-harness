"""Pretend to be Sim Hours: sign calls exactly like it does and call the four tools.
Usage: SIMHOURS_SECRET=... uv run python test_frontdoor.py [http://localhost:8000/mcp]"""
import hashlib, hmac, json, os, sys, time
import httpx

S = os.environ.get("SIMHOURS_SECRET", "")
URL = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000/mcp"

def call(method, params, i):
    body = json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}).encode()
    t = str(int(time.time()))
    sig = hmac.new(S.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    r = httpx.post(URL, content=body, timeout=30, headers={
        "Authorization": f"Bearer {S}", "X-SimHours-Signature": f"t={t},v1={sig}",
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    return r.status_code, r.text[:200]

print("initialize ", call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                          "clientInfo": {"name": "test", "version": "1"}}, 1))
print("describe   ", call("tools/call", {"name": "describe", "arguments": {}}, 2))
d = {"name": "deliver", "arguments": {"product_id": "p1", "request_id": "r1", "kind": "ticket.created",
                                       "virtual_now": "2026-12-14T10:00:00Z", "payload": {}}}
print("deliver #1 ", call("tools/call", d, 3))
print("deliver #2 ", call("tools/call", d, 4), "(must be the same answer)")
