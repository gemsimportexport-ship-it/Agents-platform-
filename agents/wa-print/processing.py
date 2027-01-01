"""wa-print :: processing -- turn WhatsApp images / PDFs into a print-ready PDF.

Images  -> fix rotation -> find the paper and flatten it (crop the background)
        -> remove shadows -> high-contrast black & white -> one page each, fitted to A4/A5.
PDFs    -> every page is checked. A page with clean black text and no photos is kept as it is
           (sharp, not re-drawn). A page with colour, photos or a scan is converted like an image.
           If every page is clean, the original PDF is printed unchanged.

Needs: pip install pymupdf opencv-python-headless numpy pillow
"""
import os
import re
import shutil
import subprocess
import tempfile

import cv2
import fitz  # PyMuPDF
import numpy as np
from PIL import Image, ImageOps

PAPER_PT = {"A4": (595.28, 841.89), "A5": (419.53, 595.28)}  # portrait, points
MARGIN_PT = 14  # about 5 mm
RENDER_DPI = 200
MAX_SIDE = 2400  # pixels, long side of a processed page


# ---------------------------------------------------------------- image steps
def load_image(path):
    im = Image.open(path)
    im = ImageOps.exif_transpose(im).convert("RGB")
    return cv2.cvtColor(np.array(im), cv2.COLOR_RGB2BGR)


def _order(pts):
    s, d = pts.sum(1), np.diff(pts, axis=1).ravel()
    return np.array([pts[np.argmin(s)], pts[np.argmin(d)], pts[np.argmax(s)], pts[np.argmax(d)]], dtype="float32")


def _small(bgr, side=800):
    h, w = bgr.shape[:2]
    scale = min(1.0, side / max(h, w))
    return (cv2.resize(bgr, (int(w * scale), int(h * scale))) if scale < 1 else bgr.copy()), scale


def _valid_quad(q, area, scale, max_frac):
    """4 different corners that really enclose a big, not-skinny area."""
    q = np.asarray(q, dtype="float32")
    if len({tuple(np.round(p)) for p in q}) < 4:
        return False
    a = cv2.contourArea((q * scale).astype("float32"))
    sides = [np.linalg.norm(q[i] - q[(i + 1) % 4]) * scale for i in range(4)]
    return 0.20 * area < a < max_frac * area and min(sides) > 0.15 * np.sqrt(area)


def hugs_frame(q, w, h, tol=0.02):
    """True when 3+ corners sit on the photo's border: that is the photo's own frame, not a sheet of paper."""
    q = np.asarray(q, dtype="float32")
    on = sum(1 for x, y in q if x <= tol * w or x >= (1 - tol) * w or y <= tol * h or y >= (1 - tol) * h)
    return on >= 3


def _quad_from_contours(cnts, area, scale, max_frac=0.90):
    for c in sorted(cnts, key=cv2.contourArea, reverse=True)[:5]:
        hull = cv2.convexHull(c)
        approx = cv2.approxPolyDP(hull, 0.02 * cv2.arcLength(hull, True), True)
        if len(approx) == 4:
            q = _order(approx.reshape(4, 2).astype("float32"))
            if _valid_quad(q, area, 1.0, max_frac):
                return q / scale
    return None


def find_by_edges(bgr):
    small, scale = _small(bgr)
    gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (5, 5), 0)
    edges = cv2.dilate(cv2.Canny(gray, 50, 150), np.ones((5, 5), np.uint8))
    cnts, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    return _quad_from_contours(cnts, small.shape[0] * small.shape[1], scale)


def find_by_brightness(bgr):
    """A sheet of paper is the biggest bright, even area. Works when the paper is held in a
    hand or lies on a busy desk, where edge lines are broken."""
    small, scale = _small(bgr)
    h, w = small.shape[:2]
    gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (9, 9), 0)
    t, _ = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    # keep only clearly bright pixels that are also low in colour (paper is white/grey)
    sat = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)[:, :, 1]
    mask = ((gray > max(t, 120)) & (sat < 70)).astype(np.uint8) * 255
    k = max(5, w // 40) | 1
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k * 2 + 1, k * 2 + 1)))
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        return None
    c = max(cnts, key=cv2.contourArea)
    area = h * w
    ca = cv2.contourArea(c)
    if not (0.12 * area < ca < 0.80 * area):
        return None
    x, y, bw, bh = cv2.boundingRect(c)
    if bw > 0.97 * w or bh > 0.97 * h:   # touches both sides of the photo: not a sheet of paper
        return None
    quad = _quad_from_contours([c], area, scale, max_frac=0.80)
    if quad is not None:
        return quad
    # not a clean 4-corner shape (a thumb covers one side): use the tilted bounding box,
    # but only when the blob really fills it (a rectangle, not a scattered shape)
    rect = cv2.minAreaRect(c)
    if ca < 0.75 * rect[1][0] * rect[1][1]:
        return None
    return _order(cv2.boxPoints(rect).astype("float32") / scale)


def _edge_scores(gray, vertical, step=5, thr=18):
    """For every column (vertical=True) or row: how many pixels along it sit on a clear
    brightness step. A paper edge scores high even if a hand hides part of it."""
    g = gray if vertical else gray.T
    box = cv2.blur(g, (step, 1))
    d = np.zeros_like(g)
    d[:, step:-step] = box[:, 2 * step:] - box[:, :-2 * step]
    return (np.abs(d) > thr).sum(axis=0).astype(np.float32)


def _peak(score, lo, hi, n, first=False):
    """Strongest edge between lo and hi. With first=True: the nearest-to-lo edge that is
    almost as strong (so the paper's bottom wins over a laptop base further down)."""
    lo, hi = int(max(lo, 0)), int(min(hi, len(score)))
    if hi - lo < 3:
        return None, 0.0
    sm = np.convolve(score, np.ones(5) / 5, mode="same")
    seg = sm[lo:hi]
    i = int(np.argmax(seg))
    if first:
        strong = np.where((seg >= 0.75 * seg[i]) & (seg >= np.roll(seg, 1)) & (seg >= np.roll(seg, -1)))[0]
        if len(strong):
            i = int(strong[0])
    return lo + i, float(seg[i] / n)


def find_by_lines(bgr, min_score=0.35):
    """Find the paper from its long straight edges. Works when a hand covers part of one side
    or a white laptop sits next to the paper. Result is an upright (not tilted) rectangle."""
    small, scale = _small(bgr)
    H, W = small.shape[:2]
    gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (5, 5), 0).astype(np.float32)
    sv, sh = _edge_scores(gray, True), _edge_scores(gray, False)
    m = 0.008   # a notebook can start right at the photo's top edge
    x0, fl = _peak(sv, m * W, 0.45 * W, H)
    x1, fr = _peak(sv, 0.55 * W, (1 - m) * W, H)
    y0, ft = _peak(sh, m * H, 0.40 * H, W)
    y1, fb = _peak(sh, 0.50 * H, (1 - m) * H, W, first=True)
    if None in (x0, x1, y0, y1) or min(fl, fr, ft, fb) < min_score:
        return None
    if (x1 - x0) < 0.40 * W or (y1 - y0) < 0.35 * H or (x1 - x0) * (y1 - y0) > 0.92 * W * H:
        return None
    def pad(conf):
        """Room to add outside an edge. A sharp edge (notebook on a desk) needs almost none; an edge
        a hand partly covers is found a bit inside the paper, so it gets more, never cutting writing."""
        return W * (0.008 + 0.03 * min(1.0, max(0.0, (0.8 - conf) / 0.4)))
    x0, x1 = max(0, x0 - pad(fl)), min(W - 1, x1 + pad(fr))
    y0, y1 = max(0, y0 - pad(ft)), min(H - 1, y1 + pad(fb))
    q = np.array([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], dtype="float32")
    return q / scale


def find_by_grabcut(bgr, side=560):
    """The whole sheet, even when it is not white (pink bills) or runs to the edge of the photo.
    grabCut cuts out the main object: the middle of the photo is certainly paper, the outer frame is
    only probably background. The four corners come from the outline of that object."""
    h, w = bgr.shape[:2]
    sc = min(1.0, side / float(max(h, w)))
    small = cv2.resize(bgr, (max(8, int(w * sc)), max(8, int(h * sc))), interpolation=cv2.INTER_AREA)
    H, W = small.shape[:2]
    m = np.full((H, W), cv2.GC_PR_BGD, np.uint8)
    m[int(H * 0.02):int(H * 0.98), int(W * 0.02):int(W * 0.98)] = cv2.GC_PR_FGD
    cy, cx, ch, cw = H // 2, W // 2, int(H * 0.15), int(W * 0.15)
    m[cy - ch:cy + ch, cx - cw:cx + cw] = cv2.GC_FGD
    try:
        cv2.grabCut(small, m, None, np.zeros((1, 65)), np.zeros((1, 65)), 6, cv2.GC_INIT_WITH_MASK)
    except cv2.error:
        return None
    fg = ((m == cv2.GC_FGD) | (m == cv2.GC_PR_FGD)).astype(np.uint8) * 255
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, ((max(5, W // 40) | 1),) * 2)
    fg = cv2.morphologyEx(cv2.morphologyEx(fg, cv2.MORPH_OPEN, k), cv2.MORPH_CLOSE, k)
    cnts, _ = cv2.findContours(fg, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        return None
    c = max(cnts, key=cv2.contourArea)
    hull, ca = cv2.convexHull(c), cv2.contourArea(c)
    quad = None
    for eps in (0.01, 0.015, 0.02, 0.03, 0.04):
        ap = cv2.approxPolyDP(hull, eps * cv2.arcLength(hull, True), True)
        if len(ap) == 4:
            quad = ap.reshape(4, 2).astype("float32")
            break
    if quad is None:
        quad = cv2.boxPoints(cv2.minAreaRect(hull)).astype("float32")
    quad = _order(quad)
    qa = cv2.contourArea(quad)
    frac = qa / float(W * H)
    if not (0.25 < frac < 0.97) or ca / max(qa, 1.0) < 0.85:
        return None          # the whole photo, a sliver, or a ragged shape: not a sheet of paper
    return quad / sc


def side_support(bgr, quad, samples=40, patch=6, min_diff=12):
    """How much of each side of the outline is a real paper edge: the colour just inside differs from
    the colour just outside. The median of a small patch is used, so thin ink strokes do not count as
    an edge. A side that runs along the photo's own border counts as supported (nothing lies beyond it).
    Returns four values between 0 and 1. A cut through the middle of a sheet scores near 0."""
    h, w = bgr.shape[:2]
    d = max(8, int(0.02 * min(h, w)))
    q = np.asarray(quad, "float32")
    c = q.mean(axis=0)
    out = []
    for i in range(4):
        a, b = q[i], q[(i + 1) % 4]
        t = b - a
        n = np.array([t[1], -t[0]]) / (np.linalg.norm(t) + 1e-6)
        if np.dot(n, a - c) < 0:
            n = -n                                   # n points away from the middle of the outline
        ok = 0
        for f in np.linspace(0.08, 0.92, samples):
            p0 = a + t * f
            pin, pout = p0 - n * d, p0 + n * d
            if not (0 <= pout[0] < w and 0 <= pout[1] < h):
                ok += 1                              # beyond the photo: the sheet runs to the edge here
                continue
            if not (0 <= pin[0] < w and 0 <= pin[1] < h):
                continue

            def med(pt):
                x, y = int(pt[0]), int(pt[1])
                return np.median(bgr[max(0, y - patch):y + patch + 1, max(0, x - patch):x + patch + 1].reshape(-1, 3), axis=0)
            if np.abs(med(pin) - med(pout)).max() >= min_diff:
                ok += 1
        out.append(ok / float(samples))
    return out


def quad_is_real(bgr, quad, need=0.5):
    """True when every side of the outline is mostly a real edge (at most one may be weak)."""
    sup = sorted(side_support(bgr, quad))
    return sup[1] >= need and sup[0] >= 0.25


def quad_iou(q1, q2):
    a, b = np.asarray(q1, "float32"), np.asarray(q2, "float32")
    inter, _ = cv2.intersectConvexConvex(a, b)
    union = cv2.contourArea(a) + cv2.contourArea(b) - inter
    return inter / union if union > 0 else 0.0


def find_document(bgr, with_name=False):
    """4 corners of the whole sheet of paper, or None when none is found (the full photo is then used).
    grabCut sees the whole sheet (any colour, even touching the photo's edge); the edge finder gives
    sharper corners when it agrees with it; the line and brightness finders are the fallbacks."""
    h, w = bgr.shape[:2]
    cv2.setRNGSeed(12345)                      # grabCut starts from random guesses: same photo, same result
    g = find_by_grabcut(bgr)
    if g is not None and not quad_is_real(bgr, g):
        g = None                               # its outline cuts through the paper instead of following its edge
    e = find_by_edges(bgr)
    if e is not None and hugs_frame(e, w, h):
        e = None
    if g is not None and e is not None:
        q, name = (e, "edges") if quad_iou(g, e) >= 0.85 else (g, "grabcut")
        return (q, name) if with_name else q
    if g is not None:
        return (g, "grabcut") if with_name else g
    if e is not None:
        return (e, "edges") if with_name else e
    for name, finder in (("lines", find_by_lines), ("brightness", find_by_brightness)):
        q = finder(bgr)
        if q is not None and not hugs_frame(q, w, h):
            return (q, name) if with_name else q
    return (None, None) if with_name else None


def flatten(bgr, quad):
    tl, tr, br, bl = quad
    wid = int(max(np.linalg.norm(br - bl), np.linalg.norm(tr - tl)))
    hei = int(max(np.linalg.norm(tr - br), np.linalg.norm(tl - bl)))
    dst = np.array([[0, 0], [wid - 1, 0], [wid - 1, hei - 1], [0, hei - 1]], dtype="float32")
    return cv2.warpPerspective(bgr, cv2.getPerspectiveTransform(quad, dst), (wid, hei))


_TESS_PATHS = [r"C:\Program Files\Tesseract-OCR\tesseract.exe", "/opt/homebrew/bin/tesseract", "/usr/bin/tesseract"]


def tesseract_path():
    for p in [os.environ.get("TESSERACT", "")] + _TESS_PATHS:
        if p and os.path.exists(p):
            return p
    return shutil.which("tesseract")


def parse_osd(out):
    """Read 'Rotate: 90' and 'Orientation confidence: 7.1' from tesseract --psm 0 output."""
    rot = re.search(r"Rotate:\s*(\d+)", out or "")
    conf = re.search(r"Orientation confidence:\s*([\d.]+)", out or "")
    return (int(rot.group(1)) if rot else None), (float(conf.group(1)) if conf else 0.0)


ROTATE_CODE = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_COUNTERCLOCKWISE}


def detect_rotation(gray, min_conf=2.0):
    """Degrees to turn the page clockwise so the text is upright (0, 90, 180, 270),
    or None when Tesseract is not installed or is unsure."""
    exe = tesseract_path()
    if not exe:
        return None, "rotation check skipped (Tesseract not installed)"
    fd, tmp = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        cv2.imwrite(tmp, limit_size(gray, 1600))
        r = subprocess.run([exe, tmp, "-", "--psm", "0"], capture_output=True, text=True, timeout=60)
        rot, conf = parse_osd(r.stdout + r.stderr)
    except Exception as e:
        return None, f"rotation check failed ({type(e).__name__})"
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    if rot is None or conf < min_conf:
        return None, "rotation unclear, kept as is"
    return rot, None


def trim_edges(img, frac=0.012):
    h, w = img.shape[:2]
    dy, dx = int(h * frac), int(w * frac)
    return img[dy:h - dy, dx:w - dx]


def scan_style(gray):
    """Shadow removal + contrast: background becomes pure white, ink becomes black."""
    k = max(15, (min(gray.shape) // 25) | 1)
    bg = cv2.medianBlur(cv2.dilate(gray, np.ones((7, 7), np.uint8)), k)
    norm = cv2.divide(gray, bg, scale=255)
    # levels: anything lighter than 210 -> white, darker than 120 -> black, stretch between
    out = np.clip((norm.astype(np.float32) - 120) * (255.0 / 90.0), 0, 255).astype(np.uint8)
    return out


def content_box(gray, pad_frac=0.04, min_ink=0.0015):
    """Box around everything that is written/printed on a cleaned (white background) page.
    Specks and thin creases are ignored. Returns (x0, y0, x1, y1) or None for a blank page."""
    h, w = gray.shape[:2]
    ink = (gray < 110).astype(np.uint8)
    n, lab, st, _ = cv2.connectedComponentsWithStats(ink)
    keep = np.zeros_like(ink)
    for i in range(1, n):
        x, y, bw, bh, a = st[i]
        # drop dots and hair-thin streaks: real strokes are at least a few pixels tall or wide
        if a >= 0.00001 * h * w and max(bw, bh) >= 0.006 * max(h, w):
            keep[lab == i] = 1
    if keep.mean() < min_ink * 0.1 and keep.sum() < 50:
        return None
    # ignore a lone stroke far from the text (a ruler line, a page border): use row/column density
    rows, cols = keep.sum(1), keep.sum(0)
    ry, cx = np.where(rows >= max(2, 0.004 * w))[0], np.where(cols >= max(2, 0.004 * h))[0]
    if len(ry) < 3 or len(cx) < 3:
        return None
    pad = int(pad_frac * max(h, w))
    return (max(0, cx[0] - pad), max(0, ry[0] - pad), min(w, cx[-1] + 1 + pad), min(h, ry[-1] + 1 + pad))


def trim_to_content(gray):
    """Crop the blank paper around the content (only when it saves a real amount of paper)."""
    box = content_box(gray)
    if box is None:
        return gray, False
    x0, y0, x1, y1 = box
    h, w = gray.shape[:2]
    if (x1 - x0) * (y1 - y0) > 0.85 * h * w:
        return gray, False          # the content already fills the page
    return gray[y0:y1, x0:x1], True


def limit_size(img, side=MAX_SIDE):
    h, w = img.shape[:2]
    s = side / max(h, w)
    return cv2.resize(img, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA) if s < 1 else img


def scan_image(bgr, find_paper=True):
    """Returns (grayscale page, list of steps applied)."""
    steps = []
    cropped = False
    if find_paper:
        quad, how = find_document(bgr, with_name=True)
        if quad is not None:
            bgr = trim_edges(flatten(bgr, quad))
            steps.append(f"paper found ({how}), cropped and flattened")
            cropped = True
        else:
            steps.append("no paper edge found, full image used")
    gray = limit_size(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY))
    rot, note = detect_rotation(gray)
    if rot:
        gray = cv2.rotate(gray, ROTATE_CODE[rot])
        steps.append(f"rotated {rot}")
    elif note:
        steps.append(note)
    gray = scan_style(gray)
    if cropped:
        # the crop can include a thin strip of background at the border: make it white
        h, w = gray.shape[:2]
        b = max(2, int(0.015 * min(h, w)))
        gray[:b, :] = 255
        gray[-b:, :] = 255
        gray[:, :b] = 255
        gray[:, -b:] = 255
    steps.append("shadows removed, black and white, high contrast")
    return gray, steps        # the WHOLE sheet, like a camera scanner: never cropped to the writing


# ---------------------------------------------------------------- pdf checks
def page_is_clean_text(page):
    """True when a PDF page is black text on white: has real text, no big pictures, no colour."""
    text = page.get_text().strip()
    rect = page.rect
    page_area = rect.width * rect.height
    img_area = 0.0
    for info in page.get_image_info():
        b = fitz.Rect(info["bbox"]) & rect
        img_area += b.width * b.height
    if len(text) < 30:
        return False, "no text layer (scanned or picture page)"
    if img_area > 0.15 * page_area:
        return False, "contains photos or a scan"
    pix = page.get_pixmap(dpi=40)
    a = np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.w, pix.n)[:, :, :3].astype(np.int16)
    spread = a.max(2) - a.min(2)
    if (spread > 60).mean() > 0.005:
        return False, "contains colour"
    dark_bg = (a.mean(2) < 128).mean()
    if dark_bg > 0.4:
        return False, "dark background"
    return True, "clean black text"


def render_page(page):
    pix = page.get_pixmap(dpi=RENDER_DPI)
    a = np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.w, pix.n)[:, :, :3]
    return cv2.cvtColor(np.ascontiguousarray(a), cv2.COLOR_RGB2BGR)


# ---------------------------------------------------------------- output
def _png(gray):
    ok, buf = cv2.imencode(".png", gray)
    return buf.tobytes()


def page_size(paper, orientation):
    pw, ph = PAPER_PT[paper]
    return (ph, pw) if orientation == "landscape" else (pw, ph)


def add_image_page(doc, gray, paper, orientation="portrait"):
    """One sheet with the picture upright and fitted inside the margins. The sheet is portrait or
    landscape as chosen; the picture is never turned."""
    pw, ph = page_size(paper, orientation)
    h, w = gray.shape[:2]
    page = doc.new_page(width=pw, height=ph)
    box = fitz.Rect(MARGIN_PT, MARGIN_PT, pw - MARGIN_PT, ph - MARGIN_PT)
    s = min(box.width / w, box.height / h)
    iw, ih = w * s, h * s
    x0 = box.x0 + (box.width - iw) / 2
    y0 = box.y0 + (box.height - ih) / 2
    page.insert_image(fitz.Rect(x0, y0, x0 + iw, y0 + ih), stream=_png(gray))


def add_kept_page(doc, src, pno, paper, orientation="portrait"):
    """A clean PDF page kept as it is. On a landscape sheet it is turned 90 degrees and fitted."""
    if orientation == "portrait":
        doc.insert_pdf(src, from_page=pno, to_page=pno)
        return
    pw, ph = page_size(paper, "landscape")
    page = doc.new_page(width=pw, height=ph)
    page.show_pdf_page(fitz.Rect(MARGIN_PT, MARGIN_PT, pw - MARGIN_PT, ph - MARGIN_PT), src, pno, rotate=90)


def build_print_pdf(files, paper, out_path, out_landscape=None):
    """files: list of (kind, path). Writes the portrait PDF to out_path and, when out_landscape is
    given, the same pages on landscape sheets. Returns a report dict."""
    docs = {"portrait": fitz.open()}
    if out_landscape:
        docs["landscape"] = fitz.open()
    report = {"files": [], "pages": 0, "original_pdf": None, "landscape_file": None}

    def add_image(gray):
        for o, d in docs.items():
            add_image_page(d, gray, paper, o)

    def add_kept(src, i):
        for o, d in docs.items():
            add_kept_page(d, src, i, paper, o)

    if len(files) == 1 and files[0][0] == "pdf":
        src = fitz.open(files[0][1])
        checks = [page_is_clean_text(p) for p in src]
        if checks and all(ok for ok, _ in checks):
            report["original_pdf"] = files[0][1]       # portrait = the original file, untouched
            report["pages"] = len(src)
            report["files"].append({"file": files[0][1], "steps": ["all pages clean black text, original kept"]})
            if out_landscape:
                land = fitz.open()
                for i in range(len(src)):
                    add_kept_page(land, src, i, paper, "landscape")
                land.save(out_landscape, garbage=3, deflate=True)
                report["landscape_file"] = out_landscape
            return report
    for kind, path in files:
        entry = {"file": path, "steps": []}
        try:
            if kind == "image":
                gray, steps = scan_image(load_image(path))
                add_image(gray)
                entry["steps"] = steps
            else:
                src = fitz.open(path)
                for i, p in enumerate(src):
                    ok, why = page_is_clean_text(p)
                    if ok:
                        add_kept(src, i)
                        entry["steps"].append(f"page {i + 1}: kept ({why})")
                    else:
                        gray, _ = scan_image(render_page(p), find_paper=False)
                        add_image(gray)
                        entry["steps"].append(f"page {i + 1}: converted ({why})")
        except Exception as e:
            entry["error"] = f"{type(e).__name__}: {e}"
        report["files"].append(entry)
    report["pages"] = len(docs["portrait"])
    if report["pages"]:
        docs["portrait"].save(out_path, garbage=3, deflate=True)
        if out_landscape:
            docs["landscape"].save(out_landscape, garbage=3, deflate=True)
            report["landscape_file"] = out_landscape
    return report
