"""shop-demand :: model — adaptive, learning low-stock decision engine.

NOT a static minimum. For every product sold today we blend:

  * today's sold quantity          (current demand signal)
  * a learned average daily sales  (EWMA over past days -> sales velocity)
  * current available stock        (from Zoho)
  * days of stock remaining        (stock / velocity)
  * demand tier                    (slow / medium / fast / very-fast)

and decide whether the product needs replenishment.

### Tiers (per the spec's examples)
    slow        : ~1-5   /day  -> small threshold, short cover is fine
    medium      : ~20-50 /day  -> higher minimum stock
    fast        : ~100-200 /day-> replenish much earlier
    very-fast   : 200+   /day  -> earliest trigger
The TIER is derived from the *learned velocity*, so a product that is only
occasionally sold is not treated like a fast-mover after a single big invoice.

### Threshold
We express the replenishment threshold as **cover days x velocity** — i.e. we
want to always hold at least `cover_days` worth of sales on the shelf. Faster
tiers get MORE cover days (they stock out faster and hurt more), exactly the
spec's "fast-moving products trigger replenishment much earlier".

    threshold = ceil(cover_days[tier] * velocity)       (never below floor[tier])

### Learning
`VelocityStore` keeps an exponentially-weighted moving average of each item's
daily sales. Each run folds today's quantity in:

    ema := alpha * today + (1 - alpha) * ema

so the model continuously adapts to changing demand without any manual tuning.
A rising trend (today >> ema) is also surfaced so the message/report can show it.

Pure stdlib; the store is a small JSON file under the agent's data dir.
"""
import json
import math
import os
import time


# ---------------------------------------------------------------------------
# Learning velocity store (EWMA of daily sales per item)
# ---------------------------------------------------------------------------
class VelocityStore:
    """Persisted {item_key: {ema, days, last_qty, last_date, peak}}."""

    def __init__(self, path, alpha=0.3):
        self.path = path
        self.alpha = alpha
        self.data = {}
        self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                self.data = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            self.data = {}

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def velocity(self, key):
        """Learned average daily sales for an item (0.0 if never seen)."""
        rec = self.data.get(key)
        return float(rec["ema"]) if rec and rec.get("ema") is not None else 0.0

    def record(self, key, today_qty, date_str):
        """Fold today's quantity into the EWMA. Idempotent per (key, date):
        running twice on the same day does not double-count.
        """
        rec = self.data.get(key)
        if rec and rec.get("last_date") == date_str:
            return  # already folded today
        prev = float(rec["ema"]) if rec and rec.get("ema") is not None else None
        ema = today_qty if prev is None else (self.alpha * today_qty + (1 - self.alpha) * prev)
        peak = max(today_qty, float(rec.get("peak", 0)) if rec else 0.0)
        self.data[key] = {
            "ema": round(ema, 3),
            "days": (rec.get("days", 0) + 1) if rec else 1,
            "last_qty": today_qty,
            "last_date": date_str,
            "peak": round(peak, 3),
            "updated": int(time.time()),
        }


# ---------------------------------------------------------------------------
# Tiering + threshold
# ---------------------------------------------------------------------------
# Default tier bands keyed on learned velocity (pieces/day). Fully overridable
# from config so the shop can tune without touching code.
DEFAULT_TIERS = [
    # name,        max_velocity,  cover_days, floor
    ("slow",         5,            3,          2),
    ("medium",       50,           4,          10),
    ("fast",         200,          5,          40),
    ("very_fast",    float("inf"), 6,          80),
]


def _tier_for(velocity, tiers):
    for name, vmax, cover, floor in tiers:
        if velocity <= vmax:
            return name, cover, floor
    name, _, cover, floor = tiers[-1]
    return name, cover, floor


def tiers_from_config(cfg_tiers):
    """Build the tier table from config, falling back to defaults."""
    if not cfg_tiers:
        return DEFAULT_TIERS
    out = []
    for t in cfg_tiers:
        out.append((
            t["name"],
            float(t.get("max_velocity", float("inf"))),
            float(t.get("cover_days", 3)),
            float(t.get("floor", 0)),
        ))
    out.sort(key=lambda x: x[1])
    return out


# ---------------------------------------------------------------------------
# The decision
# ---------------------------------------------------------------------------
def evaluate(item_key, name, today_qty, stock, store, tiers,
             min_days_remaining=2.0, trend_factor=1.5):
    """Decide whether ONE product needs replenishment.

    Returns a dict describing the decision (used for both the message and the
    report). `needs` is the boolean the message filters on.

    Logic:
      velocity   = max(learned EMA incl. today, today's qty)   # responsive to spikes
      tier       = band(velocity)
      threshold  = max(floor[tier], ceil(cover_days[tier] * velocity))
      days_left  = stock / velocity                            (inf if velocity 0)
      needs      = stock is known AND (
                       stock <= threshold                      # below dynamic reorder point
                    OR days_left < min_days_remaining          # about to run out
                   )
      trend      = today_qty >= trend_factor * prior_ema       # demand rising
    """
    prior_ema = store.velocity(item_key)
    # Velocity used for the decision this run: blend learned history with today's
    # signal, and never under-react to a big spike today.
    folded = (0.3 * today_qty + 0.7 * prior_ema) if prior_ema else today_qty
    velocity = max(folded, today_qty, prior_ema)

    tier, cover_days, floor = _tier_for(velocity, tiers)
    threshold = max(float(floor), math.ceil(cover_days * velocity))

    if stock is None:
        days_left = None
        needs = False  # cannot judge without stock; surfaced as 'unknown stock'
        reason = "stock unknown (not tracked in Zoho)"
    else:
        days_left = (stock / velocity) if velocity > 0 else float("inf")
        below_threshold = stock <= threshold
        running_out = days_left < min_days_remaining
        needs = below_threshold or running_out
        if needs:
            bits = []
            if below_threshold:
                bits.append(f"stock {int(stock)} <= reorder {int(threshold)}")
            if running_out:
                bits.append(f"~{days_left:.1f}d cover left")
            reason = "; ".join(bits)
        else:
            reason = f"ok (stock {int(stock)} > reorder {int(threshold)})"

    trend_up = prior_ema > 0 and today_qty >= trend_factor * prior_ema

    return {
        "item_key": item_key,
        "name": name,
        "sold_today": today_qty,
        "velocity": round(velocity, 2),
        "prior_ema": round(prior_ema, 2),
        "tier": tier,
        "threshold": int(threshold),
        "stock": None if stock is None else int(stock),
        "days_left": (None if days_left is None
                      else (999 if days_left == float("inf") else round(days_left, 1))),
        "trend_up": trend_up,
        "needs": needs,
        "reason": reason,
    }
