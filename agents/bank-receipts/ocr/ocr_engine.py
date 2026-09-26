"""Pluggable OCR — one interface, platform-specific backends.

  ocr_engine.recognize(image_path) -> list[str]  (raw text lines)

Backend chosen by config 'ocr.engine' (apple_vision | windows_ocr | auto).
'auto' picks apple_vision on macOS, windows_ocr on Windows. This is the ONLY
place the OCR backend is selected — the pipeline calls recognize() and doesn't care.
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def _apple_vision(image_path):
    """macOS dev: on-device Apple Vision via the Swift helper."""
    swift = os.path.join(HERE, "ocr.swift")
    # OCR output is UTF-8; force it. Without encoding=, text=True uses the OS
    # locale codec (cp1252 on the Windows VPS), which throws UnicodeDecodeError
    # on non-ASCII bytes, leaves stdout None, and crashes downstream on .split().
    out = subprocess.run(["swift", swift, image_path], capture_output=True, text=True,
                         encoding="utf-8", errors="replace", timeout=120).stdout
    lines, keep = [], False
    for ln in out.split("\n"):
        if ln.startswith("===FILE==="):
            keep = True; continue
        if ln.startswith("===END==="):
            break
        if keep:
            lines.append(ln)
    return lines


def _windows_ocr(image_path):
    """VPS prod: Windows.Media.Ocr via a bundled PowerShell helper (WinRT)."""
    ps1 = os.path.join(HERE, "ocr_windows.ps1")
    # use an absolute powershell path (PATH may not carry into the pipeline context)
    pwsh = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                        "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    if not os.path.isfile(pwsh):
        pwsh = "powershell"
    proc = subprocess.run([pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass",
                           "-File", ps1, "-Image", image_path],
                          capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=120)
    if proc.returncode != 0 and not proc.stdout.strip():
        raise RuntimeError(f"windows_ocr failed rc={proc.returncode}: {proc.stderr.strip()[:300]}")
    return [ln for ln in proc.stdout.split("\n") if ln.strip()]


def _google_vision(image_path, key_path):
    """Cloud fallback: Google Cloud Vision (reads the rupee amount on-device OCR misses)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "ocr_google_vision", os.path.join(HERE, "ocr_google_vision.py"))
    gv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gv)
    return gv.recognize(image_path, key_path)


def recognize(image_path, engine="auto", vision_key=None):
    if engine == "auto":
        # NB: use sys.platform, NOT the stdlib 'platform' module — this project has
        # its own top-level 'platform' package that shadows it.
        engine = "windows_ocr" if sys.platform.startswith("win") else "apple_vision"
    if engine == "apple_vision":
        return _apple_vision(image_path)
    if engine == "windows_ocr":
        return _windows_ocr(image_path)
    if engine == "google_vision":
        return _google_vision(image_path, vision_key)
    raise ValueError(f"unknown OCR engine: {engine}")
