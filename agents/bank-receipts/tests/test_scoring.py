"""Standalone sanity test for score_party tuning — NO product (core.*) import,
so it is safe to run. Loads auto_entry by file path and checks that a clean
name match scores high while a wrong/partial one stays low.
Run:  python3 tests/test_scoring.py
"""
import importlib.util
import os

HERE = os.path.dirname(os.path.abspath(__file__))
AE = os.path.join(HERE, "..", "modules", "auto_entry.py")


def _load_score_party():
    # auto_entry imports nothing heavy at module top except stdlib, so load it
    # by path. If it pulls core.* at import we fall back to exec'ing only the
    # functions we need — but it does not, so a direct spec load works.
    spec = importlib.util.spec_from_file_location("ae_test", AE)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def main():
    m = _load_score_party()
    customers = [
        "Anuj Mobile Morena (9329452002)",
        "ANUJ MARKETING GWALIOR",
        "KHUSHI SONI SHOP",
        "SHIVANI MOBILE BHANDER (9009696153)",
        "AKASH GOYAL SHIVPURI",
        "RANDOM UNRELATED PARTY",
    ]
    aliases = {}
    cases = [
        ("Anuj mobile morena", "Anuj Mobile Morena (9329452002)", True),   # clean -> high
        ("Akash goyal shivpuri", "AKASH GOYAL SHIVPURI", True),            # clean -> high
        ("Shivani bander", "SHIVANI MOBILE BHANDER (9009696153)", True),   # partial but clear
        ("Khushi soni", "KHUSHI SONI SHOP", True),                         # clean -> high
        ("Totally different xyz", None, False),                            # no match -> low
        # NEAR-MISS negatives: only ONE token overlaps -> must stay BELOW 0.95
        ("Anuj kumar", None, False),          # only 'anuj' overlaps Anuj Mobile Morena
        ("Goyal traders", None, False),       # only 'goyal' overlaps AKASH GOYAL SHIVPURI
    ]
    print(f"{'caption':28} {'best':38} {'score':>6}  verdict")
    ok = True
    for cap, expect_best, expect_high in cases:
        best, score, cands, reason = m.score_party(cap, customers, aliases)
        high = score >= 0.95
        verdict = "OK" if (high == expect_high) else "FAIL"
        if verdict == "FAIL":
            ok = False
        print(f"{cap:28} {str(best):38} {score:6.3f}  {verdict} "
              f"(matched={reason.get('matched_tokens')}/{reason.get('caption_tokens')})")
    print("\nRESULT:", "ALL OK" if ok else "SOME FAILED")


if __name__ == "__main__":
    main()
