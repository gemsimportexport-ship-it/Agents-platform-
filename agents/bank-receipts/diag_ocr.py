r"""Diagnostic: show stored OCR text length + preview + parsed fields per receipt.
Run:  .\.venv\Scripts\python.exe agents\bank-receipts\diag_ocr.py
"""
import os
import sqlite3
import sys

AGENT_DIR = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(AGENT_DIR, "data", "bank_receipts.db")

c = sqlite3.connect(DB)
c.row_factory = sqlite3.Row
rows = c.execute("SELECT file, ocr_text, utr, rcpt_date, paid_to, ocr_confidence "
                 "FROM receipts ORDER BY id DESC LIMIT 3").fetchall()
for r in rows:
    t = r["ocr_text"] or ""
    print("=" * 60)
    print("file:", r["file"])
    print("ocr_text length:", len(t))
    print("ocr_text preview:", repr(t[:120]))
    print("parsed -> utr:", r["utr"], "| date:", r["rcpt_date"],
          "| paid_to:", r["paid_to"], "| conf:", r["ocr_confidence"])
