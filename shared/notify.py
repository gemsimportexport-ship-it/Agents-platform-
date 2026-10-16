"""shared.notify — send notifications via the Telegram router, with a
direct-Telegram fallback.

Delivery order:
  1. Try the platform router (ROUTER_URL/send, default http://127.0.0.1:4100).
  2. If the router is unreachable, send DIRECTLY to the Telegram Bot API using
     TELEGRAM_TOKEN + a chat id (TELEGRAM_CHAT_ID in .env, or a group->id map in
     config under notifications.telegram_chat_ids).

Stdlib only, non-fatal: a delivery failure never crashes an agent.
"""
import json
import urllib.request
import urllib.error

from . import config, log

_log = log.get_logger("notify")


def _router_send(text, group, router=None):
    router = router or config.env("ROUTER_URL", config.get("notifications", "router_url",
                                                  default="http://127.0.0.1:4100"))
    payload = json.dumps({"group": group, "message": text}).encode()
    req = urllib.request.Request(router.rstrip("/") + "/send", data=payload,
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as resp:
        _log.info("notify delivered via router: %s", resp.status)
        return True


def _resolve_chat_id(group):
    """Find a Telegram chat id for this group.

    Order: a per-group map in config (notifications.telegram_chat_ids.<group>),
    then the single TELEGRAM_CHAT_ID env var as the default destination.
    """
    mapped = config.get("notifications", "telegram_chat_ids", group, default=None)
    # A valid Telegram chat id is numeric (groups are negative, e.g. -100123...).
    # Ignore an unset/placeholder value (e.g. "PASTE_CHAT_ID_HERE") so delivery
    # falls back to TELEGRAM_CHAT_ID instead of trying to post to a bad id.
    if mapped:
        s = str(mapped).strip()
        if s.lstrip("-").isdigit():
            return s
        _log.warning("chat id for group '%s' is not numeric (%r); using TELEGRAM_CHAT_ID fallback",
                     group, s)
    return config.env("TELEGRAM_CHAT_ID", default=None)


def _telegram_direct(text, group):
    token = config.env("TELEGRAM_TOKEN", default=None)
    chat_id = _resolve_chat_id(group)
    if not token or not chat_id:
        _log.warning("direct Telegram unavailable (token=%s chat_id=%s); message NOT sent",
                     bool(token), bool(chat_id))
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({"chat_id": chat_id, "text": text,
                          "disable_web_page_preview": True}).encode()
    req = urllib.request.Request(url, data=payload,
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            _log.info("notify delivered via direct Telegram: %s", resp.status)
            return True
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:300]
        _log.warning("direct Telegram HTTP %s: %s", e.code, body)
        return False
    except Exception as e:
        _log.warning("direct Telegram failed (non-fatal): %s", e)
        return False


def send(text, group=None):
    group = group or config.get("notifications", "group", default="cp-auto-update")
    # Direct Telegram is the primary path: the :4100 router is not deployed in
    # this setup, so trying it first only produced an "unreachable" warning and a
    # wasted connect timeout on every notification. The router is now OPT-IN: it
    # is attempted ONLY when ROUTER_URL is explicitly set (env or config). When it
    # is, a router failure still falls back to direct Telegram.
    router_url = config.env("ROUTER_URL",
                            config.get("notifications", "router_url", default=None))
    if router_url:
        try:
            return _router_send(text, group, router_url)
        except urllib.error.URLError as e:
            _log.warning("router unreachable (%s); using direct Telegram", e)
        except Exception as e:
            _log.warning("router send error (%s); using direct Telegram", e)
    # Direct Telegram (primary when no router configured; fallback otherwise).
    return _telegram_direct(text, group)
