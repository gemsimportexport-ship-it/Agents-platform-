#!/usr/bin/env python3
"""Standalone test of the adaptive model + message (no network, no WhatsApp)."""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.dirname(HERE)
sys.path.insert(0, AGENT)

import model as m
import message as msg
import zoho

tiers = m.DEFAULT_TIERS
tmp = tempfile.mkdtemp()
store = m.VelocityStore(os.path.join(tmp, "velocity.json"), alpha=0.3)

print("== 1. consolidation / dedup (qty_sold_today) ==")
invs = [
    {"line_items": [
        {"item_id": "A", "name": "Charger 20W", "quantity": 3},
        {"item_id": "B", "name": "USB Cable",   "quantity": 50},
    ]},
    {"line_items": [
        {"item_id": "A", "name": "Charger 20W", "quantity": 2},   # same item again
        {"item_id": "C", "name": "Earbuds Pro", "quantity": 150},
    ]},
]
sold = zoho.qty_sold_today(invs)
assert sold["A"]["qty"] == 5, sold["A"]
assert len([k for k in sold]) == 3
print("  Charger 20W consolidated to", sold["A"]["qty"], "(2 invoices) OK")

print("\n== 2. adaptive tiers + dynamic threshold ==")
cases = [
    # name,         sold_today, stock,  expect_needs
    ("Charger 20W",   5,        20,    False),   # slow mover, stock fine
    ("Charger 20W",   5,         6,    True),    # slow mover, stock near reorder
    ("USB Cable",     50,       60,    True),    # medium: reorder ~ 4*50=200 -> needs
    ("Earbuds Pro",   150,      300,   True),    # fast: reorder ~ 5*150=750 -> needs
    ("Rare Part",     1,       100,    False),   # slow, deep stock
]
for name, q, stock, expect in cases:
    s = m.VelocityStore(os.path.join(tempfile.mkdtemp(), "v.json"))
    d = m.evaluate(name, name, q, stock, s, tiers, min_days_remaining=2.0)
    flag = "NEEDS" if d["needs"] else "ok"
    print(f"  {name:14} sold {q:4} stock {stock:4} tier={d['tier']:9} "
          f"reorder={d['threshold']:4} days_left={d['days_left']} -> {flag}")
    assert d["needs"] == expect, f"{name}: expected needs={expect} got {d['needs']}"
print("  all tier/threshold expectations OK")

print("\n== 3. learning (EWMA adapts across days) ==")
s = m.VelocityStore(os.path.join(tempfile.mkdtemp(), "v.json"), alpha=0.5)
for day, q in enumerate([10, 10, 100, 100], start=1):
    s.record("X", q, f"2026-10-0{day}")
    print(f"  day{day}: sold {q:3} -> learned velocity {s.velocity('X')}")
assert s.velocity("X") > 10, "velocity should rise toward the recent higher sales"
# idempotent same-day
before = s.velocity("X")
s.record("X", 999, "2026-10-04")  # same date as last -> ignored
assert s.velocity("X") == before, "same-day record must not double count"
print("  EWMA rose with demand and is idempotent per day OK")

print("\n== 4. message format (clean + dedup + total) ==")
decs = [
    {"name": "Product A", "needs": True,  "days_left": 1.0, "velocity": 5,   "sold_today": 5,   "stock": 4,  "tier": "slow",   "trend_up": False},
    {"name": "Product B", "needs": True,  "days_left": 2.0, "velocity": 50,  "sold_today": 50,  "stock": 60, "tier": "medium", "trend_up": True},
    {"name": "Product C", "needs": True,  "days_left": 0.5, "velocity": 150, "sold_today": 150, "stock": 70, "tier": "fast",   "trend_up": False},
    {"name": "Product D", "needs": False, "days_left": 99,  "velocity": 1,   "sold_today": 1,   "stock": 99, "tier": "slow",   "trend_up": False},
]
text = msg.build(decs, {"show_details": False})
print(text)
assert "Total Products: 3" in text          # only the 3 that need it
assert "Product D" not in text               # not needing -> excluded
assert text.count("Product C") == 1          # dedup / once
# urgency ordering: C (0.5d) first
assert text.index("Product C") < text.index("Product A") < text.index("Product B")
print("\n  message correct (3 products, urgency-ordered, D excluded) OK")

print("\nALL TESTS PASSED ✅")
