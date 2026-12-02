"""Sales person-wise sales report.

Report interface (every future report implements the same two methods):
    collect(client, cfg, start, end) -> data dict (pure data, no formatting)
    render(data, cfg)                -> WhatsApp text
"""
from datetime import datetime
from decimal import Decimal

import formatting as fmt


class Report:
    name = "salesperson_sales"
    period_kind = "daily"

    # ---- data ------------------------------------------------------------
    def collect(self, client, cfg, start, end):
        rc = cfg["report"]
        exclude = {s.lower() for s in rc.get("exclude_statuses", ["draft", "void"])}
        raw = client.fetch_invoices(start, end, cfg["zoho"].get("invoice_page_size", 200))
        data = self.aggregate(raw, start, end, exclude,
                              rc.get("unassigned_label", "NO SALES PERSON"),
                              rc.get("uppercase_names", True))
        counts = {}
        for inv in raw:
            s = str(inv.get("status", "")).lower()
            counts[s] = counts.get(s, 0) + 1
        data["fetched"] = len(raw)
        data["status_counts"] = counts
        data["sample"] = {k: raw[0].get(k) for k in
                          ("invoice_number", "date", "status", "total",
                           "salesperson_name", "salesperson_id")} if raw else None
        return data

    @staticmethod
    def aggregate(invoices, start, end, exclude_statuses, unassigned_label, uppercase=True):
        by_person = {}
        used = skipped = 0
        for inv in invoices:
            status = str(inv.get("status", "")).strip().lower()
            if status in exclude_statuses:
                skipped += 1
                continue
            d = str(inv.get("date", ""))[:10]
            if d and not (start.isoformat() <= d <= end.isoformat()):
                skipped += 1   # defensive: API returned an out-of-range invoice
                continue
            name = (inv.get("salesperson_name") or "").strip() or unassigned_label
            if uppercase:
                name = name.upper()
            rec = by_person.setdefault(name, {"name": name, "total": Decimal(0), "invoices": 0})
            rec["total"] += fmt.to_decimal(inv.get("total"))
            rec["invoices"] += 1
            used += 1
        rows = sorted(by_person.values(), key=lambda r: (-r["total"], r["name"]))
        return {
            "start": start, "end": end, "rows": rows,
            "grand_total": sum((r["total"] for r in rows), Decimal(0)),
            "invoice_count": used, "skipped": skipped,
        }

    # ---- text ------------------------------------------------------------
    def render(self, data, cfg):
        m = cfg["message"]
        div = cfg["report"].get("display_divisor", 100)
        show_count = m.get("show_invoice_count", False)
        label = data["start"].strftime("%d-%b-%Y")
        if data["start"] != data["end"]:
            label += " to " + data["end"].strftime("%d-%b-%Y")
        lines = [m.get("title", "\U0001F4CA *Yesterday Sales Report*"), "", f"Date: {label}", ""]
        if not data["rows"]:
            lines += [m.get("empty_text", "No sales recorded."), ""]
        for r in data["rows"]:
            line = f"{r['name']} - {fmt.format_amount(r['total'], div)}"
            if show_count:
                line += f" ({r['invoices']} inv)"
            lines += [line, ""]
        lines += [
            "-" * 32, "",
            f"Total Sales: {fmt.format_amount(data['grand_total'], div)}", "",
            m.get("footer", "Generated Automatically from Zoho Books"),
        ]
        return "\n".join(lines)
