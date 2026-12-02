"""Report registry. Add a report = add a module with a `Report` class and one
line in REPORTS. run.py picks it by name (config.report.name or --report)."""
from . import salesperson_sales

REPORTS = {
    salesperson_sales.Report.name: salesperson_sales.Report,
    # Future (same interface, no changes to run.py):
    #   "customer_sales", "item_sales", "branch_sales", "target_vs_achievement",
    #   "top_products", "collection", plus weekly/monthly via period.resolve().
}


def get(name):
    try:
        return REPORTS[name]()
    except KeyError:
        raise ValueError(f"unknown report {name!r}; available: {sorted(REPORTS)}")
