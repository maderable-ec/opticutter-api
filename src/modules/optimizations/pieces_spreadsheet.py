"""The optimizer's Excel template for clients, and the reader for the copy they fill.

A seller hands the template to a client, the client writes their cut list in
it, and the seller imports the file in the optimizer. Two halves, both pure
(bytes in, bytes or cells out; the router gives them the catalog):

- ``build_pieces_template`` writes the workbook. It is built per request,
  because the Material list is the LIVE catalog of active MDP boards -- the
  one thing a static file could not carry.
- ``read_spreadsheet_rows`` turns an uploaded workbook into rows of text and
  nothing more. What those rows MEAN (which column is which, how a Canto reads,
  which board a Material names) stays in the web's import, the single place the
  import semantics live: the web feeds these rows to the same parser that reads
  a paste from Excel. So the API never needs to change when the import does.

Three things here are mirrored by the web (``src/features/optimizer/``), and a
change to one side is a change to both:

- ``TEMPLATE_COLUMNS`` -- the header words ``piecesCsv.HEADER_ALIASES`` maps;
- ``CANTO_CHOICES`` -- ``optimizerForm.CANTO_NOTATIONS`` without the blank;
- ``board_label`` -- ``piecesImport.boardLabel``, the key a Material resolves by.
"""

import io
import zipfile
from datetime import date, datetime, time
from typing import Iterable, List, Sequence, Tuple

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

TEMPLATE_SHEET = "Despiece"
INSTRUCTIONS_SHEET = "Instrucciones"
MATERIALS_SHEET = "Materiales"
TEMPLATE_FILENAME = "plantilla-despiece.xlsx"
XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# (header, width, what the cell's prompt tells the client). The headers are what
# the web's import maps by name; a renamed header has to be added there as an
# alias, or every template already in a client's hands stops importing.
TEMPLATE_COLUMNS: Tuple[Tuple[str, int, str], ...] = (
    (
        "Material",
        46,
        "Elige el tablero MDP de la lista o escribe el que quieres (color y "
        "espesor).",
    ),
    (
        "Largo (mm)",
        12,
        "Medida final en milímetros, en la dirección de la veta del tablero.",
    ),
    ("Ancho (mm)", 12, "La otra medida final, en milímetros."),
    ("Cantidad", 10, "Cuántas piezas iguales."),
    (
        "Descripción",
        28,
        "Nombre de la pieza: Lateral, Puerta, Repisa… (opcional).",
    ),
    (
        "Canto",
        10,
        "Lados con canto: L = largos, C = cortos (2L1C = dos largos y un corto). "
        "Vacío si no lleva.",
    ),
    ("Tipo de canto", 14, "CS = canto suave · CD = canto duro."),
    (
        "Rotar",
        9,
        "«sí» si la pieza puede girarse al cortar (sin veta); «no» si el largo "
        "va con la veta.",
    ),
)

# The Canto list: the web's ``CANTO_NOTATIONS`` minus its blank ('—'), which in
# a spreadsheet is an empty cell.
CANTO_CHOICES = ("1L", "2L", "1C", "2C", "1L1C", "1L2C", "2L1C", "4L")
BAND_TYPE_CHOICES = ("CS", "CD")
ROTATE_CHOICES = ("sí", "no")

# Rows that carry the lists and the number checks. Past them a client can keep
# typing; the cells just lose the drop-downs.
TEMPLATE_ROWS = 300
MAX_PIECE_MM = 3000

# The reader's limits. An uploaded workbook is untrusted: a zip whose members
# inflate past ``MAX_UNCOMPRESSED_BYTES`` is refused before openpyxl opens it,
# and the XML itself is parsed through defusedxml (see requirements.txt).
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 30 * 1024 * 1024
MAX_ROWS = 2000
MAX_COLUMNS = 30

_HEADER_FILL = PatternFill("solid", fgColor="1D1D1B")  # BRAND_BLACK
_HEADER_FONT = Font(bold=True, color="FFFFFF")
_TITLE_FONT = Font(bold=True, size=14)
_SECTION_FONT = Font(bold=True)

NOT_XLSX = (
    "No se pudo leer el archivo como Excel (.xlsx). Si es un .xls o un .ods, "
    "ábrelo y guárdalo como .xlsx."
)


class SpreadsheetError(ValueError):
    """An uploaded file that cannot be read as rows (the router answers 422)."""


def board_label(name: str, code: str) -> str:
    """How a board reads in the Material list: the web resolves exactly this."""
    return f"{name} ({code})"


# --------------------------------------------------------------------------- #
# The template
# --------------------------------------------------------------------------- #


def build_pieces_template(board_labels: Sequence[str]) -> bytes:
    """The client's workbook: «Despiece» to fill, «Instrucciones», and the
    hidden «Materiales» the Material drop-down reads.

    ``board_labels`` are the boards to list (today, the active MDP ones) as
    ``board_label`` writes them, in the order the list should show. With none,
    the Material column is free text.
    """
    wb = Workbook()
    sheet = wb.active
    sheet.title = TEMPLATE_SHEET
    _write_pieces_sheet(sheet, len(board_labels))
    _write_instructions(wb.create_sheet(INSTRUCTIONS_SHEET))
    _write_materials(wb.create_sheet(MATERIALS_SHEET), board_labels)
    wb.active = 0
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _write_pieces_sheet(ws, board_count: int) -> None:
    for col, (header, width, _) in enumerate(TEMPLATE_COLUMNS, start=1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(vertical="center")
        ws.column_dimensions[get_column_letter(col)].width = width
    ws.freeze_panes = "A2"
    ws.row_dimensions[1].height = 22

    first, last = 2, TEMPLATE_ROWS + 1

    def column_range(index: int) -> str:
        letter = get_column_letter(index)
        return f"{letter}{first}:{letter}{last}"

    def prompt(index: int) -> Tuple[str, str]:
        header, _, text = TEMPLATE_COLUMNS[index - 1]
        # Excel caps the prompt's title at 32 characters and its body at 255.
        return header[:32], text[:255]

    validations: List[Tuple[int, DataValidation]] = []
    if board_count:
        # Not enforced (``showErrorMessage`` off): a client may want a board we
        # do not list, and the seller maps it on import. No leading "=": the
        # file stores formulas without it, and Excel offers to "repair" one that
        # has it.
        validations.append(
            (
                1,
                DataValidation(
                    type="list",
                    formula1=f"{MATERIALS_SHEET}!$A$2:$A${board_count + 1}",
                    allow_blank=True,
                    showErrorMessage=False,
                ),
            )
        )
    for index in (2, 3):
        validations.append(
            (
                index,
                DataValidation(
                    type="decimal",
                    operator="between",
                    formula1="1",
                    formula2=str(MAX_PIECE_MM),
                    allow_blank=True,
                    # A warning, not a stop: an odd size is the client's call.
                    showErrorMessage=True,
                    errorStyle="warning",
                    errorTitle="Medida fuera de rango",
                    error=f"Escribe la medida en milímetros, entre 1 y {MAX_PIECE_MM}.",
                ),
            )
        )
    validations.append(
        (
            4,
            DataValidation(
                type="whole",
                operator="greaterThanOrEqual",
                formula1="1",
                allow_blank=True,
                showErrorMessage=True,
                errorTitle="Cantidad",
                error="La cantidad es un número entero desde 1.",
            ),
        )
    )
    for index, choices, title in (
        (6, CANTO_CHOICES, "Canto"),
        (7, BAND_TYPE_CHOICES, "Tipo de canto"),
        (8, ROTATE_CHOICES, "Rotar"),
    ):
        validations.append(
            (
                index,
                DataValidation(
                    type="list",
                    formula1=f'"{",".join(choices)}"',
                    allow_blank=True,
                    # openpyxl leaves the error off by default, which would let
                    # any text through a list the import then cannot read.
                    showErrorMessage=True,
                    errorTitle=title,
                    error="Elige un valor de la lista.",
                ),
            )
        )
    # Descripción gets a prompt and no rule.
    validations.append(
        (5, DataValidation(type=None, allow_blank=True, showErrorMessage=False))
    )

    for index, dv in validations:
        dv.promptTitle, dv.prompt = prompt(index)
        dv.showInputMessage = True
        dv.add(column_range(index))
        ws.add_data_validation(dv)


# The instruction sheet, line by line: (text, style). An empty text is a blank line.
_INSTRUCTIONS: Tuple[Tuple[str, str], ...] = (
    ("Plantilla de despiece", "title"),
    (
        "Escribe una fila por cada pieza en la hoja «Despiece» y envíanos el "
        "archivo. Las medidas son las FINALES de la pieza terminada, en "
        "milímetros: nosotros descontamos lo que haga falta al cortar.",
        "text",
    ),
    ("", "text"),
    ("Columnas", "section"),
    (
        "Material: elige el tablero MDP de la lista o escribe el que quieres.",
        "text",
    ),
    (
        "Largo (mm): la medida que va en la dirección de la veta del tablero.",
        "text",
    ),
    ("Ancho (mm): la otra medida.", "text"),
    ("Cantidad: cuántas piezas iguales.", "text"),
    ("Descripción: el nombre de la pieza (opcional).", "text"),
    ("Canto: qué lados llevan canto. Vacío si la pieza no lleva.", "text"),
    ("Tipo de canto: CS (canto suave) o CD (canto duro).", "text"),
    (
        "Rotar: «sí» si la pieza puede girarse al cortar (un tablero sin veta); "
        "«no» si el largo tiene que ir con la veta.",
        "text",
    ),
    ("", "text"),
    ("Cómo se escribe el canto", "section"),
    (
        "L = lados largos (los que van a lo largo de la medida mayor de la pieza).",
        "text",
    ),
    ("C = lados cortos.", "text"),
    (
        "El número dice cuántos: 1L = un lado largo · 2L = los dos largos · "
        "2L1C = los dos largos y un corto · 4L = los cuatro lados.",
        "text",
    ),
    ("", "text"),
    ("Ejemplo", "section"),
)

_EXAMPLE = ("Melamina blanca 18 mm", 720, 560, 2, "Lateral", "2L1C", "CS", "no")
_EXAMPLE_NOTE = (
    "Dos laterales de 720 × 560 mm con canto suave en los dos lados largos y en "
    "uno corto."
)


def _write_instructions(ws) -> None:
    ws.column_dimensions["A"].width = 24
    for col in "BCDEFGH":
        ws.column_dimensions[col].width = 14
    row = 1
    for text, style in _INSTRUCTIONS:
        cell = ws.cell(row=row, column=1, value=text or None)
        if style == "title":
            cell.font = _TITLE_FONT
        elif style == "section":
            cell.font = _SECTION_FONT
        row += 1
    for col, (header, _, _) in enumerate(TEMPLATE_COLUMNS, start=1):
        cell = ws.cell(row=row, column=col, value=header)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
    row += 1
    for col, value in enumerate(_EXAMPLE, start=1):
        ws.cell(row=row, column=col, value=value)
    ws.cell(row=row + 1, column=1, value=_EXAMPLE_NOTE)


def _write_materials(ws, board_labels: Iterable[str]) -> None:
    ws.cell(row=1, column=1, value="Material").font = _SECTION_FONT
    width = 10
    for row, label in enumerate(board_labels, start=2):
        ws.cell(row=row, column=1, value=label)
        width = max(width, len(label))
    ws.column_dimensions["A"].width = min(width + 2, 80)
    ws.sheet_state = "hidden"


# --------------------------------------------------------------------------- #
# The reader
# --------------------------------------------------------------------------- #


def read_spreadsheet_rows(data: bytes) -> Tuple[str, List[List[str]]]:
    """The rows of an uploaded workbook as text: ``(sheet title, rows)``.

    Reads «Despiece» when the workbook has it (the template, even if the client
    left another sheet active) and the active sheet otherwise. Empty rows are
    dropped and so are the empty cells at the end of a row; nothing else is
    interpreted -- see the module docstring. Raises ``SpreadsheetError``.
    """
    if not data:
        raise SpreadsheetError("El archivo está vacío.")
    if len(data) > MAX_FILE_BYTES:
        raise SpreadsheetError(
            f"El archivo supera el máximo de {MAX_FILE_BYTES // (1024 * 1024)} MB."
        )
    _check_archive(data)
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # openpyxl raises a zoo of types for a bad file
        raise SpreadsheetError(NOT_XLSX) from exc
    try:
        ws = _sheet_to_read(wb)
        if ws is None:
            raise SpreadsheetError("El Excel no tiene ninguna hoja con datos.")
        ws.reset_dimensions()  # a file's stated size is often wrong
        rows: List[List[str]] = []
        for values in ws.iter_rows(values_only=True):
            cells = [_cell_text(v) for v in values[:MAX_COLUMNS]]
            while cells and cells[-1] == "":
                cells.pop()
            if not cells:
                continue
            if len(rows) == MAX_ROWS:
                raise SpreadsheetError(
                    f"El archivo tiene más de {MAX_ROWS} filas; divídelo en partes."
                )
            rows.append(cells)
        return ws.title, rows
    finally:
        wb.close()


def _check_archive(data: bytes) -> None:
    """Refuses what is not a zip, or a zip that would inflate past the cap.

    The sizes come from the central directory, and ``zipfile`` never inflates a
    member past its declared size, so the sum bounds what openpyxl can read.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            inflated = sum(info.file_size for info in archive.infolist())
    except (zipfile.BadZipFile, ValueError) as exc:
        raise SpreadsheetError(NOT_XLSX) from exc
    if inflated > MAX_UNCOMPRESSED_BYTES:
        raise SpreadsheetError("El archivo es demasiado grande para leerlo.")


def _sheet_to_read(wb):
    """«Despiece» if present, else the active sheet; never a chart sheet."""
    if TEMPLATE_SHEET in wb.sheetnames:
        return wb[TEMPLATE_SHEET]
    active = wb.active
    if active is not None and hasattr(active, "iter_rows"):
        return active
    return next((ws for ws in wb.worksheets if hasattr(ws, "iter_rows")), None)


def _cell_text(value) -> str:
    """A cell as the import reads it: what a paste from Excel would carry."""
    if value is None:
        return ""
    if isinstance(value, bool):  # before int: a bool IS an int
        return "sí" if value else "no"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return f"{value:.6f}".rstrip("0").rstrip(".")
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    # A tab or a line break inside a cell would split it on the web's side,
    # which reads these rows as tab-separated lines.
    return " ".join(str(value).split())
