"""wa-print :: layouts -- turn a list of model numbers into a paper-saving printable PDF.

Normal Print : boxed cells like an Excel sheet, filled top to bottom down the left column,
               then the middle column, then the right column.
Order List   : the same, but every model has an empty box in front (to tick or write a quantity)
               and a line after it (to write the quantity). Rows are taller.

Page use: the layout with the fewest pages wins. Among those, the largest readable font wins.
So if only 2-3 models would spill onto a second page, the font is reduced a little (never
below MIN_FONT) until everything fits on the page.
"""
import fitz  # PyMuPDF

PAPER_PT = {"A4": (595.28, 841.89), "A5": (419.53, 595.28)}
MARGIN = 20.0
MIN_FONT = 8.0
MAX_FONT = 30.0
MAX_COLS = 6
FONT = "hebo"  # Helvetica Bold: clear to read on a thermal-free office printer
CELL_PAD = 4.0


def text_w(text, size):
    return fitz.get_text_length(text, fontname=FONT, fontsize=size)


def row_height(size, mode):
    return size * (2.1 if mode == "order" else 1.7)


def cell_need(items, size, mode):
    """Width one cell must have for the longest item at this font size."""
    longest = max(text_w(t, size) for t in items)
    extra = (size * 1.5 + size * 0.5 + 24) if mode == "order" else 0   # box + gap + room for a quantity line
    return longest + extra + 2 * CELL_PAD


def plan(items, paper, mode):
    """Pick (cols, font size, rows per page, pages)."""
    pw, ph = PAPER_PT[paper]
    uw, uh = pw - 2 * MARGIN, ph - 2 * MARGIN
    best = None
    size = MAX_FONT
    while size >= MIN_FONT - 1e-9:
        rh = row_height(size, mode)
        rows = int(uh // rh)
        need = cell_need(items, size, mode)
        cols = min(MAX_COLS, int(uw // need))
        if cols >= 1 and rows >= 1:
            # use as many columns as the items can fill, so cells stay wide and nothing is cramped
            cols = max(1, min(cols, -(-len(items) // rows) if len(items) > rows else cols))
            per_page = rows * cols
            pages = -(-len(items) // per_page)
            cand = (pages, -size, cols)
            if best is None or cand < best[0]:
                best = (cand, cols, size, rows, pages)
        size -= 0.5
    if best is None:  # a very long text: one column at the smallest size that fits
        size = max(5.0, min(MIN_FONT, uw / max(text_w(t, 1) for t in items) * 0.9))
        rows = int(uh // row_height(size, mode))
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
    cw = uw / cols
    rh = row_height(size, mode)
    per_page = rows * cols
    doc = fitz.open()
    grey = (0.6, 0.6, 0.6)
    for start in range(0, len(items), per_page):
        chunk = items[start:start + per_page]
        page = doc.new_page(width=pw, height=ph)
        for k, text in enumerate(chunk):
            col, row = divmod(k, rows)          # fill down the left column first, then the next
            x0, y0 = MARGIN + col * cw, MARGIN + row * rh
            cell = fitz.Rect(x0, y0, x0 + cw, y0 + rh)
            page.draw_rect(cell, color=grey, width=0.5)
            ty = y0 + rh / 2 + size * 0.35
            if mode == "order":
                b = size * 1.1
                box = fitz.Rect(x0 + CELL_PAD + 2, y0 + (rh - b) / 2, x0 + CELL_PAD + 2 + b, y0 + (rh + b) / 2)
                page.draw_rect(box, color=(0, 0, 0), width=1.2)
                tx = box.x1 + size * 0.5
                page.insert_text((tx, ty), text, fontname=FONT, fontsize=size)
                lx = tx + text_w(text, size) + size * 0.4
                if lx < x0 + cw - CELL_PAD - 12:   # line to write the quantity on
                    page.draw_line((lx, y0 + rh - rh * 0.22), (x0 + cw - CELL_PAD, y0 + rh - rh * 0.22),
                                   color=grey, width=0.6)
            else:
                page.insert_text((x0 + CELL_PAD + 2, ty), text, fontname=FONT, fontsize=size)
    doc.save(out_path, garbage=3, deflate=True)
    return {"pages": len(doc), "cols": cols, "size": round(size, 1), "items": len(items)}
