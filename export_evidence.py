"""Turn each run's private diary (data*/log.jsonl) into evidence files that are safe to publish.

usage:  uv run python export_evidence.py halden_final=data_halden larkspur_run1=data_larkspur1 \
                                         larkspur_run2=data_larkspur2 larkspur_run3=data
writes: evidence/<label>/summary.json   counts computed from the diary (every figure in RESULTS.md comes from here)
        evidence/<label>/deliveries.csv one row per delivery: request id, kind, virtual time, status, version, ms, summary
        evidence/<label>/money.csv      every refund / credit / approval call and whether the world accepted it
        evidence/conversations/         the questions the factory asked the client's people and their answers
        evidence/<label>/change.json    the change order text, how it was read, and the report_change_live call
Secrets are never copied: tokens, relay keys, webhook secrets and run URLs with tokens are replaced by [hidden].
"""
import csv
import json
import re
import sys
from collections import Counter
from pathlib import Path

SECRET_KEYS = {"app_token", "factory_token", "token", "secret", "inbound_secret", "webhook_secret", "authorization",
               "relay_key", "api_key"}
SECRET_TEXT = re.compile(r"swrelay\.v1\.[\w.\-]+|sk-or-[\w\-]+|whsec_[\w\-]+|eyJ[\w\-]+\.[\w\-]+\.[\w\-]+")


def clean(x):
    if isinstance(x, dict):
        return {k: ("[hidden]" if k.lower() in SECRET_KEYS or "token" in k.lower() or "secret" in k.lower() else clean(v))
                for k, v in x.items()}
    if isinstance(x, list):
        return [clean(v) for v in x]
    if isinstance(x, str):
        return SECRET_TEXT.sub("[hidden]", x)
    return x


def load(path: Path):
    for line in path.open(encoding="utf-8", errors="replace"):
        try:
            yield clean(json.loads(line))
        except ValueError:
            continue


def export(label: str, folder: str):
    log = Path(folder) / "log.jsonl"
    if not log.exists():
        print(f"skip {label}: {log} not found")
        return
    out = Path("evidence") / label
    out.mkdir(parents=True, exist_ok=True)
    events = list(load(log))
    run_ids, scenario, deliveries, money, qa, change = set(), "", [], [], [], {"orders": [], "applied": [], "live": []}
    kinds, statuses, versions = Counter(), Counter(), Counter()
    slow = 0
    for e in events:
        ev = e.get("event")
        item = e.get("item") or {}
        if ev == "relay_item":
            if item.get("run_id"):
                run_ids.add(item["run_id"])
            a = item.get("args") or {}
            if item.get("tool") == "submit_order":
                scenario = scenario or a.get("client_name", "")
                change["orders"].append({"order_id": a.get("order_id"), "kind": a.get("kind"),
                                         "virtual_now": a.get("virtual_now"), "request_text": a.get("request_text")})
        elif ev == "deliver":
            deliveries.append(e)
            kinds[e.get("kind")] += 1
            statuses[e.get("status")] += 1
            versions[e.get("served_by_version")] += 1
        elif ev == "deliver_slow":
            slow += 1
        elif ev == "world_call" and e.get("tool") in ("payments_refund", "payments_issue_credit", "payments_credit",
                                                        "teamchat_request_approval"):
            a = e.get("args") or {}
            money.append({"t": e.get("t"), "tool": e.get("tool"), "ok": e.get("ok"), "attempt": e.get("attempt", 1),
                          "order_id": a.get("order_id") or a.get("subject"), "amount_cents": a.get("amount"),
                          "channel": a.get("channel", ""), "idempotency_key": a.get("idempotency_key"),
                          "result_or_error": (e.get("result") or e.get("error") or "")[:200]})
        elif ev == "world_call" and e.get("tool") == "ask_person" and e.get("ok"):
            a = e.get("args") or {}
            qa.append((a.get("persona_id"), a.get("question"), e.get("result", "")))
        elif ev in ("change_request", "lk_change_applied"):
            change["applied"].append(e)
        elif ev == "report_change_live":
            change["live"].append(e)

    with (out / "deliveries.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["request_id", "kind", "virtual_now", "status", "served_by_version", "ms", "summary"])
        for d in deliveries:
            w.writerow([d.get("request_id"), d.get("kind"), d.get("virtual_now"), d.get("status"),
                        d.get("served_by_version"), d.get("ms"), d.get("summary")])
    with (out / "money.csv").open("w", newline="", encoding="utf-8") as f:
        cols = ["t", "tool", "ok", "attempt", "order_id", "amount_cents", "channel", "idempotency_key", "result_or_error"]
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(money)
    if qa:
      with (out / "discovery.md").open("w", encoding="utf-8") as f:
        f.write(f"# Discovery: {label}\n\nQuestions the factory asked the client's people (ask_person), with the answers as returned.\n\n")
        for who, q, a in qa:
            f.write(f"**{who}**: {q}\n\n> {a[:600]}\n\n")
    (out / "change.json").write_text(json.dumps(change, indent=1, default=str), encoding="utf-8")

    ok_money = [m for m in money if m["ok"] and m["tool"] != "teamchat_request_approval"]
    summary = {
        "label": label, "scenario": scenario, "run_ids": sorted(run_ids), "source": f"{folder}/log.jsonl",
        "diary_events": len(events),
        "deliveries_answered_by_harness": len(deliveries),
        "deliveries_by_kind": dict(kinds), "deliveries_by_status": dict(statuses),
        "deliveries_by_version": dict(versions),
        "answered_deferred_to_meet_deadline": slow,
        "graded_style_tickets_LK_or_TK": sum(1 for d in deliveries if re.match(r"(LK|TK)-", str(d.get("request_id")))),
        "money_calls_accepted": len(ok_money),
        "money_calls_failed_attempts": sum(1 for m in money if not m["ok"]),
        "distinct_money_idempotency_keys": len({m["idempotency_key"] for m in ok_money}),
        "approvals_requested": sum(1 for m in money if m["tool"] == "teamchat_request_approval" and m["ok"]),
        "questions_answered": len(qa),
        "change_orders": [o for o in change["orders"] if o.get("kind") == "change"],
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=1, default=str), encoding="utf-8")
    print(f"{label}: {len(deliveries)} deliveries, {len(ok_money)} money calls, {len(qa)} answers -> {out}/")


if __name__ == "__main__":
    pairs = [a.split("=", 1) for a in sys.argv[1:] if "=" in a]
    if not pairs:
        raise SystemExit(__doc__)
    for label, folder in pairs:
        export(label, folder)
    # the interviews (conversations/) and the cost/stage ledger (ledger/): one line per question / stage, all runs appended
    for src in ("conversations", "ledger", "molds"):
        d = Path(src)
        if d.is_dir():
            dst = Path("evidence") / src
            dst.mkdir(parents=True, exist_ok=True)
            for f in d.glob("*"):
                if f.is_file():
                    txt = f.read_text(encoding="utf-8", errors="replace")
                    lines = []
                    for line in txt.splitlines():
                        try:
                            lines.append(json.dumps(clean(json.loads(line)), default=str))
                        except ValueError:
                            lines.append(SECRET_TEXT.sub("[hidden]", line))
                    if f.suffix == ".json":
                        try:
                            (dst / f.name).write_text(json.dumps(clean(json.loads(txt)), indent=1, default=str), encoding="utf-8")
                            continue
                        except ValueError:
                            pass
                    (dst / f.name).write_text("\n".join(lines) + "\n", encoding="utf-8")
            print(f"{src}/ copied to evidence/{src}/")
    # final safety net: nothing secret may leave
    leaks = [str(p) for p in Path("evidence").rglob("*") if p.is_file() and SECRET_TEXT.search(p.read_text(errors="ignore"))]
    print("secret check:", "CLEAN" if not leaks else f"FOUND in {leaks}")
