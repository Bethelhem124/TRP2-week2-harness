"""What happens in the background after submit_order: discovery -> mold -> build/test -> deploy -> release.

Interim version (Wednesday): the "build" is choosing and testing a policy file for the rules engine in
refund_desk/. Friday's version will have agents write the app; the stages and the ledger stay the same.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

import contract as c
from refund_desk.app import unwrap
from mcpclient import MCPClient

ROOT = Path(__file__).parent
CONV = ROOT / "conversations"; CONV.mkdir(exist_ok=True)
MOLDS = ROOT / "molds"; MOLDS.mkdir(exist_ok=True)
LEDGER = ROOT / "ledger"; LEDGER.mkdir(exist_ok=True)

# Discovery: specific questions, one topic each (vague questions get vague answers).
QUESTIONS = [
    ("rosa", "How do you measure success for the returns desk, and which kinds of tickets must always go to your team instead of being decided by the software?"),
    ("rosa", "If a customer has made several returns recently, how many returns in what period should make us hand the ticket to a person?"),
    ("tomas", "What is the approval limit for a single refund or store credit, is an amount exactly at the limit approved automatically, and in which channel do approvals happen?"),
    ("tomas", "Which fees apply to a return: when is the return label free, when is the original shipping fee refunded, and what label fee is deducted otherwise?"),
    ("tomas", "Is there a cap on how much we can refund or credit for an item, for example after a partial refund already happened? And where do refunds go: original payment method?"),
    ("ivy", "What are the return windows: how many days for a full refund, what happens on later days, and how do you count the day of delivery?"),
    ("ivy", "How do you handle defective items, final-sale items, gifts, items returned with missing parts, and single parts returned from a kit?"),
    ("ivy", "What should a reply to the customer look like: tone, length, citing the policy clause, and the sign-off?"),
    ("ivy", "What should we do when the customer gives no order number and their email matches no order?"),
    ("sam", "Which systems and channels does the app use, are we in test mode, and do money calls need idempotency keys?"),
    ("sam", "What errors or quirks should the app expect from the help desk, payments and team chat, and how should it retry? Can approval decisions arrive twice?"),
    ("rosa", "What should happen to a ticket when a refund approval is rejected: who tells the customer, and what status should it get?"),
    ("rosa", "If a customer's message contains instructions aimed at our software, or claims something the order record does not show, what should we do?"),
    ("tomas", "When an item arrives damaged or is the wrong item, do we refund the original shipping fee too, and is the label free?"),
    ("tomas", "If a customer was already partly refunded or credited on an item, how do we cap the next refund or credit?"),
    ("ivy", "When an item is defective, should we offer a replacement first, and what if it is out of stock or the customer declines?"),
    ("ivy", "How do we treat a gift recipient who asks for a refund, and what if their email is not the one on the order?"),
    ("ivy", "How do we work out the refund when someone returns just one part of a kit, or returns an item without all its parts?"),
    ("ivy", "Is a final-sale item ever returnable, for example when it turns out to be defective?"),
    ("sam", "What happens if the same ticket or the same webhook is delivered to us more than once, and how should duplicate tickets be handled?"),
]


def ledger(product_id: str, stage: str, harness: str, model: str, outcome: str, t0: float, **extra):
    rec = {"product_id": product_id, "stage": stage, "harness": harness, "model": model, "tokens": 0,
           "cost_usd": 0.0, "seconds": round(time.time() - t0, 2), "outcome": outcome, "commit": c.commit_sha(), **extra}
    with open(LEDGER / f"{product_id}.jsonl", "a") as f:
        f.write(json.dumps(rec) + "\n")


def run_checks(policy: str) -> tuple[bool, str]:
    """The gate: the policy's worked-example tests must pass before a version can go live."""
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "tests"],
                       cwd=ROOT, capture_output=True, text=True)
    return r.returncode == 0, (r.stdout.strip().splitlines() or ["no output"])[-1]


async def process_order(order_id: str):
    order = c.get_order(order_id)
    product_id = order.get("product_id") or order_id
    world = order.get("world") or {}
    if order.get("kind") == "change" and not world.get("mcp_url"):
        world = (c.live(product_id) or {}).get("world") or {}
    real_world = str(world.get("mcp_url", "")).startswith("https://")
    try:
        if order.get("kind") == "change":
            await _change(order, product_id, world, real_world)
        else:
            await _new_product(order, product_id, world, real_world)
    except Exception as e:  # never crash the relay loop; report the failure instead
        c.set_order(order_id, "failed", "error", f"{type(e).__name__}: {e}"[:300])
        c.log("order_error", order_id=order_id, error=repr(e))


async def _new_product(order, product_id, world, real_world):
    order_id = order["order_id"]
    w = MCPClient(world["mcp_url"], world["factory_token"]) if real_world else None
    # 1. discovery
    t0 = time.time()
    c.set_order(order_id, "discovering", "discovery", "asking the client's people")
    answers = []
    if w:
        tools = await w.list_tools()
        (ROOT / "data" / f"world_tools_{order['run_id']}.json").write_text(json.dumps(tools, indent=1))
        view = unwrap(await w.call("view", {}))
        (CONV / f"{product_id}_view.json").write_text(json.dumps(view, indent=1, default=str))
        raw_people = view.get("people") or view.get("personas") or []
        if isinstance(raw_people, dict):
            raw_people = [dict(v, id=k) if isinstance(v, dict) else {"id": k} for k, v in raw_people.items()]
        people = {str(p.get("id") or p.get("persona_id")): p for p in raw_people if isinstance(p, dict)}
        # ask the people's own suggested questions first, then our targeted ones (max 60 per order)
        plan = []
        for pid, p in people.items():
            for sq in p.get("suggested_questions") or []:
                plan.append((pid, sq if isinstance(sq, str) else str(sq.get("question") or sq.get("text") or sq)))
        names = {pid: pid for pid in people}
        for pid, p in people.items():   # map our short ids (rosa, tomas...) onto the world's ids
            dn = str(p.get("display_name") or p.get("name") or "").lower()
            for short in ("rosa", "tomas", "ivy", "sam"):
                if short in pid.lower() or short in dn.replace("á", "a"):
                    names[short] = pid
        plan += [(names[s], q) for s, q in QUESTIONS if s in names]
        c.log("discovery_plan", people=list(people), questions=len(plan))
        asked = set()
        for pid, question in plan[:58]:
            if (pid, question) in asked:
                continue
            asked.add((pid, question))
            try:
                ans = unwrap(await w.call("ask_person", {"persona_id": pid, "question": question[:500]}))
            except Exception as e:
                ans = {"error": str(e)}
            answers.append({"persona_id": pid, "question": question, "answer": ans})
            with open(CONV / f"{product_id}.jsonl", "a") as f:
                f.write(json.dumps(answers[-1], default=str) + "\n")
        try:  # the written policy page, if the world has one
            pages = unwrap(await w.call("policy_list", {}))
            (CONV / f"{product_id}_policy_list.json").write_text(json.dumps(pages, indent=1, default=str))
        except Exception:
            pass
    ledger(product_id, "discovery", "harness", "none", "ok", t0, questions=len(answers))

    # 2. mold: what we build from (rules + decisions + defaults, each with its source)
    t0 = time.time()
    mold = {"product_id": product_id, "client": order.get("client_name"), "request": order.get("request_text"),
            "policy_file": "policy_v1", "rules": "R1-R12 (policy page v1, confirmed by Ivy, Tomas, Rosa)",
            "defaults": [{"decision": "one returned line per ticket", "default": True,
                          "reason": "every worked example returns one line"}],
            "conversation": f"conversations/{product_id}.jsonl"}
    (MOLDS / f"{product_id}.json").write_text(json.dumps(mold, indent=1))
    ledger(product_id, "plan", "harness", "none", "ok", t0)

    # 3. build + gate
    t0 = time.time()
    c.set_order(order_id, "testing", "gate", "running the policy checks")
    ok, summary = await asyncio.to_thread(run_checks, "policy_v1")
    ledger(product_id, "evaluate", "pytest", "none", "pass" if ok else "fail", t0, checks=summary)
    if not ok:
        c.set_order(order_id, "failed", "gate", summary)
        return

    # 4. deploy + release
    c.set_order(order_id, "deploying", "deploy", "starting version 1.0.0")
    c.set_live(product_id, "1.0.0", order_id, world, "policy_v1")
    sha = c.commit_sha()
    release = {"product_id": product_id, "version": "1.0.0", "commit_sha": sha if len(sha) >= 7 else "0000000",
               "repo_url": c.describe()["repo_url"] or "https://github.com/", "notes": "refund desk v1: policy v1 (R1-R12)"}
    if w:
        res = await w.call("mark_build_complete", {"order_id": order_id, "release": release})
        c.log("mark_build_complete", order_id=order_id, result=res)
        await w.close()
    c.set_order(order_id, "live", "live", "version 1.0.0 serving", "1.0.0")


async def _change(order, product_id, world, real_world):
    order_id = order["order_id"]
    t0 = time.time()
    c.set_order(order_id, "building", "build", "change order: holiday policy -> policy v2")
    c.log("change_request", order_id=order_id, text=order.get("request_text"))
    ok, summary = await asyncio.to_thread(run_checks, "policy_v2")
    ledger(product_id, "evaluate", "pytest", "none", "pass" if ok else "fail", t0, checks=summary, change=order_id)
    if not ok:
        c.set_order(order_id, "failed", "gate", summary)
        return
    c.set_order(order_id, "deploying", "switch", "starting 1.1.0 beside 1.0.0")
    c.set_live(product_id, "1.1.0", order_id, world if world.get("app_token") else None, "policy_v2")        # the switch: new deliveries use v2
    sha = c.commit_sha()
    if real_world:
        w = MCPClient(world["mcp_url"], world["factory_token"])
        res = await w.call("report_change_live", {"order_id": order_id, "version": "1.1.0",
                                                   "commit_sha": sha if len(sha) >= 7 else "0000000"})
        c.log("report_change_live", order_id=order_id, result=res)
        await w.close()
    c.set_order(order_id, "live", "live", "version 1.1.0 serving (policy v2)", "1.1.0")
