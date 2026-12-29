"""The `.xlsx` reader, the one place where an archive from outside is opened (docs/SECURITY.md, threat 11).

Every workbook is built in memory from strings. The hostile ones stay a few kilobytes: a small limit passed by the
test stands for the real one."""

from __future__ import annotations

import io
import re
import struct
import zipfile
import zlib
from collections.abc import Mapping

import pytest

from goulot.net import xlsx
from goulot.net.xlsx import XlsxError, read_xlsx, xlsx_sources

MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
RELS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE = "http://schemas.openxmlformats.org/package/2006/relationships"
CANARY = "Fictium-Canari-91"


def sheet_xml(rows: str) -> str:
    return f'<worksheet xmlns="{MAIN}"><sheetData>{rows}</sheetData></worksheet>'


def relation(number: int, target: str, *, kind: str = "worksheet", extra: str = "") -> str:
    return f'<Relationship Id="rId{number}" Type="{RELS}/{kind}" Target="{target}"{extra}/>'


def parts(*sheets: tuple[str, str], shared: str | None = None, relations: str | None = None) -> dict[str, str]:
    """The parts of a workbook: (name, rows of XML) for each sheet."""
    listed = "".join(f'<sheet name="{name}" sheetId="{n}" r:id="rId{n}"/>' for n, (name, _) in enumerate(sheets, 1))
    rels = "".join(relation(n, f"worksheets/sheet{n}.xml") for n in range(1, len(sheets) + 1))
    built = {
        "xl/workbook.xml": f'<workbook xmlns="{MAIN}" xmlns:r="{RELS}"><sheets>{listed}</sheets></workbook>',
        "xl/_rels/workbook.xml.rels":
            f'<Relationships xmlns="{PACKAGE}">{rels if relations is None else relations}</Relationships>',
    }
    for n, (_, rows) in enumerate(sheets, 1):
        built[f"xl/worksheets/sheet{n}.xml"] = sheet_xml(rows)
    if shared is not None:
        built["xl/sharedStrings.xml"] = f'<sst xmlns="{MAIN}">{shared}</sst>'
    return built


def zipped(members: Mapping[str, str | bytes], method: int = zipfile.ZIP_DEFLATED) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", method) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return out.getvalue()


def inline(text: str, ref: str = "A1") -> str:
    return f'<c r="{ref}" t="inlineStr"><is><t>{text}</t></is></c>'


def row(cells: str, number: int = 1) -> str:
    return f'<row r="{number}">{cells}</row>'


SIMPLE = parts(("Plants", row(inline("Alpha"))))


def read(data: bytes, **limits: int) -> dict[str, list[list[str]]]:
    return read_xlsx(data, source="gem", **limits)


def one_sheet(rows: str, shared: str | None = None) -> list[list[str]]:
    return read(zipped(parts(("S", rows), shared=shared)))["S"]


def refusal(data: bytes, **limits: int) -> str:
    """The message of the refusal."""
    with pytest.raises(XlsxError) as caught:
        read(data, **limits)
    return str(caught.value)


def with_part(name: str, content: str | bytes = "x") -> bytes:
    return zipped({**SIMPLE, name: content})


def patched(data: bytes, name: str, *, local: tuple[int, str, int], central: tuple[int, str, int]) -> bytes:
    """The header fields of one member rewritten: (offset in the header, struct format, value)."""
    out = bytearray(data)
    for signature, at_name, (offset, fmt, value) in ((b"PK\x03\x04", 30, local), (b"PK\x01\x02", 46, central)):
        start = out.find(signature)
        while bytes(out[start + at_name:start + at_name + len(name)]) != name.encode():
            start = out.find(signature, start + 4)
        struct.pack_into(fmt, out, start + offset, value)
    return bytes(out)


# --- who may send one ------------------------------------------------------------------------------------------
def test_only_two_sources_may_send_xlsx() -> None:
    assert xlsx_sources() == {"gem", "world_bank_pink_sheet"}
    for source in xlsx_sources():
        assert read_xlsx(zipped(SIMPLE), source=source) == {"Plants": [["Alpha"]]}
    for source in ("eu_oil_bulletin", "epa_cdr", "npri", "", "GEM"):
        with pytest.raises(XlsxError, match="source non autorisée"):
            read_xlsx(zipped(SIMPLE), source=source)


# --- refused before anything is read ---------------------------------------------------------------------------
def test_not_a_zip_refused() -> None:
    for data in (b"", b"plain text", b"PK\x03\x04 broken", b"junk before" + zipped(SIMPLE)):
        assert "illisible" in refusal(data)


def test_too_many_members_refused() -> None:
    members = {**SIMPLE, **{f"docProps/{n}.xml": "" for n in range(501 - len(SIMPLE))}}
    assert "trop de fichiers" in refusal(zipped(members))
    del members["docProps/0.xml"]
    assert read(zipped(members))


def test_encrypted_member_refused() -> None:
    data = patched(zipped(SIMPLE), "xl/workbook.xml", local=(6, "<H", 1), central=(8, "<H", 1))
    assert "chiffré" in refusal(data)


def test_duplicate_member_refused() -> None:
    out = io.BytesIO(zipped(SIMPLE))
    with zipfile.ZipFile(out, "a") as archive, pytest.warns(UserWarning):
        archive.writestr("xl/workbook.xml", "other")
    assert "en double" in refusal(out.getvalue())
    assert "en double" in refusal(with_part("XL/Workbook.xml"))


def test_path_traversal_refused() -> None:
    for name in ("../evil.xml", "xl/../../evil.xml", "/etc/passwd", "xl\\evil.xml", "C:evil.xml", "c:/evil.xml"):
        assert "nom de fichier" in refusal(with_part(name))


def two_names(header: str, extra: str) -> bytes:
    """A workbook whose last member carries a second name, in the unicode path extra field (0x7075)."""
    info = zipfile.ZipInfo(header)
    field = struct.pack("<BL", 1, zlib.crc32(header.encode())) + extra.encode()
    info.extra = struct.pack("<HH", 0x7075, len(field)) + field
    out = io.BytesIO(zipped(SIMPLE))
    with zipfile.ZipFile(out, "a") as archive:
        archive.writestr(info, "x")
    return out.getvalue()


def test_member_with_two_names_refused() -> None:
    """`zipfile` opens a member by the second name: it must be the one that was checked."""
    for extra in ("xl/vbaProject.bin", "xl/externalLinks/e.xml", "../evil.xml", "xl/a.zip", "docProps/b.txt"):
        assert "nom de fichier" in refusal(two_names("docProps/a.txt", extra))
    assert read(two_names("docProps/a.txt", "docProps/a.txt")) == {"Plants": [["Alpha"]]}


def test_nul_in_a_name_refused() -> None:
    data = with_part("docProps/a_b.txt").replace(b"a_b.txt", b"a\0b.txt")
    assert "nom de fichier" in refusal(data)


def test_too_many_members_counted_before_the_list_is_built(monkeypatch: pytest.MonkeyPatch) -> None:
    data = zipped(SIMPLE)
    built: list[object] = []
    monkeypatch.setattr(xlsx, "MAX_MEMBERS", len(SIMPLE) - 1)
    monkeypatch.setattr(zipfile, "ZipFile", built.append)
    assert "trop de fichiers" in refusal(data)
    assert built == []


def test_compression_other_than_deflate_refused() -> None:
    """bzip2 and LZMA cannot be unpacked a bounded piece at a time."""
    assert "compression" in refusal(zipped(SIMPLE, zipfile.ZIP_BZIP2))
    assert "compression" in refusal(zipped(SIMPLE, zipfile.ZIP_LZMA))
    assert read(zipped(SIMPLE, zipfile.ZIP_STORED))


def test_macro_or_external_link_workbook_refused() -> None:
    for name in ("xl/vbaProject.bin", "xl/VBAProject.BIN"):
        assert "macros" in refusal(with_part(name))
    for name in ("xl/externalLinks/externalLink1.xml", "xl/embeddings/oleObject1.bin"):
        assert "lien externe ou objet" in refusal(with_part(name))


def test_excel_4_macro_sheet_refused() -> None:
    """A macro, like `vbaProject.bin`: refused whether or not the list of sheets names it."""
    for kind in ("xlMacrosheet", "xlIntlMacrosheet"):
        macro = relation(2, "macrosheets/sheet1.xml", kind=kind)
        unlisted = parts(("S", ""), relations=relation(1, "worksheets/sheet1.xml") + macro)
        assert "macros" in refusal(zipped(unlisted))
        listed = dict(unlisted)
        listed["xl/workbook.xml"] = listed["xl/workbook.xml"].replace(
            "</sheets>", '<sheet name="M" sheetId="2" r:id="rId2"/></sheets>')
        assert "macros" in refusal(zipped(listed))


def test_external_relation_refused() -> None:
    external = relation(2, "https://evil.example/book.xlsx", kind="externalLinkPath", extra=' TargetMode="External"')
    data = zipped(parts(("S", ""), relations=relation(1, "worksheets/sheet1.xml") + external))
    assert "lien externe" in refusal(data)


def test_nested_archive_refused() -> None:
    for name in ("xl/media/data.zip", "xl/media/BOOK.XLSX", "docProps/a.tar.gz", "xl/a.7z"):
        assert "archive" in refusal(with_part(name))
    assert "archive" in refusal(with_part("xl/media/image1.png", zipped({"a": "b"})))
    assert "archive" in refusal(with_part("xl/media/image1.png", b"PK"))


# --- sizes, measured while unpacking ---------------------------------------------------------------------------
def test_zip_bomb_refused() -> None:
    data = zipped(parts(("S", row(inline("0" * 200_000)))))
    assert len(data) < 3_000
    assert "trop volumineux" in refusal(data, max_unzipped=10_000, max_ratio=1_000)
    assert "trop volumineux" in refusal(data, max_ratio=2)
    # The header lies: it announces 100 bytes for a part that unfolds to 200 000.
    lying = patched(data, "xl/worksheets/sheet1.xml", local=(22, "<I", 100), central=(24, "<I", 100))
    assert re.search("illisible|trop volumineux", refusal(lying, max_unzipped=10_000, max_ratio=1_000))


def test_announced_size_is_never_believed() -> None:
    """A header that announces a gigabyte for a small part changes nothing: only what comes out is counted."""
    giant = 1_000_000_000
    data = patched(zipped(SIMPLE), "xl/workbook.xml", local=(22, "<I", giant), central=(24, "<I", giant))
    assert read(data, max_unzipped=10_000) == {"Plants": [["Alpha"]]}


def test_limit_counts_all_the_parts_together() -> None:
    rows = row(inline("0" * 6_000))
    assert read(zipped(parts(("A", rows))), max_unzipped=10_000, max_ratio=1_000)
    assert "trop volumineux" in refusal(zipped(parts(("A", rows), ("B", rows))), max_unzipped=10_000, max_ratio=1_000)


def test_too_many_cells_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Many rows with one cell far to the right: the gaps before it cost memory too."""
    monkeypatch.setattr(xlsx, "MAX_CELLS", 2_000)
    rows = "".join(row(inline("x", f"ALL{n}"), n) for n in (1, 2, 3))
    assert "trop de cellules" in refusal(zipped(parts(("S", rows))))


# --- XML -------------------------------------------------------------------------------------------------------
def test_xml_entity_bomb_refused() -> None:
    bomb = ('<!DOCTYPE w [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]>'
            f'<worksheet xmlns="{MAIN}"><sheetData>{row(inline("&b;"))}</sheetData></worksheet>')
    external = f'<!DOCTYPE w SYSTEM "https://evil.example/x.dtd"><worksheet xmlns="{MAIN}"/>'
    for name in ("xl/worksheets/sheet1.xml", "xl/workbook.xml", "xl/_rels/workbook.xml.rels",
                 "xl/sharedStrings.xml"):
        for doc in (bomb, external, "<unclosed>"):
            assert "illisible" in refusal(with_part(name, doc))


def test_deeply_nested_xml_refused() -> None:
    assert "illisible" in refusal(with_part("xl/worksheets/sheet1.xml", "<a>" * 200 + "</a>" * 200))


def test_xml_with_endless_new_names_refused() -> None:
    """The parser remembers every name it meets: a few megabytes of new ones would take gigabytes."""
    elements = "".join(f"<n{i}/>" for i in range(1_100))
    attributes = "".join(f'<c a{i}=""/>' for i in range(1_100))
    for rows in (elements, attributes):
        assert "illisible" in refusal(with_part("xl/worksheets/sheet1.xml", sheet_xml(rows)))


def test_namespace_prefixes_are_counted_with_the_names() -> None:
    rows = "".join(f'<c xmlns:p{i}="u"/>' for i in range(1_100))
    assert "illisible" in refusal(with_part("xl/worksheets/sheet1.xml", sheet_xml(rows)))


def test_enormous_tag_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tag is only handed over once complete, all its attributes in memory: its length is bounded. A long text,
    handed over piece by piece, is not concerned."""
    monkeypatch.setattr(xlsx, "MAX_TAG_BYTES", 100_000)
    long = "0123456789" * 30_000
    tag = sheet_xml(f'<row x="{long}"/>')
    assert "illisible" in refusal(with_part("xl/worksheets/sheet1.xml", tag), max_ratio=1_000)
    assert read(zipped(parts(("S", row(inline(long))))), max_ratio=1_000) == {"S": [[long]]}


# --- the parts that are opened ---------------------------------------------------------------------------------
def test_sheets_follow_the_workbook_and_its_relations() -> None:
    members = parts(("Zeta", row(inline("z"))), ("Alpha", row(inline("a"))),
                    relations=relation(1, "/xl/worksheets/sheet1.xml") + relation(2, "worksheets/sheet2.xml")
                    + relation(3, "chartsheets/sheet1.xml", kind="chartsheet"))
    members["xl/workbook.xml"] = members["xl/workbook.xml"].replace(
        "</sheets>", '<sheet name="Chart" sheetId="3" r:id="rId3"/></sheets>')
    found = read(zipped(members))
    assert list(found) == ["Zeta", "Alpha"] and found == {"Zeta": [["z"]], "Alpha": [["a"]]}


def test_sheet_outside_the_worksheets_folder_refused() -> None:
    for target in ("sharedStrings.xml", "../docProps/core.xml", "/docProps/core.xml", "worksheets/sheet1.bin"):
        assert "feuille" in refusal(zipped(parts(("S", ""), relations=relation(1, target))))
    assert "feuille" in refusal(zipped(parts(("S", ""), relations="")))
    assert "illisible" in refusal(zipped(parts(("S", ""), relations=relation(1, "worksheets/absent.xml"))))


def test_dialog_sheet_is_left_unread() -> None:
    members = parts(("S", ""), relations=relation(1, "dialogsheets/sheet1.xml", kind="dialogsheet"))
    assert read(zipped(members)) == {}


def test_too_many_sheets_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx, "MAX_MEMBERS", 8)
    members = parts(("S", ""), relations=relation(1, "chartsheets/sheet1.xml", kind="chartsheet"))
    one = '<sheet name="S" sheetId="1" r:id="rId1"/>'
    members["xl/workbook.xml"] = members["xl/workbook.xml"].replace(one, one * 8)
    assert read(zipped(members)) == {}
    members["xl/workbook.xml"] = members["xl/workbook.xml"].replace("</sheets>", one + "</sheets>")
    assert "feuille" in refusal(zipped(members))


def test_relation_that_is_not_a_worksheet_refused() -> None:
    members = parts(("S", ""), relations=relation(1, "worksheets/sheet1.xml", kind="styles"))
    assert "feuille" in refusal(zipped(members))


def test_sheet_without_a_name_refused() -> None:
    assert "feuille" in refusal(zipped(parts(("", ""))))


def test_same_sheet_twice_refused() -> None:
    same_part = relation(1, "worksheets/sheet1.xml") + relation(2, "worksheets/sheet1.xml")
    assert "feuille" in refusal(zipped(parts(("A", ""), ("B", ""), relations=same_part)))
    assert "feuille" in refusal(zipped(parts(("A", ""), ("A", ""))))


# --- the cells -------------------------------------------------------------------------------------------------
def test_shared_strings_with_runs_and_without_phonetics() -> None:
    shared = ('<si><t>first</t></si>'
              '<si><r><rPr><b/></rPr><t xml:space="preserve">two </t></r><r><t>runs &amp; 甲厂</t></r>'
              '<rPh sb="0" eb="1"><t>phonetic</t></rPh><phoneticPr fontId="1"/></si>')
    cells = '<c r="A1" t="s"><v>1</v></c><c r="B1" t="s"><v>0</v></c>'
    assert one_sheet(row(cells), shared) == [["two runs & 甲厂", "first"]]


def test_shared_string_that_does_not_exist_refused() -> None:
    for value in ("1", "-1", "one", "9" * 30):
        cell = f'<c t="s"><v>{value}</v></c>'
        assert "illisible" in refusal(zipped(parts(("S", row(cell)), shared="<si><t>a</t></si>")))


def test_inline_string_with_runs() -> None:
    cell = '<c r="A1" t="inlineStr"><is><r><t>in</t></r><r><t>line</t></r><rPh><t>no</t></rPh></is></c>'
    assert one_sheet(row(cell)) == [["inline"]]


def test_formula_gives_its_stored_value_only() -> None:
    cells = ('<c r="A1" t="str"><f>CONCAT("a","b")</f><v>ab</v></c>'
             '<c r="B1"><f>1+1</f><v>2</v></c><c r="C1"><f>NOW()</f></c>'
             '<c r="D1" t="str"><f>WEBSERVICE("https://evil.example")</f><v>stored</v></c>')
    assert one_sheet(row(cells)) == [["ab", "2", "", "stored"]]


def test_booleans_errors_and_dates() -> None:
    cells = ('<c t="b"><v>1</v></c><c t="b"><v>0</v></c><c t="e"><v>#DIV/0!</v></c>'
             '<c t="d"><v>2026-12-29</v></c>')
    assert one_sheet(row(cells)) == [["1", "0", "", "2026-12-29"]]


def test_numbers_as_a_spreadsheet_shows_them() -> None:
    written = ("4.4999999999999998E-2", "1200.0", "1200", "-0.0", "0.30000000000000004", "1E-5",
               "2711205217", "1.2E15", "1E300")
    shown = ["0.045", "1200", "1200", "0", "0.3", "0.00001", "2711205217", "1200000000000000", "1e+300"]
    cells = "".join(f"<c><v>{value}</v></c>" for value in written)
    assert one_sheet(row(cells)) == [shown]
    assert one_sheet(row('<c t="n"><v>7</v></c>')) == [["7"]]


def test_cell_that_is_not_what_it_says_refused() -> None:
    for cell in ("<c><v>abc</v></c>", "<c><v>nan</v></c>", "<c><v>1e999</v></c>", '<c t="b"><v>yes</v></c>',
                 '<c t="zz"><v>1</v></c>', '<c r="11"><v>1</v></c>', '<c r="A"><v>1</v></c>'):
        assert "illisible" in refusal(zipped(parts(("S", row(cell)))))
    assert "illisible" in refusal(zipped(parts(("S", '<row r="x"><c><v>1</v></c></row>'))))


def test_gaps_keep_the_column_and_empty_rows_are_left_out() -> None:
    rows = (row(inline("a", "B1") + inline("b", "E1"))
            + '<row r="2"/>' + row('<c r="A3" s="4"/>' + inline("", "B3") + '<c r="C3" t="e"><v>#N/A</v></c>', 3)
            + row(inline("c", "A4") + '<c r="D4" s="1"/>', 4)
            + "<row><c><v>5</v></c><c><v>6</v></c></row>")
    assert one_sheet(rows) == [["", "a", "", "", "b"], ["c"], ["5", "6"]]


def test_far_cell_creates_nothing() -> None:
    last = inline("edge", "ALL1")  # column 1000
    assert one_sheet(row(last)) == [[""] * 999 + ["edge"]]
    for ref in ("ALM1", "XFD1", "ZZZZZZZZZZZZ1"):
        assert "trop de colonnes" in refusal(zipped(parts(("S", row(inline("x", ref))))))
    assert one_sheet(row(inline("x", "A300000"), 300_000)) == [["x"]]
    for number in (300_001, 10**12):
        assert "trop de lignes" in refusal(zipped(parts(("S", row(inline("x"), number)))))
    # Formatting alone, far away, is an ordinary spreadsheet: nothing is created for it.
    styled = row(inline("a") + '<c r="XFD1" s="2"/>') + '<row r="1048576"><c r="A1048576" s="2"/></row>'
    assert one_sheet(styled) == [["a"]]


def test_too_many_rows_with_the_same_number_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The number a row announces is not enough: the rows themselves are counted."""
    monkeypatch.setattr(xlsx, "MAX_ROWS", 3)
    unnumbered = f"<row>{inline('b')}</row>"
    assert len(one_sheet(row(inline("a")) * 2 + unnumbered)) == 3
    for rows in (row(inline("a")) * 4, (row(inline("a")) + unnumbered) * 2):
        assert "trop de lignes" in refusal(zipped(parts(("S", rows))))


# --- messages --------------------------------------------------------------------------------------------------
def test_error_message_never_repeats_a_content_of_the_file() -> None:
    rows = row(inline(CANARY))
    hostile = [
        zipped(parts((CANARY, rows), (CANARY, rows))),
        zipped(parts((CANARY, row(f'<c t="{CANARY}"><v>{CANARY}</v></c>')))),
        zipped(parts((CANARY, row(f"<c><v>{CANARY}</v></c>")))),
        zipped(parts((CANARY, row(f'<c r="{CANARY}"><v>1</v></c>')))),
        zipped(parts((CANARY, f"<{CANARY}>"))),
        zipped(parts((CANARY, rows), relations=relation(1, f"{CANARY}.xml"))),
        with_part(f"../{CANARY}"),
        with_part(f"xl/{CANARY}.zip"),
        patched(with_part(CANARY), CANARY, local=(14, "<I", 0), central=(16, "<I", 0)),
    ]
    for data in hostile:
        with pytest.raises(XlsxError) as caught:
            read(data)
        error = caught.value
        assert CANARY not in str(error) and CANARY not in repr(error)
        assert error.__cause__ is None and (error.__context__ is None or error.__suppress_context__)
