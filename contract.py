"""The Factory contract v1: what the harness does for describe, submit_order, order_status, deliver
and the world's webhooks. Transport-free: relay.py (and server.py) only move messages in and out.

State lives in SQLite (data/harness.db) so a restart loses nothing:
  orders      one row per order (new_product or change)
  products    which version of each product is live
  deliveries  first answer per (product_id, request_id): a repeat returns it and changes nothing
  events      webhook ids already handled (dedupe)
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

ROOT = Path(__file__).parent
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
NAME, VERSION = "bethelhem-delivery-harness", "0.4.0"

_lock = threading.Lock()
_db = sqlite3.connect(os.environ.get("HARNESS_DB", str(DATA / "harness.db")), check_same_thread=False)
_db.executescript("""
CREATE TABLE IF NOT EXISTS orders (order_id TEXT PRIMARY KEY, product_id TEXT, kind TEXT, state TEXT,
  stage TEXT, note TEXT, release TEXT, body TEXT, created REAL);
CREATE TABLE IF NOT EXISTS products (product_id TEXT PRIMARY KEY, live_version TEXT, order_id TEXT, world TEXT,
  policy TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS deliveries (product_id TEXT, request_id TEXT, result TEXT, served_at REAL,
  PRIMARY KEY (product_id, request_id));
CREATE TABLE IF NOT EXISTS events (event_key TEXT PRIMARY KEY, result TEXT, at REAL);
""")


def q(sql, args=()):
    with _lock:
        cur = _db.execute(sql, args)
        _db.commit()
        return cur.fetchall()


def log(event: str, **data):
    """Append-only run log (deliveries/, conversations/ and the ledger are built from it)."""
    with open(Path(os.environ.get("HARNESS_LOG", str(DATA / "log.jsonl"))), "a") as f:
        f.write(json.dumps({"t": time.time(), "event": event, **data}, default=str) + "\n")


def commit_sha() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, stderr=subprocess.DEVNULL).strip()
    except Exception:
        return "0000000"


# ---------------- describe ----------------

def describe() -> dict:
    return {"contract_version": "1", "name": NAME, "version": VERSION,
            "repo_url": os.environ.get("HARNESS_REPO_URL", ""),
            "harnesses": ["refund-desk-rules"], "models": ["none (rules in code)"]}


# ---------------- orders ----------------

def submit_order(args: dict, start_background) -> dict:
    order_id = args["order_id"]
    row = q("SELECT product_id, kind, body FROM orders WHERE order_id=?", (order_id,))
    if row and json.loads(row[0][2] or "{}").get("run_id") != args.get("run_id"):
        # same order id but a NEW run: forget the old run's product, so the new run is built fresh
        old_pid = row[0][0]
        log("new_run_reset", order_id=order_id, product_id=old_pid, run_id=args.get("run_id"))
        q("DELETE FROM orders WHERE order_id=? OR product_id=?", (order_id, old_pid))
        q("DELETE FROM products WHERE product_id=?", (old_pid,))
        q("DELETE FROM deliveries WHERE product_id=?", (old_pid,))
        row = None
    if row:                                  # same order twice = one order, and the SAME answer as the first time
        return {"accepted": True, "product_id": row[0][0], "message": f"{row[0][1]} order queued"}
    kind = args.get("kind", "new_product")
    product_id = args.get("product_id") or order_id
    q("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?)",
      (order_id, product_id, kind, "queued", "accepted", "", None, json.dumps(args), time.time()))
    log("order", order_id=order_id, kind=kind, product_id=product_id, request_text=args.get("request_text"))
    start_background(order_id)
    return {"accepted": True, "product_id": product_id, "message": f"{kind} order queued"}


def set_order(order_id: str, state: str, stage: str = "", note: str = "", release: str | None = None):
    q("UPDATE orders SET state=?, stage=?, note=?, release=COALESCE(?, release) WHERE order_id=?",
      (state, stage, note, release, order_id))
    log("order_state", order_id=order_id, state=state, stage=stage, note=note, release=release)


def order_status(args: dict) -> dict:
    row = q("SELECT state, stage, note, release FROM orders WHERE order_id=?", (args["order_id"],))
    if not row:
        return {"state": "failed", "stage": "unknown", "note": "no such order"}
    state, stage, note, release = row[0]
    out = {"state": state, "stage": stage, "note": note}
    if release:
        out["release"] = release            # a version string, e.g. "1.0.0"
    return out


def get_order(order_id: str) -> dict:
    return json.loads(q("SELECT body FROM orders WHERE order_id=?", (order_id,))[0][0])


# ---------------- products and versions ----------------

def set_live(product_id: str, version: str, order_id: str, world: dict | None, policy: str):
    """Blue-green switch: one row update. A delivery reads the live version once, at its start,
    so a delivery that began on the old version finishes on it and the next one uses the new one."""
    old = q("SELECT world FROM products WHERE product_id=?", (product_id,))
    world_json = json.dumps(world) if world else (old[0][0] if old else None)
    q("INSERT INTO products VALUES (?,?,?,?,?,?) ON CONFLICT(product_id) DO UPDATE SET "
      "live_version=excluded.live_version, policy=excluded.policy, world=excluded.world, updated=excluded.updated",
      (product_id, version, order_id, world_json, policy, time.time()))
    log("switch", product_id=product_id, version=version, policy=policy)


def live(product_id: str) -> dict | None:
    row = q("SELECT live_version, world, policy, order_id FROM products WHERE product_id=?", (product_id,))
    if not row:
        return None
    v, w, p, o = row[0]
    return {"version": v, "world": json.loads(w) if w else None, "policy": p, "order_id": o}


# ---------------- deliveries (exactly once per request_id) ----------------

async def deliver(args: dict, handle) -> dict:
    product_id, request_id = args["product_id"], args["request_id"]
    first = q("SELECT result FROM deliveries WHERE product_id=? AND request_id=?", (product_id, request_id))
    if first:
        log("deliver_repeat", product_id=product_id, request_id=request_id)
        return json.loads(first[0][0])
    t0 = time.time()
    result = await handle(args)          # the app does the work (refund_desk/app.py)
    result["request_id"] = request_id
    q("INSERT OR IGNORE INTO deliveries VALUES (?,?,?,?)", (product_id, request_id, json.dumps(result), time.time()))
    log("deliver", product_id=product_id, request_id=request_id, kind=args.get("kind"),
        virtual_now=args.get("virtual_now"), status=result.get("status"),
        served_by_version=result.get("served_by_version"), summary=result.get("summary"),
        ms=int((time.time() - t0) * 1000))
    # first writer wins, even if two copies raced
    return json.loads(q("SELECT result FROM deliveries WHERE product_id=? AND request_id=?",
                        (product_id, request_id))[0][0])


def event_seen(key: str) -> bool:
    """True if this webhook/event was already handled; otherwise marks it as handled."""
    with _lock:
        cur = _db.execute("INSERT OR IGNORE INTO events VALUES (?,?,?)", (key, "", time.time()))
        _db.commit()
        return cur.rowcount == 0
