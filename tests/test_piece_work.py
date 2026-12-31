"""Workshop work written on the cut list, end to end: the shop does it, the bill
charges it (``additional_services.creates_work``, ``Requirement.work``).

The counting rules are pinned without a DB in ``tests/unit/test_service_lines.py``;
this covers what only real rows prove: the catalog's gates, that a quote is
recounted when it is saved and never when it is read, and that an order freezes
the work, opens the additional activity for it and prints it.
"""

import io

import pytest
from pypdf import PdfReader

from src.modules.preorders.model import PreOrderModel
from tests.order_helpers import (
    _BRANCH,
    _activity,
    _create_board,
    _create_client,
    _mint_order,
    _to_in_process,
)

_URL = "/api/v1/additional-services/"
_HINGE = {
    "name": "Abisagrado",
    "price": 0.25,
    "createsWork": True,
    "code": "p",
    "chargeBy": "count",
}
_GLUE = {
    "name": "Ensamble 2 piezas",
    "price": 5,
    "createsWork": True,
    "chargeBy": "assembly",
    "assemblyLayers": 2,
}


def _service(client, data=_HINGE):
    resp = client.post(_URL, json=data)
    assert resp.status_code == 201, resp.text
    return resp.json()["data"]


def _row(label="Puerta", quantity=4, **over):
    return {
        "priority": 0,
        "height": 700,
        "width": 400,
        "quantity": quantity,
        "materialKey": "b1",
        "label": label,
        **over,
    }


def _quote(client, rows, services=()):
    c = _create_client(client, identifier="0100000470")
    b = _create_board(client, code="MELWORK")
    return {
        "clientId": c["id"],
        "branchId": _BRANCH,
        "materials": [{"key": "b1", "source": "catalog", "productId": b["id"]}],
        "requirements": rows,
        "additionalServices": list(services),
    }


def _lines(preorder):
    return [
        (s["name"], s["quantity"], s["unitPrice"], s["fromPieces"])
        for s in preorder["additionalServices"]
    ]


# --- The catalog ---------------------------------------------------------------
def test_a_service_is_a_plain_charge_unless_it_says_otherwise(client):
    data = _service(client, {"name": "Flete", "price": 3})
    assert data["createsWork"] is False
    assert (data["code"], data["chargeBy"], data["assemblyLayers"]) == (
        None,
        "manual",
        None,
    )


def test_a_work_keeps_its_code_in_upper_case(client):
    assert _service(client)["code"] == "P"


@pytest.mark.parametrize(
    "over, field",
    [
        ({"code": " "}, "code"),
        # Read as the Ens code of an assembly wherever it is typed.
        ({"code": "E"}, "code"),
        ({"code": "ensam"}, "code"),
        ({"chargeBy": "assembly", "code": None}, "assemblyLayers"),
    ],
)
def test_a_work_that_could_never_be_written_or_billed_is_refused(client, over, field):
    resp = client.post(_URL, json={**_HINGE, **over})
    assert resp.status_code == 422
    assert resp.json()["errors"][0]["field"] == field
    assert client.get(_URL).json()["data"] == []


def test_two_services_never_share_a_code_nor_the_layers_of_an_assembly(client):
    _service(client)
    _service(client, _GLUE)
    code = client.post(_URL, json={**_HINGE, "name": "Perforación"})
    layers = client.post(_URL, json={**_GLUE, "name": "Otro ensamble"})
    name = client.post(_URL, json={"name": "Abisagrado", "price": 1})
    assert [r.status_code for r in (code, layers, name)] == [409, 409, 409]
    # Each on the field of the form it is about.
    assert [r.json()["errors"][0]["field"] for r in (code, layers, name)] == [
        "code",
        "assemblyLayers",
        "name",
    ]


def test_an_edit_is_judged_by_what_it_leaves(client):
    svc = _service(client)
    url = f"{_URL}{svc['id']}"
    # The price alone: the work fields stay.
    assert client.put(url, json={"price": 0.3}).json()["data"]["code"] == "P"
    # Turning it into an assembly without its layers is refused, and changes nothing.
    refused = client.put(url, json={"chargeBy": "assembly"})
    assert refused.status_code == 422
    assert client.get(url).json()["data"]["chargeBy"] == "count"
    # Back to a plain charge: what only a work needs is cleared.
    plain = client.put(url, json={"createsWork": False}).json()["data"]
    assert (plain["code"], plain["chargeBy"]) == (None, "manual")


# --- The quote -------------------------------------------------------------------
def test_the_code_on_the_piece_is_the_line_on_the_bill(client):
    svc = _service(client)
    work = [{"serviceId": svc["id"], "text": "2P (L)", "units": 2}]
    payload = _quote(client, [_row(work=work)])
    pre = client.post("/api/v1/preorders/", json=payload).json()["data"]
    assert _lines(pre) == [("Abisagrado", 8, 0.25, True)]
    # 8 x 0.25 = 2.00 with tax.
    assert pre["optimization"]["pricing"]["servicesTotal"] == 1.74
    url = f"/api/v1/preorders/{pre['id']}"

    # The price is the seller's; the quantity sent is not taken.
    line = {**pre["additionalServices"][0], "unitPrice": 0.5, "quantity": 1}
    pre = client.put(url, json={"additionalServices": [line]}).json()["data"]
    assert _lines(pre) == [("Abisagrado", 8, 0.5, True)]

    # Editing only the cut list recounts it, at that price.
    pre = client.put(url, json={"requirements": [_row(quantity=1, work=work)]}).json()[
        "data"
    ]
    assert _lines(pre) == [("Abisagrado", 2, 0.5, True)]
    assert pre["requirements"][0]["work"] == work

    # An edit of anything else, and a read, leave the lines as saved, even after
    # the catalog changed.
    client.put(f"{_URL}{svc['id']}", json={"chargeBy": "piece", "price": 9})
    client.put(url, json={"notes": "ref"})
    assert _lines(client.get(url).json()["data"]) == [("Abisagrado", 2, 0.5, True)]

    # The work goes, and its line with it.
    pre = client.put(url, json={"requirements": [_row()]}).json()["data"]
    assert _lines(pre) == []


def test_an_assembly_bills_once_and_takes_over_the_line_typed_by_hand(client):
    svc = _service(client, _GLUE)
    layers = [
        _row(label=n, quantity=2, assemblyCode="E1", assemblyAllowance=True)
        for n in ("Tapa A", "Tapa B")
    ]
    by_hand = {
        "serviceId": svc["id"],
        "name": "Ensamble 2 piezas",
        "unitPrice": 3.75,
        "quantity": 1,
    }
    payload = _quote(client, layers, [by_hand])
    pre = client.post("/api/v1/preorders/", json=payload).json()["data"]
    assert _lines(pre) == [("Ensamble 2 piezas", 2, 3.75, True)]


def test_a_quote_from_before_the_works_reads_and_edits_as_it_was(client, db_session):
    """Its codes stay codes and its line stays the seller's: nothing here parses."""
    svc = _service(client)
    by_hand = {
        "serviceId": svc["id"],
        "name": "Abisagrado",
        "unitPrice": 0.25,
        "quantity": 3,
    }
    payload = _quote(client, [_row(hingingCode="2P (L)")], [by_hand])
    pre = client.post("/api/v1/preorders/", json=payload).json()["data"]
    # As the rows were stored then: without the keys this release added.
    row = db_session.get(PreOrderModel, pre["id"])
    row.requirements = [
        {k: v for k, v in r.items() if k != "work"} for r in row.requirements
    ]
    row.additional_services = [
        {k: v for k, v in s.items() if k != "from_pieces"}
        for s in row.additional_services
    ]
    db_session.commit()
    url = f"/api/v1/preorders/{pre['id']}"
    read = client.get(url).json()["data"]
    assert _lines(read) == [("Abisagrado", 3, 0.25, False)]
    assert read["requirements"][0]["hingingCode"] == "2P (L)"
    total = read["optimization"]["pricing"]["total"]
    assert total == pre["optimization"]["pricing"]["total"]


# --- The order -------------------------------------------------------------------
def test_the_order_freezes_the_work_for_the_shop_and_the_bill(client, db_session):
    svc = _service(client)
    work = [
        {"serviceId": svc["id"], "text": "2P (L)", "units": 2},
        {"text": "FILO 45°"},
    ]
    line = {
        "serviceId": svc["id"],
        "name": "Abisagrado",
        "unitPrice": 0.25,
        "quantity": 4,
        "fromPieces": True,
    }
    rows = [_row(quantity=2, work=work), _row(label="Fondo", quantity=1)]
    order = _mint_order(client, db_session, _quote(client, rows, [line]))
    by_label = {p["label"]: p["workText"] for p in order["pieces"]}
    assert by_label == {"Puerta": "2P (L) · FILO 45°", "Fondo": None}
    assert order["additionalServices"][0]["fromPieces"] is True

    url = f"/api/v1/orders/{order['id']}"
    boards = client.get(f"{url}/cutting-plan").json()["data"]["boards"]
    placed = [(p["label"], p["workText"]) for b in boards for p in b["pieces"]]
    assert sorted(placed, key=str) == [
        ("Fondo", None),
        ("Puerta", "2P (L) · FILO 45°"),
        ("Puerta", "2P (L) · FILO 45°"),
    ]
    # The activity exists for it, and its floors count its two pieces.
    _to_in_process(client, order["id"])
    [card] = client.get("/api/v1/orders/workshop-queue").json()["data"]
    assert _activity(card, "additional")["progress"]["totalPieces"] == 2

    text = "".join(
        page.extract_text()
        for page in PdfReader(io.BytesIO(client.get(f"{url}/document").content)).pages
    )
    assert "Taller" in text and "2P (L)" in text and "FILO 45" in text
    csv = client.get(f"{url}/pieces/export?format=csv").content.decode("utf-8-sig")
    assert "Puerta 2P (L) FILO 45°" in csv
