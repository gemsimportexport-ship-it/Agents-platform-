"""Google Cloud Vision OCR backend — used as a FALLBACK when the on-device
engine (Windows.Media.Ocr / Apple Vision) misses the amount.

Windows OCR does not read the right-aligned rupee amount (the token with the
Rs glyph) on PhonePe/GPay screenshots — proven on LIVE-1790413050-8ekvf.jpg,
where the whole word-list contained no digit-amount. Google Vision reads the
rupee sign and small right-aligned tokens reliably.

  ocr_google_vision.recognize(image_path, key_path) -> list[str]  (raw text lines)

Cost: first 1000 images/month free, then ~$1.50 / 1000. Called ONLY on the
receipts the on-device engine failed to read an amount from, so the monthly
volume stays tiny. Requires: pip install google-cloud-vision, and a service
account JSON key (key_path). Auth is via GOOGLE_APPLICATION_CREDENTIALS pointed
at that key file — set per-call so nothing else in the process is affected.
"""
import os
import sys


def _ensure_stdlib_platform():
    """This project has its own top-level 'platform/' package that shadows Python's
    stdlib 'platform'. The google-cloud-vision client calls platform.python_version()
    internally, which crashes with "module 'platform' has no attribute 'python_version'"
    whenever the pipeline runs from the repo root (so the shadow is on sys.path). Load
    the REAL stdlib platform by file and pin it into sys.modules so the google libs see
    it, regardless of sys.path order. Safe + idempotent."""
    mod = sys.modules.get("platform")
    if mod is not None and hasattr(mod, "python_version"):
        return  # already the real one
    import importlib.util
    import sysconfig
    stdlib_dir = sysconfig.get_paths()["stdlib"]
    real_path = os.path.join(stdlib_dir, "platform.py")
    spec = importlib.util.spec_from_file_location("platform", real_path)
    real = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real)
    sys.modules["platform"] = real


def recognize(image_path, key_path):
    """Return the receipt's text as a list of lines via Google Vision.
    Raises on any failure (caller decides whether to swallow)."""
    if not key_path or not os.path.isfile(key_path):
        raise RuntimeError(f"google vision key not found: {key_path!r}")
    _ensure_stdlib_platform()
    # Point the client at the service-account key. Set it in-process only.
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = key_path
    from google.cloud import vision  # imported lazily so the lib is only needed on the VPS

    client = vision.ImageAnnotatorClient()
    with open(image_path, "rb") as f:
        content = f.read()
    image = vision.Image(content=content)
    # DOCUMENT_TEXT_DETECTION is tuned for dense text like receipts; it reads the
    # rupee glyph and small right-aligned amounts that on-device OCR drops.
    resp = client.document_text_detection(image=image)
    if resp.error.message:
        raise RuntimeError(f"google vision error: {resp.error.message}")
    full = resp.full_text_annotation.text if resp.full_text_annotation else ""
    return [ln for ln in full.split("\n") if ln.strip()]
