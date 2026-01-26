import io
import datetime
from dataclasses import dataclass
from typing import Any, Dict, List, Tuple

from flask import Flask, request, render_template, make_response
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = BASE_DIR / "templates"

app = Flask(__name__, template_folder=str(TEMPLATES_DIR))


# ---------------------------
# Sheet spec: Avery Zweckform L7163 (2x7, 99.1x38.1mm)
# ---------------------------


@dataclass(frozen=True)
class SheetSpec:
    cols: int
    rows: int
    label_w_mm: float
    label_h_mm: float
    margin_left_mm: float
    margin_top_mm: float
    gap_x_mm: float
    gap_y_mm: float


L7163 = SheetSpec(
    cols=2,
    rows=7,
    label_w_mm=99.1,
    label_h_mm=38.1,
    margin_left_mm=4.63,
    margin_top_mm=15.15,
    gap_x_mm=2.54,
    gap_y_mm=0.0,
)

# --- Book & verifier config ---
BOOKS: Dict[str, Dict[str, str]] = {
    "24319": {
        "book_no": "24319",
        "verifier_full": "Mgr. Tomáš Bodnar, advokát, ev. č. ČAK 18599, se sídlem Jankovcova 1037/49, Holešovice, 170 00 Praha 7",
        "verifier_short": "Mgr. Tomáš Bodnar (ČAK 18599)",
    },
    "24539": {
        "book_no": "24539",
        "verifier_full": "Mgr. František Hrabánek, advokát, ev. č. ČAK 18696, se sídlem Jankovcova 1037/49, Holešovice, 170 00 Praha 7",
        "verifier_short": "Mgr. František Hrabánek (ČAK 18696)",
    },
}

DEFAULT_SIGN_PLACE = "Jankovcova 1037/49, Holešovice, 170 00 Praha 7"
DEFAULT_CITY = "Praha"
DEFAULT_ID_DOC_KIND_TEXT = "občanského průkazu"
DEFAULT_ID_DOC_SHORT = "č.OP"


# ---------------------------
# Font (fix Czech diacritics)
# ---------------------------

FONT_NAME = "Helvetica"  # fallback
FONT_BOLD_NAME: str | None = None  # optional bold font


def init_font() -> str:
    """Register Unicode fonts for Czech diacritics.

    Expected paths:
      <repo>/assets/fonts/DejaVuSans.ttf
      <repo>/assets/fonts/DejaVuSans-Bold.ttf   (optional)

    If bold isn't present, we still work with the regular font.
    """
    global FONT_NAME, FONT_BOLD_NAME

    regular_path = BASE_DIR / "assets" / "fonts" / "DejaVuSans.ttf"
    bold_path = BASE_DIR / "assets" / "fonts" / "DejaVuSans-Bold.ttf"

    # Regular
    if regular_path.exists():
        try:
            pdfmetrics.registerFont(TTFont("DejaVuSans", str(regular_path)))
            FONT_NAME = "DejaVuSans"
        except Exception:
            FONT_NAME = "Helvetica"
    else:
        FONT_NAME = "Helvetica"

    # Bold (best effort)
    FONT_BOLD_NAME = None
    if bold_path.exists():
        try:
            pdfmetrics.registerFont(TTFont("DejaVuSans-Bold", str(bold_path)))
            FONT_BOLD_NAME = "DejaVuSans-Bold"
        except Exception:
            FONT_BOLD_NAME = None

    return FONT_NAME


# Best-effort init
init_font()


# ---------------------------
# Helpers
# ---------------------------


def mm_to_pt(mm: float) -> float:
    return (mm / 25.4) * 72.0


def index_to_page_and_xy(
    spec: SheetSpec, start_index_1based: int, offset: int
) -> Tuple[int, float, float]:
    page_w, page_h = A4
    per_page = spec.cols * spec.rows

    idx0 = (start_index_1based - 1) + offset
    page_no = idx0 // per_page
    pos0 = idx0 % per_page

    col = pos0 % spec.cols
    row = pos0 // spec.cols  # 0 = první řádek odshora

    x = mm_to_pt(spec.margin_left_mm + col * (spec.label_w_mm + spec.gap_x_mm))
    y_from_top_mm = spec.margin_top_mm + row * (spec.label_h_mm + spec.gap_y_mm)
    y = page_h - mm_to_pt(y_from_top_mm) - mm_to_pt(spec.label_h_mm)
    return page_no, x, y


def wrap_text(
    text: str, max_width_pt: float, font_name: str, font_size: int
) -> List[str]:
    """Simple word-wrapping for ReportLab."""
    text = (text or "").strip()
    if not text:
        return []

    words = text.split()
    lines: List[str] = []
    current: List[str] = []

    for w in words:
        candidate = (" ".join(current + [w])).strip()
        if pdfmetrics.stringWidth(candidate, font_name, font_size) <= max_width_pt:
            current.append(w)
        else:
            if current:
                lines.append(" ".join(current))
                current = [w]
            else:
                # single long word: hard cut
                lines.append(w)
                current = []

    if current:
        lines.append(" ".join(current))

    return lines


def _font_width(txt: str, font: str, size: int) -> float:
    return pdfmetrics.stringWidth(txt, font, size)


def wrap_runs(
    runs: List[Dict[str, Any]],
    max_width_pt: float,
    default_font: str,
    default_size: int,
) -> List[List[Dict[str, Any]]]:
    """Wrap a sequence of styled runs into multiple visual lines.

    Each run is a dict: {"text": str, "bold": bool, "size": int|None}
    Output is a list of lines; each line is a list of runs with text already split.
    """
    # Tokenize into words while preserving style.
    tokens: List[Dict[str, Any]] = []
    for r in runs:
        txt = r.get("text") or ""
        if not txt:
            continue
        bold = bool(r.get("bold") or False)
        size = int(r.get("size") or default_size)

        # Split preserving spaces between words (we add a trailing space to each word except last).
        parts = txt.split(" ")
        for i, part in enumerate(parts):
            if part == "" and len(parts) == 1:
                continue
            token_text = part
            if i < len(parts) - 1:
                token_text += " "
            if token_text:
                tokens.append({"text": token_text, "bold": bold, "size": size})

    lines: List[List[Dict[str, Any]]] = []
    current: List[Dict[str, Any]] = []
    current_w = 0.0

    def token_font(bold: bool) -> str:
        if bold and FONT_BOLD_NAME:
            return FONT_BOLD_NAME
        return default_font

    for t in tokens:
        f = token_font(bool(t.get("bold")))
        s = int(t.get("size") or default_size)
        w = _font_width(t["text"], f, s)

        if current and (current_w + w) > max_width_pt:
            lines.append(current)
            current = [t]
            current_w = w
        else:
            current.append(t)
            current_w += w

    if current:
        lines.append(current)

    return lines


def draw_runs_line(
    c: canvas.Canvas,
    x_left: float,
    y_baseline: float,
    runs: List[Dict[str, Any]],
    default_font: str,
    default_size: int,
) -> None:
    """Draw a single visual line composed of styled run tokens."""
    x_cursor = x_left

    def token_font(bold: bool) -> str:
        if bold and FONT_BOLD_NAME:
            return FONT_BOLD_NAME
        return default_font

    for t in runs:
        txt = t.get("text") or ""
        if not txt:
            continue
        bold = bool(t.get("bold") or False)
        size = int(t.get("size") or default_size)
        f = token_font(bold)

        c.setFont(f, size)
        c.drawString(x_cursor, y_baseline, txt)

        # Faux-bold if requested but we have no bold font file.
        if bold and not FONT_BOLD_NAME:
            c.drawString(x_cursor + 0.35, y_baseline, txt)

        x_cursor += _font_width(txt, f, size)


def draw_label(
    c: canvas.Canvas,
    x: float,
    y: float,
    w: float,
    h: float,
    lines: List[Any],
    *,
    font_name: str | None = None,
    font_size: int = 9,
    line_height: int = 11,
    max_lines: int = 12,
) -> None:
    if not font_name:
        font_name = FONT_NAME
    padding = mm_to_pt(1.6)
    text_x = x + padding
    top_y = y + h - padding

    usable_w = max(10.0, w - (2 * padding))

    # Start just below the top, based on the default font size
    y_cursor = top_y - (font_size + 1)  # baseline offset
    produced = 0

    for raw in lines:
        # Line can be either:
        # - a string
        # - a dict like {"text": "...", "bold": True, "size": 10}
        # - a dict like {"runs": [{"text": "...", "bold": True}, ...], "size": 7}
        # Special positioned line: draw at bottom-right (does not consume vertical flow)
        if isinstance(raw, dict) and raw.get("pos") == "bottom_right":
            txt = (raw.get("text") or "").strip()
            if txt:
                br_size = int(raw.get("size") or font_size)
                br_bold = bool(raw.get("bold") or False)
                br_font = FONT_BOLD_NAME if (br_bold and FONT_BOLD_NAME) else font_name

                c.setFont(br_font, br_size)
                x_right = x + w - padding
                y_bottom = y + padding  # baseline near bottom
                c.drawRightString(x_right, y_bottom, txt)
                if br_bold and not FONT_BOLD_NAME:
                    c.drawRightString(x_right + 0.35, y_bottom, txt)
            continue
        # Special layout block: three columns within one label (used for Label B)
        if isinstance(raw, dict) and raw.get("layout") == "three_col":
            cols = raw.get("cols") or [[], [], []]
            col1_lines = cols[0] if len(cols) > 0 else []
            col2_lines = cols[1] if len(cols) > 1 else []
            col3_lines = cols[2] if len(cols) > 2 else []

            gap = mm_to_pt(float(raw.get("gap_mm") or 2.0))
            ratios = raw.get("ratios") or [1, 1, 1]
            r1, r2, r3 = float(ratios[0]), float(ratios[1]), float(ratios[2])
            r_sum = max(0.0001, r1 + r2 + r3)

            total_w = usable_w - (2 * gap)
            col_w1 = total_w * (r1 / r_sum)
            col_w2 = total_w * (r2 / r_sum)
            col_w3 = total_w * (r3 / r_sum)

            x1 = text_x
            x2 = text_x + col_w1 + gap
            x3 = text_x + col_w1 + gap + col_w2 + gap

            # Optional vertical separators (like book columns)
            if raw.get("separators", True):
                y_top = top_y
                y_bottom = y + padding
                c.saveState()
                c.setLineWidth(0.3)
                sep1_x = text_x + col_w1 + (gap / 2.0)
                sep2_x = text_x + col_w1 + gap + col_w2 + (gap / 2.0)
                c.line(sep1_x, y_bottom, sep1_x, y_top)
                c.line(sep2_x, y_bottom, sep2_x, y_top)
                c.restoreState()

            y1 = y_cursor
            y2 = y_cursor
            y3 = y_cursor

            produced_local = 0

            def _draw_col(
                lines_src: List[str], col_x: float, col_w: float, y_start: float
            ) -> Tuple[float, int]:
                yy = y_start
                cnt = 0
                for item in lines_src:
                    t = (item or "").strip()
                    if not t:
                        yy -= line_height
                        cnt += 1
                        continue
                    wrapped_local = wrap_text(t, col_w, font_name, font_size)
                    for wl in wrapped_local:
                        if produced + produced_local >= max_lines:
                            return yy, cnt
                        c.setFont(font_name, font_size)
                        c.drawString(col_x, yy, wl)
                        yy -= line_height
                        cnt += 1
                return yy, cnt

            y1, c1 = _draw_col(col1_lines, x1, col_w1, y1)
            produced_local += c1
            y2, c2 = _draw_col(col2_lines, x2, col_w2, y2)
            produced_local += c2
            y3, c3 = _draw_col(col3_lines, x3, col_w3, y3)
            produced_local += c3

            produced += produced_local
            y_cursor = min(y1, y2, y3)
            continue
        if isinstance(raw, dict):
            # Runs-based rich line (inline bold)
            if raw.get("runs"):
                text = ""  # sentinel: handled separately
                bold = False
                line_size = int(raw.get("size") or font_size)
                line_font = font_name
                runs = raw.get("runs")
            else:
                runs = None
                text = (raw.get("text") or "").strip()
                bold = bool(raw.get("bold") or False)
                line_size = int(raw.get("size") or font_size)

                # If explicit font is provided, use it. Otherwise choose bold font when requested.
                if raw.get("font"):
                    line_font = raw.get("font")
                else:
                    line_font = (
                        FONT_BOLD_NAME if (bold and FONT_BOLD_NAME) else font_name
                    )
        else:
            runs = None
            text = (raw or "").strip()
            bold = False
            line_font = font_name
            line_size = font_size

        c.setFont(line_font, line_size)

        # Rich inline line: wrap and draw using runs
        if runs is not None:
            wrapped_runs_lines = wrap_runs(runs, usable_w, font_name, line_size)
            for run_line in wrapped_runs_lines:
                if produced >= max_lines:
                    return
                draw_runs_line(c, text_x, y_cursor, run_line, font_name, line_size)
                y_cursor -= line_height
                produced += 1
            continue

        # Right-align count like "3x" on the right edge (book style)
        if text.endswith("x") and text[:-1].isdigit():
            if produced >= max_lines:
                return
            x_right = x + w - padding
            c.drawRightString(x_right, y_cursor, text)
            if bold and not FONT_BOLD_NAME:
                # Faux-bold: overdraw slightly shifted
                c.drawRightString(x_right + 0.35, y_cursor, text)
            y_cursor -= line_height
            produced += 1
            continue

        wrapped = wrap_text(text, usable_w, line_font, line_size)
        for wl in wrapped:
            if produced >= max_lines:
                return
            c.drawString(text_x, y_cursor, wl)
            if bold and not FONT_BOLD_NAME:
                # Faux-bold: overdraw slightly shifted
                c.drawString(text_x + 0.35, y_cursor, wl)
            y_cursor -= line_height
            produced += 1


def build_pdf(labels: List[List[Any]], start_index: int, spec: SheetSpec) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)

    label_w = mm_to_pt(spec.label_w_mm)
    label_h = mm_to_pt(spec.label_h_mm)

    current_page = 0
    for offset, lines in enumerate(labels):
        page_no, x, y = index_to_page_and_xy(spec, start_index, offset)

        while current_page < page_no:
            c.showPage()
            current_page += 1

        # Slightly smaller font for dense labels; wrapping handles long text.
        draw_label(
            c,
            x,
            y,
            label_w,
            label_h,
            lines,
            font_name=FONT_NAME,
            font_size=7,
            line_height=8,
            max_lines=24,
        )

    c.showPage()
    c.save()
    return buf.getvalue()


def today_iso() -> str:
    return datetime.date.today().isoformat()


def format_date_cz(iso_yyyy_mm_dd: str) -> str:
    """YYYY-MM-DD -> DD.MM.YYYY (fallback: original string)."""
    try:
        d = datetime.date.fromisoformat((iso_yyyy_mm_dd or "").strip())
        return d.strftime("%d.%m.%Y")
    except Exception:
        return (iso_yyyy_mm_dd or "").strip()


def year_from_sign_date(sign_date_iso: str) -> str:
    s = (sign_date_iso or "").strip()
    if len(s) >= 4 and s[:4].isdigit():
        return s[:4]
    return str(datetime.date.today().year)


def group_id_number(s: str) -> str:
    raw = (s or "").strip()
    digits = "".join(ch for ch in raw if ch.isdigit())
    if digits and digits == raw:
        return " ".join(digits[i : i + 3] for i in range(0, len(digits), 3)).strip()
    return raw


def split_address_lines(addr: str) -> List[str]:
    """Split a comma-separated address into multiple short lines."""
    a = (addr or "").strip()
    if not a:
        return []
    parts = [p.strip() for p in a.split(",") if p.strip()]
    if len(parts) <= 1:
        return [a]
    return parts


def build_labels(form: Dict[str, Any]) -> List[List[Any]]:
    book_id = form.get("book_id", "24319")
    book_cfg = BOOKS.get(book_id, BOOKS["24319"])

    book_row = (form.get("book_row") or "").strip()
    sign_date_iso = (form.get("sign_date") or "").strip() or today_iso()
    sign_date_cz = format_date_cz(sign_date_iso)

    copies = int(form.get("copies") or 1)
    copies = max(1, copies)

    place_city = (form.get("place_city") or "").strip() or DEFAULT_CITY
    sign_place = (form.get("sign_place") or "").strip() or DEFAULT_SIGN_PLACE

    first_name = (form.get("first_name") or "").strip()
    last_name = (form.get("last_name") or "").strip()
    full_name = f"{first_name} {last_name}".strip()
    birth_date_cz = format_date_cz((form.get("birth_date") or "").strip())
    birth_place = (form.get("birth_place") or "").strip()
    address = (form.get("address") or "").strip()

    id_doc_kind_text = (
        form.get("id_doc_kind_text") or ""
    ).strip() or DEFAULT_ID_DOC_KIND_TEXT
    id_doc_short = (form.get("id_doc_short") or "").strip() or DEFAULT_ID_DOC_SHORT
    id_doc_number = group_id_number((form.get("id_doc_number") or "").strip())

    deed_description = (form.get("deed_description") or "").strip()

    year = year_from_sign_date(sign_date_iso)

    header_no = f"{book_cfg['book_no']}/{book_row}/{year}"

    label_a_lines = [
        {"text": "PROHLÁŠENÍ O PRAVOSTI PODPISU", "bold": True, "size": 8},
        f"Běžné číslo knihy o prohlášeních pravosti podpisu {header_no}",
        book_cfg["verifier_full"],
        {
            "runs": [
                {"text": "prohlašuji, že "},
                {"text": f"{full_name}", "bold": True},
                {
                    "text": f", nar. {birth_date_cz}, místo nar. {birth_place}, bytem {address},"
                },
            ],
            "size": 7,
        },
        f"jehož/jejíž totožnost byla prokázána z {id_doc_kind_text} č. {id_doc_number},",
        f"tuto listinu v(e) {copies} vyhotovení(ch) přede mnou vlastnoručně podepsal/a.",
        f"V {place_city} dne {sign_date_cz}",
        {"pos": "bottom_right", "text": "vlastnoruční podpis advokáta", "size": 7},
    ]

    # --- A) Štítek na listinu (A) × počet vyhotovení ---
    labels: List[List[Any]] = []

    for _ in range(copies):
        labels.append(label_a_lines)

        # --- B) Levá část knihy (B) 1× ---
    # 3 sloupce jako v knize:
    #  - sloupec 2: Datum a místo prohlášení
    #  - sloupec 3: Identifikace podepisujícího
    #  - sloupec 4: Doklad

    col_2: List[str] = [
        sign_date_cz,
        *split_address_lines(sign_place),
    ]

    addr_lines = split_address_lines(address)

    col_3: List[str] = [
        full_name,
        f"{birth_date_cz},",
        birth_place,
        *addr_lines,
    ]

    col_4: List[str] = [
        f"{id_doc_short}:",
        id_doc_number,
    ]

    labels.append(
        [
            {
                "layout": "three_col",
                "cols": [col_2, col_3, col_4],
                "ratios": [1, 1, 1],  # třetiny
                "gap_mm": 2.0,
                "separators": True,
            }
        ]
    )

    # --- C) Pravá část knihy (C) 1× ---
    labels.append(
        [
            deed_description,
            f"{copies}x",
        ]
    )

    return labels


# ---------------------------
# Routes
# ---------------------------


@app.get("/healthz")
def healthz():
    return "ok", 200


@app.get("/")
@app.get("/index.html")
def home():
    return render_template("index.html")


@app.get("/favicon.ico")
def favicon():
    # Avoid noisy 404s in logs; optional.
    return "", 204


@app.post("/api/generate")
def generate():
    try:
        start_index = int(request.form.get("start_index") or "1")
    except ValueError:
        return make_response("Bad start_index", 400)

    if start_index < 1:
        return make_response("start_index must be >= 1", 400)

    # Collect form fields
    form: Dict[str, Any] = {}
    keys = [
        "book_id",
        "book_row",
        "first_name",
        "last_name",
        "birth_date",
        "birth_place",
        "address",
        "id_doc_kind_text",
        "id_doc_short",
        "id_doc_number",
        "place_city",
        "sign_date",
        "copies",
        "deed_description",
        "sign_place",
    ]
    for k in keys:
        form[k] = (request.form.get(k) or "").strip()

    # Basic validation for required fields
    required = [
        "book_id",
        "book_row",
        "first_name",
        "last_name",
        "birth_date",
        "birth_place",
        "address",
        "id_doc_number",
        "copies",
        "deed_description",
    ]
    missing = [k for k in required if not form.get(k)]
    if missing:
        return make_response(f"Missing fields: {', '.join(missing)}", 400)

    try:
        # normalize int copies
        form["copies"] = int(form.get("copies") or 1)
    except ValueError:
        return make_response("Bad copies", 400)

    if int(form["copies"]) < 1:
        return make_response("copies must be >= 1", 400)

    labels = build_labels(form)
    pdf_bytes = build_pdf(labels=labels, start_index=start_index, spec=L7163)

    resp = make_response(pdf_bytes)
    resp.headers["Content-Type"] = "application/pdf"
    resp.headers["Content-Disposition"] = 'attachment; filename="labels.pdf"'
    return resp


if __name__ == "__main__":
    # lokální běh
    app.run(host="127.0.0.1", port=5000, debug=True)
