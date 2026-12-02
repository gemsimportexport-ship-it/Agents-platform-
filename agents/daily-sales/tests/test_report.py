import json
import os
import sys
import unittest
from datetime import date, datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import formatting as fmt            # noqa: E402
import period                       # noqa: E402
from reports import salesperson_sales as sp   # noqa: E402


class TestFormat(unittest.TestCase):
    def test_spec_examples(self):
        for actual, shown in [(66347, "\u20b9663.47"), (56820, "\u20b9568.20"),
                              (32814, "\u20b9328.14"), (9306, "\u20b993.06"),
                              (555555, "\u20b95,555.55"), (165287, "\u20b91,652.87")]:
            self.assertEqual(fmt.format_amount(actual), shown)

    def test_indian_grouping(self):
        self.assertEqual(fmt.format_amount(123456789), "\u20b912,34,567.89")
        self.assertEqual(fmt.format_amount(0), "\u20b90.00")
        self.assertEqual(fmt.format_amount("1000000000"), "\u20b91,00,00,000.00")


class TestAggregate(unittest.TestCase):
    D = date(2026, 12, 1)

    def inv(self, sp_name, total, status="sent", d="2026-12-01"):
        return {"salesperson_name": sp_name, "total": total, "status": status, "date": d}

    def test_group_sort_filter(self):
        invs = [self.inv("neha baghel", 32814), self.inv("Sonam Rajpoot", 60000),
                self.inv("Sonam Rajpoot", 6347, "paid"),
                self.inv("X", 999, "draft"), self.inv("Y", 999, "void"),
                self.inv("Z", 5, "sent", "2026-11-30"), self.inv("", 100)]
        d = sp.Report.aggregate(invs, self.D, self.D, {"draft", "void"}, "NO SALES PERSON")
        self.assertEqual([r["name"] for r in d["rows"]],
                         ["SONAM RAJPOOT", "NEHA BAGHEL", "NO SALES PERSON"])
        self.assertEqual(d["rows"][0]["invoices"], 2)
        self.assertEqual(float(d["grand_total"]), 99261.0)
        self.assertEqual(d["skipped"], 3)

    def test_render(self):
        cfg = json.load(open(os.path.join(os.path.dirname(HERE), "config.json"), encoding="utf-8"))
        d = sp.Report.aggregate([self.inv("a", 66347), self.inv("b", 9306)],
                                self.D, self.D, {"draft", "void"}, "N")
        text = sp.Report().render(d, cfg)
        self.assertIn("Date: 01-Dec-2026", text)
        self.assertIn("A - \u20b9663.47", text)
        self.assertIn("Total Sales: \u20b9756.53", text)
        self.assertLess(text.index("A - "), text.index("B - "))


class TestPeriod(unittest.TestCase):
    def test_yesterday_ist(self):
        ist = timezone(timedelta(hours=5, minutes=30))
        now = datetime(2026, 12, 2, 11, 59, tzinfo=ist)
        self.assertEqual(period.resolve("daily", "Asia/Kolkata", 1, None, now)[0], date(2026, 12, 1))
        self.assertEqual(period.resolve("daily", "Asia/Kolkata", 0, None, now)[0], date(2026, 12, 2))


if __name__ == "__main__":
    unittest.main()
