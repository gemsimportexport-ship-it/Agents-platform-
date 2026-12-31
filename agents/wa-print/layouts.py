"""wa-print :: layouts -- turn a list of model numbers into a printable PDF.

ONE fixed design for every list: the same font size and the same cell size on A4 and A5, whatever
the number of models. Nothing is zoomed to fill the page. A bigger page just holds more cells:

    A5 Order List : 2 column pairs x 24 rows = 48 models per page
    A4 Order List : 3 column pairs x 35 rows = 105 models per page
    (Normal Print has narrower cells without a QTY. cell: A5 3 x 27 = 81, A4 4 x 40 = 160)

A short list leaves the rest of the page blank. A long list simply continues on the next page.
Cells fill from the top of the left column downwards, then the next column to the right.

Normal Print : boxed cells like an Excel sheet.
Order List   : pairs of columns "MODELS | QTY.", an empty QTY. cell after every model, and a grey
               header row on top of every column pair.
"""
import fitz  # PyMuPDF

PAPER_PT = {"A4": (595.28, 841.89), "A5": (419.53, 595.28)}
MARGIN = 20.0
FONT = "hebo"            # Helvetica Bold
FONT_SIZE = 11.0         # the single text size, for every paper and list type
MIN_FIT = 6.0            # one very long name may shrink to this to stay inside its own cell
ROW_H = {"order": 22.0, "normal": 20.0}      # fixed cell height
COL_W = {"order": 185.0, "normal": 125.0}    # fixed width of one MODELS (+ QTY.) column
QTY_W = 40.0             # fixed width of the empty QTY. cell
CELL_PAD = 4.0
GREY = (0.6, 0.6, 0.6)
HEAD = (0.88, 0.88, 0.88)


def text_w(text, size):
    return fitz.get_text_length(text, fontname=FONT, fontsize=size)


def grid(paper, mode):
    """(columns across, rows down) that fit on one page. The header row of the order list is not counted."""
    pw, ph = PAPER_PT[paper]
    cols = max(1, int((pw - 2 * MARGIN) // COL_W[mode]))
    usable_h = ph - 2 * MARGIN - (ROW_H[mode] if mode == "order" else 0)
    rows = max(1, int(usable_h // ROW_H[mode]))
    return cols, rows


def plan(items, paper, mode):
    cols, rows = grid(paper, mode)
    per_page = cols * rows
    pages = -(-len(items) // per_page)
    return {"cols": cols, "size": FONT_SIZE, "rows": rows, "pages": pages, "per_page": per_page}


def fit_size(text, width):
    """The standard size, or smaller only for a name too long for its cell."""
    w = text_w(text, FONT_SIZE)
    return FONT_SIZE if w <= width else max(MIN_FIT, FONT_SIZE * width / w)


def build_layout_pdf(items, paper, mode, out_path):
    """mode: 'order' or 'normal'. Returns {'pages', 'cols', 'size', 'items', 'per_page'}."""
    items = [i.strip() for i in items if i and i.strip()]
    if not items:
        raise ValueError("no items to print")
    pl = plan(items, paper, mode)
    pw, ph = PAPER_PT[paper]
    cols, rows, per_page = pl["cols"], pl["rows"], pl["per_page"]
    cw, rh = COL_W[mode], ROW_H[mode]
    top = MARGIN + (rh if mode == "order" else 0)
    doc = fitz.open()
    for start in range(0, len(items), per_page):
        chunk = items[start:start + per_page]
        page = doc.new_page(width=pw, height=ph)
        used_cols = -(-len(chunk) // rows)
        if mode == "order":                          # header on top of each column pair that is used
            for col in range(used_cols):
                x0 = MARGIN + col * cw
                for label, xa, xb in (("MODELS", x0, x0 + cw - QTY_W), ("QTY.", x0 + cw - QTY_W, x0 + cw)):
                    page.draw_rect(fitz.Rect(xa, MARGIN, xb, MARGIN + rh), color=GREY, fill=HEAD, width=0.5)
                    page.insert_text((xa + CELL_PAD + 2, MARGIN + rh / 2 + 3.5), label, fontname=FONT, fontsize=9)
        for k, text in enumerate(chunk):
            col, row = divmod(k, rows)               # down the left column first, then the next column
            x0, y0 = MARGIN + col * cw, top + row * rh
            name_w = cw - (QTY_W if mode == "order" else 0)
            page.draw_rect(fitz.Rect(x0, y0, x0 + name_w, y0 + rh), color=GREY, width=0.5)
            if mode == "order":
                page.draw_rect(fitz.Rect(x0 + name_w, y0, x0 + cw, y0 + rh), color=GREY, width=0.5)   # empty QTY. cell
            size = fit_size(text, name_w - 2 * CELL_PAD - 2)
            page.insert_text((x0 + CELL_PAD + 2, y0 + rh / 2 + size * 0.35), text, fontname=FONT, fontsize=size)
    doc.save(out_path, garbage=3, deflate=True)
    return {"pages": len(doc), "cols": cols, "size": FONT_SIZE, "items": len(items), "per_page": per_page}
