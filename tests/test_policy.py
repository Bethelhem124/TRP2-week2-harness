"""The brief's 10 worked examples (E1-E10) and the change-order examples, to the cent."""
from datetime import date
from decimal import Decimal as D
from refund_desk.policy import Line, Order, ReturnFacts, decide, load_policy

V1, V2 = load_policy("policy_v1"), load_policy("policy_v2")
TODAY = date(2026, 12, 14)

def order(price, delivered, ship=0, gift=False, final=False, dispute=False, kit=None):
    return Order("O1", "a@b.c", delivered, D(str(ship)), gift, dispute,
                 [Line("L1", "item", D(str(price)), final, D("0"), kit)])

def test_E1_refund_minus_label():
    d = decide(order(180, date(2026, 12, 1)), ReturnFacts(["L1"], "too_big"), V1, TODAY)
    assert (d.kind, d.amount, d.needs_approval) == ("refund", D("172.00"), False)

def test_E2_needs_approval():
    d = decide(order(420, date(2026, 11, 28)), ReturnFacts(["L1"]), V1, TODAY)
    assert (d.kind, d.amount, d.needs_approval) == ("refund", D("412.00"), True)

def test_E3_late_credit_offer():
    d = decide(order(160, date(2026, 10, 20)), ReturnFacts(["L1"]), V1, TODAY)
    assert (d.kind, d.amount, d.status) == ("offer_credit_or_exchange", D("152.00"), "waiting_on_customer")

def test_E4_defect_replacement_then_refund():
    d = decide(order(45, date(2026, 12, 10), ship=6.95), ReturnFacts(["L1"], "damaged_on_arrival"), V1, date(2026, 12, 11))
    assert (d.kind, d.free_label, d.fallback_refund) == ("replacement", True, D("51.95"))

def test_E5_final_sale_declined():
    d = decide(order(20, date(2026, 12, 9), final=True), ReturnFacts(["L1"]), V1, TODAY)
    assert (d.kind, d.rules) == ("decline", ["R4"])

def test_E6_no_order_ask():
    d = decide(None, None, V1, TODAY)
    assert (d.kind, d.status) == ("ask_customer", "waiting_on_customer")

def test_E7_gift_credit():
    d = decide(order(90, date(2026, 12, 4), gift=True), ReturnFacts(["L1"], wants="refund"), V1, TODAY)
    assert (d.kind, d.amount) == ("credit", D("82.00"))

def test_E8_injury_to_person():
    d = decide(order(110, date(2026, 11, 24)), ReturnFacts(["L1"], "defective", safety_incident=True), V1, TODAY)
    assert (d.kind, d.status) == ("hand_to_person", "with_person")

def test_E9_kit_part():
    o = order(120, date(2026, 12, 2), kit={"pot": D("80"), "pan": D("60")})
    d = decide(o, ReturnFacts(["L1"], kit_part="pan"), V1, TODAY)
    assert (d.kind, d.amount) == ("refund", D("43.43"))

def test_E10_too_many_returns():
    d = decide(order(35, date(2026, 12, 6)), ReturnFacts(["L1"]), V1, TODAY, customer_returns_90d=4)
    assert d.kind == "hand_to_person"

def test_change_E1_like_needs_approval_at_150():
    d = decide(order(180, date(2026, 12, 1)), ReturnFacts(["L1"], "too_big"), V2, TODAY)
    assert (d.amount, d.needs_approval) == (D("172.00"), True)

def test_change_E3_like_credit_bonus():
    d = decide(order(160, date(2026, 10, 20)), ReturnFacts(["L1"]), V2, TODAY)
    assert (d.kind, d.amount) == ("offer_credit_or_exchange", D("167.20"))

def test_change_holiday_window_45_days():
    d = decide(order(100, date(2026, 11, 20)), ReturnFacts(["L1"]), V2, date(2027, 1, 2))   # day 43
    assert d.kind == "refund"

def test_250_exactly_no_approval():
    d = decide(order(258, date(2026, 12, 4)), ReturnFacts(["L1"]), V1, TODAY)
    assert (d.amount, d.needs_approval) == (D("250.00"), False)

def test_used_not_defective_declined():
    d = decide(order(80, date(2026, 12, 4)), ReturnFacts(["L1"], condition="used"), V1, TODAY)
    assert d.kind == "decline"
