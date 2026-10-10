# SHOP DEMAND agent — deploy & runbook

Daily, after business hours: scans **today's Zoho Books invoices**, runs an
**adaptive, learning** low-stock model, and posts **one** consolidated
`📦 SHOP DEMAND` list to the **SHOP DEMAND** WhatsApp group.

It **reuses** the existing Baileys `wa-capture` WhatsApp session (no second WA
client) and the same Zoho OAuth credentials as `zoho-cp-sync` / `wa-community`.

## Files
- `run.py`      — orchestrator (scan → analyse → message → send → learn)
- `zoho.py`     — Zoho reads (today's invoices + line items, all items w/ stock)
- `model.py`    — adaptive tiered threshold + EWMA velocity learning store
- `message.py`  — clean, de-duplicated WhatsApp message
- `wa_bridge.py`— file bridge to the Baileys drainer (`send-group`, `list`)
- `config.json` — all tunables
- `data/velocity.json` — the learned per-item sales velocity (auto-created)

## One-time setup (on the VPS)

1. **Drainer upgrade** — `services/wa-capture/wa-commands.js` gained a
   `send-group` op (post text to a `@g.us` JID). Deploy the updated wa-capture
   and `nssm restart agents-wa-capture`. (Expect the ~15s libsignal resync
   burst; it is harmless.)

2. **Find the SHOP DEMAND group JID** (the bot must be a member of that group):
   ```
   python run.py --discover-group
   ```
   Copy the JID beside `SHOP DEMAND` into `config.json → whatsapp.target_group_jid`.
   (If left empty, the agent resolves it by name each run — setting it is faster
   and avoids an extra list call.)

3. **Dry-run** (no WhatsApp send; prints the message it *would* post):
   ```
   python run.py                 # today
   python run.py --date 2026-10-10
   ```
   `learn_in_dry_run: true` means the model keeps learning daily velocity even
   during dry-runs, so by the time you go live the thresholds are already tuned.

4. **Go live** — set `config.json → run.mode: "live"` (or pass `--live`), set the
   registry entry `enabled: true`, and schedule it.

## Scheduling
Registered in `platform/registry.json` as `shop-demand`, `schedule: "0 21 * * *"`
(9:00 PM daily — configurable). It is **disabled by default**; enable after the
dry-run check. On this stack schedule it however the platform runner / NSSM /
cron already drives the other scheduled agents (same mechanism as `zoho-cp-sync`
and `wa-community`).

## The adaptive model (not a static minimum)
For each product sold today it computes a **learned velocity** (EWMA of daily
sales), classifies it into a demand **tier**, and derives a **dynamic reorder
point** = `cover_days[tier] × velocity` (floored). It flags replenishment when
`stock ≤ reorder point` **or** estimated **days-of-stock-remaining** drops below
`min_days_remaining`.

| tier       | velocity (pcs/day) | cover_days | floor |
|------------|--------------------|------------|-------|
| slow       | ≤ 5                | 3          | 2     |
| medium     | ≤ 50               | 4          | 10    |
| fast       | ≤ 200              | 5          | 40    |
| very_fast  | > 200              | 6          | 80    |

Faster movers get *more* cover days, so they trigger **earlier** — exactly the
spec's intent. All bands are editable in `config.json → model.tiers`.

## Error handling
- Zoho transient failures auto-retry (`http_retries` × `http_backoff_secs`).
- If Zoho is still unreachable after all retries, the admin is alerted via
  Telegram (`shared.notify`) and the run exits non-zero **without sending**.
- WhatsApp send failures / unresolved group JID also alert the admin.

## Safety
- `run.mode` starts at `dry-run`; `emergency_stop: true` halts all sends.
- The message is sent **once** per run; products are consolidated and de-duped.
- `send_when_empty: false` → silent on days with nothing to replenish.
- The drainer's existing per-day cap + inter-send gap also throttle this op.

## Future enhancements (architecture already supports)
`model.py` exposes velocity, trend, tier and days-remaining per product — the
hooks for predictive forecasting, seasonal adjustment, supplier-wise grouping,
suggested reorder quantities, PO auto-generation and periodic reports.
