"""The harness process, connected to Sim Hours through the RELAY (no public address needed).

Our harness connects OUT to Sim Hours' relay (an MCP server) and asks "anything for me?":
    endpoint_inbox_next(wait_s=20)  -> one item, or null after 20 s
    endpoint_inbox_ack(message_id)  -> "I've got it" (else it is offered again after 30 s)
    ... handle it: kind = health | probe | call (describe/submit_order/order_status/deliver) | webhook
    endpoint_reply(message_id, output) -> the answer goes back to Sim Hours
Several polls run at once (max 4), so a slow delivery never blocks the others.

Run:  set -a; source ~/.secrets/w2.env; set +a; uv run python relay.py
      (needs SIMHOURS_RELAY_KEY; optional SIMHOURS_URL, default https://simhours.10academy.org)
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import traceback

import contract as c
import factory
from mcpclient import MCPClient, backoff
from refund_desk import app

BASE = os.environ.get("SIMHOURS_URL", "https://simhours.10academy.org").rstrip("/")
RELAY_URL = f"{BASE}/api/mcp/relay"
POLLERS = 2
_background: set[asyncio.Task] = set()


async def _later(order_id: str):
    await asyncio.sleep(2)          # let the reply to submit_order go out first
    await factory.process_order(order_id)


def start_background(order_id: str):
    task = asyncio.get_running_loop().create_task(_later(order_id))
    _background.add(task)
    task.add_done_callback(_background.discard)


def pick(d, *keys, default=None):
    for k in keys:
        if isinstance(d, dict) and k in d and d[k] is not None:
            return d[k]
    return default


async def handle_item(item: dict) -> dict:
    """Turn one relay item into the output Sim Hours expects."""
    kind = pick(item, "kind", "type", default="call")
    body = pick(item, "call", "payload", "body", "request", default=item)
    if kind in ("health", "probe"):
        return c.describe()
    if kind == "webhook":
        # the envelope {type, timestamp, data} may sit in args / envelope / body / payload, or be the item itself
        env = None
        for k in ("args", "envelope", "body", "payload", "webhook", "event"):
            v = item.get(k)
            if isinstance(v, str):
                try:
                    v = json.loads(v)
                except ValueError:
                    v = None
            if isinstance(v, dict) and v:
                env = v.get("envelope") if isinstance(v.get("envelope"), dict) else v
                break
        if env is None:
            env = item
        if "type" not in env and isinstance(env.get("body"), dict):
            env = env["body"]
        wid = pick(item, "webhook_id", default=pick(env, "webhook_id", "id", default=""))
        if wid and c.event_seen(f"webhook:{wid}"):
            return {"ok": True, "duplicate": True}
        run_id = pick(item, "run_id", default=pick(env, "run_id"))
        row = c.q("SELECT product_id FROM orders WHERE body LIKE ? AND kind='new_product'", (f'%"run_id": "{run_id}"%',))
        product_id = row[0][0] if row else None
        if not product_id:
            row = c.q("SELECT product_id FROM products ORDER BY rowid DESC LIMIT 1")
            product_id = row[0][0] if row else None
        if not product_id:
            return {"ok": False, "reason": "unknown run"}
        lv = c.live(product_id)
        if str(lv["policy"]).startswith("larkspur"):
            c.log("larkspur_webhook", item=item)
            from larkspur import desk
            w = app.world_client(product_id, lv["world"])
            res = await desk.handle_event(w, product_id, lv["version"], env)
            return {"ok": True, **res}
        w = app.world_client(product_id, lv["world"])
        from refund_desk.policy import load_policy
        res = await app.handle_event(w, product_id, lv["version"], load_policy(lv["policy"]), env)
        return {"ok": True, **res}
    # kind == call: a contract tool
    tool = pick(body, "tool", "name", "method")
    args = pick(body, "arguments", "args", "input", "params", default={}) or {}
    if tool == "describe":
        return c.describe()
    if tool == "submit_order":
        return c.submit_order(args, start_background)
    if tool == "order_status":
        return c.order_status(args)
    if tool == "deliver":
        return await deliver_in_time(item, args)
    raise ValueError(f"unknown tool {tool!r}")


ANSWER_BUDGET_S = 8.0      # run 1: 138 of 310 deliveries timed out; answer inside the window, keep working after


def _budget(item: dict) -> float:
    """Seconds left before Sim Hours stops waiting for this delivery (from the item's deadline when it has one)."""
    dl = item.get("deadline") or item.get("deadline_ms") or item.get("expires_at")
    try:
        if isinstance(dl, (int, float)) or str(dl).isdigit():
            t = float(dl) / (1000 if float(dl) > 1e11 else 1)
        else:
            from datetime import datetime
            t = datetime.fromisoformat(str(dl).replace("Z", "+00:00")).timestamp()
        return max(1.5, min(ANSWER_BUDGET_S, t - time.time() - 2.0))
    except Exception:
        return ANSWER_BUDGET_S


async def deliver_in_time(item: dict, args: dict) -> dict:
    """Answer within the window. If the work is slower (Sim Hours busy), say 'deferred' now and let the same task
    finish in the background: the ticket still gets its refund/reply, and the stored result answers any re-delivery."""
    task = asyncio.get_running_loop().create_task(c.deliver(args, app.handle))
    done, _ = await asyncio.wait({task}, timeout=_budget(item))
    if task in done:
        return task.result()
    c.log("deliver_slow", request_id=args.get("request_id"), budget_s=_budget(item))
    lv = c.live(args.get("product_id", "")) or {}
    return {"status": "deferred", "served_by_version": lv.get("version", "none"), "request_id": args.get("request_id"),
            "summary": "accepted; still working on it in the background"}


async def poller(relay: MCPClient, n: int):
    fails = 0
    while True:
        try:
            got = await relay.call("endpoint_inbox_next", {"wait_s": 20})
            item = got.get("item") if isinstance(got, dict) else None
            fails = 0
            if not item:
                continue
            mid = item.get("message_id")
            c.log("relay_item", poller=n, item=item)
            await relay.call("endpoint_inbox_ack", {"message_id": mid})
            asyncio.get_running_loop().create_task(answer(relay, mid, item))
        except Exception as e:
            fails += 1
            wait = backoff(fails, e)                 # 1, 2, 4, 8 ... 30 s with a little randomness, or Retry-After
            c.log("relay_error", poller=n, error=repr(e)[:500], wait_s=round(wait, 1))
            await asyncio.sleep(wait)


async def reply_safely(relay: MCPClient, mid: str, payload: dict, tries: int = 4):
    """Send the answer back; a 502 from Sim Hours is retried with growing waits instead of crashing the task."""
    for i in range(1, tries + 1):
        try:
            return await relay.call("endpoint_reply", {"message_id": mid, **payload})
        except Exception as e:
            c.log("reply_retry", message_id=mid, attempt=i, error=repr(e)[:200])
            if i == tries:
                return {"ok": False, "error": repr(e)[:200]}
            await asyncio.sleep(backoff(i, e))


async def answer(relay: MCPClient, mid: str, item: dict):
    t0 = time.time()
    try:
        out = await handle_item(item)
        res = await reply_safely(relay, mid, {"output": out})
    except Exception as e:
        c.log("handler_error", message_id=mid, error=repr(e)[:500], tb=traceback.format_exc()[-1500:])
        res = await reply_safely(relay, mid, {"error": {"code": type(e).__name__}})
    c.log("relay_reply", message_id=mid, ms=int((time.time() - t0) * 1000), result=res)


async def main():
    key = os.environ.get("SIMHOURS_RELAY_KEY")
    if not key:
        raise SystemExit("SIMHOURS_RELAY_KEY is not set (source ~/.secrets/w2.env first)")
    relay = MCPClient(RELAY_URL, key, timeout=40)
    tools = [t["name"] for t in await relay.list_tools()]
    print(f"connected to {RELAY_URL}; relay tools: {tools}", flush=True)
    # resume orders a crash or a restart interrupted (newer than 6 hours, not yet live)
    for (oid,) in c.q("SELECT order_id FROM orders WHERE state NOT IN ('live') AND created > ?", (time.time() - 6 * 3600,)):
        print(f"resuming order {oid}", flush=True)
        c.log("order_resume", order_id=oid)
        start_background(oid)
    await asyncio.gather(*(poller(relay, n) for n in range(POLLERS)))


if __name__ == "__main__":
    asyncio.run(main())
