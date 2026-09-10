"""platform.run_agent — generic runner. Launches ANY registered agent by name.

  python -m platform.run_agent <agent-name>     # run one agent's entrypoint
  python -m platform.run_agent --list           # list registered agents
  python -m platform.run_agent --all-services   # run all enabled 'service' agents

Entrypoint format in registry.json: 'package.module:function' (importable) OR
a script path relative to the platform root. This runner is what NSSM / Task
Scheduler invoke on the VPS — so adding an agent needs no new service code.
"""
import importlib
import json
import os
import sys

# make the platform root importable (so 'agents.x.run' and 'shared.*' resolve)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from shared import log  # noqa: E402

_log = log.get_logger("run_agent")
REGISTRY = os.path.join(ROOT, "platform", "registry.json")


def load_registry():
    with open(REGISTRY, encoding="utf-8") as f:
        return json.load(f)["agents"]


def find(name):
    for a in load_registry():
        if a["name"] == name:
            return a
    return None


def _resolve(entrypoint):
    """Return a callable from 'pkg.mod:func'. Handles hyphenated agent dirs."""
    mod_path, func = entrypoint.split(":")
    # importlib can't import 'agents.bank-receipts.run' (hyphen) directly;
    # load it by file path instead.
    parts = mod_path.split(".")
    file_path = os.path.join(ROOT, *parts) + ".py"
    if os.path.isfile(file_path):
        spec = importlib.util.spec_from_file_location(mod_path.replace(".", "_"), file_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    else:
        module = importlib.import_module(mod_path)
    return getattr(module, func)


def run(name):
    a = find(name)
    if not a:
        _log.error("unknown agent '%s' (see --list)", name)
        return 2
    if not a.get("enabled", True):
        _log.warning("agent '%s' is disabled in registry; skipping", name)
        return 0
    _log.info("starting agent '%s' (%s) entry=%s", name, a["type"], a["entrypoint"])
    try:
        fn = _resolve(a["entrypoint"])
        fn()
        _log.info("agent '%s' finished", name)
        return 0
    except Exception as e:
        _log.error("agent '%s' failed: %s", name, e, exc_info=True)
        return 1


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    if not argv or argv[0] == "--list":
        for a in load_registry():
            state = "on" if a.get("enabled", True) else "OFF"
            print(f"  [{state}] {a['name']:16} {a['type']:10} {a.get('schedule') or '-':12} {a['entrypoint']}")
        return 0
    if argv[0] == "--all-services":
        rc = 0
        for a in load_registry():
            if a["type"] == "service" and a.get("enabled", True):
                rc |= run(a["name"])
        return rc
    return run(argv[0])


if __name__ == "__main__":
    sys.exit(main())
