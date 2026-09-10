"""shared.notify — send notifications via the existing Telegram router.

Reuses the antigravity-platform router (or direct Telegram if configured).
Stdlib only, non-fatal: a delivery failure never crashes an agent.
"""
import json
import urllib.request
import urllib.error

from . import config, log

_log = log.get_logger("notify")


def send(text, group=None):
    router = config.env("ROUTER_URL", config.get("notifications", "router_url",
                                                  default="http://127.0.0.1:4100"))
    group = group or config.get("notifications", "group", default="cp-auto-update")
    payload = json.dumps({"group": group, "message": text}).encode()
    try:
        req = urllib.request.Request(router.rstrip("/") + "/send", data=payload,
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=60) as resp:
            _log.info("notify delivered: %s", resp.status)
            return True
    except urllib.error.URLError as e:
        _log.warning("router unreachable (%s); message NOT sent", e)
        return False
    except Exception as e:
        _log.warning("notify skipped (non-fatal): %s", e)
        return False
