"""The one archive from outside that is opened: an `.xlsx` workbook, from the two sources `config/atlas.yaml` marks
`archive: xlsx` (docs/SECURITY.md, threat 11).

The bytes are checked by nobody before this module, so it is a security boundary first: it reads in memory, writes
nothing, reaches no network, computes no formula, counts what really comes out of the compression, and its messages
never repeat anything the file holds."""

from __future__ import annotations

import io
import math
import re
import zipfile
from decimal import Decimal
from functools import lru_cache

import yaml
from defusedxml.ElementTree import DefusedXMLParser

from goulot.settings import CONFIG_DIR

MAX_MEMBERS = 500
MAX_COLUMNS = 1_000
MAX_ROWS = 300_000
MAX_CELLS = 5_000_000  # in the whole workbook, gaps included: what is returned has a bounded size
MAX_DEPTH = 50  # of the XML; a workbook stays under ten
CHUNK = 64 * 1024
MAX_NAMES = 1_000  # distinct element and attribute names of a part: the parser keeps each one
MAX_TAG_BYTES = 1024 * 1024  # without anything handed over by the parser: one giant tag

WORKBOOK = "xl/workbook.xml"
RELATIONS = "xl/_rels/workbook.xml.rels"
SHARED = "xl/sharedStrings.xml"
SHEETS = "xl/worksheets/"

NESTED = (".zip", ".xlsx", ".xlsm", ".xlsb", ".docx", ".pptx", ".jar", ".gz", ".tgz", ".tar", ".bz2", ".xz", ".7z",
          ".rar", ".zst")
OTHER_SHEETS = ("/chartsheet", "/dialogsheet")  # no cells to read: never opened


class XlsxError(ValueError):
    pass


def _unreadable() -> XlsxError:
    return XlsxError("Classeur Excel illisible ou abîmé : il est refusé.")


def _macros() -> XlsxError:
    return XlsxError("Classeur Excel refusé : il contient des macros.")


def _bad_name() -> XlsxError:
    return XlsxError("Classeur Excel refusé : nom de fichier dangereux à l'intérieur.")


def _bad_sheet() -> XlsxError:
    return XlsxError("Classeur Excel refusé : la liste de ses feuilles est incohérente.")


@lru_cache(maxsize=1)
def xlsx_sources() -> frozenset[str]:
    """The sources allowed to send a workbook."""
    config = yaml.safe_load((CONFIG_DIR / "atlas.yaml").read_text(encoding="utf-8"))
    return frozenset(source["id"] for source in config["sources"] if source.get("archive") == "xlsx")


# --- the archive -----------------------------------------------------------------------------------------------
def _open(data: bytes) -> zipfile.ZipFile:
    """The archive, once everything its list of members shows has been checked."""
    if not data.startswith(b"PK\x03\x04"):
        raise _unreadable()
    too_many = XlsxError("Classeur Excel refusé : il contient trop de fichiers.")
    if data.count(b"PK\x01\x02") > MAX_MEMBERS:  # counted before the list is built in memory
        raise too_many
    archive = zipfile.ZipFile(io.BytesIO(data))
    members = archive.infolist()
    if len(members) > MAX_MEMBERS:
        raise too_many
    seen: set[str] = set()
    for member in members:
        _check_member(member)
        if member.filename.casefold() in seen:
            raise XlsxError("Classeur Excel refusé : un fichier y est en double.")
        seen.add(member.filename.casefold())
    for member in members:  # two bytes of each, to find an archive under another name
        with archive.open(member) as part:
            if part.read(2) == b"PK":
                raise XlsxError("Classeur Excel refusé : il contient une archive.")
    return archive


def _check_member(member: zipfile.ZipInfo) -> None:
    # The name `zipfile` opens the member by. It differs from the one in the header when an extra field carries
    # another (or after a NUL): no honest workbook has two names for one file.
    name = member.filename
    if name != member.orig_filename:
        raise _bad_name()
    if member.flag_bits & 0x41:
        raise XlsxError("Classeur Excel refusé : il est chiffré.")
    # The other methods cannot be unpacked a bounded piece at a time.
    if member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise XlsxError("Classeur Excel refusé : méthode de compression inhabituelle.")
    if name.startswith("/") or ".." in name or "\\" in name or re.match("[A-Za-z]:", name):
        raise _bad_name()
    *folders, last = name.casefold().split("/")
    if last == "vbaproject.bin":
        raise _macros()
    if {"externallinks", "embeddings"} & set(folders):
        raise XlsxError("Classeur Excel refusé : il contient un lien externe ou objet incorporé.")
    if last.endswith(NESTED):
        raise XlsxError("Classeur Excel refusé : il contient une archive.")


class _Budget:
    """What may still be taken in: the bytes that come out of the compression, counted chunk by chunk and never
    taken from the zip's headers; the cells given back."""

    def __init__(self, limit: int, refusal: str) -> None:
        self.left, self.refusal = limit, refusal

    def take(self, size: int) -> None:
        self.left -= size
        if self.left < 0:
            raise XlsxError(f"Classeur Excel refusé : {self.refusal}.")


# --- XML, element by element: no tree is built ------------------------------------------------------------------
def _local(tag: str) -> str:
    return tag.rpartition("}")[2]


class _Target:
    """What the XML parser calls. `path` holds the open elements, `text` what is being collected."""

    def __init__(self) -> None:
        self.path: list[str] = []
        self.text: io.StringIO | None = None
        self.names: set[str] = set()
        self.heard = True  # something was handed over since last asked

    def start(self, tag: str, attributes: dict[str, str]) -> None:
        self.heard = True
        self.names.add(tag)
        self.names.update(attributes)
        if len(self.path) >= MAX_DEPTH or len(self.names) > MAX_NAMES:
            raise _unreadable()
        name = _local(tag)
        self.path.append(name)
        self.opened(name, attributes)

    def start_ns(self, prefix: str, uri: str) -> None:
        """A declared prefix never shows as an attribute, but the parser keeps it like any name."""
        self.names.add(f"xmlns:{prefix}")
        if len(self.names) > MAX_NAMES:
            raise _unreadable()

    def end(self, tag: str) -> None:
        self.heard = True
        self.closed(self.path.pop())

    def data(self, text: str) -> None:
        self.heard = True
        if self.text is not None:
            self.text.write(text)

    def close(self) -> None:
        return None

    def opened(self, name: str, attributes: dict[str, str]) -> None:
        raise NotImplementedError

    def closed(self, name: str) -> None:
        raise NotImplementedError

    def parent(self) -> str:
        return self.path[-1] if self.path else ""


def _parse(archive: zipfile.ZipFile, name: str, target: _Target, budget: _Budget) -> None:
    parser = DefusedXMLParser(target=target, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    silent = 0  # bytes fed since the parser last handed something over
    with archive.open(name) as part:
        while chunk := part.read(min(CHUNK, MAX_TAG_BYTES)):
            budget.take(len(chunk))
            target.heard = False
            parser.feed(chunk)
            silent = 0 if target.heard else silent + len(chunk)
            if silent > MAX_TAG_BYTES:
                raise _unreadable()
    parser.close()


class _Relations(_Target):
    def __init__(self) -> None:
        super().__init__()
        self.found: dict[str, tuple[str, str]] = {}  # id -> (type, target)

    def opened(self, name: str, attributes: dict[str, str]) -> None:
        if name != "Relationship":
            return
        if attributes.get("TargetMode", "").casefold() == "external":
            raise XlsxError("Classeur Excel refusé : il contient un lien externe.")
        if attributes.get("Type", "").casefold().endswith("macrosheet"):  # Excel 4 macros
            raise _macros()
        self.found[attributes.get("Id", "")] = (attributes.get("Type", ""), attributes.get("Target", ""))

    def closed(self, name: str) -> None:
        pass


class _Workbook(_Target):
    def __init__(self) -> None:
        super().__init__()
        self.sheets: list[tuple[str, str]] = []  # (name, relation id), in the workbook's order

    def opened(self, name: str, attributes: dict[str, str]) -> None:
        if name != "sheet" or self.path[-2:-1] != ["sheets"]:
            return
        relation = next((value for key, value in attributes.items() if key.startswith("{") and _local(key) == "id"), "")
        if len(self.sheets) >= MAX_MEMBERS:
            raise _bad_sheet()
        self.sheets.append((attributes.get("name", ""), relation))

    def closed(self, name: str) -> None:
        pass


class _Rich(_Target):
    """The text of a string: all its `<t>`, but not those of the phonetic guide `<rPh>`."""

    def opened(self, name: str, attributes: dict[str, str]) -> None:
        if name == "t" and "rPh" not in self.path:
            self.text = self.string()

    def closed(self, name: str) -> None:
        if name == "t":
            self.text = None

    def string(self) -> io.StringIO | None:
        """Where the text of the current string goes; None outside one."""
        raise NotImplementedError


class _Shared(_Rich):
    def __init__(self) -> None:
        super().__init__()
        self.strings: list[str] = []
        self.item: io.StringIO | None = None

    def string(self) -> io.StringIO | None:
        return self.item

    def opened(self, name: str, attributes: dict[str, str]) -> None:
        if name == "si":
            self.item = io.StringIO()
        super().opened(name, attributes)

    def closed(self, name: str) -> None:
        super().closed(name)
        if name == "si" and self.item is not None:
            self.strings.append(self.item.getvalue())
            self.item = None


def _column(reference: str) -> int:
    """« C7 » is in column 3."""
    found = re.fullmatch("([A-Z]+)[0-9]+", reference)
    if not found:
        raise _unreadable()
    if len(found[1]) > 3:
        return MAX_COLUMNS + 1
    column = 0
    for letter in found[1]:
        column = column * 26 + ord(letter) - ord("A") + 1
    return column


def _number(written: str) -> str:
    """With 15 significant digits, as a spreadsheet shows it; in full unless it is huge or tiny."""
    try:
        value = float(written)
    except ValueError:
        raise _unreadable() from None
    if not math.isfinite(value):
        raise _unreadable()
    if value == 0:
        return "0"
    shown = format(value, ".15g")
    return format(Decimal(shown), "f") if 1e-20 <= abs(value) < 1e21 else shown


class _Sheet(_Rich):
    def __init__(self, shared: list[str], cells: _Budget) -> None:
        super().__init__()
        self.shared = shared
        self.budget = cells
        self.rows: list[list[str]] = []
        self.row = 0  # number of the current row
        self.column = 0  # of the current cell
        self.cells: dict[int, str] = {}  # column -> text, of the current row
        self.kind = ""
        self.value = io.StringIO()  # of the current cell, as stored
        self.inline = io.StringIO()  # or written in the cell

    def string(self) -> io.StringIO | None:
        return self.inline if "is" in self.path else None

    def opened(self, name: str, attributes: dict[str, str]) -> None:
        above = self.path[-2:-1]
        if name == "row" and above == ["sheetData"]:
            number = attributes.get("r", str(self.row + 1))
            if not re.fullmatch("[0-9]{1,18}", number):
                raise _unreadable()
            self.row, self.column, self.cells = int(number), 0, {}
        elif name == "c" and above == ["row"]:
            reference = attributes.get("r")
            self.column = self.column + 1 if reference is None else _column(reference)
            self.kind = attributes.get("t", "n")
            self.value, self.inline = io.StringIO(), io.StringIO()
        elif name == "v" and above == ["c"]:
            self.text = self.value
        else:
            super().opened(name, attributes)

    def closed(self, name: str) -> None:
        if name == "v":
            self.text = None
        elif name == "c" and self.parent() == "row":
            self._keep(self._cell())
        elif name == "row" and self.parent() == "sheetData":
            self._add_row()
        else:
            super().closed(name)

    def _cell(self) -> str:
        stored = self.value.getvalue()
        if self.kind == "inlineStr":
            return self.inline.getvalue()
        if self.kind in ("str", "d"):  # the stored result of a formula, a date written out
            return stored
        if self.kind == "e" or not stored:
            return ""
        if self.kind == "n":
            return _number(stored)
        if self.kind == "b" and stored in ("0", "1"):
            return stored
        if self.kind == "s" and re.fullmatch("[0-9]{1,9}", stored) and int(stored) < len(self.shared):
            return self.shared[int(stored)]
        raise _unreadable()

    def _keep(self, text: str) -> None:
        """A cell without text creates nothing, however far it is."""
        if not text:
            return
        if self.column > MAX_COLUMNS:
            raise XlsxError("Classeur Excel refusé : une feuille a trop de colonnes.")
        self.cells[self.column] = text

    def _add_row(self) -> None:
        if not self.cells:
            return
        if self.row > MAX_ROWS or len(self.rows) >= MAX_ROWS:
            raise XlsxError("Classeur Excel refusé : une feuille a trop de lignes.")
        width = max(self.cells)
        self.budget.take(width)
        self.rows.append([self.cells.get(column, "") for column in range(1, width + 1)])
        self.cells = {}


# --- the workbook ----------------------------------------------------------------------------------------------
def _sheet_part(target: str) -> str:
    """Where a relation of the workbook points, from the folder `xl/` or from the root of the archive."""
    part = target[1:] if target.startswith("/") else f"xl/{target}"
    if not (part.startswith(SHEETS) and part.endswith(".xml") and ".." not in part):
        raise _bad_sheet()
    return part


def _read(data: bytes, budget: _Budget) -> dict[str, list[list[str]]]:
    with _open(data) as archive:
        names = set(archive.namelist())
        relations, workbook, shared = _Relations(), _Workbook(), _Shared()
        _parse(archive, RELATIONS, relations, budget)
        _parse(archive, WORKBOOK, workbook, budget)
        if SHARED in names:
            _parse(archive, SHARED, shared, budget)
        cells = _Budget(MAX_CELLS, "il a trop de cellules")
        sheets: dict[str, list[list[str]]] = {}
        read: set[str] = set()
        for name, relation in workbook.sheets:
            if relation not in relations.found:
                raise _bad_sheet()
            kind, target = relations.found[relation]
            if kind.endswith(OTHER_SHEETS):
                continue
            part = _sheet_part(target)
            if not kind.endswith("/worksheet") or not name or name in sheets or part in read:
                raise _bad_sheet()
            read.add(part)
            sheet = _Sheet(shared.strings, cells)
            _parse(archive, part, sheet, budget)
            sheets[name] = sheet.rows
        return sheets


def read_xlsx(
    data: bytes, *, source: str, max_unzipped: int = 50_000_000, max_ratio: int = 100
) -> dict[str, list[list[str]]]:
    """Sheet name -> rows of texts, the sheets in the workbook's order. A cell keeps its column (gaps are ""), a row
    ends at its last text and a row without any is left out. `XlsxError` for anything refused."""
    if source not in xlsx_sources():
        raise XlsxError("Classeur Excel refusé : source non autorisée à en envoyer.")
    unzipped = _Budget(min(max_unzipped, max_ratio * len(data)), "une fois décompressé, il est trop volumineux")
    try:
        return _read(data, unzipped)
    except XlsxError:
        raise
    except Exception:  # zipfile, zlib and expat name members and quote the file in their messages
        raise _unreadable() from None
