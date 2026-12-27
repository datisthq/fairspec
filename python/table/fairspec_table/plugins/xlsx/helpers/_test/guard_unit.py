from __future__ import annotations

import time
import io
import warnings
import zipfile

import pytest
from fairspec_dataset import write_temp_file

from ..guard import assert_sheet_size

TOO_LARGE = "Sheet is too large to load"
MALFORMED = "Spreadsheet markup is malformed"


class TestAssertSheetSize:
    def test_should_accept_a_small_sheet(self):
        path = _write_xlsx(
            '<row r="1"><c r="A1"><v>1</v></c><c r="B1"><v>2</v></c></row>'
        )
        assert_sheet_size(path)

    def test_should_reject_a_sheet_naming_a_far_cell(self):
        path = _write_xlsx(
            '<row r="1"><c r="A1"><v>1</v></c></row>'
            '<row r="1048576"><c r="XFD1048576"><v>1</v></c></row>'
        )
        with pytest.raises(Exception, match=TOO_LARGE):
            assert_sheet_size(path)

    def test_should_accept_a_far_cell_without_a_value(self):
        path = _write_xlsx(
            '<row r="1"><c r="A1"><v>1</v></c></row>'
            '<row r="1048576"><c r="XFD1048576" s="1"/></row>'
        )
        assert_sheet_size(path)

    def test_should_read_a_reference_after_a_quoted_gt(self):
        path = _write_xlsx(
            '<row r="1"><c r="A1"><v>1</v></c></row>'
            '<row><c t="n" x=">" r="XFD1048576"><v>1</v></c></row>'
        )
        with pytest.raises(Exception, match=TOO_LARGE):
            assert_sheet_size(path)

    def test_should_place_cells_without_a_reference_one_after_another(self):
        wide = "<c><v>1</v></c>" * 10_001
        path = _write_xlsx(
            f'<row r="1">{wide}</row><row r="5001"><c r="A5001"><v>1</v></c></row>'
        )
        with pytest.raises(Exception, match=TOO_LARGE):
            assert_sheet_size(path)

    def test_should_reject_ods_cells_repeated_over_a_large_range(self):
        path = _write_ods(
            '<table:table-row table:number-rows-repeated="1048576">'
            '<table:table-cell table:number-columns-repeated="16384" '
            'office:value-type="float" office:value="1"><text:p>1</text:p>'
            "</table:table-cell></table:table-row>"
        )
        with pytest.raises(Exception, match=TOO_LARGE):
            assert_sheet_size(path)

    def test_should_accept_empty_ods_cells_repeated_to_the_sheet_edge(self):
        path = _write_ods(
            '<table:table-row><table:table-cell office:value-type="float" '
            'office:value="1"><text:p>1</text:p></table:table-cell>'
            '<table:table-cell table:number-columns-repeated="16383"/></table:table-row>'
            '<table:table-row table:number-rows-repeated="1048575">'
            '<table:table-cell table:number-columns-repeated="16384"/></table:table-row>'
        )
        assert_sheet_size(path)

    def test_should_reject_an_xlsb_workbook(self):
        path = write_temp_file(_zip({"xl/workbook.bin": ""}))
        with pytest.raises(Exception, match="xlsb is not supported"):
            assert_sheet_size(path)

    def test_should_skip_a_file_that_is_not_a_zip_archive(self):
        path = write_temp_file("id,name\n1,a\n")
        assert_sheet_size(path)

    def test_should_find_a_zip_archive_behind_prepended_data(self):
        archive = _zip({"xl/worksheets/sheet1.xml": _create_sheet(FAR_CELLS)})
        path = write_temp_file(b"junk" + archive)
        with pytest.raises(Exception, match=TOO_LARGE):
            assert_sheet_size(path)

    @pytest.mark.parametrize(
        ("folder", "workbook"),
        [
            ("xl/", "workbook.xml"),
            ("xl/", "book.xml"),
            ("other/", "workbook.xml"),
            ("", "w.xml"),
        ],
    )
    def test_should_scan_a_sheet_the_workbook_relationships_place_elsewhere(
        self, folder: str, workbook: str
    ):
        path = _write_moved_sheet(f"{folder}_rels/{workbook}.rels", f"{folder}data/s.xml")
        with pytest.raises(Exception, match=TOO_LARGE):
            assert_sheet_size(path)

    def test_should_scan_a_sheet_behind_a_decoy_target(self):
        path = _write_moved_sheet(
            "xl/_rels/workbook.xml.rels", "xl/data/s.xml", 'x:Target="no" x:Type="image"'
        )
        with pytest.raises(Exception, match=TOO_LARGE):
            assert_sheet_size(path)

    def test_should_scan_a_sheet_behind_a_commented_relationship(self):
        path = _write_moved_sheet(
            "xl/_rels/workbook.xml.rels",
            "xl/data/s.xml",
            before='<!-- <Relationship a=" -->',
            after='<!-- "> -->',
        )
        with pytest.raises(Exception, match=TOO_LARGE):
            assert_sheet_size(path)

    def test_should_scan_a_sheet_stored_under_backslashes(self):
        path = _write_moved_sheet("xl/_rels/workbook.xml.rels", "xl\\data\\s.xml")
        with pytest.raises(Exception, match=TOO_LARGE):
            assert_sheet_size(path)

    @pytest.mark.parametrize(
        "name", ["_rels/a\\b.xml.rels", "_rels/a\\_rels\\b.xml.rels", "other.rels"]
    )
    def test_should_reject_relationships_of_an_unclear_folder(self, name: str):
        path = _write_moved_sheet(name, "data/s.xml")
        with pytest.raises(Exception, match="ambiguous relationships name"):
            assert_sheet_size(path)

    def test_should_reject_many_unclosed_comments_quickly(self):
        path = _write_xlsx("<row><c><v>1</v></c></row>" + "<!--" * 250_000)
        start = time.monotonic()
        with pytest.raises(Exception, match=MALFORMED):
            assert_sheet_size(path)
        assert time.monotonic() - start < 5

    def test_should_reject_a_relationship_to_a_missing_sheet(self):
        path = _write_moved_sheet("xl/_rels/workbook.xml.rels", "xl/other/s.xml")
        with pytest.raises(Exception, match="misses a sheet"):
            assert_sheet_size(path)

    @pytest.mark.parametrize(
        "rows",
        [
            '<row><c x:r="A2" r="XFD1048576"><v>1</v></c></row>',
            '<!-- <c a=" --><row><c r="XFD1048576"><v>1</v></c></row><!-- "> -->',
            '<row r="1048576"><c r="XFC1"/><c><v>1</v></c></row>',
        ],
    )
    def test_should_place_a_cell_where_calamine_does(self, rows: str):
        path = _write_xlsx('<row r="1"><c r="A1"><v>1</v></c></row>' + rows)
        with pytest.raises(Exception, match=TOO_LARGE):
            assert_sheet_size(path)

    @pytest.mark.parametrize(
        "rows",
        [
            '<row><c r="A2" r="XFD1048576"><v>1</v></c></row>',
            '<row><c r="A4294967297"><v>1</v></c></row>',
            '<row><c t="<"><v>1</v></c></row>',
            '<row><c><v><c r="A1"/></v></c></row>',
            "<row><c><v>1</v></row></c>",
            "<row><c>\x00</c></row>",
        ],
    )
    def test_should_reject_ambiguous_markup(self, rows: str):
        with pytest.raises(Exception, match=MALFORMED):
            assert_sheet_size(_write_xlsx(rows))

    def test_should_read_a_comment_longer_than_a_chunk(self):
        comment = "<!--" + "<c>" * 500_000 + "-->"
        path = _write_xlsx(f"{comment}<row><c><v>1</v></c></row>")
        assert_sheet_size(path)

    def test_should_reject_ods_rows_starting_far_from_the_first_column(self):
        path = _write_ods(
            '<table:table-row><table:table-cell table:number-columns-repeated="16383"/>'
            '<table:table-cell office:value="1"/></table:table-row>' * 3_100
        )
        with pytest.raises(Exception, match=TOO_LARGE):
            assert_sheet_size(path)

    def test_should_reject_an_ods_cell_repeated_zero_times(self):
        path = _write_ods(
            '<table:table-row><table:table-cell table:number-columns-repeated="0"/>'
            "</table:table-row>"
        )
        with pytest.raises(Exception, match=MALFORMED):
            assert_sheet_size(path)

    def test_should_reject_an_archive_with_duplicate_entries(self):
        buffer = io.BytesIO()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with zipfile.ZipFile(buffer, "w") as archive:
                archive.writestr(
                    "xl/worksheets/sheet1.xml",
                    _create_sheet('<row r="1"><c r="A1"><v>1</v></c></row>'),
                )
                archive.writestr("xl/worksheets/sheet1.xml", _create_sheet(FAR_CELLS))
        path = write_temp_file(buffer.getvalue())
        with pytest.raises(Exception, match="duplicate entries"):
            assert_sheet_size(path)

    def test_should_reject_a_utf_16_sheet(self):
        sheet = ("\ufeff" + _create_sheet(FAR_CELLS)).encode("utf-16-le")
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("xl/worksheets/sheet1.xml", sheet)
        path = write_temp_file(buffer.getvalue())
        with pytest.raises(Exception, match=MALFORMED):
            assert_sheet_size(path)


FAR_CELLS = (
    '<row r="1"><c r="A1"><v>1</v></c></row>'
    '<row r="1048576"><c r="XFD1048576"><v>1</v></c></row>'
)


def _create_sheet(sheet_data: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?><worksheet '
        'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{sheet_data}</sheetData></worksheet>"
    )


def _write_xlsx(sheet_data: str) -> str:
    return write_temp_file(_zip({"xl/worksheets/sheet1.xml": _create_sheet(sheet_data)}))


def _write_moved_sheet(
    relationships: str, sheet: str, attrs: str = "", *, before: str = "", after: str = ""
) -> str:
    kind = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"
    text = (
        f'<Relationships>{before}<Relationship Id="rId1" {attrs} Type="{kind}" '
        f'Target="data/s.xml"/>{after}</Relationships>'
    )
    return write_temp_file(_zip({relationships: text, sheet: _create_sheet(FAR_CELLS)}))


def _write_ods(rows: str) -> str:
    content = (
        '<?xml version="1.0" encoding="UTF-8"?><office:document-content '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
        "<office:body><office:spreadsheet>"
        f'<table:table table:name="Sheet1">{rows}</table:table>'
        "</office:spreadsheet></office:body></office:document-content>"
    )
    return write_temp_file(_zip({"content.xml": content}))


def _zip(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()
