"""After a learning run: write learn_report.txt with everything we need to build the next version (no secrets)."""
import glob, json, re
SECRET = re.compile(r"token|secret|authorization|relay_key|api_key", re.I)
def red(x):
    if isinstance(x, dict): return {k: ("***" if SECRET.search(k) else red(v)) for k, v in x.items()}
    if isinstance(x, list): return [red(v) for v in x]
    return x
out = []; P = out.append
P("== PEOPLE: QUESTIONS AND ANSWERS")
for f in sorted(glob.glob("conversations/*.jsonl")):
    for line in open(f):
        a = json.loads(line); P(f"[{a['persona_id']}] Q: {a['question']}\n    A: {json.dumps(a['answer'], default=str)[:1500]}")
P("\n== VIEW (brief + people)")
for f in sorted(glob.glob("conversations/*_view.json")): P(open(f).read()[:4000])
P("\n== POLICY PAGES")
for f in sorted(glob.glob("conversations/*_policy_pages.json")): P(open(f).read()[:20000])
for f in sorted(glob.glob("conversations/*_policy_list.json")): P("list: " + open(f).read()[:3000])
P("\n== TOOLS (name | required | fields | enums)")
for f in sorted(glob.glob("data/world_tools_*.json"))[-1:]:
    for t in json.load(open(f)):
        s = t.get("inputSchema") or {}; props = s.get("properties") or {}
        enums = {k: v.get("enum") for k, v in props.items() if isinstance(v, dict) and v.get("enum")}
        P(f"{t['name']} | {s.get('required')} | {list(props)} | {enums} | {str(t.get('description',''))[:200]}")
ev = [json.loads(l) for l in open("data/log.jsonl")]
P("\n== TICKETS (text + records), up to 60")
for e in [e for e in ev if e["event"] == "larkspur_ticket"][:60]:
    P(f"-- {e['ticket_id']}\nTICKET: {e['ticket'][:1500]}\nRECORDS: {e['records'][:3000]}")
P("\n== JOBS")
for e in ev:
    if e["event"] == "larkspur_job": P(json.dumps(red(e), default=str)[:8000])
P("\n== WEBHOOKS")
for e in ev:
    if e["event"] == "larkspur_webhook": P(json.dumps(red(e.get("item")), default=str)[:1500])
P("\n== DELIVERY KINDS + CHANGE ORDER")
for e in ev:
    if e["event"] == "larkspur_delivery" and e.get("kind") != "ticket.created": P(json.dumps(red(e), default=str)[:1500])
    if e["event"] == "change_request": P("CHANGE: " + str(e.get("text"))[:3000])
P("\n== ERRORS")
for e in ev:
    if e["event"] in ("delivery_error", "handler_error", "order_error", "policy_pages_error") or (e["event"] == "world_call" and not e.get("ok")):
        P(json.dumps(red(e), default=str)[:600])
open("learn_report.txt", "w").write("\n".join(out)); print("learn_report.txt written:", len(out), "entries")
