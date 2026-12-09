"""Chinese (CJK) text must really be *in* a PDF -- and still be there when the
PDF is produced by the shipped ``.exe``.

The requirement, from the user: a bot that read a database must be able to hand
back a `.md`, an `.xlsx` **or a PDF**, and in a Chinese context a PDF full of
``?`` is not "done".

What this file pins:

1. the text layer of a generated PDF contains the CJK characters -- checked by
   decoding the PDF's own ``/ToUnicode`` CMap and the CIDs in its content
   stream, i.e. the same mechanism a viewer uses to copy text out (no third
   party PDF library is needed, and none is used);
2. the CJK font is *really embedded* (``/FontFile2`` + ``/Type0`` +
   ``/CIDFontType2`` + ``/Identity-H``, and a subset, not the whole 19 MB face);
3. when no CJK font exists, the PDF is **refused** with a reason and a log line
   -- never silently written with ``?`` -- and `md`/`xlsx` are still offered;
4. Latin-1-only documents are byte-for-byte what they were before this change
   (the English/digit regression, pinned by digest);
5. `md` / `xlsx` keep full UTF-8 and need no font at all;
6. no font file is shipped in the repository or the binary (licence), so the
   font can only ever come from the machine's own font directory;
7. the new dependency is *declared* (requirements.txt / pyproject.toml) and
   *collected* into the PyInstaller build -- a lazy import that works only in
   the source checkout is the failure this whole change exists to avoid.

RED before the fix (recorded, the code at HEAD=cb185dc)::

    $ .venv/Scripts/python.exe -c "... write_pdf([{'region':'华东'}], out,
      title='销售报表') ..."
    meta: {... 'bytes': 906, 'non_latin1_replaced': 8}
    has FontFile2: False   has ToUnicode: False
    has Type0: False       has CIDFont: False
    stream: b'BT /F1 10.0 Tf ...\\n(????) Tj T*\\n(Source: sales.db) ...\\n(?? | ?? | 12.5) Tj'
    $ pdftotext -enc UTF-8 before.pdf -
    ???? Source: sales.db
    region | city | amount ---------------------?? | ?? | 12.5 West | North | 7

Every assertion in tests 1-2 fails on that output, and test 3's refusal did not
exist at all (the old writer substituted instead).

Offline throughout: no network, no real database, no real WeChat message. Fonts
are *read* from the machine's font directory and never copied into the repo.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import zlib
from pathlib import Path

import pytest

from kairos import data_guard, docgen
from kairos.docgen import PDFFontUnavailableError, write_pdf
from kairos.skeleton.general_tools import general_tools

# These tests assert on the Windows font set by name (``msyh.ttc``) and on the
# bytes of the embedded subset; another platform's font tree cannot satisfy
# them, and pretending otherwise would be a skip disguised as a pass.
pytestmark = pytest.mark.skipif(
    os.name != "nt", reason="asserts on the Windows CJK font set (msyh.ttc)")

# ---------------------------------------------------------------------------
# a standard-library PDF text reader (the verification, not the writer)
# ---------------------------------------------------------------------------


def _objects(raw: bytes) -> dict[int, bytes]:
    """Every ``N 0 obj ... endobj`` body, keyed by object number."""
    out: dict[int, bytes] = {}
    for m in re.finditer(rb"(?m)^(\d+)\s+(\d+)\s+obj\b", raw):
        start = m.end()
        out[int(m.group(1))] = raw[start:raw.find(b"endobj", start)]
    return out


def _stream(body: bytes) -> bytes | None:
    """An object's stream payload, inflating ``/FlateDecode``."""
    m = re.search(rb"stream\r?\n", body)
    if not m:
        return None
    data = body[m.end():body.rfind(b"endstream")]
    if data.endswith(b"\r\n"):
        data = data[:-2]
    elif data.endswith(b"\n"):
        data = data[:-1]
    if b"/FlateDecode" in body[:m.start()]:
        data = zlib.decompress(data)
    return data


def _utf16be(hexstr: str) -> str:
    b = bytes.fromhex(hexstr)
    if len(b) % 2:
        b += b"\x00"
    return b.decode("utf-16-be", "replace")


def _tounicode_map(objs: dict[int, bytes]) -> dict[int, str]:
    """CID -> character, from every ``/ToUnicode`` CMap in the document."""
    cmap: dict[int, str] = {}
    for body in objs.values():
        for ref in re.findall(rb"/ToUnicode\s+(\d+)\s+0\s+R", body):
            data = _stream(objs.get(int(ref), b""))
            if not data:
                continue
            text = data.decode("latin-1")
            for block in re.findall(r"beginbfchar(.*?)endbfchar", text, re.S):
                for src, dst in re.findall(
                        r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block):
                    cmap[int(src, 16)] = _utf16be(dst)
            for block in re.findall(r"beginbfrange(.*?)endbfrange", text, re.S):
                for lo, hi, dst in re.findall(
                        r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*"
                        r"<([0-9A-Fa-f]+)>", block):
                    for i in range(int(lo, 16), int(hi, 16) + 1):
                        cmap[i] = _utf16be("%08X" % (int(dst, 16)
                                                     + i - int(lo, 16)))
    return cmap


def _unescape(raw: bytes) -> bytes:
    """A PDF literal string's escapes, resolved."""
    out = bytearray()
    i = 0
    simple = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b",
              b"f": b"\f", b"(": b"(", b")": b")", b"\\": b"\\"}
    while i < len(raw):
        if raw[i:i + 1] != b"\\":
            out += raw[i:i + 1]
            i += 1
            continue
        nxt = raw[i + 1:i + 2]
        if nxt in simple:
            out += simple[nxt]
            i += 2
        elif nxt.isdigit():
            val, taken = 0, 0
            for d in raw[i + 1:i + 4]:
                if not (48 <= d <= 55):
                    break
                val = val * 8 + (d - 48)
                taken += 1
            out.append(val & 0xFF)
            i += 1 + taken
        else:
            i += 2
    return bytes(out)


def _text_operands(data: bytes):
    """Every ``Tj`` string operand of a content stream: ``(kind, bytes)``."""
    for m in re.finditer(rb"<([0-9A-Fa-f\s]+)>\s*Tj", data):
        yield "hex", bytes.fromhex(re.sub(rb"\s", b"", m.group(1)).decode())
    for m in re.finditer(rb"\((?:[^()\\]|\\.)*\)\s*Tj", data):
        blob = m.group(0)
        yield "lit", _unescape(blob[1:blob.rfind(b")")])


def pdf_text_layer(raw: bytes) -> str:
    """The text a viewer would copy out, via ``/ToUnicode``.

    A literal string is decoded as 2-byte CIDs when the document has a ToUnicode
    CMap (that is what ``/Identity-H`` means) and as Latin-1 otherwise.
    """
    objs = _objects(raw)
    cmap = _tounicode_map(objs)
    chunks: list[str] = []
    for body in objs.values():
        data = _stream(body)
        if not data or (b"Tj" not in data and b"TJ" not in data):
            continue
        for kind, payload in _text_operands(data):
            if cmap and kind == "lit":
                cids = [int.from_bytes(payload[i:i + 2], "big")
                        for i in range(0, len(payload) - 1, 2)]
                chunks.append("".join(cmap.get(c, "\ufffd") for c in cids))
            else:
                chunks.append(payload.decode("latin-1"))
    return "\n".join(chunks)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

WINDOWS_FONTS = Path(r"C:\Windows\Fonts")
MSYH = WINDOWS_FONTS / "msyh.ttc"

#: The Latin-1-only document the pre-change writer produced, by digest. This is
#: the "English/digit behaviour is unchanged" pin: the base-14 path must still
#: emit exactly these bytes (it has no timestamp, so it is deterministic).
LEGACY_EN_PDF_SHA256 = (
    "f4a06ea4d129611123414189cdf6d42626969d0e66fea0571efe39aa4e1f68ba")
EN_ROWS = [{"region": "East", "qty": 12}, {"region": "West", "qty": 7}]
CJK_ROWS = [{"region": "华东", "city": "北京", "amount": 12.5}]


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A private data dir: never the developer's real ``~/.kairos``."""
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("KAIROS_DATA_DIR", str(data))
    monkeypatch.delenv(docgen.PDF_FONT_ENV, raising=False)
    monkeypatch.delenv(docgen.PDF_FONT_INDEX_ENV, raising=False)
    data_guard.reset_store()
    yield data
    data_guard.reset_store()


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    return root


def _tool(root, name="make_document"):
    return {t.name: t for t in general_tools(root)}[name]


def _call(project_id, tool, **kwargs):
    from kairos.data_guard import use_project
    with use_project(project_id):
        return asyncio.run(tool.execute(**kwargs))


# ---------------------------------------------------------------------------
# (1) the text layer really carries the CJK characters
# ---------------------------------------------------------------------------


def test_cjk_text_survives_into_the_pdf_text_layer(tmp_path):
    """RED at HEAD: the text layer read back was ``????`` / ``?? | ??``."""
    out = tmp_path / "report.pdf"
    meta = write_pdf(CJK_ROWS, out, title="销售报表", note="Source: sales.db")
    raw = out.read_bytes()

    assert raw.startswith(b"%PDF-"), raw[:8]
    text = pdf_text_layer(raw)
    for needle in ("销售报表", "华东", "北京", "12.5", "Source: sales.db"):
        assert needle in text, (needle, text)
    # Nothing was substituted away, and nothing is unencodable.
    assert "?" not in text, text
    assert "\ufffd" not in text, text
    assert "non_latin1_replaced" not in meta, meta
    assert meta["pdf_font"]["file"], meta


def test_the_cjk_font_is_really_embedded_and_subset(tmp_path):
    """A real embedded font program + the CMap that makes the text addressable.

    ``/FontFile2``  = the TrueType program is inside the PDF;
    ``/ToUnicode``  = the CID -> character map a viewer copies text through;
    ``/Type0`` + ``/CIDFontType2`` + ``/Identity-H`` = how those bytes are drawn.
    The size bound proves it is a *subset*: the source face is ~19 MB, so a
    whole-font embed could not produce a 13 KB document.
    """
    out = tmp_path / "report.pdf"
    write_pdf(CJK_ROWS, out, title="销售报表")
    raw = out.read_bytes()
    for marker in (b"/FontFile2", b"/ToUnicode", b"/Type0", b"/CIDFontType2",
                   b"/Identity-H"):
        assert marker in raw, (marker, raw[:400])
    assert len(raw) < 2_000_000, len(raw)
    # The embedded program is a font, not a stub.
    prog = re.search(rb"/FontFile2\s+(\d+)\s+0\s+R", raw)
    assert prog, "no /FontFile2 reference"
    embedded = _stream(_objects(raw)[int(prog.group(1))]) or b""
    assert embedded[:4] in (b"\x00\x01\x00\x00", b"OTTO", b"true"), embedded[:8]
    assert len(embedded) > 2000, len(embedded)


# ---------------------------------------------------------------------------
# (2) no font => a refusal with a reason, never a silent '?'
# ---------------------------------------------------------------------------


def test_no_font_available_refuses_the_pdf_instead_of_writing_question_marks(
        tmp_path, monkeypatch, caplog):
    """The behaviour with no CJK font: raise + log + say why. ``?`` is banned."""
    monkeypatch.setattr(docgen, "find_cjk_font", lambda *a, **k: None)
    out = tmp_path / "cjk.pdf"
    with caplog.at_level("ERROR"):
        with pytest.raises(PDFFontUnavailableError) as excinfo:
            write_pdf(CJK_ROWS, out, title="销售报表")
    message = str(excinfo.value)
    assert docgen.PDF_FONT_ENV in message, message
    assert "xlsx" in message and "md" in message, message
    assert not out.exists(), "a refused PDF must not leave a file behind"
    assert any("PDF_FONT_UNAVAILABLE" in r.message for r in caplog.records), \
        [r.message for r in caplog.records]


def test_discovery_with_no_font_directories_finds_nothing(monkeypatch):
    """The real discovery path, with the machine's font dirs taken away."""
    monkeypatch.setattr(docgen, "cjk_font_dirs", lambda: [])
    assert docgen.find_cjk_font("北京") is None


def test_an_operator_override_is_honoured_and_a_bad_one_is_an_error(
        tmp_path, monkeypatch, caplog):
    """``KAIROS_PDF_FONT`` wins -- and is never silently ignored when wrong."""
    monkeypatch.setenv(docgen.PDF_FONT_ENV, str(tmp_path / "not-a-font.ttf"))
    with caplog.at_level("ERROR"):
        with pytest.raises(PDFFontUnavailableError) as excinfo:
            write_pdf(CJK_ROWS, tmp_path / "x.pdf", title="销售报表")
    assert docgen.PDF_FONT_ENV in str(excinfo.value)
    assert any("PDF_FONT_UNAVAILABLE" in r.message for r in caplog.records)


def test_a_bogus_font_index_is_reported(tmp_path, monkeypatch):
    monkeypatch.setenv(docgen.PDF_FONT_ENV, str(MSYH))
    monkeypatch.setenv(docgen.PDF_FONT_INDEX_ENV, "zero")
    with pytest.raises(PDFFontUnavailableError) as excinfo:
        docgen.find_cjk_font("北京")
    assert docgen.PDF_FONT_INDEX_ENV in str(excinfo.value)


@pytest.mark.skipif(not MSYH.is_file(), reason="no Microsoft YaHei on this box")
def test_discovery_finds_an_installed_font_and_the_override_selects_it(
        monkeypatch):
    """The real thing: a font borrowed from the system font directory."""
    font = docgen.find_cjk_font("销售报表 华东 北京")
    assert font is not None, docgen.cjk_font_dirs()
    assert font.path.is_file()
    assert font.path.parent in docgen.cjk_font_dirs(), font.path
    assert font.describe()["source"] == "system-font"

    monkeypatch.setenv(docgen.PDF_FONT_ENV, str(MSYH))
    monkeypatch.setenv(docgen.PDF_FONT_INDEX_ENV, "0")
    assert docgen.find_cjk_font("北京").path == MSYH


@pytest.mark.skipif(not MSYH.is_file(), reason="no Microsoft YaHei on this box")
def test_a_character_the_font_cannot_draw_is_reported_not_hidden(
        tmp_path, monkeypatch, caplog):
    """Honesty about a *gap* in the chosen font, instead of a silent blank."""
    cmap = docgen._font_codepoints(str(MSYH), 0)
    assert cmap, "msyh.ttc could not be read"
    probe = [chr(c) for c in range(0x0900, 0x0980)]          # Devanagari
    probe += [chr(c) for c in range(0x1200, 0x1380)]         # Ethiopic
    missing_char = next((c for c in probe if ord(c) not in cmap), None)
    assert missing_char, "this font covers everything it was probed with"

    monkeypatch.setattr(docgen, "find_cjk_font",
                        lambda *a, **k: docgen.PdfFont(path=MSYH))
    out = tmp_path / "gap.pdf"
    with caplog.at_level("WARNING"):
        meta = write_pdf([{"name": f"北京{missing_char}"}], out, title="销售报表")
    assert meta.get("pdf_missing_glyphs") == 1, meta
    assert any("PDF_FONT_MISSING_GLYPHS" in r.message for r in caplog.records), \
        [r.message for r in caplog.records]
    # The rest of the line still made it in, and the file is a real PDF.
    text = pdf_text_layer(out.read_bytes())
    assert "北京" in text, text


def test_the_base14_writer_refuses_non_latin1_rather_than_substituting():
    """Defence in depth: the old path can no longer be walked with CJK text."""
    with pytest.raises(PDFFontUnavailableError):
        docgen._render_pdf_base14([["北京"]])
    # ...and it is untouched for what it is for.
    assert docgen._render_pdf_base14([["Beijing"]]).startswith(b"%PDF-1.4")


# ---------------------------------------------------------------------------
# (3) English / digits are byte-for-byte what they were
# ---------------------------------------------------------------------------


def test_latin1_only_pdfs_are_byte_for_byte_unchanged(tmp_path):
    """The regression pin: same bytes as the writer before this change."""
    out = tmp_path / "en.pdf"
    meta = write_pdf(EN_ROWS, out, title="Sales by region",
                     note="Source: sales.db")
    raw = out.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == LEGACY_EN_PDF_SHA256, raw[:64]
    assert meta["bytes"] == len(raw) == 892
    assert "pdf_font" not in meta, meta
    # Still the original minimal writer, with no font program at all.
    assert raw.startswith(b"%PDF-1.4")
    assert b"/FontFile2" not in raw and b"/ToUnicode" not in raw
    text = pdf_text_layer(raw)
    assert "Sales by region" in text and "East" in text and "12" in text, text


def test_an_english_pdf_needs_no_font_at_all(tmp_path, monkeypatch):
    """A machine with no CJK font can still write a plain English PDF."""
    monkeypatch.setattr(docgen, "find_cjk_font", lambda *a, **k: None)
    out = tmp_path / "en.pdf"
    meta = write_pdf(EN_ROWS, out, title="Sales by region")
    assert meta["bytes"] == out.stat().st_size
    assert pdf_text_layer(out.read_bytes()).count("region") >= 1


def test_digits_and_numbers_keep_their_type_in_the_pdf_text(tmp_path):
    out = tmp_path / "n.pdf"
    write_pdf([{"n": 1234.5, "i": 7}], out, title="Numbers")
    text = pdf_text_layer(out.read_bytes())
    assert "1234.5" in text and "7" in text, text


# ---------------------------------------------------------------------------
# (4) md / xlsx carry the same CJK, as UTF-8, with no font involved
# ---------------------------------------------------------------------------


def test_md_and_xlsx_take_the_cjk_without_any_font(tmp_path, monkeypatch):
    """Neither format may depend on the font machinery: full UTF-8 instead."""
    import zipfile

    monkeypatch.setattr(docgen, "find_cjk_font", lambda *a, **k: None)
    md = docgen.write_markdown(CJK_ROWS, tmp_path / "r.md", title="销售报表",
                               note="Source: sales.db")
    xlsx = docgen.write_xlsx(CJK_ROWS, tmp_path / "r.xlsx", title="销售报表")

    raw_md = (tmp_path / "r.md").read_bytes()
    decoded = raw_md.decode("utf-8")
    assert "销售报表" in decoded and "华东" in decoded and "北京" in decoded
    assert not raw_md.startswith(b"\xef\xbb\xbf"), "no BOM: plain UTF-8"
    # ``bytes`` in the metadata counts the UTF-8 text; the file on disk is
    # newline-translated by Windows text mode (\n -> \r\n). That mismatch is
    # pre-existing md behaviour and is deliberately NOT touched here.
    assert md["bytes"] == len(decoded.replace("\r\n", "\n").encode("utf-8"))

    raw_xlsx = (tmp_path / "r.xlsx").read_bytes()
    assert raw_xlsx[:4] == b"PK\x03\x04", raw_xlsx[:8]
    with zipfile.ZipFile(tmp_path / "r.xlsx") as z:
        sheet = z.read("xl/worksheets/sheet1.xml").decode("utf-8")
    assert "华东" in sheet and "北京" in sheet, sheet
    assert xlsx["bytes"] == len(raw_xlsx)


def test_the_document_writer_needs_no_pdf_library_for_md_or_xlsx(
        tmp_path, monkeypatch):
    """Importing the module, and writing md/xlsx, must not touch fpdf2."""
    import builtins
    import sys

    real_import = builtins.__import__

    def deny(name, *args, **kwargs):
        if name.split(".")[0] in ("fpdf", "fontTools"):
            raise AssertionError(f"{name} was imported by a md/xlsx write")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", deny)
    monkeypatch.delitem(sys.modules, "fpdf", raising=False)
    docgen.write_markdown([{"a": "北京"}], tmp_path / "x.md", title="销售报表")
    docgen.write_xlsx([{"a": "北京"}], tmp_path / "x.xlsx", title="销售报表")


# ---------------------------------------------------------------------------
# (5) the font is borrowed, never shipped (licence)
# ---------------------------------------------------------------------------


def test_no_font_file_is_committed_and_none_is_referenced_as_bundled():
    """A Microsoft face cannot be redistributed, so none may be in the tree."""
    repo = Path(__file__).resolve().parents[1]
    offenders = []
    for pattern in ("*.ttf", "*.ttc", "*.otf", "*.ttf.gz"):
        for path in repo.rglob(pattern):
            rel = path.relative_to(repo).as_posix()
            if rel.startswith(("web/node_modules/", "node_modules/")) \
                    or ".venv/" in rel or rel.startswith("vendor/"):
                continue
            offenders.append(rel)
    assert offenders == [], offenders

    source = (repo / "kairos" / "docgen.py").read_text(encoding="utf-8")
    # Only ever a runtime lookup of the OS font directory -- no bundled copy.
    assert "C:/Windows" in source or "WINDIR" in source
    for banned in ("kairos/fonts", "vendor/fonts", "assets/fonts"):
        assert banned not in source, banned


@pytest.mark.skipif(not MSYH.is_file(), reason="no Microsoft YaHei on this box")
def test_the_font_is_read_from_the_system_directory_not_copied(tmp_path):
    """The chosen path is inside the OS font dir, and stays there."""
    font = docgen.find_cjk_font("北京")
    assert font is not None
    assert font.path == MSYH, font.path
    # Nothing was written next to it and no copy appeared in the working dir.
    assert font.path.parent == WINDOWS_FONTS
    assert not list(tmp_path.rglob("*.ttc")), "a font was copied out"


# ---------------------------------------------------------------------------
# (6) the dependency is declared and really collected into the binary
# ---------------------------------------------------------------------------


def test_the_pdf_dependency_is_declared_and_collected_into_the_binary():
    """Declared in both metadata files, and collected by the build script.

    The old comment in ``docgen`` was right about the trap: a dependency the
    source checkout happens to have, that PyInstaller does not collect, is
    invisible until the shipped ``.exe`` needs it. This is the pin that the
    declared dependency and the frozen build agree.
    """
    repo = Path(__file__).resolve().parents[1]
    requirements = (repo / "requirements.txt").read_text(encoding="utf-8")
    pyproject = (repo / "pyproject.toml").read_text(encoding="utf-8")
    build = (repo / "scripts" / "build_binary.py").read_text(encoding="utf-8")

    assert re.search(r"(?m)^fpdf2[><=]", requirements), requirements
    assert re.search(r'"fpdf2[><=]', pyproject), pyproject
    # Collected whole (submodules + data), not merely named.
    assert '"--collect-all", "fpdf"' in build, build
    assert '"--collect-submodules", "fontTools"' in build, build
    assert '"fpdf",' in build and '"fontTools",' in build, build

    docgen_src = (repo / "kairos" / "docgen.py").read_text(encoding="utf-8")
    for banned in ("import openpyxl", "import reportlab", "import pandas"):
        assert banned not in docgen_src, banned
    assert "import zipfile" in docgen_src


def test_the_spec_that_builds_the_exe_collects_fpdf():
    """Whatever spec is on disk must collect the PDF writer too."""
    repo = Path(__file__).resolve().parents[1]
    spec = repo / "dist" / ".spec" / "kairos-code.spec"
    if not spec.is_file():
        pytest.skip("no generated spec on this checkout")
    text = spec.read_text(encoding="utf-8")
    assert "collect_all('fpdf')" in text, text


# ---------------------------------------------------------------------------
# (7) through the real tool, the way the bot calls it
# ---------------------------------------------------------------------------


def test_make_document_writes_a_cjk_pdf_the_tool_reports_honestly(
        home, project):
    tool = _tool(project)
    result = _call("cjkproj", tool, path="销售.pdf", format="pdf",
                   rows=CJK_ROWS, title="销售报表")
    assert result.success, result.error
    out = project / "销售.pdf"
    assert out.is_file() and out.stat().st_size > 0

    text = pdf_text_layer(out.read_bytes())
    assert "销售报表" in text and "华东" in text and "北京" in text, text
    assert "?" not in text, text
    # The result tells the operator which font was borrowed.
    assert result.metadata["pdf_font"]["file"], result.metadata
    assert ".ttc" in result.output or ".ttf" in result.output, result.output
    assert "non_latin1_replaced" not in result.metadata, result.metadata


def test_make_document_refuses_the_pdf_but_still_offers_md_and_xlsx(
        home, project, monkeypatch):
    """When the font is missing: the PDF fails loudly, md/xlsx still work."""
    monkeypatch.setattr(docgen, "find_cjk_font", lambda *a, **k: None)
    tool = _tool(project)
    rows = CJK_ROWS

    pdf = _call("cjkproj", tool, path="no.pdf", format="pdf", rows=rows,
                title="销售报表")
    assert pdf.success is False, pdf
    assert docgen.PDF_FONT_ENV in (pdf.error or ""), pdf.error
    assert "xlsx" in (pdf.error or ""), pdf.error
    assert not (project / "no.pdf").exists()

    md = _call("cjkproj", tool, path="yes.md", format="md", rows=rows,
               title="销售报表")
    xlsx = _call("cjkproj", tool, path="yes.xlsx", format="xlsx", rows=rows,
                 title="销售报表")
    assert md.success and xlsx.success, (md.error, xlsx.error)
    assert "销售报表" in (project / "yes.md").read_text(encoding="utf-8")
    import zipfile
    with zipfile.ZipFile(project / "yes.xlsx") as z:
        assert "华东" in z.read("xl/worksheets/sheet1.xml").decode("utf-8")


def test_make_document_pdfs_are_cjk_safe_through_a_real_database(
        home, project):
    """The end-to-end shape the user asked for: read a DB, hand back a PDF."""
    import sqlite3

    db = project / "sales.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE sales (region TEXT, city TEXT, amount REAL)")
    con.executemany("INSERT INTO sales VALUES (?, ?, ?)",
                    [("华东", "北京", 120.5), ("West", "North", 77.25)])
    con.commit()
    con.close()

    tool = _tool(project)
    result = _call("cjkproj", tool, path="db.pdf", format="pdf",
                   db=str(db), query="SELECT region, city, amount FROM sales",
                   title="销售报表")
    assert result.success, result.error
    text = pdf_text_layer((project / "db.pdf").read_bytes())
    assert "销售报表" in text and "华东" in text and "北京" in text, text
    # The source stamp is on the page (the tail is width-trimmed, as before).
    assert "Source:" in text and "region | city | amount" in text, text
