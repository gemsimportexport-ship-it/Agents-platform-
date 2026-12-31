"""wa-print :: layouts -- turn a list of model numbers into a paper-saving printable PDF.

Normal Print : boxed cells like an Excel sheet, filled top to bottom down the left column,
               then the middle column, then the right column.
Order List   : like a hand-made Excel sheet: pairs of columns "MODELS | QTY.", with an empty
               QTY. cell right after every model. A grey header row on every page. Rows are taller.

Page use: the layout with the fewest pages wins. Among those, the largest readable font wins.
So if only 2-3 models would spill onto a second page, the font is reduced a little (never
below MIN_FONT) until everything fits on the page.
"""
import fitz  # PyMuPDF

PAPER_PT = {"A4": (595.28, 841.89), "A5": (419.53, 595.28)}
MARGIN = 20.0
MIN_FONT = 8.0
MAX_COLS = 6
# The designated font size for each paper and list type. A short list prints at this size and the
# rest of the page stays blank (no zooming up to fill the page). Only a list too long for one page
# gets a smaller font, never below MIN_FONT.
STANDARD_FONT = {("A4", "order"): 14.0, ("A5", "order"): 12.0, ("A4", "normal"): 18.0, ("A5", "normal"): 15.0}
MAX_COL_W = 300.0     # one column never stretches wider than this, so the QTY. cell stays next to the name
FONT = "hebo"  # Helvetica Bold: clear to read on a thermal-free office printer
CELL_PAD = 4.0


def text_w(text, size):
    return fitz.get_text_length(text, fontname=FONT, fontsize=size)


def row_height(size, mode):
    return size * (2.1 if mode == "order" else 1.7)


def qty_w(size):
    """Width of the empty QTY. cell: room to write 3-4 digits by hand."""
    return max(size * 3.0, 38.0)


def cell_need(items, size, mode):
    """Width one column (model, plus QTY. cell for the order list) needs at this font size."""
    longest = max(text_w(t, size) for t in items)
    return longest + 2 * CELL_PAD + (qty_w(size) if mode == "order" else 0)


def plan(items, paper, mode):
    """Pick (cols, font size, rows per page, pages)."""
    pw, ph = PAPER_PT[paper]
    uw, uh = pw - 2 * MARGIN, ph - 2 * MARGIN
    best = None
    size = STANDARD_FONT.get((paper, mode), 14.0)
    while size >= MIN_FONT - 1e-9:
        rh = row_height(size, mode)
        rows = int(uh // rh) - (1 if mode == "order" else 0)   # the order list has a header row
        need = cell_need(items, size, mode)
        cols = min(MAX_COLS, int(uw // need))
        if cols >= 1 and rows >= 1:
            # use as many columns as the items can fill, so cells stay wide and nothing is cramped
            cols = max(1, min(cols, -(-len(items) // rows)))
            per_page = rows * cols
            pages = -(-len(items) // per_page)
            cand = (pages, -size, cols)
            if best is None or cand < best[0]:
                best = (cand, cols, size, rows, pages)
        size -= 0.5
    if best is None:  # a very long text: one column at the smallest size that fits
        size = max(5.0, min(MIN_FONT, uw / max(text_w(t, 1) for t in items) * 0.9))
        rows = int(uh // row_height(size, mode)) - (1 if mode == "order" else 0)
        return {"cols": 1, "size": size, "rows": max(rows, 1), "pages": -(-len(items) // max(rows, 1))}
    _, cols, size, rows, pages = best
    return {"cols": cols, "size": size, "rows": rows, "pages": pages}


def build_layout_pdf(items, paper, mode, out_path):
    """mode: 'order' or 'normal'. Returns {'pages', 'cols', 'size', 'items'}."""
    items = [i.strip() for i in items if i and i.strip()]
    if not items:
        raise ValueError("no items to print")
    pl = plan(items, paper, mode)
    pw, ph = PAPER_PT[paper]
    cols, size, rows = pl["cols"], pl["size"], pl["rows"]
    uw = pw - 2 * MARGIN
    cw = min(uw / cols, MAX_COL_W)
    rh = row_height(size, mode)
    per_page = rows * cols
    doc = fitz.open()
    grey = (0.6, 0.6, 0.6)
    head = (0.88, 0.88, 0.88)
    for start in range(0, len(items), per_page):
        chunk = items[start:start + per_page]
        page = doc.new_page(width=pw, height=ph)
        top = MARGIN + (rh if mode == "order" else 0)
        if mode == "order":
            qw = qty_w(size)
            hs = min(size * 0.85, 14)
            for col in range(min(cols, -(-len(chunk) // rows))):
                x0 = MARGIN + col * cw
                for label, xa, xb in (("MODELS", x0, x0 + cw - qw), ("QTY.", x0 + cw - qw, x0 + cw)):
                    r = fitz.Rect(xa, MARGIN, xb, MARGIN + rh)
                    page.draw_rect(r, color=grey, fill=head, width=0.5)
                    page.insert_text((xa + CELL_PAD + 2, MARGIN + rh / 2 + hs * 0.35), label, fontname=FONT, fontsize=hs)
        for k, text in enumerate(chunk):
            col, row = divmod(k, rows)          # fill down the left column first, then the next
            x0, y0 = MARGIN + col * cw, top + row * rh
            ty = y0 + rh / 2 + size * 0.35
            if mode == "order":
                page.draw_rect(fitz.Rect(x0, y0, x0 + cw - qw, y0 + rh), color=grey, width=0.5)
                page.draw_rect(fitz.Rect(x0 + cw - qw, y0, x0 + cw, y0 + rh), color=grey, width=0.5)  # empty QTY. cell
            else:
                page.draw_rect(fitz.Rect(x0, y0, x0 + cw, y0 + rh), color=grey, width=0.5)
            page.insert_text((x0 + CELL_PAD + 2, ty), text, fontname=FONT, fontsize=size)
    doc.save(out_path, garbage=3, deflate=True)
    return {"pages": len(doc), "cols": cols, "size": round(size, 1), "items": len(items)}
