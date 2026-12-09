"""Document writers: rows in, a real ``.md`` / ``.xlsx`` / ``.pdf`` out.

The user's requirement is that a WeChat bot which has *read* a database can
turn what it read into a markdown note, an Excel sheet or a PDF. This module is
that last step, and it is written with the standard library only on purpose:

* ``xlsx`` is a ZIP of small XML parts; :mod:`zipfile` plus a few literal
  templates is the whole format for a single-sheet table (this is also how
  ``kairos/tools/xlsx_read.py`` already reads one, in the other direction).
* ``pdf`` here is a minimal PDF 1.4 writer: one built-in Helvetica font, a
  page per N rows, a real cross-reference table.
* ``md`` is text.

Why not ``openpyxl`` / ``reportlab``: ``openpyxl`` is not a Kairos dependency
at all (it is present in this checkout only because ``akshare`` pulled it in),
and a PyInstaller build only bundles what the import graph reaches -- so an
import of it would work in this venv and fail in the shipped ``.exe``. The
stdlib path always works, in both.

CJK: base-14 Helvetica covers Latin-1 only, and a CJK character written through
it can only become ``?`` -- so the PDF writer no longer has a base-14-only path
for text that needs more. When the text contains a character outside Latin-1 the
writer embeds a *real* TrueType CJK font, discovered **at runtime** from the
system font directories (``%WINDIR%\\Fonts\\msyh.ttc`` and friends), and writes
the text as Identity-H CIDs with a ToUnicode CMap, so the text layer survives:
it can be selected and copied back out of the PDF.

No font file is shipped in the repository or in the frozen ``.exe``. Microsoft's
CJK faces are not redistributable, so the only licence-safe route is to borrow
the one already installed on the machine the app runs on. Nothing is copied:
the path is read, the used glyphs are subset into the PDF, and that is all.

If no usable font can be found, a PDF that needs one is **refused**
(:class:`PDFFontUnavailableError`, logged as ``PDF_FONT_UNAVAILABLE``) instead of
being silently degraded to ``?``; markdown and XLSX still carry the full text.
``KAIROS_PDF_FONT`` (with ``KAIROS_PDF_FONT_INDEX`` for a face inside a ``.ttc``)
overrides the discovery, and a path an operator set that does not exist is an
error rather than a reason to quietly use a different font.

The PDF writer is pure Python (``fpdf2``) and is a *declared* dependency: it is
in ``requirements.txt`` / ``pyproject.toml`` and collected into the PyInstaller
build by ``scripts/build_binary.py``, because a lazy import that works in this
checkout and is missing from the shipped ``.exe`` is exactly the failure mode
this module used to warn about.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import sys
import zipfile
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import (Any, Callable, Dict, FrozenSet, Iterable, List, Optional,
                    Sequence, Set, Tuple)
from xml.sax.saxutils import escape as xml_escape

logger = logging.getLogger("kairos.docgen")

#: Rows per PDF page.
PDF_ROWS_PER_PAGE = 40

#: PDF page geometry (US Letter, points).
_PAGE_W, _PAGE_H = 612.0, 792.0
_MARGIN = 54.0
_LEADING = 16.0
_FONT_SIZE = 10.0


# ---------------------------------------------------------------------------
# shared: rows -> a rectangular table
# ---------------------------------------------------------------------------


def normalize_rows(rows: Sequence[Any],
                   columns: Optional[Iterable[str]] = None
                   ) -> Tuple[List[str], List[List[Any]]]:
    """``(header, body)`` from dict rows or list rows, never raising.

    A list of dicts: the header is the union of keys (first-seen order) unless
    ``columns`` says otherwise. A list of lists: the first row is assumed to be
    a header when every cell is a non-empty string, else a synthetic
    ``col1..colN`` header is used.
    """
    cols = [str(c) for c in (columns or [])]
    body: List[List[Any]] = []
    rows = list(rows or [])

    if rows and all(isinstance(r, dict) for r in rows):
        if not cols:
            for r in rows:
                for k in r.keys():
                    if str(k) not in cols:
                        cols.append(str(k))
        for r in rows:
            body.append([r.get(c, r.get(str(c), "")) for c in cols])
        return cols, body

    if rows and all(isinstance(r, (list, tuple)) for r in rows):
        first = list(rows[0])
        looks_like_header = bool(first) and all(
            isinstance(c, str) and c.strip() for c in first)
        start = 0
        if looks_like_header and not cols:
            cols = [str(c) for c in first]
            start = 1
        elif not cols:
            cols = [f"col{i + 1}" for i in range(len(first))]
        for r in rows[start:]:
            body.append(list(r))
        return cols, body

    # Anything else: one column per row, stringified.
    if not cols:
        cols = ["value"]
    for r in rows:
        body.append([r])
    return cols, body


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _latin1(text: str) -> Tuple[str, int]:
    """``text`` as PDF-safe Latin-1, plus how many characters were replaced."""
    out: List[str] = []
    dropped = 0
    for ch in text:
        try:
            ch.encode("latin-1")
        except UnicodeEncodeError:
            out.append("?")
            dropped += 1
        else:
            out.append(ch)
    return "".join(out), dropped


def _needs_non_latin1(text: str) -> bool:
    """True when ``text`` has a character base-14 Helvetica cannot draw."""
    try:
        text.encode("latin-1")
    except UnicodeEncodeError:
        return True
    return False


# ---------------------------------------------------------------------------
# markdown
# ---------------------------------------------------------------------------


def write_markdown(rows: Sequence[Any], path: Path, *,
                   title: str = "",
                   columns: Optional[Iterable[str]] = None,
                   note: str = "") -> dict:
    """Write an aligned GitHub-flavoured markdown table. Returns metadata."""
    cols, body = normalize_rows(rows, columns)
    lines: List[str] = []
    if title:
        lines.append(f"# {title}")
        lines.append("")
    if note:
        lines.append(note)
        lines.append("")

    def esc(v: Any) -> str:
        return _cell_text(v).replace("|", "\\|").replace("\n", "<br>")

    lines.append("| " + " | ".join(esc(c) for c in cols) + " |")
    lines.append("| " + " | ".join("---" for _ in cols) + " |")
    for row in body:
        cells = [esc(row[i]) if i < len(row) else "" for i in range(len(cols))]
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")
    text = "\n".join(lines)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return {"format": "md", "path": str(path), "rows": len(body),
            "columns": len(cols), "bytes": len(text.encode("utf-8"))}


# ---------------------------------------------------------------------------
# xlsx (minimal OOXML, one sheet, inline strings)
# ---------------------------------------------------------------------------

_XLSX_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
    'Target="xl/workbook.xml"/></Relationships>'
)
_XLSX_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/xl/workbook.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
    '<Override PartName="/xl/worksheets/sheet1.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
    '<Override PartName="/xl/styles.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
    '<Override PartName="/docProps/core.xml" '
    'ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
    '</Types>'
)
_XLSX_WORKBOOK_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
    'Target="worksheets/sheet1.xml"/>'
    '<Relationship Id="rId2" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
    'Target="styles.xml"/></Relationships>'
)
_XLSX_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
    '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
    '<fills count="2"><fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill></fills>'
    '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/>'
    '</border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" '
    'borderId="0"/></cellStyleXfs>'
    '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" '
    'xfId="0"/><xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" '
    'applyFont="1"/></cellXfs>'
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/>'
    '</cellStyles>'
    '<dxfs count="0"/>'
    '</styleSheet>'
)
_XLSX_CORE = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<cp:coreProperties '
    'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
    'xmlns:dc="http://purl.org/dc/elements/1.1/">'
    '<dc:creator>Kairos</dc:creator>'
    '<cp:lastModifiedBy>Kairos</cp:lastModifiedBy>'
    '</cp:coreProperties>'
)


def _col_name(idx: int) -> str:
    """0 -> A, 25 -> Z, 26 -> AA (the OOXML column reference)."""
    name = ""
    idx += 1
    while idx:
        idx, rem = divmod(idx - 1, 26)
        name = chr(65 + rem) + name
    return name


def _is_number(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float)):
        return True
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return False
        try:
            float(s)
        except ValueError:
            return False
        return True
    return False


def _xlsx_cell(ref: str, value: Any, style: int = 0) -> str:
    s = f' s="{style}"' if style else ""
    if _is_number(value):
        return f'<c r="{ref}"{s}><v>{_cell_text(value).strip()}</v></c>'
    text = xml_escape(_cell_text(value))
    if not text:
        return f'<c r="{ref}"{s}/>'
    return (f'<c r="{ref}"{s} t="inlineStr">'
            f'<is><t xml:space="preserve">{text}</t></is></c>')


def write_xlsx(rows: Sequence[Any], path: Path, *,
               title: str = "",
               columns: Optional[Iterable[str]] = None) -> dict:
    """Write a single-sheet ``.xlsx``. Returns metadata (including bytes)."""
    cols, body = normalize_rows(rows, columns)
    sheet = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
        '<sheetData>',
    ]
    # The header row is bold (style 1); data rows are plain. Values keep their
    # numeric type so Excel sees numbers, not text.
    cells = "".join(_xlsx_cell(f"{_col_name(i)}1", c, style=1)
                    for i, c in enumerate(cols))
    sheet.append(f'<row r="1">{cells}</row>')
    for r_i, row in enumerate(body, start=2):
        cells = "".join(
            _xlsx_cell(f"{_col_name(i)}{r_i}",
                       row[i] if i < len(row) else "")
            for i in range(len(cols)))
        sheet.append(f'<row r="{r_i}">{cells}</row>')
    sheet.append('</sheetData></worksheet>')
    sheet_xml = "".join(sheet)

    sheet_name = (title or "Sheet1").strip()[:31] or "Sheet1"
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{xml_escape(sheet_name)}" sheetId="1" r:id="rId1"/></sheets>'
        '</workbook>'
    )

    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _XLSX_TYPES)
        z.writestr("_rels/.rels", _XLSX_RELS)
        z.writestr("xl/workbook.xml", workbook)
        z.writestr("xl/_rels/workbook.xml.rels", _XLSX_WORKBOOK_RELS)
        z.writestr("xl/styles.xml", _XLSX_STYLES)
        z.writestr("xl/worksheets/sheet1.xml", sheet_xml)
        z.writestr("docProps/core.xml", _XLSX_CORE)
    data = buf.getvalue()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return {"format": "xlsx", "path": str(path), "rows": len(body),
            "columns": len(cols), "bytes": len(data), "sheet": sheet_name}


# ---------------------------------------------------------------------------
# pdf: which font can actually draw the text
# ---------------------------------------------------------------------------

#: An explicit font file for non-Latin-1 PDF text. Wins over discovery, and is
#: an error (never silently ignored) when the path does not exist.
PDF_FONT_ENV = "KAIROS_PDF_FONT"
#: Which face to take out of a ``.ttc`` collection (default ``0``).
PDF_FONT_INDEX_ENV = "KAIROS_PDF_FONT_INDEX"


class PDFFontUnavailableError(RuntimeError):
    """The text needs a font this machine does not have.

    Raised instead of writing ``?``: a PDF that says nothing is worse than a
    refusal that says why, and ``md`` / ``xlsx`` still carry the full text.
    """


@dataclass(frozen=True)
class PdfFont:
    """A font *borrowed* from the machine -- never copied, never shipped."""

    path: Path
    index: int = 0
    #: PDF font resource name. ASCII letters/digits only, since it becomes part
    #: of a /Font dictionary key.
    family: str = "KairosCJK"

    def describe(self) -> Dict[str, Any]:
        return {"file": str(self.path), "collection_index": self.index,
                "source": "system-font", "embedded": True}


#: Candidate file names, best first, per platform. The Windows list is the one
#: that matters in practice (msyh.ttc = Microsoft YaHei); the others keep macOS
#: and Linux working with a real CJK face instead of Latin-1 fallback.
_CJK_FONT_FILES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("win32", ("msyh.ttc", "msyhl.ttc", "msyhbd.ttc", "simsun.ttc", "simhei.ttf",
               "Deng.ttf", "simkai.ttf", "simfang.ttf", "NotoSansSC-VF.ttf")),
    ("darwin", ("PingFang.ttc", "Hiragino Sans GB.ttc", "STHeiti Light.ttc",
                "STHeiti Medium.ttc", "Songti.ttc",
                "NotoSansCJK-Regular.ttc")),
    ("linux", ("NotoSansCJK-Regular.ttc", "NotoSansCJKsc-Regular.otf",
               "NotoSansSC-Regular.otf", "SourceHanSansSC-Regular.otf",
               "wqy-zenhei.ttc", "wqy-microhei.ttc",
               "DroidSansFallbackFull.ttf", "uming.ttc", "ukai.ttc")),
)


def cjk_font_names() -> Tuple[str, ...]:
    """File names to look for on this platform, best first."""
    for key, names in _CJK_FONT_FILES:
        if key == sys.platform or (key == "win32" and os.name == "nt"):
            return names
    return _CJK_FONT_FILES[-1][1]


def cjk_font_dirs() -> List[Path]:
    """Directories to look in, in order: system fonts first, then per-user."""
    home = Path.home()
    dirs: List[Path] = []
    if os.name == "nt":
        dirs.append(Path(os.environ.get("WINDIR") or "C:/Windows") / "Fonts")
        local = os.environ.get("LOCALAPPDATA")
        if local:  # fonts a user installed without admin rights
            dirs.append(Path(local) / "Microsoft" / "Windows" / "Fonts")
    elif sys.platform == "darwin":
        dirs += [Path("/System/Library/Fonts"), Path("/Library/Fonts"),
                 home / "Library" / "Fonts"]
    else:
        dirs += [Path("/usr/share/fonts"), Path("/usr/local/share/fonts"),
                 home / ".local" / "share" / "fonts", home / ".fonts"]
    return [d for d in dirs if d.is_dir()]


def _font_codepoint_sort(candidates: Sequence[Path]) -> List[Path]:
    """Order paths by how early their file name appears in the candidate list."""
    order = {name.lower(): i for i, name in enumerate(cjk_font_names())}
    return sorted(candidates, key=lambda p: (order.get(p.name.lower(), 999),
                                             str(p)))


def _candidate_paths() -> List[Path]:
    """Every installed font file we would accept as a CJK face, best first."""
    names = cjk_font_names()
    dirs = cjk_font_dirs()
    found: List[Path] = []
    # Fast path: the name sits directly in a font directory (the common case).
    # Names are the outer loop so preference is by name, not by directory.
    for name in names:
        for d in dirs:
            p = d / name
            if p.is_file() and p not in found:
                found.append(p)
    # Slow path: the same names nested somewhere (distro font trees are deep).
    seen = {p.name.lower() for p in found}
    for name in names:
        if name.lower() in seen:
            continue
        for d in dirs:
            for p in _font_codepoint_sort([q for q in d.rglob(name)
                                           if q.is_file()]):
                if p not in found:
                    found.append(p)
                break
    return found


@lru_cache(maxsize=16)
def _font_codepoints(path_str: str, index: int) -> Optional[FrozenSet[int]]:
    """Codepoints the font has a glyph for, or ``None`` if it cannot be read.

    ``None`` means "unknown", not "nothing": ``fpdf2`` has its own font parser,
    so an unreadable font is still a candidate rather than an automatic no. The
    result is cached because loading a 19 MB CJK face is not free.
    """
    try:
        from fontTools.ttLib import TTFont
    except ImportError as exc:
        logger.warning("PDF_FONT_NO_FONTTOOLS: %s cannot be checked for glyph "
                       "coverage (%s); trying it anyway", path_str, exc)
        return None
    face = None
    try:
        face = TTFont(path_str, fontNumber=index, lazy=True)
        return frozenset((face.getBestCmap() or {}).keys())
    except Exception as exc:  # noqa: BLE001 - any unreadable face is skipped
        logger.warning("PDF_FONT_UNREADABLE: %s (face %d): %s: %s", path_str,
                       index, type(exc).__name__, exc)
        return None
    finally:
        if face is not None:
            try:
                face.close()
            except Exception:  # noqa: BLE001 - a close failure must be visible
                logger.debug("PDF_FONT_CLOSE_FAILED: %s", path_str,
                             exc_info=True)


def _needed_codepoints(text: str) -> Set[int]:
    """Codepoints a font must cover: everything but whitespace."""
    return {ord(ch) for ch in text if not ch.isspace()}


def _sample(codepoints: Iterable[int], limit: int = 12) -> str:
    chars = "".join(chr(c) for c in sorted(codepoints)[:limit])
    more = len(set(codepoints)) - limit
    return chars + (f" ...(+{more})" if more > 0 else "")


def _pdf_font_index() -> int:
    raw = (os.environ.get(PDF_FONT_INDEX_ENV) or "").strip()
    if not raw:
        return 0
    try:
        return int(raw)
    except ValueError as exc:
        raise PDFFontUnavailableError(
            f"{PDF_FONT_INDEX_ENV}={raw!r} is not an integer; it selects a face "
            f"inside a .ttc collection (default 0)") from exc


def find_cjk_font(required_text: str = "") -> Optional[PdfFont]:
    """The best installed CJK font for ``required_text``, or ``None``.

    Preference is: ``KAIROS_PDF_FONT`` if set, else the first candidate file
    that covers every non-space character of ``required_text``, else the most
    preferred candidate that exists (with ``PDF_FONT_BEST_EFFORT`` logged). A
    font that cannot be read by ``fontTools`` is used anyway, because ``fpdf2``
    parses fonts itself.
    """
    override = (os.environ.get(PDF_FONT_ENV) or "").strip()
    if override:
        path = Path(override).expanduser()
        if not path.is_file():
            logger.error("PDF_FONT_UNAVAILABLE: %s=%s is not a file",
                         PDF_FONT_ENV, override)
            raise PDFFontUnavailableError(
                f"{PDF_FONT_ENV} points at {override!r}, which is not a readable "
                f"font file; point it at a .ttf/.ttc/.otf or unset it to use the "
                f"fonts installed on this machine")
        logger.info("PDF_FONT_SELECTED: %s (from %s)", path, PDF_FONT_ENV)
        return PdfFont(path=path, index=_pdf_font_index())

    wanted = _needed_codepoints(required_text)
    candidates = _candidate_paths()
    fallback: Optional[PdfFont] = None
    for path in candidates:
        font = PdfFont(path=path)
        have = _font_codepoints(str(path), font.index)
        if have is None:
            if fallback is None:
                fallback = font
            continue
        missing = wanted - have
        if not missing:
            logger.info("PDF_FONT_SELECTED: %s covers %d character(s)",
                        path, len(wanted))
            return font
        logger.info("PDF_FONT_INCOMPLETE: %s is missing %d character(s): %s",
                    path, len(missing), _sample(missing))
        if fallback is None:
            fallback = font
    if fallback is not None:
        logger.warning("PDF_FONT_BEST_EFFORT: nothing on this machine covers "
                       "every character; using %s", fallback.path)
        return fallback
    logger.error("PDF_FONT_UNAVAILABLE: no CJK-capable font found in %s "
                 "(looked for %s)", [str(d) for d in cjk_font_dirs()],
                 ", ".join(cjk_font_names()))
    return None


def _fit_to_width(pdf: Any, line: str, max_w: float) -> str:
    """``line`` trimmed (with ``...``) until it fits ``max_w`` points."""
    if not line or pdf.get_string_width(line) <= max_w:
        return line
    ellipsis = "..."
    lo, hi = 0, len(line)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if pdf.get_string_width(line[:mid] + ellipsis) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return line[:lo] + ellipsis


def _render_pdf_embedded(font: PdfFont, pages: Sequence[Sequence[str]], *,
                         title: str) -> Tuple[bytes, Dict[str, Any]]:
    """Draw ``pages`` with ``font`` embedded (subset) + a ToUnicode CMap."""
    from fpdf import FPDF  # declared dependency; lazy so md/xlsx need nothing

    pdf = FPDF(unit="pt", format=(_PAGE_W, _PAGE_H))
    pdf.set_margins(_MARGIN, _MARGIN, _MARGIN)
    pdf.set_auto_page_break(auto=False)
    if title:
        pdf.set_title(title)
    pdf.add_font(font.family, "", str(font.path),
                 collection_font_number=font.index)
    pdf.set_font(font.family, "", _FONT_SIZE)

    text = "\n".join(line for page in pages for line in page)
    have = _font_codepoints(str(font.path), font.index)
    missing: Set[str] = set()
    if have is None:
        logger.warning("PDF_FONT_COVERAGE_UNKNOWN: %s could not be read, so "
                       "missing glyphs cannot be reported", font.path)
    else:
        missing = {ch for ch in text if not ch.isspace() and ord(ch) not in have}
        if missing:
            logger.warning("PDF_FONT_MISSING_GLYPHS: %s cannot draw %d "
                           "character(s): %s", font.path, len(missing),
                           _sample(ord(c) for c in missing))

    max_w = _PAGE_W - 2 * _MARGIN
    for page in pages:
        pdf.add_page()
        y = _MARGIN
        for line in page:
            pdf.set_xy(_MARGIN, y)
            pdf.cell(max_w, _LEADING, _fit_to_width(pdf, line, max_w))
            y += _LEADING

    meta: Dict[str, Any] = {"pdf_font": font.describe()}
    if missing:
        meta["pdf_missing_glyphs"] = len(missing)
    return bytes(pdf.output()), meta


def _render_pdf_base14(pages: Sequence[Sequence[str]]) -> bytes:
    """The original writer: one built-in Helvetica, Latin-1 text only.

    Reached only when nothing in the document needs more than Latin-1, and it
    still refuses to substitute if that ever stops being true -- a silent ``?``
    is the one outcome this module must not produce.
    """
    contents: List[str] = []
    for lines in pages:
        safe_lines = []
        for line in lines:
            safe, dropped = _latin1(line)
            if dropped:
                raise PDFFontUnavailableError(
                    "internal: non-Latin-1 text reached the base-14 PDF writer "
                    f"({dropped} character(s)); this is a bug, not a document")
            safe_lines.append(safe)
        contents.append(_pdf_text_ops(safe_lines))

    # Object layout: 1 catalog, 2 pages, 3 font F1, 4 font F2,
    # 5..4+N page objects, then 5+N..(4+2N) content streams.
    n = len(contents)
    page_ids = [5 + i for i in range(n)]
    content_ids = [5 + n + i for i in range(n)]

    objects: Dict[int, bytes] = {}
    objects[1] = (b"<< /Type /Catalog /Pages 2 0 R >>")
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[2] = (f"<< /Type /Pages /Count {n} /Kids [{kids}] >>").encode()
    objects[3] = (b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
                  b"/Encoding /WinAnsiEncoding >>")
    objects[4] = (b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold "
                  b"/Encoding /WinAnsiEncoding >>")
    for i, pid in enumerate(page_ids):
        objects[pid] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {_PAGE_W:.0f} "
            f"{_PAGE_H:.0f}] /Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> "
            f"/Contents {content_ids[i]} 0 R >>").encode()
    for i, cid in enumerate(content_ids):
        raw = contents[i].encode("latin-1", "replace")
        objects[cid] = (f"<< /Length {len(raw)} >>\nstream\n".encode() + raw
                        + b"\nendstream")

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: Dict[int, int] = {}
    for oid in sorted(objects):
        offsets[oid] = len(out)
        out += f"{oid} 0 obj\n".encode() + objects[oid] + b"\nendobj\n"
    xref_at = len(out)
    total = max(objects) + 1
    out += f"xref\n0 {total}\n".encode()
    out += b"0000000000 65535 f \n"
    for oid in range(1, total):
        off = offsets.get(oid, 0)
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {total} /Root 1 0 R >>\nstartxref\n"
            f"{xref_at}\n%%EOF\n").encode()
    return bytes(out)


def _pdf_escape(text: str) -> str:
    return (text.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)"))


def _pdf_text_ops(lines: Sequence[str], *, size: float = _FONT_SIZE,
                  bold: bool = False) -> str:
    font = "F2" if bold else "F1"
    ops = [f"BT /{font} {size} Tf {_LEADING} TL "
           f"{_MARGIN:.1f} {_PAGE_H - _MARGIN:.1f} Td"]
    for line in lines:
        ops.append(f"({_pdf_escape(line)}) Tj T*")
    ops.append("ET")
    return "\n".join(ops)


def _truncate_cells(cols: Sequence[str], row: Sequence[Any],
                    width: int = 110) -> str:
    """One table row as a single text line (kept inside the page width)."""
    cells = [(_cell_text(row[i]) if i < len(row) else "")
             for i in range(len(cols))]
    line = " | ".join(c.replace("\n", " ").replace("\t", " ") for c in cells)
    return line[:width] + ("..." if len(line) > width else "")


def _pdf_page_lines(cols: Sequence[str], body: Sequence[Sequence[Any]],
                    head_lines: Sequence[str]) -> List[List[str]]:
    """The document's text, chunked into pages (40 data rows a page)."""

    def page_lines(chunk: Sequence[Sequence[Any]]) -> List[str]:
        out: List[str] = []
        out.append(" | ".join(cols)[:110])
        out.append("-" * min(110, max(20, len(" | ".join(cols)))))
        for row in chunk:
            out.append(_truncate_cells(cols, row))
        return out

    per_page = PDF_ROWS_PER_PAGE
    chunks = [list(body[i:i + per_page])
              for i in range(0, len(body), per_page)] or [[]]
    return [[*([*head_lines] if p_i == 0 else []), *page_lines(chunk)]
            for p_i, chunk in enumerate(chunks)]


def write_pdf(rows: Sequence[Any], path: Path, *,
              title: str = "",
              columns: Optional[Iterable[str]] = None,
              note: str = "") -> dict:
    """Write a paginated ``.pdf``, with a real font when the text needs one.

    Latin-1-only documents keep the original minimal writer (byte for byte).
    Anything else embeds a CJK font found on this machine and writes a ToUnicode
    CMap, so the text is really *in* the file. When no font can be found the
    document is refused with :class:`PDFFontUnavailableError` -- ``?`` is never a
    silent answer.
    """
    cols, body = normalize_rows(rows, columns)

    # Build the text line list, then chunk it into pages.
    head_lines: List[str] = []
    if title:
        head_lines.append(title)
    if note:
        head_lines.extend(note.splitlines())
    if head_lines:
        head_lines.append("")

    pages = _pdf_page_lines(cols, body, head_lines)
    text = "\n".join(line for page in pages for line in page)

    meta: Dict[str, Any] = {"format": "pdf", "path": str(path),
                            "rows": len(body), "columns": len(cols),
                            "pages": len(pages)}
    if _needs_non_latin1(text):
        font = find_cjk_font(text)
        if font is None:
            reason = (
                "this document contains characters outside Latin-1 and no "
                "CJK-capable font is installed, so the PDF would have to be "
                "written with '?' placeholders; refused. Install a CJK font "
                "(Microsoft YaHei / SimSun / Noto Sans CJK / WenQuanYi) or set "
                f"{PDF_FONT_ENV} to a .ttf/.ttc path -- or write format=md or "
                "format=xlsx, which carry the full text")
            # The refusal is logged by the writer, not only by the discovery, so
            # an operator reading the log sees it even when a font dir was
            # unreadable rather than empty.
            logger.error("PDF_FONT_UNAVAILABLE: %s", reason)
            raise PDFFontUnavailableError(reason)
        data, font_meta = _render_pdf_embedded(font, pages, title=title)
        meta.update(font_meta)
    else:
        data = _render_pdf_base14(pages)

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    meta["bytes"] = len(data)
    return meta


# ---------------------------------------------------------------------------
# reading the source data (the read-only half)
# ---------------------------------------------------------------------------

#: Statement prefixes a *read* may start with, for a database this module opens
#: itself. Mirrors ``kairos.data_guard.SQL_READ_VERBS`` -- imported rather than
#: copied where possible, so there is one whitelist, not two.
def read_sqlite_rows(db_path: str, query: str,
                     params: Sequence[Any] = ()) -> Tuple[List[str], List[Any]]:
    """Run ``query`` against ``db_path`` **read-only** and return its rows.

    Two independent nets, on purpose:

    * the statement is judged by the same whitelist the command-line screen
      uses (:func:`kairos.data_guard.classify_sql_statement`), so a write is
      refused *before* SQLite is asked to do anything, with the same readable
      reason;
    * the connection is opened with SQLite's own ``mode=ro`` URI, so even a
      statement that slipped past the whitelist cannot write the file.

    Raises ``ValueError`` on anything that is not a read.
    """
    from kairos import data_guard

    text = (query or "").strip()
    if not text:
        raise ValueError("query is empty")
    verdict = data_guard.classify_sql_statement(text)
    if verdict.refused:
        raise ValueError(f"refused (read-only data policy): {verdict.reason}")

    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        cur = con.execute(text, tuple(params or ()))
        columns = ([d[0] for d in cur.description] if cur.description else [])
        rows = [list(r) for r in cur.fetchall()]
    finally:
        con.close()
    return columns, rows


# ---------------------------------------------------------------------------
# one entry point
# ---------------------------------------------------------------------------

# The three writers do not share a signature: only markdown and pdf accept
# ``note`` (xlsx has no place for one). Declaring the registry as
# ``Callable[..., dict]`` keeps the table extensible — a new format only has to
# add an entry — while the dispatch below stays responsible for passing only
# the keywords the chosen format understands.
_WRITERS: Dict[str, Callable[..., dict]] = {
    "md": write_markdown, "markdown": write_markdown,
    "xlsx": write_xlsx, "excel": write_xlsx,
    "pdf": write_pdf,
}


def write_document(fmt: str, rows: Sequence[Any], path: Path, *,
                   title: str = "",
                   columns: Optional[Iterable[str]] = None,
                   note: str = "") -> dict:
    """Write ``rows`` to ``path`` in ``fmt`` (md / xlsx / pdf)."""
    key = (fmt or "").strip().lower().lstrip(".")
    writer = _WRITERS.get(key)
    if writer is None:
        raise ValueError(f"unsupported document format: {fmt!r} "
                         f"(supported: {', '.join(sorted(set(_WRITERS)))})")
    if key in ("md", "markdown"):
        return writer(rows, path, title=title, columns=columns, note=note)
    if key == "pdf":
        return writer(rows, path, title=title, columns=columns, note=note)
    return writer(rows, path, title=title, columns=columns)


__all__ = [
    "PDF_FONT_ENV",
    "PDF_FONT_INDEX_ENV",
    "PDF_ROWS_PER_PAGE",
    "PDFFontUnavailableError",
    "PdfFont",
    "cjk_font_dirs",
    "cjk_font_names",
    "find_cjk_font",
    "normalize_rows",
    "read_sqlite_rows",
    "write_document",
    "write_markdown",
    "write_pdf",
    "write_xlsx",
]
