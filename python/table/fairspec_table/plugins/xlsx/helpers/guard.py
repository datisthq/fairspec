from __future__ import annotations

import codecs
import os
import re
import zipfile
from collections.abc import Callable

MAX_SHEET_CELLS = 50_000_000


def assert_sheet_size(path: str) -> None:
    """Raise when the workbook's sheets span more cells than a load can hold.

    calamine allocates every cell between the first and the last used one before
    returning, so a tiny file naming a far cell would abort the process.
    """
    status = os.stat(path)
    key = (path, status.st_size, status.st_mtime_ns)
    if key in _CHECKED:
        return

    # Not a zip archive: calamine then reads it as xls, which caps a sheet's size
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            _assert_archive_size(archive)

    _CHECKED[key] = None
    while len(_CHECKED) > _MAX_CHECKED:
        del _CHECKED[next(iter(_CHECKED))]


_CHECKED: dict[tuple[str, int, int], None] = {}
_MAX_CHECKED = 64
_XLSX_SHEET = re.compile(r"^xl/worksheets/[^/]+\.xml$")
_RELATIONSHIPS = re.compile(r"((?:.*/)?)_rels/[^/]*\.rels", re.DOTALL)


def _assert_archive_size(archive: zipfile.ZipFile) -> None:
    by_name: dict[str, zipfile.ZipInfo] = {}
    for info in archive.infolist():
        name = _normalize_name(info.filename)
        if name in by_name:
            raise Exception("Spreadsheet archive has duplicate entries")
        by_name[name] = info

    if "xl/workbook.bin" in by_name:
        raise Exception("Spreadsheet format xlsb is not supported")

    # calamine opens the sheets the workbook's relationships name, wherever they live, and
    # finds the workbook itself through `_rels/.rels`, so any part may be the workbook
    sheets = {name: info for name, info in by_name.items() if _XLSX_SHEET.match(name)}
    for name, info in by_name.items():
        if not name.endswith(".rels"):
            continue
        # A backslash in the workbook's own name is a slash here, so its folder is unknown
        match = _RELATIONSHIPS.fullmatch(name)
        if not match or "/_rels/" in f"/{match.group(1)}":
            raise Exception("Spreadsheet archive has an ambiguous relationships name")
        for target in _read_sheet_targets(archive, info, match.group(1)):
            if target not in by_name:
                raise Exception("Spreadsheet archive misses a sheet it names")
            sheets[target] = by_name[target]

    total = 0

    def check_cells(cells: int) -> None:
        if total + cells > MAX_SHEET_CELLS:
            raise Exception(
                f"Sheet is too large to load: it spans more than {MAX_SHEET_CELLS} cells"
            )

    for info in sheets.values():
        fast = _scan_zip_entry(archive, info, _XlsxFastScanner())
        if fast is None or total + fast > MAX_SHEET_CELLS:
            fast = _scan_zip_entry(archive, info, _XlsxScanner(check_cells))
        total += fast or 0

    content = by_name.get("content.xml")
    if content:
        total += _scan_zip_entry(archive, content, _OdsScanner(check_cells)) or 0


# calamine looks a part up without regard to case or to the kind of slash
def _normalize_name(name: str) -> str:
    return name.replace("\\", "/").lower()


def _read_sheet_targets(
    archive: zipfile.ZipFile, info: zipfile.ZipInfo, folder: str
) -> list[str]:
    reader = _RelationshipReader()
    _scan_zip_entry(archive, info, reader)
    return [
        _normalize_name(target[1:] if target.startswith("/") else folder + target)
        for target in reader.targets
    ]


def _scan_zip_entry(
    archive: zipfile.ZipFile, info: zipfile.ZipInfo, scanner: _Scanner
) -> int | None:
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise Exception("Spreadsheet archive uses an unsupported compression method")

    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    with archive.open(info) as stream:
        while chunk := stream.read(1 << 20):
            # Neither is legal in XML: they mark UTF-16, which calamine cannot read, and
            # ISO-2022-JP, whose escapes could hide a tag
            if b"\x00" in chunk or b"\x1b" in chunk:
                raise _create_malformed_error()
            scanner.push(decoder.decode(chunk))
    scanner.push(decoder.decode(b"", final=True), final=True)

    return scanner.finish()


def _create_malformed_error() -> Exception:
    return Exception("Spreadsheet markup is malformed")


_MAX_REST_LENGTH = 1 << 24
_MAX_DEPTH = 10_000

# A tag here holds no "<", even quoted, so nothing can hide the tag after it. A "<" that opens
# none of these is the last group, and fails the file: it is what makes a missed tag impossible
_SPACE = r"[ \t\r\n]"
_NAME = r"""[^ \t\r\n<>"'/=]+"""
_ATTRIBUTE = rf"""{_SPACE}+({_NAME}){_SPACE}*={_SPACE}*("[^"<]*"|'[^'<]*')"""
_TOKEN = re.compile(
    r"<!--[\s\S]*?-->|<!\[CDATA\[[\s\S]*?\]\]>|<\?[^?>][\s\S]*?\?>"
    rf"""|<(/?)([^ \t\r\n<>"'/=!?]{_NAME[:-1]}*)"""
    rf"""((?:{_SPACE}+{_NAME}{_SPACE}*={_SPACE}*(?:"[^"<]*"|'[^'<]*'))*){_SPACE}*(/?)>|(<(?:(?:!--|!\[CDATA\[|\?)[\s\S]*)?)"""
)
_ATTRIBUTES = re.compile(_ATTRIBUTE)
_XLSX_FAST_TAG = re.compile(
    rf"<(?:[^ \t\r\n<>:]*:)?c(?=[ \t\r\n/>])"
    rf'(?:{_SPACE}+r="([A-Za-z]{{1,3}})([0-9]{{1,7}})"'
    rf'(?:{_SPACE}+(?:s|t|cm|vm|ph)="[^"<]*")*{_SPACE}*/?>)?'
)
_REFERENCE = re.compile(r"([A-Za-z]{1,3})([0-9]{1,7})")
_ROW_NUMBER = re.compile(r"[0-9]{1,7}")
_REPEAT = re.compile(r"[0-9]{1,10}")


class _Bounds:
    def __init__(self, check_cells: Callable[[int], None]) -> None:
        self.check_cells = check_cells
        self.min_row = self.min_col = float("inf")
        self.max_row = self.max_col = 0

    def count(self) -> int:
        if not self.max_row:
            return 0
        rows = self.max_row - int(self.min_row) + 1
        return rows * (self.max_col - int(self.min_col) + 1)

    def add(self, from_row: int, to_row: int, from_col: int, to_col: int) -> None:
        if (
            from_row >= self.min_row
            and to_row <= self.max_row
            and from_col >= self.min_col
            and to_col <= self.max_col
        ):
            return
        self.min_row = min(self.min_row, from_row)
        self.max_row = max(self.max_row, to_row)
        self.min_col = min(self.min_col, from_col)
        self.max_col = max(self.max_col, to_col)
        self.check_cells(self.count())


class _Scanner:
    def __init__(self, pattern: re.Pattern[str]) -> None:
        self.pattern = pattern
        self.rest = ""

    def push(self, text: str, *, final: bool = False) -> None:
        data = self.rest + text

        # A tag cannot hold "<", so only the text from the last one can be incomplete
        cut = len(data) if final else max(data.rfind("<"), 0)
        tags, cut = self.read_tags(data, cut, final)
        self.rest = data[cut:]
        self.on_tags(tags)
        if len(self.rest) > _MAX_REST_LENGTH:
            raise _create_malformed_error()

    def read_tags(
        self, data: str, cut: int, final: bool
    ) -> tuple[list[tuple[str, ...]], int]:
        return self.pattern.findall(data, 0, cut), cut

    def on_tags(self, tags: list[tuple[str, ...]]) -> None:
        raise NotImplementedError

    def finish(self) -> int | None:
        raise NotImplementedError


# Writers put r="A1" first on every cell, so the used range comes from a single
# regex. It counts empty cells too, an upper bound: on no answer the exact scan runs
class _XlsxFastScanner(_Scanner):
    def __init__(self) -> None:
        super().__init__(_XLSX_FAST_TAG)
        self.is_exact = True
        self.letters: set[str] = set()
        self.min_row = self.max_row = 0

    def on_tags(self, tags: list[tuple[str, ...]]) -> None:
        if not tags or not self.is_exact:
            return
        letters, digits = zip(*tags, strict=True)
        if "" in letters:
            self.is_exact = False
            return
        rows = list(map(int, digits))
        self.letters.update(letters)
        self.min_row = min(rows + ([self.min_row] if self.max_row else []))
        self.max_row = max(rows + [self.max_row])

    def finish(self) -> int | None:
        if not self.is_exact:
            return None
        if not self.letters:
            return 0
        cols = [_parse_column_letters(letters) for letters in self.letters]
        return (self.max_row - self.min_row + 1) * (max(cols) - min(cols) + 1)


class _XmlScanner(_Scanner):
    """Reads every tag of a well-nested document, and fails on any other."""

    def __init__(self) -> None:
        super().__init__(_TOKEN)
        self.stack: list[str] = []

    def push(self, text: str, *, final: bool = False) -> None:
        super().push(text, final=final)
        if final and (self.rest or self.stack):
            raise _create_malformed_error()

    # A comment, CDATA section or instruction may hold "<", so it can end in a later chunk
    def read_tags(
        self, data: str, cut: int, final: bool
    ) -> tuple[list[tuple[str, ...]], int]:
        # An opening without its end takes all the text left, so it is the last tag, and many
        # of them cannot each search to the end
        tags = self.pattern.findall(data, 0, cut)
        rest = tags[-1][4] if tags else ""
        if not final and rest.startswith(("<!--", "<![CDATA[", "<?")):
            return tags[:-1], cut - len(rest)
        return tags, cut

    def on_tags(self, tags: list[tuple[str, ...]]) -> None:
        stack = self.stack
        for closing, name, attrs, empty, broken in tags:
            if name:
                if closing:
                    if attrs or empty or not stack or stack.pop() != name:
                        raise _create_malformed_error()
                    self.on_end(name)
                    continue
                self.on_start(name, attrs, empty == "/")
                if empty:
                    self.on_end(name)
                else:
                    stack.append(name)
            elif broken:
                raise _create_malformed_error()
        if len(stack) > _MAX_DEPTH:
            raise _create_malformed_error()

    def on_start(self, name: str, attrs: str, is_empty: bool) -> None:
        raise NotImplementedError

    def on_end(self, name: str) -> None:
        pass

    def finish(self) -> int | None:
        return None


class _RelationshipReader(_XmlScanner):
    def __init__(self) -> None:
        super().__init__()
        self.targets: list[str] = []

    def on_start(self, name: str, attrs: str, is_empty: bool) -> None:
        if _get_local_name(name) == "Relationship":
            attributes = _read_attributes(attrs)
            if attributes.get("Type", "").endswith("sheet"):
                self.targets.append(attributes.get("Target", ""))


# calamine's own state: a row without a number keeps the count of the rows closed so far, and a
# cell without a reference follows the last column, in the row the row tag set
class _XlsxScanner(_XmlScanner):
    def __init__(self, check_cells: Callable[[int], None]) -> None:
        super().__init__()
        self.bounds = _Bounds(check_cells)
        self.is_data = False
        self.is_done = False
        self.is_cell = False
        self.row = 1
        self.col = 1

    def on_start(self, name: str, attrs: str, is_empty: bool) -> None:
        local = _get_local_name(name) if ":" in name else name
        if local not in ("c", "row", "sheetData") or self.is_done:
            return
        if self.is_cell:
            raise _create_malformed_error()
        if local == "sheetData":
            self.is_data = True
        elif self.is_data:
            reference = _read_attributes(attrs).get("r")
            if local == "row":
                if reference is not None:
                    self.row = _parse_digits(_ROW_NUMBER, reference)
                return
            self.is_cell = True
            row = self.row
            if reference is not None:
                match = _REFERENCE.fullmatch(reference)
                if not match:
                    raise _create_malformed_error()
                self.col = _parse_column_letters(match.group(1))
                row = int(match.group(2))
            if not is_empty:
                self.bounds.add(row, row, self.col, self.col)

    def on_end(self, name: str) -> None:
        local = _get_local_name(name) if ":" in name else name
        if not self.is_data or self.is_done:
            return
        if local == "c":
            self.is_cell = False
            self.col += 1
        elif local == "row":
            self.row += 1
            self.col = 1
        elif local == "sheetData":
            self.is_done = True

    def finish(self) -> int:
        return self.bounds.count()


_ODS_CELLS = ("table:table-cell", "table:covered-table-cell")
_ODS_VALUES = ("value", "value-type", "formula")


class _OdsScanner(_XmlScanner):
    def __init__(self, check_cells: Callable[[int], None]) -> None:
        super().__init__()
        self.check_cells = check_cells
        self.previous = 0
        self.bounds = _Bounds(check_cells)
        self.is_table = False
        self.is_row = False
        self.is_cell = False
        self.row = 0
        self.col = 0
        self.read = 0
        self.row_repeat = 1
        self.row_min_col = float("inf")
        self.row_max_col = 0

    def on_start(self, name: str, attrs: str, is_empty: bool) -> None:
        if name == "table:table":
            # calamine ends the outer table where the inner one ends
            if self.is_table:
                raise _create_malformed_error()
            self.is_table = True
            self.previous += self.bounds.count()
            previous = self.previous
            self.bounds = _Bounds(lambda cells: self.check_cells(previous + cells))
            self.row = 0
            self.read = 0
        elif name == "table:table-row" and self.is_table:
            if self.is_row:
                raise _create_malformed_error()
            self.is_row = True
            self.row_repeat = _read_repeat(attrs, "table:number-rows-repeated")
            self.row_min_col = float("inf")
            self.row_max_col = 0
            self.col = 0
        elif name in _ODS_CELLS and self.is_row:
            if self.is_cell:
                raise _create_malformed_error()
            self.is_cell = True
            start = self.col + 1
            self.col += _read_repeat(attrs, "table:number-columns-repeated")
            if not is_empty or _get_has_ods_value(attrs):
                self.row_min_col = min(self.row_min_col, start)
                self.row_max_col = max(self.row_max_col, self.col)

    def on_end(self, name: str) -> None:
        if name == "table:table":
            self.is_table = False
        elif name in _ODS_CELLS:
            self.is_cell = False
        elif name == "table:table-row" and self.is_row:
            self.is_row = False
            if self.row_max_col:
                # calamine holds every row from its first column before it trims the range
                self.read += self.row_max_col
                self.check_cells(self.previous + self.read)
                self.bounds.add(
                    self.row + 1,
                    self.row + self.row_repeat,
                    int(self.row_min_col),
                    self.row_max_col,
                )
            self.row += self.row_repeat

    def finish(self) -> int:
        return self.previous + self.bounds.count()


def _get_local_name(name: str) -> str:
    return name.split(":", 1)[-1]


def _read_attributes(attrs: str) -> dict[str, str]:
    if not attrs:
        return {}
    pairs = _ATTRIBUTES.findall(attrs)
    attributes = {name: value[1:-1] for name, value in pairs}
    if len(attributes) != len(pairs):
        raise _create_malformed_error()
    return attributes


def _get_has_ods_value(attrs: str) -> bool:
    if "value" not in attrs and "formula" not in attrs:
        return False
    return any(key.endswith(_ODS_VALUES) for key in _read_attributes(attrs))


def _read_repeat(attrs: str, name: str) -> int:
    if name not in attrs:
        return 1
    value = _read_attributes(attrs).get(name)
    repeat = 1 if value is None else _parse_digits(_REPEAT, value)
    if not repeat:
        raise _create_malformed_error()
    return repeat


def _parse_digits(pattern: re.Pattern[str], value: str) -> int:
    if not pattern.fullmatch(value):
        raise _create_malformed_error()
    return int(value)


def _parse_column_letters(letters: str) -> int:
    col = 0
    for letter in letters.upper():
        col = col * 26 + ord(letter) - 64
    return col
