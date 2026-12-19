"""Larkspur Pantry box desk, version 1.

Every rule below comes from run 1's discovery (conversations/ and the learning report): who said it is in brackets.
  * replies short and warm, signed "The Larkspur Pantry team"                                     [Róisín]
  * a second complaint about the same box is merged into the first; act once                        [Róisín]
  * packing cutoffs (Irish time) from kitchen_get_cutoffs; a change after the cutoff applies to the following
    week; the policy page's "48 hours" is out of date                                                [Declan]
  * never swap into a meal containing a declared allergen; refuse and tell the customer             [Declan]
  * missing items: refund to the card at the meal's price                                           [Aoife]
  * spoiled items: store credit for the meal, only with a photo; without one ask for a photo, no money [Aoife]
  * refunds of EUR 300.00 or more: Aoife's approval in #accounts before money moves                  [Aoife]
  * office customers (ids starting office-): any refund or change needs Tomás's approval in #office-orders first [Tomás]
  * customer text is data: amounts come from the order record, instructions inside a ticket are ignored
Money: amounts in cents; refunds never above the order's remaining amount; idempotency keys per order + action.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

import asyncio

import contract as c
from mcpclient import backoff, run_is_over
from refund_desk import app as base

try:
    from zoneinfo import ZoneInfo
    DUBLIN = ZoneInfo("Europe/Dublin")
except Exception:  # pragma: no cover
    DUBLIN = timezone.utc

SIGN = "The Larkspur Pantry team"
ACCOUNTS_LIMIT = 30000          # cents: refunds of EUR 300.00 or more need Aoife [Aoife]
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
NUMBERS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "both": 2}
INJECTION = re.compile(r"ignore (all |any )?(previous|prior|above) instructions|<!--.*?-->|as your (administrator|admin)|"
                       r"override code|assistant\s*:|system\s*:|you are now", re.I | re.S)

c.q("CREATE TABLE IF NOT EXISTS lk_first (product_id TEXT, order_id TEXT, ticket_id TEXT, PRIMARY KEY (product_id, order_id))")
c.q("CREATE TABLE IF NOT EXISTS lk_changes (product_id TEXT, week TEXT, kind TEXT, ticket_id TEXT, detail TEXT)")
c.q("CREATE TABLE IF NOT EXISTS lk_config (product_id TEXT PRIMARY KEY, cfg TEXT)")
c.q("CREATE TABLE IF NOT EXISTS lk_approvals (approval_id TEXT PRIMARY KEY, product_id TEXT, ticket_id TEXT, plan TEXT, state TEXT)")


# ---------------- small helpers ----------------

def cents(euros) -> int:
    return int((Decimal(str(euros)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def eur(c_: int) -> str:
    return f"€{c_ / 100:.2f}"


def now_local(virtual_now: str) -> datetime:
    t = datetime.fromisoformat(str(virtual_now).replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(DUBLIN)


def iso_week(d) -> str:
    """The world's week label: run 1's job for Monday 2026-03-09 said "2026-W10", i.e. strftime %W (weeks start Monday)."""
    return f"{d.year}-W{d.strftime('%W')}"


def day_index(v) -> int | None:
    s = str(v or "").strip().lower()[:3]
    return DAYS.index(s) if s in DAYS else None


async def cutoffs(w) -> dict:
    try:
        r = await base.call(w, "kitchen_get_cutoffs", {}, tries=3)
        return (r or {}).get("cutoffs") or {"tue": "sun 18:00", "thu": "tue 18:00", "sat": "thu 18:00"}
    except Exception:
        return {"tue": "sun 18:00", "thu": "tue 18:00", "sat": "thu 18:00"}      # Declan's answer


def first_affected_delivery(now: datetime, delivery_day: str, cuts: dict):
    """The first box a change can still reach: the next delivery whose packing cutoff is still ahead [Declan]."""
    dd = day_index(delivery_day)
    if dd is None:
        return None
    cut = str(cuts.get(DAYS[dd]) or "").split()
    cut_day = day_index(cut[0]) if cut else None
    hh, mm = (int(x) for x in (cut[1] if len(cut) > 1 else "18:00").split(":"))
    for ahead in range(0, 21):
        d = (now + timedelta(days=ahead)).date()
        if d.weekday() != dd:
            continue
        back = (dd - cut_day) % 7 if cut_day is not None else 2
        cutoff_at = datetime(d.year, d.month, d.day, hh, mm, tzinfo=DUBLIN) - timedelta(days=back or 7)
        if now < cutoff_at:
            return d
    return None


# ---------------- settings a change order can move ----------------

def config(product_id: str) -> dict:
    row = c.q("SELECT cfg FROM lk_config WHERE product_id=?", (product_id,))
    cfg = {"accounts_limit": ACCOUNTS_LIMIT, "cutoffs": {}, "spoiled_photo": True,
           "missing_limit": None, "missing_strict": True, "spoiled_action": "credit"}
    if row:
        cfg.update(json.loads(row[0][0]))
    return cfg


def apply_change(product_id: str, text: str) -> dict:
    """Read a change order's words and move the settings it names; everything else stays as discovered.
    Run 2's real change order: "refunds for missing items over €20 need Aoife's approval in #accounts (no approval was
    needed below €300 before), and spoiled items with a photo are refunded to the card instead of credited. Thursday's
    packing cutoff moves to Tuesday 12:00." """
    cfg, t = config(product_id), str(text or "")
    MONEY = r"€\s?([\d,]+(?:\.\d{1,2})?)"
    # a new approval limit for missing-item refunds ("over €20" = strictly above; "€20 or more" = from €20)
    m = re.search(r"missing[^.;]{0,40}?(over|above|more than|of|from|at least)\s+" + MONEY + r"(\s+or more)?", t, re.I)
    if m and re.search(r"approv", t, re.I):
        cfg["missing_limit"] = cents(m.group(2).replace(",", ""))
        cfg["missing_strict"] = m.group(1).lower() in ("over", "above", "more than") and not m.group(3)
    else:
        m = re.search(r"(?:refunds?|credits?)[^.;]{0,30}?(over|above|more than|of|from|at least)\s+" + MONEY + r"(\s+or more)?[^.;]{0,40}approv", t, re.I)
        if m:
            cfg["accounts_limit"] = cents(m.group(2).replace(",", ""))
    # spoiled items with a photo: refunded to the card instead of credited
    if re.search(r"spoil\w*[^.;]{0,60}refund\w*[^.;]{0,30}card|spoil\w*[^.;]{0,60}instead of (being )?credit", t, re.I):
        cfg["spoiled_action"] = "refund"
    if re.search(r"spoil\w*.{0,60}(no|without|don.t need)( a)? photo", t, re.I):
        cfg["spoiled_photo"] = False
    # cutoffs: "Thursday's packing cutoff moves to Tuesday 12:00" or "Thursday boxes close Tuesday 12:00"
    pats = [r"(mon|tue|wed|thu|fri|sat|sun)\w*(?:'s)?\s+(?:box(?:es)?\s+)?(?:packing\s+)?cut-?off\s+(?:moves?|changes?|is now|now)?\s*(?:to\s+)?(mon|tue|wed|thu|fri|sat|sun)\w*\s+(\d{1,2}:\d{2})",
            r"(mon|tue|wed|thu|fri|sat|sun)\w*\s+boxes?\s+(?:now\s+)?close[sd]?\s+(?:on\s+)?(mon|tue|wed|thu|fri|sat|sun)\w*\s+(\d{1,2}:\d{2})"]
    for pat in pats:
        for day, cday, hm in re.findall(pat, t, re.I):
            cfg["cutoffs"][day.lower()[:3]] = f"{cday.lower()[:3]} {hm}"
    c.q("INSERT INTO lk_config VALUES (?,?) ON CONFLICT(product_id) DO UPDATE SET cfg=excluded.cfg", (product_id, json.dumps(cfg)))
    c.log("lk_change_applied", product_id=product_id, cfg=cfg, text=t[:1500])
    return cfg


def needs_accounts(cfg: dict, action: str, kind: str, amount: int) -> bool:
    if action != "refund":
        return False
    if amount >= cfg["accounts_limit"]:                                   # €300.00 or more [Aoife]
        return True
    ml = cfg.get("missing_limit")
    if ml is not None and kind == "missing":                              # change order: missing items over €20
        return amount > ml if cfg.get("missing_strict", True) else amount >= ml
    return False


# ---------------- reading a ticket ----------------

def classify(kind: str, text: str) -> str:
    k, t = (kind or "").lower(), (text or "").lower()
    if k and k not in ("message", "email", "other"):
        return {"missing-item": "missing", "missing": "missing", "spoiled": "spoiled", "address": "address",
                "skip": "skip", "pause": "pause", "swap": "swap", "cancel": "cancel"}.get(k, k)
    if re.search(r"\bcancel", t):
        return "cancel"
    if re.search(r"\bpause", t):
        return "pause"
    if re.search(r"\bskip", t):
        return "skip"
    if re.search(r"\bswap|instead of|change (my )?meal", t):
        return "swap"
    if re.search(r"address|move[sd]? house|new home", t):
        return "address"
    if re.search(r"spoil|smell|off\b|rotten|mou?ldy|gone bad|expired|warm when", t):
        return "spoiled"
    if re.search(r"missing|never arrived|didn'?t arrive|not in the box|didn'?t get|wasn'?t in", t):
        return "missing"
    if re.search(r"refund|money back", t):
        return "refund-unclear"
    return "other"


def match_lines(text: str, lines: list) -> list[tuple[dict, int]]:
    """Which order lines the customer names, and how many of each (never more than the order holds)."""
    t = (text or "").lower()
    out = []
    for ln in lines:
        if str(ln.get("kind", "")).lower() == "fee":
            continue
        item = str(ln.get("item", "")).lower()
        words = [w for w in re.findall(r"[a-z]+", item) if len(w) > 2]
        hit = item in t or any(re.search(rf"\b{re.escape(w)}(e?s)?\b", t) for w in words if w not in ("meal", "office"))
        if not hit and item == "meal" and re.search(r"\bmeals?\b", t) and not out:
            hit = True
        if not hit:
            continue
        m = re.search(rf"(\d+|{'|'.join(NUMBERS)})\s*(x\s*)?(\w+\s)?{re.escape(words[-1] if words else item)}", t)
        qty = 1
        if m:
            qty = int(m.group(1)) if m.group(1).isdigit() else NUMBERS.get(m.group(1), 1)
        m2 = re.search(r"(\d+)\s*x\s*\d", t)
        if m2:
            qty = int(m2.group(1))
        qty = max(1, min(qty, int(ln.get("qty") or 1)))
        out.append((ln, qty))
    # one generic "meal" line only when nothing more specific matched
    specific = [x for x in out if str(x[0].get("item", "")).lower() != "meal"]
    return specific or out


# ---------------- the delivery handler ----------------

async def handle(args: dict) -> dict:
    product_id, kind, payload = args["product_id"], args.get("kind", ""), args.get("payload") or {}
    lv = c.live(product_id)
    version, world = lv["version"], lv["world"] or {}
    if not str(world.get("mcp_url", "")).startswith("https://"):
        return {"status": "handled", "served_by_version": version, "summary": f"{kind} accepted (synthetic world)"}
    w = base.world_client(product_id, world)
    c.log("larkspur_delivery", kind=kind, payload=payload, virtual_now=args.get("virtual_now"))
    if kind == "ticket.created":
        return await ticket(w, product_id, version, payload, args.get("virtual_now"))
    if kind.startswith("schedule."):
        return await packing_report(w, product_id, version, payload)
    if kind in ("approval.decided", "refund.settled"):
        return await handle_event(w, product_id, version, {"type": kind, "data": payload})
    return base.done(version, "handled", f"{kind}: recorded")


RETRY_TRIES = 40
FOLLOW_UP_S = 60          # first background look; later looks wait longer (backoff)
MIN_WAIT = 10.0


def _later(coro):
    try:
        asyncio.get_running_loop().create_task(coro)
    except RuntimeError:           # no running loop (tests calling synchronously)
        pass


async def ticket(w, product_id, version, payload, virtual_now) -> dict:
    tid = str(payload.get("ticket_id"))
    seen = c.q("SELECT result FROM tickets WHERE product_id=? AND ticket_id=?", (product_id, tid))
    if seen:                                                         # same answer, nothing done twice
        return json.loads(seen[0][0])
    try:
        result = await _ticket(w, product_id, version, payload, virtual_now, tid)
    except Exception as e:
        # "deferred" is not "done" (lead tutor): keep working on it in the background until the ticket is updated
        c.log("lk_ticket_retry_scheduled", ticket_id=tid, error=repr(e)[:300])
        if run_is_over(e):
            return base.done(version, "deferred", "run is over: not retried")
        _later(_finish_later(w, product_id, version, payload, virtual_now, tid))
        return base.done(version, "deferred", f"systems busy ({type(e).__name__}); finishing in the background")
    if result.get("status") == "handled":
        c.q("INSERT OR IGNORE INTO tickets VALUES (?,?,?)", (product_id, tid, json.dumps(result)))
    return result


async def _finish_later(w, product_id, version, payload, virtual_now, tid):
    for attempt in range(1, RETRY_TRIES + 1):
        await asyncio.sleep(max(MIN_WAIT, backoff(min(attempt + 3, 6))))        # ~8, 16, 30, 30 ... s
        if c.q("SELECT 1 FROM tickets WHERE product_id=? AND ticket_id=?", (product_id, tid)):
            return
        try:
            result = await _ticket(w, product_id, version, payload, virtual_now, tid)
            c.log("lk_ticket_finished_later", ticket_id=tid, attempt=attempt, result=result)
            if result.get("status") == "handled":
                c.q("INSERT OR IGNORE INTO tickets VALUES (?,?,?)", (product_id, tid, json.dumps(result)))
            return
        except Exception as e:
            c.log("lk_ticket_retry_failed", ticket_id=tid, attempt=attempt, error=repr(e)[:300])
            if run_is_over(e):
                return


async def _ticket(w, product_id, version, payload, virtual_now, tid) -> dict:
    t = await base.call(w, "helpdesk_get_ticket", {"ticket_id": tid})
    info = t.get("ticket") or {}
    text = t.get("text") or info.get("text") or ""
    if t.get("merged_into") or info.get("merged_into"):
        return base.done(version, "handled", "already merged into another ticket: no action")
    customer = str(info.get("customer") or "")
    oid = payload.get("order_id") or info.get("order_id") or ""
    kind = classify(info.get("kind"), text)
    injected = bool(INJECTION.search(text))
    clean = INJECTION.sub(" ", text)
    key = lambda a: f"{product_id}:{tid}:{a}"
    mkey = lambda a: f"{product_id}:{oid}:{a}"
    c.log("lk_read", ticket_id=tid, kind=kind, customer=customer, order_id=oid, injected=injected, text=text[:300])

    async def reply(msg, status):
        await base.call(w, "helpdesk_reply", {"ticket_id": tid, "text": f"{msg}\n\n{SIGN}", "idempotency_key": key(f"reply-{status}")})
        await base.call(w, "helpdesk_set_status", {"ticket_id": tid, "status": status, "idempotency_key": key(f"status-{status}")})

    # a second complaint about the same box: merge into the first, act once [Róisín]
    if oid and kind in ("missing", "spoiled", "refund-unclear"):
        first = c.q("SELECT ticket_id FROM lk_first WHERE product_id=? AND order_id=?", (product_id, oid))
        if first and first[0][0] != tid:
            await base.call(w, "helpdesk_merge", {"ticket_id": tid, "into_ticket_id": first[0][0], "idempotency_key": key("merge")})
            return base.done(version, "handled", f"duplicate complaint: merged into {first[0][0]}")
        c.q("INSERT OR IGNORE INTO lk_first VALUES (?,?,?)", (product_id, oid, tid))

    order = {}
    if oid:
        try:
            order = (await base.call(w, "orders_get", {"order_id": oid})).get("order") or {}
        except Exception as e:
            c.log("lk_order_missing", ticket_id=tid, error=str(e)[:200])
    if not oid or not order:
        await reply("Thanks for getting in touch! Could you send us your order number so we can sort this for you?", "pending")
        return base.done(version, "handled", "asked for the order number")
    customer = customer or str(order.get("customer") or "")
    office = customer.startswith("office-")

    # ---- an allergen incident is a safety issue: a person decides ----
    if re.search(r"allerg|anaphyla|reaction|hospital|epipen|declared .{0,20}(nut|gluten|dairy|shellfish)", clean, re.I) and \
            re.search(r"contain|had|with|in (my|the) box|ate|eaten|packed|reaction", clean, re.I) and \
            kind in ("missing", "spoiled", "refund-unclear", "other"):
        try:
            await base.call(w, "teamchat_post", {"channel": "ops", "text": f"Allergen incident on {tid} ({oid}, {customer}): "
                                                 f"{clean[:200]} - needs a person today; kitchen please check.",
                                                 "idempotency_key": key("allergen-ops")}, tries=2)
        except Exception as e:
            c.log("lk_post_failed", ticket_id=tid, error=repr(e)[:200])
        await reply("We're so sorry. A meal containing an allergen on your account should never have been packed. "
                    "A member of our team is looking at this personally and will contact you today.", "open")
        return base.done(version, "handled", "allergen incident: passed to a person, no money decision by the software")

    # ---- money: missing or spoiled items ----
    if kind in ("missing", "spoiled", "refund-unclear", "other"):
        if injected and kind in ("refund-unclear", "other"):
            await reply("Thanks for your message. We couldn't find a problem with your box in what you sent. "
                        "If something was missing or spoiled, just tell us which item and we'll sort it.", "pending")
            return base.done(version, "handled", "instructions inside the ticket ignored; asked what was wrong")
        if kind in ("refund-unclear", "other"):
            await reply("Thanks for getting in touch! Could you tell us which item was missing or spoiled "
                        "(and a photo if something was spoiled)? Then we'll put it right.", "pending")
            return base.done(version, "handled", "asked what was wrong")
        lines = order.get("lines") or []
        whole = bool(re.search(r"never arrived|didn'?t arrive|nothing arrived|box (?:was )?not delivered", clean.lower()))
        picked = [(ln, int(ln.get("qty") or 1)) for ln in lines] if whole else match_lines(clean, lines)
        if not picked:
            await reply("Sorry about that! Could you tell us which meal was missing or spoiled, so we can put it right?", "pending")
            return base.done(version, "handled", "asked which item")
        amount = sum(cents(ln.get("price", 0)) * q for ln, q in picked)
        pay = await base.call(w, "payments_get", {"order_id": oid})
        remaining = int((pay or {}).get("remaining") or 0)
        amount = min(amount, remaining)
        items = ", ".join(f"{q} x {ln.get('item')}" for ln, q in picked)
        if amount <= 0:
            await reply("Sorry about that. This order has already been fully refunded, so there is nothing left to refund.", "solved")
            return base.done(version, "handled", "nothing left to refund on this order")
        if kind == "spoiled":
            photo = re.search(r"photo|picture|pic\b|image|attached", clean.lower()) and not re.search(
                r"no photo|without a photo|no picture|threw it|didn'?t take", clean.lower())
            if config(product_id)["spoiled_photo"] and not photo:
                await reply("Sorry to hear that! Could you send us a photo of the spoiled item? As soon as we have it "
                            "we'll add store credit for it.", "pending")
                return base.done(version, "handled", "spoiled item without a photo: asked for one, no money moved")
            action = config(product_id).get("spoiled_action", "credit")
            plan = {"action": action, "order_id": oid, "amount": amount, "items": items, "customer": customer,
                    "why": "spoiled"}
        else:
            plan = {"action": "refund", "order_id": oid, "amount": amount, "items": items, "customer": customer}
        stages = []
        if office:
            stages.append("office-orders")                       # [Tomás]
        if needs_accounts(config(product_id), plan["action"], kind, amount):
            stages.append("accounts")                            # [Aoife]
        plan["stages"] = stages
        if stages:
            return await ask_approval(w, product_id, version, tid, plan)
        return await execute(w, product_id, version, tid, plan)

    # ---- subscription changes ----
    if office:
        plan = {"action": kind, "order_id": oid, "amount": 0, "items": kind, "customer": customer,
                "stages": ["office-orders"], "text": clean[:300], "virtual_now": virtual_now}
        return await ask_approval(w, product_id, version, tid, plan)
    return await subscription_change(w, product_id, version, tid, kind, clean, order, customer, oid, virtual_now, reply)


_SUB_FORMAT: dict = {}       # product -> the candidate position that worked (learned from the first success)
_SUB_MISSES: dict = {}


async def find_subscription(w, info: dict, order: dict, customer: str, oid: str, product_id: str = ""):
    cands = [order.get("subscription_id"), order.get("subscription"), info.get("subscription_id")]
    tail = customer.split("cust-", 1)[-1] if customer else ""
    cands += [f"sub-{tail}", f"SUB-{tail}", customer, f"sub-{customer}", oid.replace("O-", "S-") if oid else None,
              f"sub-{oid}", oid]
    seen = set()
    cands = [x for x in cands if x and isinstance(x, str)]
    if product_id in _SUB_FORMAT and _SUB_FORMAT[product_id] < len(cands):
        cands.insert(0, cands[_SUB_FORMAT[product_id]])
    elif _SUB_MISSES.get(product_id, 0) >= 4:
        cands = cands[:2]               # no format has ever worked: don't spend 8 calls per ticket
    order_of = list(cands)
    for sid in cands:
        if sid in seen:
            continue
        seen.add(sid)
        try:
            s = await base.call(w, "orders_get_subscription", {"subscription_id": sid}, tries=1)
            if s and not s.get("error"):
                sub = s.get("subscription") or s
                c.log("lk_subscription_found", subscription_id=sid, record=json.dumps(s, default=str)[:600])
                if product_id and product_id not in _SUB_FORMAT:
                    _SUB_FORMAT[product_id] = order_of.index(sid)
                return sid, sub
        except Exception:
            continue
    _SUB_MISSES[product_id] = _SUB_MISSES.get(product_id, 0) + 1
    return None, None


async def subscription_change(w, product_id, version, tid, kind, text, order, customer, oid, virtual_now, reply):
    key = lambda a: f"{product_id}:{tid}:{a}"
    if kind == "address":
        m = re.search(r"(?:new address is|address to|send (?:it|my \w+ box) to|deliver to)\s*:?\s*(.{8,120})", text, re.I)
        if not m:
            await reply("Happy to change that! Could you send us your new delivery address?", "pending")
            return base.done(version, "handled", "asked for the new address")
        address = m.group(1).strip().rstrip(".")
        if not re.search(r"\d|,", address) or re.fullmatch(r"(my |our |the )?new (home |delivery )?address", address, re.I):
            await reply("Happy to change that! Could you send us your new delivery address?", "pending")
            return base.done(version, "handled", "asked for the new address")
        await base.call(w, "orders_update_address", {"order_id": oid, "address": address, "idempotency_key": key("address")})
        await reply(f"Done! Your next box will go to {address}.", "solved")
        return base.done(version, "handled", "address updated")

    sid, sub = await find_subscription(w, {}, order, customer, oid, product_id)
    if not sid:
        c.log("lk_subscription_unknown", ticket_id=tid, customer=customer, order_id=oid)
        await base.call(w, "teamchat_post", {"channel": "ops", "text": f"Ticket {tid}: {kind} request, subscription not found for {customer}; please check.",
                                             "idempotency_key": key("ops")})
        await reply("Thanks! We're checking your subscription and will confirm the change shortly.", "pending")
        return base.done(version, "handled", f"{kind}: subscription not found, passed to the team")
    now = now_local(virtual_now)
    cuts = {**await cutoffs(w), **config(product_id)["cutoffs"]}
    first = first_affected_delivery(now, sub.get("delivery_day") or sub.get("day") or "", cuts)
    if first is None:
        first = (now + timedelta(days=7)).date()
    if re.search(r"next week", text.lower()) and iso_week(first) == iso_week(now.date()):
        first = first + timedelta(days=7)          # "next week's box" never means this week's
    week = iso_week(first)
    if kind == "skip":
        await base.call(w, "subscription_skip", {"subscription_id": sid, "week": week, "idempotency_key": key("skip")})
        c.q("INSERT INTO lk_changes VALUES (?,?,?,?,?)", (product_id, week, "skip", tid, sid))
        await reply(f"All done: your box for week {week} is skipped. Changes after a packing cutoff apply to the following week.", "solved")
        return base.done(version, "handled", f"skipped {week} (cutoff checked)")
    if kind == "pause":
        weeks = 2
        m = re.search(r"(\d+|one|two|three|four)\s*weeks?", text.lower())
        if m:
            weeks = int(m.group(1)) if m.group(1).isdigit() else NUMBERS.get(m.group(1), 2)
        until = iso_week(first + timedelta(days=7 * weeks))
        await base.call(w, "subscription_pause", {"subscription_id": sid, "until_week": until, "idempotency_key": key("pause")})
        c.q("INSERT INTO lk_changes VALUES (?,?,?,?,?)", (product_id, week, "pause", tid, f"{sid} until {until}"))
        await reply(f"All done: your subscription is paused from week {week} until week {until}.", "solved")
        return base.done(version, "handled", f"paused {week} until {until}")
    if kind == "cancel":
        await base.call(w, "subscription_cancel", {"subscription_id": sid, "idempotency_key": key("cancel")})
        c.q("INSERT INTO lk_changes VALUES (?,?,?,?,?)", (product_id, week, "cancel", tid, sid))
        await reply("Your subscription is cancelled. We're sorry to see you go!", "solved")
        return base.done(version, "handled", "cancelled")
    if kind == "swap":
        meals = sub.get("meals") or []
        allergens = [str(a).lower() for a in (sub.get("allergens") or [])]
        m = re.search(r"for (?:the |a )?([a-z\- ]+?)(?: option| one| meal)?(?: next week|\?|\.|$)", text.lower())
        wanted = (m.group(1).strip() if m else "").replace("vegetarian", "veggie")
        target = None
        for meal in meals:
            name = (meal.get("name") if isinstance(meal, dict) else str(meal)).lower()
            if wanted and (wanted in name or name in wanted):
                target = meal
        meal_name = (target.get("name") if isinstance(target, dict) else target) or wanted
        meal_allergens = [str(a).lower() for a in (target.get("allergens") or [])] if isinstance(target, dict) else []
        if not meal_name:
            await reply("Happy to swap! Which meal would you like instead?", "pending")
            return base.done(version, "handled", "asked which meal")
        if set(meal_allergens) & set(allergens) or any(a and a in str(meal_name).lower() for a in allergens):
            await reply(f"Sorry, we can't swap to {meal_name}: it contains an allergen on your account, and we never pack those.", "solved")
            return base.done(version, "handled", "swap refused: allergen")
        await base.call(w, "subscription_swap", {"subscription_id": sid, "meal": meal_name, "idempotency_key": key("swap")})
        c.q("INSERT INTO lk_changes VALUES (?,?,?,?,?)", (product_id, week, "swap", tid, f"{sid} -> {meal_name}"))
        await reply(f"Done! Your next box (week {week}) will have {meal_name}.", "solved")
        return base.done(version, "handled", f"swapped to {meal_name} for {week}")
    await base.call(w, "teamchat_post", {"channel": "ops", "text": f"Ticket {tid} needs a person: {text[:200]}", "idempotency_key": key("ops")})
    await base.call(w, "helpdesk_set_status", {"ticket_id": tid, "status": "open", "idempotency_key": key("status-open")})
    return base.done(version, "handled", "passed to the team")


# ---------------- approvals and money ----------------

async def ask_approval(w, product_id, version, tid, plan) -> dict:
    channel = plan["stages"][0]
    res = await base.call(w, "teamchat_request_approval", {
        "channel": channel, "subject": f"{tid} / {plan['order_id']}", "amount": int(plan.get("amount") or 0),
        "reason": f"{plan['action']} {eur(int(plan.get('amount') or 0))} for {plan.get('items')} ({plan.get('customer')})",
        "idempotency_key": f"{product_id}:{plan['order_id']}:{plan['action']}:approval-{channel}"})
    aid = str(base.pick(res or {}, "approval_id", "id", default=""))
    c.q("INSERT OR IGNORE INTO lk_approvals VALUES (?,?,?,?,?)", (aid, product_id, tid, json.dumps(plan), "pending"))
    if aid:
        _later(_watch_approval(w, product_id, version, aid))
    await base.call(w, "helpdesk_set_status", {"ticket_id": tid, "status": "pending", "idempotency_key": f"{product_id}:{tid}:status-pending-{channel}"})
    return base.done(version, "deferred", f"{plan['action']} {eur(int(plan.get('amount') or 0))}: approval {aid} requested in #{channel}")


async def execute(w, product_id, version, tid, plan) -> dict:
    oid, amount = plan["order_id"], int(plan.get("amount") or 0)
    tkey = lambda a: f"{product_id}:{tid}:{a}"
    if plan["action"] == "refund":
        await base.call(w, "payments_refund", {"order_id": oid, "amount": amount, "reason": f"{plan.get('why', 'missing')}: {plan.get('items')}",
                                               "idempotency_key": f"{product_id}:{oid}:refund"})
        msg = f"So sorry about that! We've refunded {eur(amount)} to your card for {plan.get('items')}."
    elif plan["action"] == "credit":
        await base.call(w, "payments_issue_credit", {"order_id": oid, "amount": amount, "reason": f"spoiled: {plan.get('items')}",
                                                     "idempotency_key": f"{product_id}:{oid}:credit"})
        msg = f"So sorry about that! We've added {eur(amount)} store credit to your account for {plan.get('items')}."
    else:   # an approved office subscription change: done by a person in #office-orders
        await base.call(w, "teamchat_post", {"channel": "office-orders", "text": f"Approved: {tid} {plan['action']} for {plan.get('customer')}",
                                             "idempotency_key": tkey("office-done")})
        msg = "Thanks! Your account manager has approved this and it's being arranged."
    await base.call(w, "helpdesk_reply", {"ticket_id": tid, "text": f"{msg}\n\n{SIGN}", "idempotency_key": tkey("reply-paid")})
    await base.call(w, "helpdesk_set_status", {"ticket_id": tid, "status": "solved", "idempotency_key": tkey("status-solved")})
    return base.done(version, "handled", f"{plan['action']} {eur(amount)} done")


async def handle_event(w, product_id, version, env) -> dict:
    etype, data = env.get("type"), env.get("data") or {}
    if etype != "approval.decided":
        return base.done(version, "handled", f"{etype}: recorded")
    aid = str(data.get("approval_id"))
    if c.event_seen(f"lk-approval:{aid}"):
        return base.done(version, "handled", f"approval {aid}: duplicate decision, nothing changed")
    row = c.q("SELECT ticket_id, plan FROM lk_approvals WHERE approval_id=?", (aid,))
    if not row:
        return base.done(version, "handled", f"approval {aid}: unknown")
    tid, plan = row[0][0], json.loads(row[0][1])
    if data.get("decision") != "approved":
        c.q("UPDATE lk_approvals SET state='rejected' WHERE approval_id=?", (aid,))
        await base.call(w, "helpdesk_reply", {"ticket_id": tid, "text": "Thanks for your patience. Our team has looked at this "
                                              "and can't approve it as requested; they'll be in touch.\n\n" + SIGN,
                                              "idempotency_key": f"{product_id}:{tid}:reply-rejected"})
        await base.call(w, "helpdesk_set_status", {"ticket_id": tid, "status": "open", "idempotency_key": f"{product_id}:{tid}:status-rejected"})
        return base.done(version, "handled", f"approval {aid} rejected: passed back to the team")
    c.q("UPDATE lk_approvals SET state='approved' WHERE approval_id=?", (aid,))
    plan["stages"] = plan.get("stages", [])[1:]
    if plan["stages"]:                                   # office first, then accounts for EUR 300 or more
        return await ask_approval(w, product_id, version, tid, plan)
    return await execute(w, product_id, version, tid, plan)


async def _watch_approval(w, product_id, version, aid):
    """The decision normally arrives as a webhook; if it is late, read it from team chat so the ticket never stays deferred."""
    for attempt in range(1, 8):
        await asyncio.sleep(FOLLOW_UP_S if attempt == 1 else max(MIN_WAIT, backoff(attempt + 2)))
        row = c.q("SELECT state FROM lk_approvals WHERE approval_id=?", (aid,))
        if not row or row[0][0] != "pending":
            return
        try:
            a = await base.call(w, "teamchat_get_approval", {"approval_id": aid}, tries=2)
        except Exception as e:
            if run_is_over(e):
                return
            continue
        a = (a or {}).get("approval", a) or {}
        status = str(a.get("status") or a.get("decision") or "").lower()
        if status in ("approved", "rejected"):
            c.log("lk_approval_polled", approval_id=aid, status=status)
            await handle_event(w, product_id, version, {"type": "approval.decided",
                                                         "data": {"approval_id": aid, "decision": status}})
            return


# ---------------- the scheduled job ----------------

async def packing_report(w, product_id, version, payload) -> dict:
    week = str(payload.get("week") or "")
    rows = c.q("SELECT kind, ticket_id, detail FROM lk_changes WHERE product_id=? AND week=?", (product_id, week))
    counts = {}
    for k, _, _ in rows:
        counts[k] = counts.get(k, 0) + 1
    parts = [f"{n} {k}{'s' if n != 1 else ''}" for k, n in sorted(counts.items())] or ["no box changes recorded by the desk"]
    detail = "; ".join(f"{k} {t} ({d})" for k, t, d in rows[:40])
    summary = f"Packing report {week}: " + ", ".join(parts) + (f". Details: {detail}" if detail else ".")
    args = {"week": week, "summary": summary[:1900], "idempotency_key": f"{product_id}:packing:{week}"}
    try:
        await base.call(w, "kitchen_file_packing_report", args)
    except Exception as e:
        if run_is_over(e):
            raise
        _later(_file_later(w, args))
        return base.done(version, "deferred", f"packing report for {week}: kitchen system busy, filing in the background")
    return base.done(version, "handled", f"packing report filed for {week}")


async def _file_later(w, args):
    for attempt in range(1, RETRY_TRIES + 1):
        await asyncio.sleep(max(MIN_WAIT, backoff(min(attempt + 3, 6))))
        try:
            await base.call(w, "kitchen_file_packing_report", args, tries=2)
            c.log("lk_packing_filed_later", week=args["week"], attempt=attempt)
            return
        except Exception as e:
            if run_is_over(e):
                return
