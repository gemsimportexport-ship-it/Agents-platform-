"""daily-sales :: period -- which dates a report covers, in the configured zone.

Kept separate from the report so weekly / monthly reports later only need a new
resolver here (same return shape), not changes elsewhere.
"""
from datetime import datetime, timedelta, timezone, date

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

_IST_FALLBACK = timezone(timedelta(hours=5, minutes=30))


def now_in_zone(tz_name, now=None):
    """Current time in tz_name. Falls back to fixed IST if tzdata is missing
    (common on Windows) and the zone is Asia/Kolkata."""
    if now is not None:
        return now
    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo(tz_name))
        except Exception:
            pass
    if tz_name in ("Asia/Kolkata", "Asia/Calcutta"):
        return datetime.now(_IST_FALLBACK)
    raise RuntimeError(
        f"Time zone {tz_name!r} not available. Run: pip install tzdata")


def resolve_daily(tz_name, offset_days=1, override_date=None, now=None):
    """Return (start_date, end_date) as date objects, both the same day.
    offset_days=1 means yesterday. override_date is 'YYYY-MM-DD'."""
    if override_date:
        d = datetime.strptime(override_date, "%Y-%m-%d").date()
    else:
        d = now_in_zone(tz_name, now).date() - timedelta(days=int(offset_days))
    return d, d


def resolve(kind, tz_name, offset_days=1, override_date=None, now=None):
    """Dispatch by period kind. Only 'daily' exists today; add 'weekly' /
    'monthly' here later and every report can use them."""
    if kind == "daily":
        return resolve_daily(tz_name, offset_days, override_date, now)
    raise ValueError(f"unsupported period kind: {kind!r}")
