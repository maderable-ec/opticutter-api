"""The client's Excel template and the reader for the copy that comes back."""

import io
import zipfile

import pytest
from openpyxl import Workbook, load_workbook

from src.modules.optimizations.pieces_spreadsheet import (
    CANTO_CHOICES,
    INSTRUCTIONS_SHEET,
    MATERIALS_SHEET,
    MAX_COLUMNS,
    MAX_ROWS,
    TEMPLATE_COLUMNS,
    TEMPLATE_SHEET,
    SpreadsheetError,
    board_label,
    build_pieces_template,
    read_spreadsheet_rows,
)
from src.modules.optimizations.pricing import gross_price

BOARDS = [
    board_label("MELAMINA BLANCO RH 18", "MEL-BL-18"),
    board_label("MDF 15", "MDF15"),
]


def _template(boards=BOARDS):
    return load_workbook(io.BytesIO(build_pieces_template(boards)))


def _bytes(wb) -> bytes:
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _validations(ws):
    return {
        str(dv.sqref).split(":")[0][0]: dv for dv in ws.data_validations.dataValidation
    }


# --------------------------------------------------------------------------- #
# Template
# --------------------------------------------------------------------------- #


def test_the_template_opens_on_the_sheet_to_fill():
    wb = _template()
    assert wb.sheetnames == [TEMPLATE_SHEET, INSTRUCTIONS_SHEET, MATERIALS_SHEET]
    assert wb.active.title == TEMPLATE_SHEET
    assert wb[MATERIALS_SHEET].sheet_state == "hidden"


def test_the_header_is_what_the_web_maps():
    """The web's import maps these words: renaming one breaks the templates out there."""
    ws = _template()[TEMPLATE_SHEET]
    assert [c.value for c in ws[1]] == [
        "Material",
        "Largo (mm)",
        "Ancho (mm)",
        "Cantidad",
        "Descripción",
        "Canto",
        "Tipo de canto",
        "Rotar",
    ]
    assert ws.freeze_panes == "A2"
    assert len(TEMPLATE_COLUMNS) == 8


def test_the_material_list_is_the_catalog_it_was_given():
    wb = _template()
    materials = wb[MATERIALS_SHEET]
    assert [materials.cell(row=r, column=1).value for r in (2, 3)] == BOARDS
    dv = _validations(wb[TEMPLATE_SHEET])["A"]
    assert dv.type == "list"
    # Stored without "=", as Excel writes it (with one it offers to repair the file).
    assert dv.formula1 == f"{MATERIALS_SHEET}!$A$2:$A$3"
    # Not enforced: a client may write a board we do not list.
    assert not dv.showErrorMessage


def test_the_material_label_is_the_web_board_label():
    assert board_label("Melamina", "MEL18") == "Melamina (MEL18)"


def test_without_boards_the_material_is_free_text():
    assert "A" not in _validations(_template([])[TEMPLATE_SHEET])


def test_the_drop_downs_mirror_the_editor():
    dvs = _validations(_template()[TEMPLATE_SHEET])
    assert dvs["F"].formula1 == '"' + ",".join(CANTO_CHOICES) + '"'
    assert dvs["G"].formula1 == '"CS,CD"'
    assert dvs["H"].formula1 == '"sí,no"'
    assert (dvs["B"].type, dvs["C"].type, dvs["D"].type) == (
        "decimal",
        "decimal",
        "whole",
    )
    # The lists and the quantity refuse what they do not allow; the sizes only warn.
    for col in "DFGH":
        assert dvs[col].showErrorMessage, col
        assert dvs[col].errorStyle in (None, "stop"), col
    assert dvs["B"].showErrorMessage and dvs["B"].errorStyle == "warning"
    # Every column tells the client what goes in it.
    assert all(dv.prompt for dv in dvs.values())


def test_the_canto_list_is_the_editor_list_without_its_blank():
    # optimizerForm.CANTO_NOTATIONS in the web, minus '—'.
    assert CANTO_CHOICES == ("1L", "2L", "1C", "2C", "1L1C", "1L2C", "2L1C", "4L")


def test_the_instructions_carry_a_worked_example():
    ws = _template()[INSTRUCTIONS_SHEET]
    texts = [row[0] for row in ws.iter_rows(values_only=True) if row[0]]
    assert texts[0] == "Plantilla de despiece"
    assert any("L = lados largos" in t for t in texts)
    assert "Lateral" in [c for row in ws.iter_rows(values_only=True) for c in row]


# --------------------------------------------------------------------------- #
# Reader
# --------------------------------------------------------------------------- #


def test_a_filled_template_reads_back_as_text_rows():
    wb = _template()
    ws = wb[TEMPLATE_SHEET]
    ws.append([BOARDS[0], 720, 560.5, 2, "Lateral", "2L1C", "CS", "no"])
    ws.append([None, 300, 400])
    wb.active = 1  # the client left the instructions open
    sheet, rows = read_spreadsheet_rows(_bytes(wb))
    assert sheet == TEMPLATE_SHEET
    assert rows[0][0] == "Material"
    assert rows[1] == [BOARDS[0], "720", "560.5", "2", "Lateral", "2L1C", "CS", "no"]
    # A blank first cell stays; the empty ones at the end go.
    assert rows[2] == ["", "300", "400"]


def test_without_the_template_sheet_it_reads_the_active_one():
    wb = Workbook()
    wb.active.title = "Hoja1"
    wb.active.append(["Material", "Largo", "Ancho"])
    other = wb.create_sheet("Notas")
    other.append(["nada"])
    sheet, rows = read_spreadsheet_rows(_bytes(wb))
    assert sheet == "Hoja1"
    assert rows == [["Material", "Largo", "Ancho"]]


def test_cells_read_as_a_paste_would_carry_them():
    wb = Workbook()
    wb.active.append([True, False, 3.0, 0.1 + 0.2, "a\tb\nc", "  x  "])
    _, rows = read_spreadsheet_rows(_bytes(wb))
    assert rows == [["sí", "no", "3", "0.3", "a b c", "x"]]


def test_empty_rows_are_dropped():
    wb = Workbook()
    ws = wb.active
    ws["A1"] = "uno"
    ws["A5"] = "dos"
    ws["C7"] = None
    _, rows = read_spreadsheet_rows(_bytes(wb))
    assert rows == [["uno"], ["dos"]]


def test_a_row_is_capped_at_the_column_limit():
    wb = Workbook()
    wb.active.append([str(i) for i in range(MAX_COLUMNS + 5)])
    _, rows = read_spreadsheet_rows(_bytes(wb))
    assert len(rows[0]) == MAX_COLUMNS


def test_too_many_rows_are_refused():
    wb = Workbook()
    for i in range(MAX_ROWS + 1):
        wb.active.append([i])
    with pytest.raises(SpreadsheetError, match="filas"):
        read_spreadsheet_rows(_bytes(wb))


@pytest.mark.parametrize(
    "data",
    [b"Material,Largo,Ancho\n", b"\xd0\xcf\x11\xe0 old xls", b"PK\x03\x04 broken"],
)
def test_what_is_not_an_xlsx_is_refused(data):
    with pytest.raises(SpreadsheetError, match="xlsx"):
        read_spreadsheet_rows(data)


def test_a_zip_that_is_not_a_workbook_is_refused():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("hola.txt", "no soy un excel")
    with pytest.raises(SpreadsheetError, match="xlsx"):
        read_spreadsheet_rows(out.getvalue())


def test_an_empty_upload_is_refused():
    with pytest.raises(SpreadsheetError, match="vacío"):
        read_spreadsheet_rows(b"")


def test_a_zip_that_inflates_past_the_cap_is_refused():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("xl/big.xml", b"\0" * (31 * 1024 * 1024))
    data = out.getvalue()
    assert len(data) < 2 * 1024 * 1024  # small on the wire
    with pytest.raises(SpreadsheetError, match="demasiado grande"):
        read_spreadsheet_rows(data)


def test_an_oversized_upload_is_refused():
    with pytest.raises(SpreadsheetError, match="MB"):
        read_spreadsheet_rows(b"0" * (2 * 1024 * 1024 + 1))


# --------------------------------------------------------------------------- #
# gross_price, now beside build_pricing
# --------------------------------------------------------------------------- #


def test_gross_price_rounds_the_tax_on_its_own():
    assert gross_price(45.5, 0.15) == 52.33  # 45.50 + 6.825→6.83
    assert gross_price(25.03, 0.15) == 28.78
    assert gross_price(10.0, 0.0) == 10.0
    assert gross_price(None, 0.15) is None
