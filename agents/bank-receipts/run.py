"""agents/bank-receipts/run.py — platform entrypoint for the bank-receipts agent.

Registry calls:
  main()           -> run the full pipeline once, then serve the dashboard (service)
  pipeline_once()  -> run the pipeline once and exit (used by pipeline-api on new receipts)
  daily_summary()  -> generate + send the daily summary (scheduled)

Reuses the ported modules unchanged; only paths + OCR engine are platform-wired.
"""
import os
import sys

AGENT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(AGENT_DIR))  # platform root
for p in (ROOT, AGENT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from shared import log, config  # platform shared

_log = log.get_logger("bank-receipts")
DATA = config.data_dir("bank-receipts")


def _load_module(mod, subdir="modules"):
    import importlib.util
    if AGENT_DIR not in sys.path:
        sys.path.insert(0, AGENT_DIR)
    path = os.path.join(AGENT_DIR, subdir, f"{mod}.py")
    spec = importlib.util.spec_from_file_location(f"br_{mod}", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def pipeline_once():
    """One full pass: ingest -> parse -> ocr -> link -> verify -> dedup.
    Calls each ported module's real function with a shared cfg + connection."""
    os.environ.setdefault("BR_DATA_DIR", DATA)
    _log.info("bank-receipts pipeline starting (data=%s)", DATA)

    # core shim: platform-aware config + db
    from core.config import load
    from core.db import init_db
    cfg = load()
    conn = init_db(cfg.path("database"))
    image_dir = os.path.join(DATA, "images")
    os.makedirs(image_dir, exist_ok=True)

    try:
        chat = cfg.path("chat_txt")
        _log.info("step: ingest (%s)", chat)
        _load_module("ingest").ingest(chat, cfg, conn)

        _log.info("step: parse")
        _load_module("parse").parse_clusters(conn, cfg)

        _log.info("step: ocr (dir=%s)", image_dir)
        _load_module("ocr_receipts").ocr_batch(conn, cfg, image_dir, limit=500)

        _log.info("step: link")
        _load_module("link_receipts").link(conn)

        _log.info("step: verify")
        _load_module("verify").verify(conn, cfg)

        _log.info("step: dedup")
        _load_module("dedup").run(conn, cfg)

        _log.info("bank-receipts pipeline complete")
    except Exception as e:
        _log.error("pipeline failed: %s", e, exc_info=True)
        raise


def daily_summary():
    _log.info("bank-receipts daily summary")
    from core.config import load
    m = _load_module("daily_summary")
    cfg = load()
    text = m.build_summary(cfg)
    m.deliver(cfg, text)
    print(text)


def main():
    """Service mode: run the pipeline once, then serve the dashboard (blocking)."""
    pipeline_once()
    _log.info("starting dashboard service")
    _load_module("dashboard", subdir="web").serve()


if __name__ == "__main__":
    (sys.argv[1] if len(sys.argv) > 1 else "main")
    fn = sys.argv[1] if len(sys.argv) > 1 else "main"
    {"main": main, "pipeline": pipeline_once, "summary": daily_summary}.get(fn, main)()
