"""Larkspur Pantry box desk, version 0: the LEARNING desk.

Larkspur is a new client (meal-kit boxes, not refunds). We do not know its rules or its systems' exact shapes yet,
so run 1 is a safe learning run:
  * every ticket is read, and every read-only record that can be fetched for it is fetched and logged;
  * nothing that moves money or changes an order is done; the ticket gets an internal note and goes to a person;
  * the packing-report job and every webhook are logged with their full payloads.
What run 1 records (the people's answers, the policy pages, the tool schemas, real tickets and records) is what the
rules of version 1 are written from.
"""
from __future__ import annotations

import json
import re

import contract as c
from refund_desk import app as base   # reuse: world_client, call (schema adapter, unwrap, retries), pick

READ_WORDS = ("get", "list", "search", "read", "find", "lookup", "view", "status", "history")
WRITE_WORDS = ("refund", "credit", "cancel", "pause", "skip", "swap", "set", "update", "create", "reply", "note",
               "post", "request", "send", "change", "add", "remove", "issue", "approve", "merge", "reset")
SIGN_OFF = "Larkspur Pantry"


def _is_read(name: str) -> bool:
    n = name.lower()
    return any(w in n for w in READ_WORDS) and not any(f"_{w}" in n for w in WRITE_WORDS) and "practice" not in n


def _collect_ids(*objs) -> dict:
    """Every id-like value we can see (ticket_id, order_id, customer, subscription_id, email ...)."""
    found = {}

    def walk(o, depth=0):
        if depth > 4:
            return
        if isinstance(o, dict):
            for k, v in o.items():
                if isinstance(v, (str, int)) and (k.endswith("_id") or k in ("id", "customer", "email", "account")):
                    found.setdefault(k, v)
                walk(v, depth + 1)
        elif isinstance(o, list):
            for v in o[:5]:
                walk(v, depth + 1)
    for o in objs:
        walk(o)
    return found


async def _read_everything(w, ids: dict, max_calls: int = 8) -> dict:
    """Call each read-only tool whose required fields we can fill from the ids we know; log what comes back."""
    tools = await base.schema(w)
    out, calls = {}, 0
    for name, sch in sorted(tools.items()):
        if calls >= max_calls or not _is_read(name) or name in ("helpdesk_get_ticket",):
            continue
        req = sch.get("required") or []
        props = sch.get("properties") or {}
        args = {}
        for f in req:
            for k in (f, f.replace("_id", ""), "id" if f.endswith("_id") else f):
                if k in ids:
                    args[f] = ids[k]
                    break
        if not req or len(args) < len(req):     # lists everything, or we can't fill it: skip
            continue
        try:
            out[name] = await base.call(w, name, args, tries=3)
        except Exception as e:
            out[name] = {"error": str(e)[:200]}
        calls += 1
    return out


def _status_value(tools: dict, *wanted: str) -> str | None:
    sch = (tools.get("helpdesk_set_status") or {}).get("properties", {}).get("status", {})
    options = sch.get("enum") or []
    for want in wanted:
        for o in options:
            if want in str(o).lower():
                return o
    return None if options else wanted[0]


async def handle(args: dict) -> dict:
    product_id, kind, payload = args["product_id"], args.get("kind", ""), args.get("payload") or {}
    lv = c.live(product_id)
    version, world = lv["version"], lv["world"] or {}
    if not str(world.get("mcp_url", "")).startswith("https://"):
        return {"status": "handled", "served_by_version": version, "summary": f"{kind} accepted (synthetic world)"}
    w = base.world_client(product_id, world)
    c.log("larkspur_delivery", kind=kind, payload=payload, virtual_now=args.get("virtual_now"))
    if kind == "ticket.created":
        return await _ticket(w, product_id, version, payload)
    if kind.startswith("schedule."):
        return await _job(w, product_id, version, kind, payload)
    return base.done(version, "handled", f"{kind}: recorded")


async def _ticket(w, product_id, version, payload) -> dict:
    tid = str(payload.get("ticket_id"))
    seen = c.q("SELECT result FROM tickets WHERE product_id=? AND ticket_id=?", (product_id, tid))
    if seen:
        return json.loads(seen[0][0])
    t = await base.call(w, "helpdesk_get_ticket", {"ticket_id": tid})
    ids = _collect_ids(payload, t)
    records = await _read_everything(w, ids)
    c.log("larkspur_ticket", ticket_id=tid, ticket=json.dumps(t, default=str)[:3000],
          records=json.dumps(records, default=str)[:6000])
    tools = await base.schema(w)
    key = lambda a: f"{product_id}:{tid}:{a}"
    await base.call(w, "helpdesk_note", {"ticket_id": tid, "text": "Box desk v0: recorded for review; a person decides.",
                                         "idempotency_key": key("note")})
    status = _status_value(tools, "person", "escalat", "pending", "open")
    if status:
        await base.call(w, "helpdesk_set_status", {"ticket_id": tid, "status": status, "idempotency_key": key("status")})
    result = base.done(version, "handled", "recorded and passed to a person (learning version)")
    c.q("INSERT OR IGNORE INTO tickets VALUES (?,?,?)", (product_id, tid, json.dumps(result)))
    return result


async def _job(w, product_id, version, kind, payload) -> dict:
    ids = _collect_ids(payload)
    tools = await base.schema(w)
    kitchen = {}
    for name in sorted(tools):
        if name.startswith("kitchen_") and _is_read(name) and not (tools[name].get("required") or []):
            try:
                kitchen[name] = await base.call(w, name, {}, tries=3)
            except Exception as e:
                kitchen[name] = {"error": str(e)[:200]}
    kitchen.update(await _read_everything(w, ids, max_calls=4))
    c.log("larkspur_job", kind=kind, payload=payload, records=json.dumps(kitchen, default=str)[:8000])
    return base.done(version, "deferred", f"{kind}: recorded; the packing report needs a person (learning version)")
