"""shop-demand :: message — build the clean WhatsApp SHOP DEMAND text.

Guarantees from the spec:
  * each product appears ONCE (callers pass an already-consolidated list)
  * clean, easy to read
  * a total count line
"""


def build(decisions, msg_cfg):
    """decisions: list of model.evaluate() dicts already filtered to needs=True.

    Returns the WhatsApp message string (or None if nothing to send).
    """
    needing = [d for d in decisions if d.get("needs")]
    if not needing:
        return None

    # Order: most urgent first (fewest days of cover left), then biggest sellers.
    def _urgency(d):
        dl = d.get("days_left")
        dl = 10_000 if dl is None else dl
        return (dl, -d.get("velocity", 0))

    needing.sort(key=_urgency)

    header = msg_cfg.get("header", "SHOP DEMAND")
    intro = msg_cfg.get("intro", "The following products require replenishment:")
    footer = msg_cfg.get("footer",
                         "Generated automatically from today's sales and inventory analysis.")
    show_details = bool(msg_cfg.get("show_details", False))
    max_products = int(msg_cfg.get("max_products", 80))

    lines = [header, "", intro, ""]
    shown = needing[:max_products]
    for d in shown:
        name = d.get("name") or "(unnamed item)"
        if show_details:
            extra = []
            if d.get("stock") is not None:
                extra.append(f"stock {d['stock']}")
            extra.append(f"sold today {int(d['sold_today'])}")
            extra.append(f"{d['tier']}")
            if d.get("trend_up"):
                extra.append("↑ demand")
            lines.append(f"- {name}  ({', '.join(extra)})")
        else:
            # Clean list: append available qty after the name, e.g.
            #   NOTHING CMF BUDS PRO COPY PODS (CIRCLE)  (64)
            if d.get("stock") is not None:
                lines.append(f"- {name}  ({d['stock']})")
            else:
                lines.append(f"- {name}")

    overflow = len(needing) - len(shown)
    if overflow > 0:
        lines.append(f"- …and {overflow} more")

    lines.append("")
    lines.append(f"Total Products: {len(needing)}")
    lines.append("")
    lines.append(footer)
    return "\n".join(lines)


def _product_line(d, show_details):
    """Format a single product's one-line text (identical to build()'s lines)."""
    name = d.get("name") or "(unnamed item)"
    if show_details:
        extra = []
        if d.get("stock") is not None:
            extra.append(f"stock {d['stock']}")
        extra.append(f"sold today {int(d['sold_today'])}")
        extra.append(f"{d['tier']}")
        if d.get("trend_up"):
            extra.append("↑ demand")
        return f"- {name}  ({', '.join(extra)})"
    if d.get("stock") is not None:
        return f"- {name}  ({d['stock']})"
    return f"- {name}"


def build_messages(decisions, msg_cfg):
    """Same product selection/ordering as build(), but return a LIST of separate
    WhatsApp messages (one per product) for easier reading on the phone:

        [ "SHOP DEMAND",
          "The following products require replenishment:",
          "- VIVO PRO SERIES CHARGER (KKK)  (-1)",
          "- ONEPLUS NORD BUDS 3 PRO COPY PODS  (0)",
          ...
          "Total Products: 41",
          "Generated automatically from today's sales and inventory analysis." ]

    NOTE: this changes ONLY the WhatsApp output format. The product list,
    thresholds, selection and ordering logic are untouched — they come from the
    exact same filtering/sorting as build().

    Returns [] when nothing needs replenishment.
    """
    needing = [d for d in decisions if d.get("needs")]
    if not needing:
        return []

    # Order: most urgent first (fewest days of cover left), then biggest sellers.
    def _urgency(d):
        dl = d.get("days_left")
        dl = 10_000 if dl is None else dl
        return (dl, -d.get("velocity", 0))

    needing.sort(key=_urgency)

    header = msg_cfg.get("header", "SHOP DEMAND")
    intro = msg_cfg.get("intro", "The following products require replenishment:")
    footer = msg_cfg.get("footer",
                         "Generated automatically from today's sales and inventory analysis.")
    show_details = bool(msg_cfg.get("show_details", False))
    max_products = int(msg_cfg.get("max_products", 80))

    messages = [header, intro]
    shown = needing[:max_products]
    for d in shown:
        messages.append(_product_line(d, show_details))

    overflow = len(needing) - len(shown)
    if overflow > 0:
        messages.append(f"- …and {overflow} more")

    messages.append(f"Total Products: {len(needing)}")
    messages.append(footer)
    return messages
