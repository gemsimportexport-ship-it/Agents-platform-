"""core.config shim — lets the ported bank-receipts modules keep using
`from core.config import load` while running inside the platform.

Backs onto the ported config.json but resolves database/images under the agent's
own data/ dir, and honors BR_DATA_DIR if the platform sets it.
"""
import json
import os

AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # agents/bank-receipts
CONFIG_PATH = os.path.join(AGENT_DIR, "config.json")
DATA_DIR = os.environ.get("BR_DATA_DIR", os.path.join(AGENT_DIR, "data"))


class Config:
    def __init__(self, path=CONFIG_PATH):
        with open(path) as f:
            self._raw = json.load(f)

    def get(self, *keys, default=None):
        node = self._raw
        for k in keys:
            if not isinstance(node, dict) or k not in node:
                return default
            node = node[k]
        return node

    def path(self, name):
        # database + chat_txt resolve under the agent data dir; others as configured
        if name == "database":
            return os.path.join(DATA_DIR, "bank_receipts.db")
        if name == "chat_txt":
            return os.path.join(DATA_DIR, "_chat.txt")
        p = self.get("paths", name, default="")
        if not p:
            return ""
        return p if os.path.isabs(p) else os.path.join(AGENT_DIR, p)

    @property
    def raw(self):
        return self._raw


_cfg = None


def load():
    global _cfg
    if _cfg is None:
        _cfg = Config()
    return _cfg
