"""The optimizer's Excel template and its reader, over HTTP.

``GET /optimize/pieces-template`` hands a seller the workbook a client fills,
with today's active MDP boards in the Material list; ``POST
/optimize/spreadsheet-rows`` reads the copy that comes back into rows of text
for the web's import. The workbook itself is covered in
``tests/unit/test_pieces_spreadsheet.py``.
"""

import io

from openpyxl import load_workbook

from src.modules.optimizations.pieces_spreadsheet import (
    MATERIALS_SHEET,
    TEMPLATE_SHEET,
    XLSX_MEDIA_TYPE,
)
from src.modules.products.model import ProductModel
from tests.order_helpers import _token_for

from .test_orders import _create_board


def _board(client, code, subtype="MDP"):
    """A board with a subtype: ``_create_board`` registers it without one."""
    attributes = {"height": 2440, "width": 1220, "thickness": 18}
    if subtype is not None:
        attributes["subtype"] = subtype
    resp = client.post(
        "/api/v1/products/",
        json={
            "type": "board",
            "code": code,
            "name": f"Melamina {code}",
            "price": 45.5,
            "attributes": attributes,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["data"]


def _upload(client, data, name="despiece.xlsx", **kw):
    return client.post(
        "/api/v1/optimize/spreadsheet-rows",
        files={"file": (name, data, XLSX_MEDIA_TYPE)},
        **kw,
    )


def test_the_template_lists_the_active_mdp_boards_by_name(client, db_session):
    _board(client, "ZZ18")
    _board(client, "AA15")
    # Only MDP: the rest of the catalog is quoted, but the seller picks it.
    _board(client, "MDF15", subtype="MDF")
    _board(client, "OSB12", subtype="OSB")
    _board(client, "HAND18", subtype=None)  # registered by hand, no subtype
    retired = _board(client, "OLD9")
    db_session.get(ProductModel, retired["id"]).is_active = False
    db_session.commit()

    resp = client.get("/api/v1/optimize/pieces-template")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == XLSX_MEDIA_TYPE
    assert 'filename="plantilla-despiece.xlsx"' in resp.headers["content-disposition"]

    wb = load_workbook(io.BytesIO(resp.content))
    materials = [
        row[0] for row in wb[MATERIALS_SHEET].iter_rows(min_row=2, values_only=True)
    ]
    assert materials == ["Melamina AA15 (AA15)", "Melamina ZZ18 (ZZ18)"]


def test_a_filled_template_comes_back_as_rows(client):
    _create_board(client, code="MEL18")
    template = client.get("/api/v1/optimize/pieces-template").content
    wb = load_workbook(io.BytesIO(template))
    wb[TEMPLATE_SHEET].append(
        ["Melamina MEL18 (MEL18)", 720, 560, 2, "Lateral", "2L1C", "CS", "no"]
    )
    out = io.BytesIO()
    wb.save(out)

    resp = _upload(client, out.getvalue())
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["sheet"] == TEMPLATE_SHEET
    assert data["rows"][1] == [
        "Melamina MEL18 (MEL18)",
        "720",
        "560",
        "2",
        "Lateral",
        "2L1C",
        "CS",
        "no",
    ]


def test_a_file_that_is_not_an_xlsx_is_a_422_on_the_file(client):
    resp = _upload(client, b"Material,Largo,Ancho\n", name="piezas.csv")
    assert resp.status_code == 422
    error = resp.json()["errors"][0]
    assert error["field"] == "file"
    assert "xlsx" in error["message"]


def test_the_seller_gets_the_template(client, db_session):
    seller = _token_for(client, db_session, "vendedor")
    resp = client.get("/api/v1/optimize/pieces-template", headers=seller)
    assert resp.status_code == 200


def test_the_shop_floor_does_not(client, db_session):
    operator = _token_for(client, db_session, "operador")
    assert (
        client.get("/api/v1/optimize/pieces-template", headers=operator).status_code
        == 403
    )
    assert _upload(client, b"x", headers=operator).status_code == 403
