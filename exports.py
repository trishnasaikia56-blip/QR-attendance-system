"""File exporters: CSV, Excel (.xlsx), Word (.docx) and PDF.

No extra libraries are needed. Every function takes plain Python data
(a title, column headers and rows) and returns the file as bytes, so the Flask
app can send it straight to the browser.
"""
import csv
import io
import re
import zipfile
from datetime import datetime
from xml.sax.saxutils import escape

FORMATS = {
    "csv": "text/csv; charset=utf-8",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pdf": "application/pdf",
}

_BAD_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def clean(value):
    """Text that is safe to put in XML/PDF (None becomes an empty string)."""
    return _BAD_XML.sub("", "" if value is None else str(value))


def guard(value):
    """Stop spreadsheet formula injection when a CSV is opened in Excel."""
    if isinstance(value, str) and value.lstrip("\ufeff \t\r\n")[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def generated_stamp():
    return "Generated " + datetime.now().strftime("%d %b %Y, %H:%M")


# ------------------------------------------------------------------- CSV
def to_csv(headers, rows):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(headers)
    for row in rows:
        writer.writerow([guard(c) for c in row])
    # The BOM makes Excel read names correctly.
    return ("﻿" + out.getvalue()).encode("utf-8")


# ------------------------------------------------------------------ XLSX
def _col_letter(i):
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def _sheet_name(title):
    name = re.sub(r"[\[\]:*?/\\]", " ", clean(title)).strip() or "Sheet1"
    return name[:31]


def to_xlsx(title, headers, rows):
    ncols = len(headers)
    widths = []
    for i in range(ncols):
        longest = max([len(clean(headers[i]))] + [len(clean(r[i])) for r in rows])
        widths.append(min(max(longest + 3, 8), 60))

    def cell(ref, value, style=0):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            text = escape(clean(value))
            return (f'<c r="{ref}" s="{style}" t="inlineStr"><is>'
                    f'<t xml:space="preserve">{text}</t></is></c>')
        return f'<c r="{ref}" s="{style}"><v>{value}</v></c>'

    sheet_rows = ['<row r="1">' + "".join(
        cell(f"{_col_letter(i)}1", h, 1) for i, h in enumerate(headers)) + "</row>"]
    for n, row in enumerate(rows, start=2):
        sheet_rows.append(f'<row r="{n}">' + "".join(
            cell(f"{_col_letter(i)}{n}", v) for i, v in enumerate(row)) + "</row>")
    cols = "".join(f'<col min="{i + 1}" max="{i + 1}" width="{w}" customWidth="1"/>'
                   for i, w in enumerate(widths))
    sheet = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
             '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
             '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" '
             'activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>'
             f"<cols>{cols}</cols><sheetData>{''.join(sheet_rows)}</sheetData></worksheet>")
    parts = {
        "[Content_Types].xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            "</Types>",
        "_rels/.rels":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>",
        "xl/workbook.xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets><sheet name="{escape(_sheet_name(title), {chr(34): "&quot;"})}" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            "</Relationships>",
        "xl/styles.xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
            '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
            '<fills count="3"><fill><patternFill patternType="none"/></fill>'
            '<fill><patternFill patternType="gray125"/></fill>'
            '<fill><patternFill patternType="solid"><fgColor rgb="FFE8EEF9"/><bgColor indexed="64"/></patternFill></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/></cellXfs>'
            '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
            "</styleSheet>",
        "xl/worksheets/sheet1.xml": sheet,
    }
    return _zip(parts)


def _zip(parts):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, content in parts.items():
            z.writestr(name, content)
    return buf.getvalue()


# ------------------------------------------------------------------ DOCX
def to_docx(title, headers, rows, subtitle=None):
    landscape = len(headers) > 6
    page_w, page_h = (16838, 11906) if landscape else (11906, 16838)
    margin = 1000
    text_w = page_w - 2 * margin
    weights = [max([len(clean(headers[i]))] + [len(clean(r[i])) for r in rows] + [5])
               for i in range(len(headers))]
    total = sum(weights)
    widths = [int(text_w * w / total) for w in weights]

    def para(text, size=19, bold=False, color=None, after=40, before=40):
        rpr = ("<w:b/>" if bold else "") + (f'<w:color w:val="{color}"/>' if color else "")
        return (f'<w:p><w:pPr><w:spacing w:before="{before}" w:after="{after}"/></w:pPr>'
                f'<w:r><w:rPr>{rpr}<w:sz w:val="{size}"/></w:rPr>'
                f'<w:t xml:space="preserve">{escape(clean(text))}</w:t></w:r></w:p>')

    def tcell(text, width, header=False):
        shade = '<w:shd w:val="clear" w:color="auto" w:fill="E8EEF9"/>' if header else ""
        return (f'<w:tc><w:tcPr><w:tcW w:w="{width}" w:type="dxa"/>{shade}</w:tcPr>'
                f"{para(text, bold=header)}</w:tc>")

    def trow(values, header=False):
        props = "<w:trPr><w:tblHeader/></w:trPr>" if header else "<w:trPr><w:cantSplit/></w:trPr>"
        return "<w:tr>" + props + "".join(
            tcell(v, widths[i], header) for i, v in enumerate(values)) + "</w:tr>"

    border = "".join(f'<w:{side} w:val="single" w:sz="4" w:space="0" w:color="999999"/>'
                     for side in ("top", "left", "bottom", "right", "insideH", "insideV"))
    table = ("<w:tbl><w:tblPr>"
             f'<w:tblW w:w="{text_w}" w:type="dxa"/><w:tblBorders>{border}</w:tblBorders>'
             '<w:tblLayout w:type="fixed"/><w:tblCellMar><w:left w:w="80" w:type="dxa"/>'
             '<w:right w:w="80" w:type="dxa"/></w:tblCellMar></w:tblPr><w:tblGrid>'
             + "".join(f'<w:gridCol w:w="{w}"/>' for w in widths) + "</w:tblGrid>"
             + trow(headers, header=True) + "".join(trow(r) for r in rows) + "</w:tbl>")
    orient = ' w:orient="landscape"' if landscape else ""
    body = (para(title, size=32, bold=True, after=60)
            + (para(subtitle, size=20, color="555555", after=160) if subtitle else "")
            + table + para(generated_stamp(), size=16, color="777777", before=160)
            + f'<w:sectPr><w:pgSz w:w="{page_w}" w:h="{page_h}"{orient}/>'
              f'<w:pgMar w:top="{margin}" w:right="{margin}" w:bottom="{margin}" w:left="{margin}" '
              'w:header="500" w:footer="500" w:gutter="0"/></w:sectPr>')
    document = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                f"<w:body>{body}</w:body></w:document>")
    parts = {
        "[Content_Types].xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
            "</Types>",
        "_rels/.rels":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>",
        "word/_rels/document.xml.rels":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            "</Relationships>",
        "word/styles.xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:cs="Calibri"/>'
            '<w:sz w:val="22"/></w:rPr></w:rPrDefault></w:docDefaults></w:styles>',
        "word/document.xml": document,
    }
    return _zip(parts)


# ------------------------------------------------------------------- PDF
# Advance widths of the built-in Helvetica font for ASCII 32..126 (1/1000 em).
_HELV = [278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278,
         556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556,
         1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778,
         667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556,
         333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
         556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584]


def text_width(s, size, bold=False, mono=False):
    if mono:
        return len(s) * 0.6 * size
    total = sum(_HELV[ord(c) - 32] if 32 <= ord(c) <= 126 else 556 for c in s)
    return total * size / 1000.0 * (1.06 if bold else 1.0)


def _pdf_text(s):
    data = clean(s).encode("cp1252", "replace")
    return data.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


class _Pdf:
    """A very small PDF writer: pages with text, lines and rectangles."""

    def __init__(self):
        self.pages = []
        self._ops = None

    def page(self, width, height):
        self._ops = []
        self.pages.append((width, height, self._ops))

    def text(self, x, y, s, size=10, font="F1", color=(0, 0, 0)):
        self._ops.append(b"BT /%s %.2f Tf %.3f %.3f %.3f rg %.2f %.2f Td (%s) Tj ET"
                         % (font.encode(), size, color[0], color[1], color[2], x, y,
                            _pdf_text(s)))

    def line(self, x1, y1, x2, y2, width=0.5, gray=0.75):
        self._ops.append(b"%.2f w %.3f G %.2f %.2f m %.2f %.2f l S"
                         % (width, gray, x1, y1, x2, y2))

    def rect(self, x, y, w, h, fill=None, stroke=None, dash=False):
        ops = b""
        if fill:
            ops += b"%.3f %.3f %.3f rg %.2f %.2f %.2f %.2f re f " % (*fill, x, y, w, h)
        if stroke is not None:
            ops += (b"[3 3] 0 d " if dash else b"") + b"0.7 w %.3f G %.2f %.2f %.2f %.2f re S" % (
                stroke, x, y, w, h) + (b" [] 0 d" if dash else b"")
        self._ops.append(ops)

    def build(self, title="Document"):
        n = len(self.pages)
        objs = {
            1: b"<< /Type /Catalog /Pages 2 0 R >>",
            2: ("<< /Type /Pages /Kids [%s] /Count %d >>" % (
                " ".join("%d 0 R" % (7 + 2 * i) for i in range(n)), n)).encode(),
            3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
            4: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
            5: b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier-Bold /Encoding /WinAnsiEncoding >>",
        }
        for i, (w, h, ops) in enumerate(self.pages):
            stream = b"\n".join(ops)
            objs[6 + 2 * i] = (b"<< /Length %d >>\nstream\n" % len(stream)) + stream + b"\nendstream"
            objs[7 + 2 * i] = (
                "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %.0f %.0f] /Resources << /Font "
                "<< /F1 3 0 R /F2 4 0 R /F3 5 0 R >> >> /Contents %d 0 R >>"
                % (w, h, 6 + 2 * i)).encode()
        info_id = 6 + 2 * n
        objs[info_id] = b"<< /Title (%s) /Producer (College Attendance) >>" % _pdf_text(title)
        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = {}
        for num in sorted(objs):
            offsets[num] = len(out)
            out += b"%d 0 obj\n" % num + objs[num] + b"\nendobj\n"
        xref = len(out)
        out += b"xref\n0 %d\n0000000000 65535 f \n" % (info_id + 1)
        for num in range(1, info_id + 1):
            out += b"%010d 00000 n \n" % offsets[num]
        out += (b"trailer\n<< /Size %d /Root 1 0 R /Info %d 0 R >>\nstartxref\n%d\n%%%%EOF\n"
                % (info_id + 1, info_id, xref))
        return bytes(out)


def _wrap(s, max_width, size, bold=False):
    """Split text into lines that fit max_width (breaks long words if needed)."""
    s = clean(s)
    if not s:
        return [""]
    lines, current = [], ""
    for word in s.split(" "):
        trial = word if not current else current + " " + word
        if text_width(trial, size, bold) <= max_width:
            current = trial
            continue
        if current:
            lines.append(current)
            current = ""
        while text_width(word, size, bold) > max_width and len(word) > 1:
            cut = len(word) - 1
            while cut > 1 and text_width(word[:cut], size, bold) > max_width:
                cut -= 1
            lines.append(word[:cut])
            word = word[cut:]
        current = word
    lines.append(current)
    return lines


def to_pdf(title, headers, rows, subtitle=None):
    headers = [clean(h) for h in headers]
    rows = [[clean(c) for c in r] for r in rows]
    size, pad, lead, margin = 9.5, 4.0, 12.0, 40.0
    natural = [max([text_width(h, size, True)] + [text_width(r[i], size) for r in rows]) + 2 * pad
               for i, h in enumerate(headers)]
    width, height = (595, 842) if sum(natural) <= 595 - 2 * margin else (842, 595)
    avail = width - 2 * margin
    scale = avail / sum(natural)
    widths = [max(w * scale, 36.0) for w in natural]
    widths = [w * avail / sum(widths) for w in widths]
    xs = [margin + sum(widths[:i]) for i in range(len(widths))]
    bottom = 50.0

    pdf = _Pdf()
    state = {"y": 0.0}

    def new_page(first):
        pdf.page(width, height)
        y = height - margin
        if first:
            pdf.text(margin, y - 14, title, size=16, font="F2")
            y -= 30
            if subtitle:
                pdf.text(margin, y - 8, subtitle, size=9.5, color=(0.35, 0.35, 0.35))
                y -= 20
            y -= 6
        head_lines = [_wrap(h, widths[i] - 2 * pad, size, True) for i, h in enumerate(headers)]
        h_height = max(len(c) for c in head_lines) * lead + 2 * pad - 2
        pdf.rect(margin, y - h_height, avail, h_height, fill=(0.91, 0.93, 0.98))
        for i, lines in enumerate(head_lines):
            for k, line in enumerate(lines):
                pdf.text(xs[i] + pad, y - pad - size - k * lead + 2, line, size, "F2")
        state["y"] = y - h_height

    new_page(True)
    if not rows:
        pdf.text(margin + pad, state["y"] - 16, "No records.", size, color=(0.4, 0.4, 0.4))
    for row in rows:
        cells = [_wrap(row[i], widths[i] - 2 * pad, size) for i in range(len(headers))]
        r_height = max(len(c) for c in cells) * lead + 2 * pad - 2
        if state["y"] - r_height < bottom:
            new_page(False)
        top = state["y"]
        for i, lines in enumerate(cells):
            for k, line in enumerate(lines):
                pdf.text(xs[i] + pad, top - pad - size - k * lead + 2, line, size)
        pdf.line(margin, top - r_height, margin + avail, top - r_height)
        state["y"] = top - r_height

    stamp, total = generated_stamp(), len(pdf.pages)
    for number, (w, h, ops) in enumerate(pdf.pages, start=1):
        pdf._ops = ops
        pdf.text(margin, 26, stamp, 8, color=(0.45, 0.45, 0.45))
        label = "Page %d of %d" % (number, total)
        pdf.text(w - margin - text_width(label, 8), 26, label, 8, color=(0.45, 0.45, 0.45))
    return pdf.build(title)


# --------------------------------------------------------------- ID slips
def _draw_slip(pdf, x, y, w, h, slip, heading, login_url):
    """One cut-out card with its corner at (x, y) and size w x h."""
    pdf.rect(x, y, w, h, stroke=0.55, dash=True)
    left, top = x + 12, y + h - 18
    pdf.text(left, top, heading, 7.5, color=(0.4, 0.4, 0.4))
    name = _wrap(slip["name"], w - 24, 12.5, True)[0]
    pdf.text(left, top - 20, name, 12.5, "F2")
    pdf.text(left, top - 34, clean(slip.get("label", "")), 9, color=(0.3, 0.3, 0.3))
    pdf.text(left, top - 54, "YOUR LOGIN ID", 7, color=(0.45, 0.45, 0.45))
    pdf.text(left, top - 74, slip["access_id"], 17, "F3", color=(0.1, 0.2, 0.6))
    if login_url:
        pdf.text(left, top - 92, "Open: " + _wrap(login_url, w - 60, 7.5)[0], 7.5)
    else:
        pdf.text(left, top - 92, "Open the attendance website your teacher shares and enter this ID.",
                 7.5)
    pdf.text(left, y + 12, "Keep this ID private. It is your login. Do not share it.", 7,
             color=(0.7, 0.1, 0.1))


def slips_pdf(slips, heading, login_url=""):
    """ID cards. Several slips are laid out 2 x 5 per A4 page to print and cut;
    a single slip becomes a small one-card PDF."""
    pdf = _Pdf()
    if len(slips) == 1:
        pdf.page(330, 170)
        _draw_slip(pdf, 8, 8, 314, 154, slips[0], heading, login_url)
        return pdf.build(heading)
    card_w, card_h, gap = 250.0, 140.0, 12.0
    left0 = (595 - 2 * card_w - gap) / 2
    per_page = 10
    for start in range(0, len(slips), per_page):
        pdf.page(595, 842)
        for k, slip in enumerate(slips[start:start + per_page]):
            col, row = k % 2, k // 2
            x = left0 + col * (card_w + gap)
            y = 842 - 40 - (row + 1) * card_h - row * gap
            _draw_slip(pdf, x, y, card_w, card_h, slip, heading, login_url)
    return pdf.build(heading)


# ------------------------------------------------------------- dispatcher
def make_file(fmt, title, headers, rows, subtitle=None):
    """Return (bytes, mimetype) for csv, xlsx, docx or pdf."""
    if fmt == "csv":
        return to_csv(headers, rows), FORMATS["csv"]
    if fmt == "xlsx":
        return to_xlsx(title, headers, rows), FORMATS["xlsx"]
    if fmt == "docx":
        return to_docx(title, headers, rows, subtitle), FORMATS["docx"]
    if fmt == "pdf":
        return to_pdf(title, headers, rows, subtitle), FORMATS["pdf"]
    raise ValueError("unknown format")
