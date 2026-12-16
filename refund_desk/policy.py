"""Halden Trail refund desk: the returns policy as plain, testable code.

The policy NUMBERS live in a policy file (policy_v1.json, policy_v2.json), so a change order is
"load a new file", not new code. This module turns facts about one return into a DECISION:
what to do, how much, which rules it rests on. It calls no service and no model, so the same
facts always give the same decision (and the tests can check every cent).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

HERE = Path(__file__).parent
CENT = Decimal("0.01")


def money(x) -> Decimal:
    return Decimal(str(x)).quantize(CENT, rounding=ROUND_HALF_UP)


def load_policy(name: str) -> dict:
    return json.loads((HERE / f"{name}.json").read_text())


# ---------------- the facts the decision needs ----------------

@dataclass
class Line:
    line_id: str
    name: str
    price_paid: Decimal                 # what the customer paid for this line (tax included)
    final_sale: bool = False
    already_refunded: Decimal = Decimal("0")
    kit_parts: dict[str, Decimal] | None = None   # part name -> list price, when the line is a kit


@dataclass
class Order:
    order_id: str
    email: str
    delivered: date
    shipping_fee: Decimal
    gift: bool
    open_dispute: bool
    lines: list[Line]


@dataclass
class ReturnFacts:
    """What the customer's message says, as structured facts (read by a model or by hand)."""
    line_ids: list[str]                       # which lines they return
    reason: str = "changed_mind"              # changed_mind | too_big | wrong_item | damaged_on_arrival | defective | other
    condition: str = "unused"                 # unused | used
    wants: str = "refund"                     # refund | credit | exchange | replacement | unspecified
    kit_part: str | None = None               # for kits: the one part returned (R12)
    missing_parts: bool = False               # returned without parts it was sold with (R7)
    safety_incident: bool = False             # injury or safety incident (R11)
    legal_threat: bool = False                # (R11)
    replacement_declined: bool = False        # customer already declined a replacement (R3)


@dataclass
class Decision:
    kind: str                                 # refund | credit | offer_credit_or_exchange | replacement | decline | ask_customer | hand_to_person
    amount: Decimal = Decimal("0")
    rules: list[str] = field(default_factory=list)
    needs_approval: bool = False
    free_label: bool = False
    status: str = "solved"                    # solved | waiting_on_customer | with_person
    detail: str = ""
    fallback_refund: Decimal | None = None    # R3: refund if the replacement is out of stock or declined


# ---------------- the rules ----------------

HALDEN_ERRORS = {"wrong_item", "damaged_on_arrival", "defective"}


def day_number(delivered: date, today: date) -> int:
    """Day of delivery is day 0 (so day 30 is inside a 30-day window)."""
    return (today - delivered).days


def refund_window(policy: dict, delivered: date) -> int:
    """R1, with the holiday rule of policy v2 (delivered in a date range -> longer window)."""
    hol = policy.get("holiday_window")
    if hol and date.fromisoformat(hol["delivered_from"]) <= delivered <= date.fromisoformat(hol["delivered_to"]):
        return hol["days"]
    return policy["refund_window_days"]


def line_value(line: Line, facts: ReturnFacts) -> tuple[Decimal, list[str]]:
    """The returned item's value before fees: R12 kit share, then R7 missing-parts deduction."""
    rules = []
    value = line.price_paid
    if line.kit_parts and facts.kit_part:
        total_list = sum(line.kit_parts.values())
        value = money(line.price_paid * line.kit_parts[facts.kit_part] / total_list)
        rules.append("R12")
    if facts.missing_parts:
        value = money(value * (Decimal(1) - Decimal("0.15")))
        rules.append("R7")
    return value, rules


def decide(order: Order | None, facts: ReturnFacts | None, policy: dict, today: date,
           customer_returns_90d: int = 0) -> Decision:
    # R9: we must know which order it is.
    if order is None:
        return Decision("ask_customer", rules=["R9"], status="waiting_on_customer",
                        detail="ask for the order number or the email used on the order")

    # R11: some tickets always go to a person, before any money decision.
    r11 = []
    if facts.safety_incident: r11.append("injury or safety incident")
    if facts.legal_threat: r11.append("legal threat")
    if order.open_dispute: r11.append("open payment dispute")
    if customer_returns_90d > policy["max_returns_90d"]: r11.append(f"{customer_returns_90d} returns in 90 days")
    if r11:
        return Decision("hand_to_person", rules=["R11"], status="with_person", detail="; ".join(r11))

    day = day_number(order.delivered, today)
    halden_error = facts.reason in HALDEN_ERRORS
    lines = [l for l in order.lines if l.line_id in facts.line_ids]
    line = lines[0]                                      # Halden Trail tickets return one line
    value, rules = line_value(line, facts)
    remaining = line.price_paid - line.already_refunded  # R6 cap

    # R3: defects are covered for a year, worn or not: replacement first.
    if facts.reason in ("defective", "damaged_on_arrival") and day <= policy["defect_cover_days"]:
        refund = money(min(value + order.shipping_fee, remaining + order.shipping_fee))
        rules = ["R3", "R5"] + rules
        if facts.replacement_declined:
            return _with_approval(Decision("refund", refund, rules, free_label=True,
                                           detail="replacement declined: full refund incl. shipping"), policy)
        return Decision("replacement", Decimal("0"), rules, free_label=True,
                        detail="replacement with a free label", fallback_refund=refund)

    # R4: final sale cannot be returned unless defective.
    if line.final_sale:
        return Decision("decline", rules=["R4"], detail="final-sale item, not defective")

    # R1/R2 cover UNUSED items in original condition: a used, non-defective item cannot be returned.
    if facts.condition == "used" and facts.reason not in HALDEN_ERRORS:
        return Decision("decline", rules=["R1", "R2"], detail="used item, not defective: not returnable")

    # R5: fees. Halden's error: free label and the shipping fee back. Otherwise $8 label fee once.
    if halden_error:
        amount = value + order.shipping_fee
        rules += ["R5"]
        free_label = True
    else:
        amount = value - Decimal(str(policy["label_fee"]))
        rules += ["R5"]
        free_label = False
    amount = money(min(amount, remaining + (order.shipping_fee if halden_error else 0)))   # R6

    window = refund_window(policy, order.delivered)
    window_rule = "R1"

    # R8: gifts get store credit only.
    if order.gift:
        credit = amount
        return _with_approval(Decision("credit", money(credit), ["R8"] + rules, free_label=free_label,
                                       detail="gift recipient: store credit"), policy)

    if day <= window or facts.reason == "wrong_item":
        return _with_approval(Decision("refund", amount, [window_rule] + rules, free_label=free_label,
                                       detail=f"day {day}, inside the {window}-day window"), policy)

    if day <= policy["late_window_days"]:
        credit = amount
        rules2 = ["R2"] + rules
        if policy.get("late_credit_bonus"):
            credit = money(credit * (Decimal(1) + Decimal(str(policy["late_credit_bonus"]))))
        return Decision("offer_credit_or_exchange", credit, rules2, status="waiting_on_customer",
                        detail=f"day {day}: store credit or exchange, not a refund")

    return Decision("decline", rules=["R2"], detail=f"day {day}: after day {policy['late_window_days']}, no return")


def _with_approval(d: Decision, policy: dict) -> Decision:
    """R10: a single refund or credit ABOVE the limit waits for approval (exactly the limit does not)."""
    if d.amount > Decimal(str(policy["approval_limit"])):
        d.needs_approval = True
        d.rules = d.rules + ["R10"]
    return d
