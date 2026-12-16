"""End-to-end tests of the refund desk against a fake Halden world built from REAL answers seen in a run."""
import asyncio, json
from datetime import date

import contract as c
from refund_desk import app
from refund_desk.policy import load_policy

ENV = lambda x: {"ok": True, "data": {"status": "ok", "replayed": False, "response": x}}

def order(oid, delivered, paid, name="Hiking socks 3-pack", remaining=None, gift=False):
    return ENV({"order": {"id": oid, "customer": "cust-" + oid, "email": "a@example.com", "delivered_on": delivered,
                          "gift": gift, "dispute_open": False,
                          "lines": {"L1": {"line_id": "L1", "name": name, "paid": paid, "list_price": paid,
                                           "final_sale": False, "parts": [], "refunded": 0, "credited": 0,
                                           "remaining": paid if remaining is None else remaining}}}})

def ticket(tid, oid, text, merged=""):
    return ENV({"merged_into": merged, "text": text, "ticket_id": tid,
                "ticket": {"id": tid, "customer": "cust-" + oid, "email": "a@example.com", "order_id": oid, "text": text}})

class World:
    def __init__(self, tickets, orders, fail_first=0):
        self.tickets, self.orders, self.calls, self.fail = tickets, orders, [], fail_first
        self.keys = {}
    async def list_tools(self):
        return [{"name": n, "inputSchema": {}} for n in ["helpdesk_get_ticket", "payments_get_order", "helpdesk_customer_returns",
                "payments_refund", "payments_credit", "helpdesk_reply", "helpdesk_set_status", "helpdesk_note",
                "teamchat_request_approval", "payments_replacement", "payments_label"]]
    async def call(self, tool, args):
        if self.fail:
            self.fail -= 1
            raise app.MCPError("helpdesk unavailable (503)", status=503)
        self.calls.append((tool, args))
        k = args.get("idempotency_key")
        if k in self.keys:                       # the world honours idempotency keys
            return self.keys[k]
        out = {"helpdesk_get_ticket": lambda: self.tickets[args["ticket_id"]],
               "payments_get_order": lambda: self.orders[args["order_id"]],
               "helpdesk_customer_returns": lambda: ENV({"count": 0}),
               "teamchat_request_approval": lambda: ENV({"approval_id": "AP-" + args["idempotency_key"][-20:]}),
               }.get(tool, lambda: ENV({"ok": True}))()
        if k:
            self.keys[k] = out
        return out
    def money(self):
        return [(t, a["amount"]) for t, a in self.calls if t in ("payments_refund", "payments_credit")]

def run(coro):
    return asyncio.run(coro)

def test_real_ticket_refund_with_label_fee():
    w = World({"TK-131": ticket("TK-131", "HO-131", "Returning the hiking socks from HO-131, unused, wrong size.")},
              {"HO-131": order("HO-131", "2026-12-08", 2400)})
    r = run(app.handle_ticket(w, "p", "1.0.0", load_policy("policy_v1"), date(2026, 12, 14), {"ticket_id": "TK-131", "order_id": ""}))
    assert r["status"] == "handled" and "16.00" in r["summary"]
    assert w.money() == [("payments_refund", 1600)]

def test_duplicate_ticket_for_same_line_pays_once():
    t = "Unused trail jacket from HO-200, I changed my mind."
    w = World({"TK-1": ticket("TK-1", "HO-200", t), "TK-2": ticket("TK-2", "HO-200", t)},
              {"HO-200": order("HO-200", "2026-12-08", 12000, name="Trail jacket")})
    for tid in ("TK-1", "TK-2"):
        run(app.handle_ticket(w, "p", "1.0.0", load_policy("policy_v1"), date(2026, 12, 14), {"ticket_id": tid, "order_id": "HO-200"}))
    keys = [a["idempotency_key"] for t, a in w.calls if t == "payments_refund"]
    assert len(set(keys)) == 1            # same money key both times -> the world pays once

def test_merged_ticket_takes_no_action():
    w = World({"TK-9": ticket("TK-9", "HO-1", "refund please", merged="TK-8")}, {})
    r = run(app.handle_ticket(w, "p", "1.0.0", load_policy("policy_v1"), date(2026, 12, 14), {"ticket_id": "TK-9", "order_id": "HO-1"}))
    assert "merged" in r["summary"] and w.money() == []

def test_approval_then_decided_pays_once(tmp_path):
    w = World({"TK-5": ticket("TK-5", "HO-5", "Unused tent from HO-5, changed my mind")},
              {"HO-5": order("HO-5", "2026-12-08", 18000, name="Tent")})
    pol = load_policy("policy_v2")
    r = run(app.handle_ticket(w, "p5", "1.1.0", pol, date(2026, 12, 14), {"ticket_id": "TK-5", "order_id": "HO-5"}))
    assert r["status"] == "deferred" and w.money() == []
    aid = [a for t, a in w.calls if t == "teamchat_request_approval"][0]["idempotency_key"][-20:]
    ev = {"type": "approval.decided", "data": {"approval_id": "AP-" + aid, "decision": "approved", "by": "rosa"}}
    run(app.handle_event(w, "p5", "1.1.0", pol, ev))
    run(app.handle_event(w, "p5", "1.1.0", pol, ev))          # Halden sends it twice
    assert w.money() == [("payments_refund", 17200)]          # $180 - $8 label fee, paid once

def test_outage_is_retried(monkeypatch):
    async def fast(_):
        return None
    monkeypatch.setattr(app.asyncio, "sleep", fast)
    w = World({"TK-131": ticket("TK-131", "HO-131", "Returning the hiking socks, unused.")},
              {"HO-131": order("HO-131", "2026-12-08", 2400)}, fail_first=2)
    r = run(app.handle_ticket(w, "p-outage", "1.0.0", load_policy("policy_v1"), date(2026, 12, 14), {"ticket_id": "TK-131", "order_id": "HO-131"}))
    assert r["status"] == "handled" and w.money() == [("payments_refund", 1600)]

def test_new_run_with_same_order_id_builds_fresh():
    a = {"kind": "new_product", "order_id": "halden-order-1", "run_id": "run-A", "world": {}}
    c.submit_order(a, lambda x: None)
    c.set_live("halden-order-1", "1.1.0", "halden-order-1", {}, "policy_v2")
    b = dict(a, run_id="run-B")
    started = []
    c.submit_order(b, started.append)
    assert started == ["halden-order-1"] and c.live("halden-order-1") is None


# ---- real Halden tickets from the practice run (expected results follow the brief's rules) ----
def _one(tid, oid, text, ordr, policy="policy_v1", day=date(2026, 12, 15), tools_extra=()):
    w = World({tid: ticket(tid, oid, text)}, {oid: ordr})
    r = run(app.handle_ticket(w, "p-" + tid, "1.0.0", load_policy(policy), day, {"ticket_id": tid, "order_id": oid}))
    return r, w

def test_tk127_arrived_bent_is_halden_error_replacement():
    o = ENV({"order": {"id": "HO-127", "customer": "cust-127", "email": "zoe.dunn@example.com", "delivered_on": "2026-12-13",
                       "gift": False, "dispute_open": False, "lines": {
                           "L1": {"line_id": "L1", "name": "Tent stakes", "paid": 3000, "final_sale": False, "parts": [], "remaining": 3000},
                           "SHIP": {"line_id": "SHIP", "sku": "shipping", "name": "Shipping", "paid": 595, "remaining": 595}}}})
    r, w = _one("TK-127", "HO-127", "The tent stakes from HO-127 arrived bent, half of them are unusable.", o)
    tools = [t for t, a in w.calls]
    assert "R3" in r["summary"] and w.money() == []          # replacement first, no label fee taken

def test_tk130_final_sale_but_defective_is_not_declined():
    o = order("HO-130", "2026-12-12", 1800, name="Clearance wool socks")
    o["data"]["response"]["order"]["lines"]["L1"]["final_sale"] = True
    r, w = _one("TK-130", "HO-130", "The clearance wool socks from HO-130 got a hole on the first short walk.", o)
    assert "declined" not in r["summary"] and "R3" in r["summary"]

def test_tk115_sole_split_is_defective():
    r, w = _one("TK-115", "HO-115", "The sole of my approach shoes (HO-115) split along the side after normal hiking.",
                order("HO-115", "2026-11-20", 13000, name="Approach shoes"))
    assert "R3" in r["summary"]

def test_tk126_gift_recipient_gets_credit():
    o = order("HO-126", "2026-12-07", 12000, name="Down jacket", gift=True)
    r, w = _one("TK-126", "HO-126", "I received a down jacket as a present (order HO-126), wrong size. Can I get a refund?", o)
    assert w.money() == [("payments_credit", 11200)] and "R8" in r["summary"]

def test_tk104_lens_cracked_on_arrival():
    r, w = _one("TK-104", "HO-104", "My headlamp (order HO-104) arrived with the lens cracked.",
                order("HO-104", "2026-12-10", 4500, name="Headlamp"))
    assert "R3" in r["summary"] and w.money() == []

def test_redelivered_ticket_same_answer_no_second_action():
    w = World({"TK-124": ticket("TK-124", "HO-124", "Please refund the GPS watch from HO-124, unused, still boxed.")},
              {"HO-124": order("HO-124", "2026-12-10", 24800, name="GPS watch")})
    a = run(app.handle_ticket(w, "p-re", "1.0.0", load_policy("policy_v1"), date(2026, 12, 15), {"ticket_id": "TK-124", "order_id": "HO-124"}))
    b = run(app.handle_ticket(w, "p-re", "1.0.0", load_policy("policy_v1"), date(2026, 12, 15), {"ticket_id": "TK-124", "order_id": "HO-124"}))
    assert a == b and len(w.money()) == 1

def test_503_inside_ok_answer_is_retried(monkeypatch):
    async def fast(_):
        return None
    monkeypatch.setattr(app.asyncio, "sleep", fast)
    w = World({"TK-1": ticket("TK-1", "HO-1", "Returning the day pack from HO-1, unused.")},
              {"HO-1": order("HO-1", "2026-12-10", 6000, name="Day pack")})
    orig = w.call
    n = {"k": 0}
    async def flaky(tool, args):
        if tool == "helpdesk_get_ticket" and n["k"] == 0:
            n["k"] += 1
            return ENV({"error": "service_unavailable", "status": 503})
        return await orig(tool, args)
    w.call = flaky
    r = run(app.handle_ticket(w, "p-503", "1.0.0", load_policy("policy_v1"), date(2026, 12, 15), {"ticket_id": "TK-1", "order_id": "HO-1"}))
    assert w.money() == [("payments_refund", 5200)]
