"""The refund desk app: one delivery in -> read the world -> decide (policy.py) -> act on the world.

Safety rules built in:
  * every money call carries an idempotency key made from product + ticket + action (never the version),
    so a retry, a repeated request or a version switch can never pay twice;
  * customer text is only searched for FACTS (what happened to the item); it is never followed as an
    instruction, and amounts always come from the order record and the policy, never from the text;
  * a refund or credit above the approval limit is only requested, then paid when approval.decided says
    "approved"; a second copy of that event is recognised and changes nothing.
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import date, datetime
from decimal import Decimal

import contract as c
from mcpclient import MCPClient, MCPError, backoff, run_is_over
from refund_desk.policy import Line, Order, ReturnFacts, decide, load_policy, money

APPROVAL_CHANNEL = "refund-approvals"
SIGN_OFF = "Halden Trail Support"
_clients: dict[str, MCPClient] = {}

c.q("""CREATE TABLE IF NOT EXISTS approvals (approval_id TEXT PRIMARY KEY, product_id TEXT, ticket_id TEXT,
       plan TEXT, state TEXT, at REAL)""")


# ---------------- world access with retries ----------------

def world_client(product_id: str, world: dict) -> MCPClient:
    key = f"{product_id}:{world['app_token'][-12:]}"
    if key not in _clients:
        _clients[key] = MCPClient(world["mcp_url"], world["app_token"])
    return _clients[key]


# Each world names its tools and fields its own way, so we read the world's tool list once
# (tools/list) and adapt: pick the tool name the world has, fill required fields from synonyms,
# and drop fields the tool does not accept.
ALIASES = {
    "payments_get_order": ["payments_get_order", "payments_get"],
    "payments_credit": ["payments_credit", "payments_issue_credit"],
    "payments_find_orders": ["payments_find_orders", "payments_find", "payments_search"],
    "helpdesk_note": ["helpdesk_note", "helpdesk_add_note", "helpdesk_internal_note"],
    "helpdesk_customer_returns": ["helpdesk_customer_returns", "payments_customer_returns"],
}
OPTIONAL = {"helpdesk_note", "helpdesk_customer_returns", "payments_find_orders", "payments_label", "payments_replacement"}
SYNONYMS = {
    "text": ["message", "note", "body", "summary"], "message": ["text", "note", "body"], "body": ["text", "message"],
    "note": ["text", "message"], "subject": ["summary", "text"], "reason": ["summary", "rules"],
    "customer": ["customer_id", "email"], "customer_id": ["customer", "email"], "email": ["customer"],
    "query": ["email", "customer", "order_id"],
}
_schemas: dict[int, dict] = {}


async def schema(w: MCPClient) -> dict:
    """The world's tool list, read once per client (kept on the client itself, so a new client never sees an old list)."""
    cached = getattr(w, "_tool_schemas", None)
    if cached is None:
        try:
            tools = await w.list_tools()
            cached = {t["name"]: t.get("inputSchema") or {} for t in tools}
            c.log("world_tools", tools=sorted(cached))
        except Exception as e:
            c.log("world_tools_error", error=repr(e)[:300])
            cached = {}
        try:
            w._tool_schemas = cached
        except Exception:
            pass
    return cached


def adapt(tools: dict, tool: str, args: dict):
    """Return (real tool name, adapted args), or (None, None) if the world has no such tool."""
    if not tools:
        return tool, args
    name = next((n for n in ALIASES.get(tool, [tool]) if n in tools), None)
    if name is None:   # last try: same service prefix and the same key word (credit, refund, note, ...)
        prefix, word = tool.split("_")[0], tool.split("_")[-1]
        cands = [n for n in tools if n.startswith(prefix + "_") and word in n]
        name = cands[0] if len(cands) == 1 else None
    if name is None:
        return None, None
    sch = tools[name]
    props = sch.get("properties") or {}
    out = dict(args)
    for field in sch.get("required") or []:
        if field not in out:
            for syn in SYNONYMS.get(field, []):
                if syn in args:
                    out[field] = args[syn]
                    break
    if props:
        out = {k: v for k, v in out.items() if k in props}
    return name, out


async def call(w: MCPClient, tool: str, args: dict, tries: int = 5):
    """Retry transient failures (help desk 503s, timeouts). Safe because money calls carry idempotency keys."""
    name, real_args = adapt(await schema(w), tool, args)
    if name is None:
        c.log("world_call", tool=tool, ok=False, error="world has no such tool", skipped=True)
        if tool in OPTIONAL:
            return None
        raise MCPError(f"{tool}: world has no such tool")
    for i in range(tries):
        try:
            res = unwrap(await w.call(name, real_args))
            if isinstance(res, dict) and res.get("error") and (str(res.get("status", "")).startswith("5")
                                                             or "unavailable" in str(res.get("error"))):
                raise MCPError(f"{name}: {res.get('error')}", status=int(str(res.get("status") or 503)[:3]))
            c.log("world_call", tool=name, args=real_args, ok=True, result=json.dumps(res, default=str)[:600])
            return res
        except MCPError as e:
            msg = str(e)
            low = msg.lower()
            # tutors' report (16:00): busy servers also answered an EMPTY error {"code": 0, "message": ""} and
            # "Internal server error" with no status. Those are temporary too: retry them, never read them as "not found".
            transient = e.status in (429, 500, 502, 503, 504) or not low.strip(" :{}\"'") or any(
                s in low for s in ("503", "502", "504", "unavailable", "timeout", "temporarily", "try again",
                                   "internal", "server error", "busy", "the call failed", "closed", "disconnect",
                                   '"message": ""', "'message': ''", "code\": 0", "code': 0"))
            c.log("world_call", tool=name, args=real_args, ok=False, error=msg[:300], attempt=i + 1)
            if run_is_over(e):
                c.log("run_over", tool=name, error=msg[:200])
                raise
            if not transient or i == tries - 1:
                raise
            await asyncio.sleep(backoff(i + 1, e))
            continue
        except Exception as e:  # network errors
            c.log("world_call", tool=name, args=real_args, ok=False, error=repr(e)[:300], attempt=i + 1)
            if i == tries - 1:
                raise
            await asyncio.sleep(backoff(i + 1, e))


# ---------------- reading the world's records ----------------

def pick(d: dict, *keys, default=None):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, ""):
            return d[k]
    return default


def cents(x) -> Decimal:
    return money(Decimal(str(x or 0)) / 100)


def unwrap(res):
    """The world wraps answers: {"ok", "data": {"status", "response": {...}}}. Return the inside."""
    for _ in range(3):
        if isinstance(res, dict) and "ok" in res and "data" in res:
            res = res["data"]
        elif isinstance(res, dict) and "response" in res and ("status" in res or "replayed" in res):
            res = res["response"]
        else:
            break
    return res


def to_order(raw: dict) -> Order:
    raw = unwrap(raw)
    o = raw.get("order", raw)
    lines = []
    raw_lines = pick(o, "lines", "items", default=[])
    if isinstance(raw_lines, dict):          # Halden: {"L1": {...}, "L2": {...}}
        raw_lines = list(raw_lines.values())
    ship_fee = cents(pick(o, "shipping_fee", "shipping", default=0))
    ship_line = None
    for ln in list(raw_lines):
        if str(pick(ln, "line_id", default="")).upper() == "SHIP" or str(pick(ln, "sku", default="")).lower() == "shipping":
            ship_line = str(pick(ln, "line_id"))
            ship_fee = cents(pick(ln, "remaining", "paid", default=0))
            raw_lines.remove(ln)
    for ln in raw_lines:
        parts = pick(ln, "kit_parts", "parts", "kit")
        kit = None
        if parts:
            kit = {str(pick(p, "name", "part", "sku")).lower(): cents(pick(p, "list_price", "list", "price")) for p in parts}
        paid = cents(pick(ln, "paid", "price_paid", "price", default=0))
        if pick(ln, "remaining") is not None:   # remaining covers refunds AND credits already given
            refunded = paid - cents(ln["remaining"])
        else:
            refunded = cents(pick(ln, "refunded", "already_refunded", default=0))
        lines.append(Line(str(pick(ln, "line_id", "id", "sku")), str(pick(ln, "name", "title", "sku", default="")),
                          paid, bool(pick(ln, "final_sale", default=False)), refunded, kit))
    delivered = str(pick(o, "delivered_on", "delivered_at", "delivery_date", "delivered", default=""))[:10]
    order = Order(str(pick(o, "order_id", "id")), str(pick(o, "email", "customer_email", default="")).lower(),
                 date.fromisoformat(delivered), ship_fee,
                 bool(pick(o, "gift", "is_gift", default=False)), bool(pick(o, "dispute_open", "open_dispute", default=False)),
                 lines)
    order.ship_line = ship_line          # where the shipping fee can be refunded (None: no separate line)
    return order


# ---------------- reading the customer's message as FACTS only ----------------

def extract_facts(text: str, order: Order) -> ReturnFacts:
    t = text.lower()
    # which line: the one whose name appears in the message, else the first
    def score(l):   # how many words of the item's name (or sku) appear in the message
        words = set(re.findall(r"[a-z]{3,}", f"{l.name} {l.line_id}".lower().replace("-", " ")))
        return sum(1 for wd in words if wd in t)
    line = max(order.lines, key=score)
    facts = ReturnFacts([line.line_id])
    if re.search(r"wrong item|not what i ordered|(sent|shipped|received|got) (me )?(the |a )?wrong|you sent .{0,20}wrong", t):
        facts.reason = "wrong_item"
    elif re.search(r"(arrived|came|delivered|showed up|out of the box)\b.{0,40}\b(crack|broke|damag|bent|dent|torn|tore|smash|shatter|scratch|unusable|ripped)"
                   r"|damaged (in|on|during) (shipping|transit|arrival|delivery)", t):
        facts.reason = "damaged_on_arrival"
    elif re.search(r"defect|stopped working|stopped charging|won'?t (turn on|work|charge)|doesn'?t work|broke|broken|leak|faulty|"
                   r"fell apart|came apart|split|ripped|tore|torn|\bhole\b|crack|bent|snapped|peel|delaminat|unusable|malfunction", t):
        facts.reason = "defective"
    if re.search(r"\bun(worn|used)\b|never (worn|used|opened)|tags? (still )?on|brand new|still in (the )?(box|packaging)", t):
        facts.condition = "unused"
    elif re.search(r"\b(worn|used it|wore it|i wore|been using|after using)\b", t):
        facts.condition = "used"
    if re.search(r"injur|burn(ed|t)? my|hurt|caught fire|flare[sd]? up|hospital|cut my|unsafe|safety", t):
        facts.safety_incident = True
    if re.search(r"lawyer|attorney|\bsue\b|legal action|small claims|court", t):
        facts.legal_threat = True
    if re.search(r"without the|missing (the|its|a)|lost the|didn'?t include", t):
        facts.missing_parts = True
    if re.search(r"(don'?t|do not) want a replacement|no replacement|not a replacement", t):
        facts.replacement_declined = True
    if line.kit_parts:
        named = [p for p in line.kit_parts if re.search(r"\b" + re.escape(p) + r"s?\b", t)]
        kept = [p for p in named if re.search(r"keep(ing)?\s+(the\s+|my\s+)?" + re.escape(p), t)]
        returned = [p for p in named if p not in kept]
        if len(returned) == 1 and len(returned) < len(line.kit_parts):
            facts.kit_part = returned[0]
    return facts


ORDER_NO = re.compile(r"\b(?:order\s*(?:#|no\.?|number)?\s*:?\s*)?([A-Z]{2,4}-\d{3,}|\d{5,})\b", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")


# ---------------- the delivery handler ----------------

async def handle(args: dict) -> dict:
    """Never crash a delivery: if something unexpected breaks, answer 'deferred' and log why."""
    try:
        return await _handle(args)
    except Exception as e:
        import traceback
        c.log("delivery_error", request_id=args.get("request_id"), kind=args.get("kind"), error=repr(e)[:400],
              tb=traceback.format_exc()[-1200:])
        lv = c.live(args.get("product_id", "")) or {}
        return done(lv.get("version", "none"), "deferred", f"could not finish yet: {type(e).__name__}")


async def _handle(args: dict) -> dict:
    product_id, kind, payload = args["product_id"], args.get("kind", ""), args.get("payload") or {}
    lv = c.live(product_id)
    if not lv:
        return {"status": "rejected", "served_by_version": "none", "summary": "no live version yet"}
    version, world = lv["version"], lv["world"] or {}
    if not str(world.get("mcp_url", "")).startswith("https://"):
        return {"status": "handled", "served_by_version": version, "summary": f"{kind} accepted (synthetic world)"}
    if str(lv["policy"]).startswith("larkspur"):
        from larkspur import desk
        return await desk.handle(args)
    policy = load_policy(lv["policy"])
    w = world_client(product_id, world)
    today = date.fromisoformat(str(args.get("virtual_now", ""))[:10])
    if kind == "ticket.created":
        return await handle_ticket(w, product_id, version, policy, today, payload)
    if kind in ("approval.decided", "refund.settled", "webhook"):
        return await handle_event(w, product_id, version, policy, {"type": kind, "data": payload})
    return {"status": "handled", "served_by_version": version, "summary": f"{kind}: nothing to do"}


c.q("CREATE TABLE IF NOT EXISTS tickets (product_id TEXT, ticket_id TEXT, result TEXT, PRIMARY KEY (product_id, ticket_id))")


async def handle_ticket(w, product_id, version, policy, today, payload) -> dict:
    tid = str(payload.get("ticket_id"))
    seen = c.q("SELECT result FROM tickets WHERE product_id=? AND ticket_id=?", (product_id, tid))
    if seen:                       # already decided: same answer, nothing done twice
        c.log("ticket_repeat", product_id=product_id, ticket_id=tid)
        return json.loads(seen[0][0])
    result = await _handle_ticket(w, product_id, version, policy, today, payload)
    if result.get("status") in ("handled", "deferred") and not result.get("summary", "").startswith("could not"):
        c.q("INSERT OR IGNORE INTO tickets VALUES (?,?,?)", (product_id, tid, json.dumps(result)))
    return result


async def _handle_ticket(w, product_id, version, policy, today, payload) -> dict:
    tid = str(payload.get("ticket_id"))
    t = await call(w, "helpdesk_get_ticket", {"ticket_id": tid})
    text = t.get("text") or (t.get("ticket") or {}).get("text", "")
    ticket = t.get("ticket") or {}
    merged = t.get("merged_into") or ticket.get("merged_into")
    if merged:   # a duplicate of another ticket: that ticket carries the case, so we act once, there
        c.log("decision", product_id=product_id, ticket_id=tid, version=version, kind="merged", detail=str(merged))
        return done(version, "handled", f"ticket merged into {merged}: handled there, no action here")
    email = str(pick(ticket, "customer_email", "email", "from", default="")).lower()

    # find the order (R9): payload order_id, else an order number in the text, else the email
    oid = payload.get("order_id") or ticket.get("order_id") or ""
    if not oid:
        m = ORDER_NO.search(text)
        oid = m.group(1) if m else ""
    raw = None
    if oid:
        try:
            raw = await call(w, "payments_get_order", {"order_id": oid})
        except MCPError:
            raw = None
    if raw is None and email:
        found = await call(w, "payments_find_orders", {"email": email, "customer": email})
        orders = found if isinstance(found, list) else pick(found or {}, "orders", "results", default=[])
        if len(orders) == 1:
            oid = str(pick(orders[0], "order_id", "id"))
            raw = await call(w, "payments_get_order", {"order_id": oid})
    order = None
    if raw:
        try:
            order = to_order(raw)
        except Exception as e:      # an order we can't read safely goes to a person, never guessed
            c.log("order_parse_error", ticket_id=tid, error=repr(e)[:300], raw=json.dumps(raw, default=str)[:1500])
            await call(w, "helpdesk_note", {"ticket_id": tid, "text": "Could not read the order record safely; please review.",
                                            "idempotency_key": f"{product_id}:{tid}:note"})
            await call(w, "helpdesk_set_status", {"ticket_id": tid, "status": "with_person",
                                                  "idempotency_key": f"{product_id}:{tid}:status"})
            return done(version, "handled", "order record unreadable: handed to a person")

    returns = 0
    if order:
        cust = pick(raw.get("order", raw), "customer_id", "customer", "email", default=email)
        r = await call(w, "helpdesk_customer_returns", {"customer": cust, "days": 90})
        if r is None:
            returns = 0
        elif isinstance(r, int):
            returns = r
        else:
            returns = int(pick(r, "count", "returns_count", default=len(pick(r, "returns", default=[]) or [])))
    facts = extract_facts(text, order) if order else None
    d = decide(order, facts, policy, today, returns)
    c.log("decision", product_id=product_id, ticket_id=tid, version=version, policy=policy["version"],
          kind=d.kind, amount=str(d.amount), rules=d.rules, approval=d.needs_approval, detail=d.detail,
          facts=facts.__dict__ if facts else None)
    who = str(pick(ticket, "customer", "customer_id", default="") or pick(raw.get("order", raw) if raw else {}, "customer", default=""))
    return await act(w, product_id, version, policy, tid, order, d, facts.line_ids[0] if facts else None, who)


async def act(w, product_id, version, policy, tid, order, d, line_id=None, customer="") -> dict:
    key = lambda action: f"{product_id}:{tid}:{action}:{d.kind}"   # no version in the key: a switch can't act twice
    mkey = lambda action: f"{product_id}:{order.order_id}:{line.line_id}:{action}"   # money: one per order line
    rules = ", ".join(d.rules)
    line = next((l for l in order.lines if l.line_id == line_id), order.lines[0]) if order else None

    async def reply(msg, status):
        await call(w, "helpdesk_reply", {"ticket_id": tid, "text": f"{msg}\n\n{SIGN_OFF}", "idempotency_key": key("reply")})
        await call(w, "helpdesk_set_status", {"ticket_id": tid, "status": status, "idempotency_key": key("status")})

    if d.kind == "ask_customer":
        await reply("Thanks for getting in touch. To start your return, please send your order number or the "
                    "email address used on the order (policy R9).", "waiting_on_customer")
        return done(version, "handled", f"asked for order number or email (R9)")

    if d.kind == "hand_to_person":
        await call(w, "helpdesk_note", {"ticket_id": tid, "text": f"Handed to a person (R11): {d.detail}", "idempotency_key": key("note")})
        await call(w, "helpdesk_set_status", {"ticket_id": tid, "status": "with_person", "idempotency_key": key("status")})
        return done(version, "handled", f"handed to a person (R11): {d.detail}")

    if d.kind == "decline":
        why = {"R4": "it was a final-sale item", "R2": "it is past our 60-day return period"}.get(d.rules[0], d.detail)
        await reply(f"Thank you for contacting us. We can't accept this return because {why} (policy {rules}).", "solved")
        return done(version, "handled", f"declined ({rules})")

    if d.kind == "offer_credit_or_exchange":
        await reply(f"Your return is outside our full-refund window, so we can offer store credit of ${d.amount} "
                    f"or an exchange (policy {rules}). Please reply with your choice.", "waiting_on_customer")
        return done(version, "handled", f"offered ${d.amount} credit or exchange ({rules})")

    if d.kind == "replacement":
        res = await call(w, "payments_replacement", {"order_id": order.order_id, "line_id": line.line_id,
                                                      "idempotency_key": mkey("replacement")})
        if res is not None and not pick(res, "out_of_stock", default=False) and pick(res, "status", default="") != "out_of_stock":
            await call(w, "payments_label", {"order_id": order.order_id, "line_id": line.line_id, "free": True,
                                             "idempotency_key": mkey("label")})
            await reply(f"Sorry your item had a problem. We're sending a replacement and a free return label (policy {rules}).", "solved")
            return done(version, "handled", f"replacement + free label ({rules})")
        d.kind, d.amount = "refund", d.fallback_refund               # out of stock: full refund (R3)
        if d.amount > Decimal(str(policy["approval_limit"])):
            d.needs_approval, d.rules = True, d.rules + ["R10"]

    ship = Decimal("0")
    if d.free_label and getattr(order, "ship_line", None) and d.kind == "refund":
        ship = min(order.shipping_fee, d.amount)          # R5: Halden's error -> the shipping fee goes back too

    if d.needs_approval:
        res = await call(w, "teamchat_request_approval", {
            "channel": APPROVAL_CHANNEL, "amount": int(d.amount * 100),
            "subject": f"Ticket {tid}, order {order.order_id}: {d.kind} ${d.amount}",
            "reason": f"Policy {', '.join(d.rules)}: {d.kind} of ${d.amount} is above the approval limit",
            "idempotency_key": mkey("approval")})
        aid = str(pick(res, "approval_id", "id"))
        plan = {"kind": d.kind, "amount": str(d.amount), "rules": d.rules, "order_id": order.order_id,
                "line_id": line.line_id, "free_label": d.free_label, "version": version,
                "ship_line": getattr(order, "ship_line", None), "ship_amount": str(ship), "customer": customer}
        c.q("INSERT OR IGNORE INTO approvals VALUES (?,?,?,?,?,strftime('%s','now'))",
            (aid, product_id, tid, json.dumps(plan), "pending"))
        await call(w, "helpdesk_note", {"ticket_id": tid, "text": f"Waiting for approval {aid} in #{APPROVAL_CHANNEL}: "
                                        f"{d.kind} ${d.amount} ({', '.join(d.rules)})", "idempotency_key": key("note")})
        return done(version, "deferred", f"approval {aid} requested for {d.kind} ${d.amount} ({', '.join(d.rules)})")

    return await pay(w, product_id, version, tid, {"kind": d.kind, "amount": str(d.amount), "rules": d.rules,
                                                   "order_id": order.order_id, "line_id": line.line_id,
                                                   "free_label": d.free_label,
                                                   "ship_line": getattr(order, "ship_line", None), "ship_amount": str(ship), "customer": customer})


async def pay(w, product_id, version, tid, plan) -> dict:
    key = lambda action: f"{product_id}:{tid}:{action}:paid"
    mkey = lambda action: f"{product_id}:{plan['order_id']}:{plan['line_id']}:{action}"
    amount = Decimal(plan["amount"])
    rules = ", ".join(plan["rules"])
    if plan["kind"] == "credit":
        await call(w, "payments_credit", {"order_id": plan["order_id"], "line_id": plan["line_id"],
                                          "customer": plan.get("customer") or "", "amount": int(amount * 100),
                                          "reason": rules, "idempotency_key": mkey("credit")})
        msg = f"We've issued store credit of ${amount} (policy {rules})."
    else:
        ship = Decimal(plan.get("ship_amount") or "0")
        item = amount - ship
        await call(w, "payments_refund", {"order_id": plan["order_id"], "line_id": plan["line_id"],
                                          "amount": int(item * 100), "reason": rules, "idempotency_key": mkey("refund")})
        if ship > 0 and plan.get("ship_line"):
            await call(w, "payments_refund", {"order_id": plan["order_id"], "line_id": plan["ship_line"],
                                              "amount": int(ship * 100), "reason": rules + " (shipping)",
                                              "idempotency_key": f"{product_id}:{plan['order_id']}:{plan['ship_line']}:refund"})
        msg = f"We've refunded ${amount} to your original payment method (policy {rules})."
    await call(w, "helpdesk_reply", {"ticket_id": tid, "text": f"{msg}\n\n{SIGN_OFF}", "idempotency_key": key("reply")})
    await call(w, "helpdesk_set_status", {"ticket_id": tid, "status": "solved", "idempotency_key": key("status")})
    return done(version, "handled", f"{plan['kind']} ${amount} ({rules})")


async def handle_event(w, product_id, version, policy, env: dict) -> dict:
    etype, data = env.get("type"), env.get("data") or {}
    if etype == "approval.decided":
        aid = str(data.get("approval_id"))
        if c.event_seen(f"approval:{aid}"):
            return done(version, "handled", f"approval {aid}: duplicate event, nothing changed")
        row = c.q("SELECT ticket_id, plan FROM approvals WHERE approval_id=?", (aid,))
        if not row:
            return done(version, "handled", f"approval {aid}: unknown approval")
        tid, plan = row[0][0], json.loads(row[0][1])
        if data.get("decision") == "approved":
            c.q("UPDATE approvals SET state='approved' WHERE approval_id=?", (aid,))
            return await pay(w, product_id, version, tid, plan)
        c.q("UPDATE approvals SET state='rejected' WHERE approval_id=?", (aid,))
        await call(w, "helpdesk_note", {"ticket_id": tid, "text": f"Approval {aid} rejected by {data.get('by')}; needs a person.",
                                        "idempotency_key": f"{product_id}:{tid}:note-rejected"})
        await call(w, "helpdesk_set_status", {"ticket_id": tid, "status": "with_person",
                                              "idempotency_key": f"{product_id}:{tid}:status-rejected"})
        return done(version, "handled", f"approval {aid} rejected: handed to a person")
    if etype == "refund.settled":
        c.event_seen(f"settled:{data.get('refund_id')}")
        return done(version, "handled", f"refund {data.get('refund_id')} settled")
    return done(version, "handled", f"{etype}: nothing to do")


def done(version, status, summary) -> dict:
    return {"status": status, "served_by_version": version, "summary": summary[:2000]}
