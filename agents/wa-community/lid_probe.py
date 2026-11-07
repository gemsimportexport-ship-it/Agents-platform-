#!/usr/bin/env python3
"""wa-community :: lid_probe — ONE-OFF read-only diagnostic.

The Community roster returns members as @lid (hidden ids), not phone JIDs, so
phone-number matching finds 0 members. Before choosing a LID->phone resolve
strategy we must see what this Baileys build actually exposes. This script
sends ONE read-only 'lid-probe' command through the normal wa-capture bridge
and prints the raw result. It sends NOTHING to WhatsApp (no add/send), so it
cannot affect the account.

Usage (on the VPS, with wa-capture running + connected):
    C:\\agents\\.venv\\Scripts\\python.exe lid_probe.py [sample_number]

If no number is given it uses a number known to be in the Community.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from wa_bridge import WaBridge  # noqa: E402
import uuid  # noqa: E402


def main():
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    group = cfg["community"].get("add_group_jid", "")
    sample = sys.argv[1] if len(sys.argv) > 1 else "919893505601"

    def _p(rel):
        return rel if os.path.isabs(rel) else os.path.join(HERE, rel)

    bridge = WaBridge(
        _p(cfg["whatsapp"]["commands_file"]),
        _p(cfg["whatsapp"]["results_file"]),
        wait_secs=cfg["whatsapp"].get("result_wait_secs", 60),
    )
    cmd = {"id": uuid.uuid4().hex, "op": "lid-probe",
           "group_jid": group, "number": sample}
    bridge._enqueue(cmd)
    res = bridge._await_result(cmd["id"])
    print(json.dumps(res, indent=2, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
