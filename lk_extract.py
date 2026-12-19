"""Pull the graded cases out of a run's diary: every LK ticket (text + records), the change order, approvals.

usage: uv run python lk_extract.py data_larkspur1/log.jsonl   ->  lk_cases.txt
"""
import json
import re
import sys

SECRET = re.compile(r"(swrelay\.v1\.\S+|sk-or-\S+|whsec_\S+|\"(app_token|factory_token|token|secret)\": \"[^\"]+\")")

path = sys.argv[1] if len(sys.argv) > 1 else "data_larkspur1/log.jsonl"
out, seen = [], set()
for line in open(path, encoding="utf-8"):
    try:
        e = json.loads(line)
    except ValueError:
        continue
    ev = e.get("event", "")
    s = json.dumps(e, default=str)
    keep = False
    if ev in ("larkspur_ticket", "lk_read") and re.search(r'"LK-\d+', s):
        keep = True
    elif ev == "relay_item" and ("submit_order" in s or "change" in s.lower() or "webhook" in s):
        keep = True
    elif ev in ("change_request", "larkspur_webhook", "report_change_live", "lk_change_applied", "deliver") and (
            ev != "deliver" or re.search(r'"LK-\d+|change', s)):
        keep = True
    elif ev == "world_call" and re.search(r"teamchat_|payments_refund|payments_issue_credit|kitchen_file", s):
        keep = True
    if keep:
        s = SECRET.sub("[hidden]", s)
        key = s[:400]
        if key not in seen:
            seen.add(key)
            out.append(s[:4000])
open("lk_cases.txt", "w", encoding="utf-8").write("\n".join(out))
print(f"lk_cases.txt written: {len(out)} entries")
