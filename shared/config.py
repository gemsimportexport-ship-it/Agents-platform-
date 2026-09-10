"""shared.config — single config source for every agent.

Loads (in order): OS environment, then a .env file (KEY=VALUE), then config.json
(non-secret tunables). Secrets come from .env / env; tunables from config.json.
Cross-platform: works on macOS (dev) and Windows (prod). No third-party deps.
"""
import json
import os

# Platform root = the agents-platform dir (parent of shared/)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_env(path):
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()
            if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
                v = v[1:-1]
            os.environ.setdefault(k, v)


_load_env(os.path.join(ROOT, ".env"))

_CONFIG = {}
_cfg_path = os.path.join(ROOT, "config.json")
if os.path.isfile(_cfg_path):
    with open(_cfg_path, encoding="utf-8") as f:
        _CONFIG = json.load(f)


def env(key, default=None, required=False):
    val = os.environ.get(key, default)
    if required and (val is None or val == ""):
        raise RuntimeError(f"Required env var missing: {key}")
    return val


def get(*keys, default=None):
    node = _CONFIG
    for k in keys:
        if not isinstance(node, dict) or k not in node:
            return default
        node = node[k]
    return node


def path(*parts):
    """Resolve a path under the platform root (cross-platform)."""
    return os.path.join(ROOT, *parts)


def data_dir(agent):
    d = path("agents", agent, "data")
    os.makedirs(d, exist_ok=True)
    return d


if __name__ == "__main__":
    print("ROOT:", ROOT)
    print("config.json loaded keys:", list(_CONFIG.keys()))
    print("example env TELEGRAM_TOKEN set:", bool(env("TELEGRAM_TOKEN")))
