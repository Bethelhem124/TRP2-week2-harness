"""Summarise data/log.jsonl into diag_report.txt (secrets hidden) so a run can be reviewed in one go."""
import json, re, collections
SECRET = re.compile(r"token|secret|key|authorization", re.I)
def red(x):
    if isinstance(x, dict): return {k: ("***" if SECRET.search(k) and k != "idempotency_key" else red(v)) for k, v in x.items()}
    if isinstance(x, list): return [red(v) for v in x]
    return x
ev = [json.loads(l) for l in open("data/log.jsonl")]
out = []; P = out.append
P("== EVENT COUNTS"); P(json.dumps(collections.Counter(e["event"] for e in ev), indent=1))
items = [e["item"] for e in ev if e["event"] == "relay_item"]
P("== RELAY ITEMS (kind/tool)"); P(json.dumps(collections.Counter(f'{i.get("kind")}/{i.get("tool")}' for i in items), indent=1))
seen = set()
for i in items:
    a = i.get("args") or {}
    k = (i.get("kind"), i.get("tool"), a.get("kind") or a.get("type"))
    if k in seen: continue
    seen.add(k); P(f"-- sample {k}"); P(json.dumps(red(i))[:1500])
P("== DECISIONS"); P(json.dumps(collections.Counter(f'{e.get("kind")} {e.get("rules")}' for e in ev if e["event"] == "decision"), indent=1))
P("== DELIVERIES"); P(json.dumps(collections.Counter(f'{e.get("kind")} -> {e.get("status")}' for e in ev if e["event"] == "deliver"), indent=1))
P("== ERRORS")
errs = collections.Counter((e["event"], e.get("tool", ""), str(e.get("error", ""))[:200]) for e in ev
                           if e["event"] in ("handler_error", "delivery_error", "order_parse_error", "relay_error", "world_tools_error", "order_error")
                           or (e["event"] == "world_call" and not e.get("ok")))
for k, n in errs.most_common(25): P(f"{n}x {k}")
P("== ONE ANSWER PER SHOP TOOL"); done = set()
for e in ev:
    if e["event"] == "world_call" and e.get("ok") and e["tool"] not in done:
        done.add(e["tool"]); P(f'-- {e["tool"]} args={json.dumps(red(e.get("args")))[:300]}'); P(str(e.get("result"))[:800])
P("== SHOP TOOL LIST")
for e in ev:
    if e["event"] == "world_tools": P(json.dumps(e["tools"])); break
open("diag_report.txt", "w").write("\n".join(out)); print("report written:", len(out), "lines")
