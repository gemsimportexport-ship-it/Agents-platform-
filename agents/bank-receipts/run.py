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

    def step(name, fn):
        try:
            _log.info("step: %s", name)
            fn()
        except FileNotFoundError as e:
            _log.info("step %s skipped (no data yet): %s", name, e)
        except Exception as e:
            _log.error("step %s failed: %s", name, e, exc_info=True)

    chat = cfg.path("chat_txt")
    live = os.path.join(DATA, "_live_chat.txt")

    def _merge_live():
        """Fold new live-capture lines into the master chat file (dedup exact lines)."""
        if not os.path.isfile(live):
            return
        existing = set()
        if os.path.isfile(chat):
            existing = set(open(chat, encoding="utf-8").read().splitlines())
        new = [ln for ln in open(live, encoding="utf-8").read().splitlines()
               if ln.strip() and ln not in existing]
        if new:
            with open(chat, "a", encoding="utf-8") as f:
                f.write("\n".join(new) + "\n")
            _log.info("merged %d new live caption lines into chat", len(new))

    step("zoho_cache", lambda: _load_module("zoho_cache").cache_payments(conn, cfg))
    step("merge_live", _merge_live)
    step("ingest", lambda: _load_module("ingest").ingest(chat, cfg, conn))
    step("parse", lambda: _load_module("parse").parse_clusters(conn, cfg))
    imgs = [f for f in os.listdir(image_dir) if f.lower().endswith(".jpg")] if os.path.isdir(image_dir) else []
    if imgs:
        step("ocr", lambda: _load_module("ocr_receipts").ocr_batch(conn, cfg, image_dir, limit=500))
    else:
        _log.info("step: ocr skipped (no images in %s yet)", image_dir)
    step("link", lambda: _load_module("link_receipts").link(conn))
    step("verify", lambda: _load_module("verify").verify(conn, cfg))
    step("reply_learn", lambda: _load_module("reply_learn").learn(conn, cfg))
    step("auto_entry", lambda: _load_module("auto_entry").decide(conn, cfg))
    step("correction_learn", lambda: _load_module("correction_learn").learn(conn, cfg))
    step("dedup", lambda: _load_module("dedup").run(conn, cfg))
    _log.info("bank-receipts pipeline complete")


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
