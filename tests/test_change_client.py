"""Correcting the client a quote or an order was raised for.

``PATCH /preorders/{id}/client`` while the quote is open, ``PATCH
/orders/{id}/client`` while the order is ``confirmed``. Neither touches the
plan (the client is not in the hash and carries no price level), and the review
link survives: the seller sends it by hand to the person they deal with, so
what was wrong is the record, not who holds the link.
"""

from src.modules.orders.model import OrderModel, OrderStatusHistoryModel
from src.modules.preorders.model import PreOrderModel, PreOrderStatusHistoryModel
from tests.order_helpers import _order_with_banding, _patch_status, _token_for

from .test_orders import _create_board, _create_client, _order_payload


def _quote(client, board=None):
    first = _create_client(client)
    board = board or _create_board(client)
    pre = client.post(
        "/api/v1/preorders/", json=_order_payload(first["id"], board["id"])
    ).json()["data"]
    return pre, first


def _second_client(client, phone="0999999999"):
    return client.post(
        "/api/v1/clients/",
        json={
            "identifier": "0100000934",
            "firstName": "Grace",
            "lastName": "Hopper",
            "phone": phone,
        },
    ).json()["data"]


def _change(client, preorder_id, client_id, **kw):
    return client.patch(
        f"/api/v1/preorders/{preorder_id}/client", json={"clientId": client_id}, **kw
    )


def _link(client, preorder_id):
    return client.post(f"/api/v1/preorders/{preorder_id}/review-link").json()["data"]


# --------------------------------------------------------------------------- #
# Quotes
# --------------------------------------------------------------------------- #


def test_a_draft_quote_moves_to_another_client(client, db_session):
    pre, first = _quote(client)
    second = _second_client(client)

    resp = _change(client, pre["id"], second["id"])
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["client"]["id"] == second["id"]
    assert data["status"] == "draft"
    # Same plan: the client is not part of what was computed.
    assert (
        data["optimization"]["optimizationHash"]
        == pre["optimization"]["optimizationHash"]
    )

    rows = (
        db_session.query(PreOrderStatusHistoryModel)
        .filter(PreOrderStatusHistoryModel.preorder_id == pre["id"])
        .all()
    )
    [row] = [r for r in rows if "Cliente cambiado" in (r.note or "")]
    assert row.from_status == row.to_status == "draft"
    assert "Ada Lovelace (0100000397)" in row.note
    assert "Grace Hopper (0100000934)" in row.note
    assert first["id"] != second["id"]


def test_the_same_client_changes_nothing(client, db_session):
    pre, first = _quote(client)

    assert _change(client, pre["id"], first["id"]).status_code == 200
    rows = (
        db_session.query(PreOrderStatusHistoryModel)
        .filter(PreOrderStatusHistoryModel.preorder_id == pre["id"])
        .all()
    )
    assert not any("Cliente cambiado" in (r.note or "") for r in rows)


def test_an_unknown_client_is_404(client):
    pre, _ = _quote(client)
    assert _change(client, pre["id"], 999_999).status_code == 404


def test_a_sent_quote_keeps_its_link_and_shows_the_new_client(client):
    pre, _ = _quote(client)
    token = _link(client, pre["id"])["token"]
    second = _second_client(client)

    resp = _change(client, pre["id"], second["id"])
    assert resp.status_code == 200
    assert resp.json()["data"]["status"] == "sent"

    review = client.get(f"/api/v1/public/review/{token}")
    assert review.status_code == 200
    assert review.json()["data"]["clientName"] == "Grace Hopper"


def test_a_sent_quote_needs_a_client_with_a_phone(client):
    pre, _ = _quote(client)
    _link(client, pre["id"])
    no_phone = _second_client(client, phone=None)

    resp = _change(client, pre["id"], no_phone["id"])
    assert resp.status_code == 422
    assert "celular" in resp.json()["errors"][0]["message"]


def test_a_draft_quote_takes_a_client_without_a_phone(client):
    """A draft was never sent, so it does not need what a review link needs."""
    pre, _ = _quote(client)
    no_phone = _second_client(client, phone=None)

    assert _change(client, pre["id"], no_phone["id"]).status_code == 200


def test_the_open_quote_cap_counts_it_for_the_new_client(client):
    client.patch("/api/v1/settings/preorders", json={"maxOpenPreordersPerClient": 1})
    board = _create_board(client)
    pre, _ = _quote(client, board)
    second = _second_client(client)
    theirs = client.post(
        "/api/v1/preorders/", json=_order_payload(second["id"], board["id"], width=500)
    )
    assert theirs.status_code == 201

    resp = _change(client, pre["id"], second["id"])
    assert resp.status_code == 422
    assert "abierta" in resp.json()["errors"][0]["message"]


def test_a_closed_quote_keeps_its_client(client, db_session):
    pre, _ = _quote(client)
    second = _second_client(client)
    db_session.get(PreOrderModel, pre["id"]).status = "rejected"
    db_session.commit()

    resp = _change(client, pre["id"], second["id"])
    assert resp.status_code == 422
    assert "ya no puede editarse" in resp.json()["errors"][0]["message"]


def test_the_put_runs_the_same_gates(client, db_session):
    """The edit endpoint still takes ``clientId``, through the same door."""
    pre, _ = _quote(client)
    _link(client, pre["id"])
    no_phone = _second_client(client, phone=None)

    refused = client.put(
        f"/api/v1/preorders/{pre['id']}", json={"clientId": no_phone["id"]}
    )
    assert refused.status_code == 422

    client.put(f"/api/v1/clients/{no_phone['id']}", json={"phone": "0999999999"})
    moved = client.put(
        f"/api/v1/preorders/{pre['id']}", json={"clientId": no_phone["id"]}
    )
    assert moved.status_code == 200
    assert moved.json()["data"]["client"]["id"] == no_phone["id"]
    rows = (
        db_session.query(PreOrderStatusHistoryModel)
        .filter(PreOrderStatusHistoryModel.preorder_id == pre["id"])
        .all()
    )
    assert any("Cliente cambiado" in (r.note or "") for r in rows)


# --------------------------------------------------------------------------- #
# Orders
# --------------------------------------------------------------------------- #


def _change_order(client, order_id, client_id, **kw):
    return client.patch(
        f"/api/v1/orders/{order_id}/client", json={"clientId": client_id}, **kw
    )


def _confirmed_from_a_quote(client):
    """An order minted the real way: quote → link → the client confirms."""
    pre, _ = _quote(client)
    token = _link(client, pre["id"])["token"]
    assert client.post(f"/api/v1/public/review/{token}/confirm").status_code == 200
    order_id = client.get(f"/api/v1/preorders/{pre['id']}").json()["data"]["orderId"]
    return pre, order_id


def test_a_confirmed_order_moves_and_so_does_its_quote(client, db_session):
    pre, order_id = _confirmed_from_a_quote(client)
    second = _second_client(client)

    resp = _change_order(client, order_id, second["id"])
    assert resp.status_code == 200
    assert resp.json()["data"]["client"]["id"] == second["id"]

    quote = client.get(f"/api/v1/preorders/{pre['id']}").json()["data"]
    assert quote["client"]["id"] == second["id"]

    order_rows = (
        db_session.query(OrderStatusHistoryModel)
        .filter(OrderStatusHistoryModel.order_id == order_id)
        .all()
    )
    [row] = [r for r in order_rows if "Cliente cambiado" in (r.note or "")]
    assert row.from_status == row.to_status == "confirmed"
    quote_rows = (
        db_session.query(PreOrderStatusHistoryModel)
        .filter(PreOrderStatusHistoryModel.preorder_id == pre["id"])
        .all()
    )
    assert any("Cliente cambiado" in (r.note or "") for r in quote_rows)


def test_the_note_travels_into_the_order_history(client, db_session):
    order = _order_with_banding(client, db_session)
    second = _second_client(client)

    resp = client.patch(
        f"/api/v1/orders/{order['id']}/client",
        json={"clientId": second["id"], "note": "Lo registró la hija"},
    )
    assert resp.status_code == 200
    rows = (
        db_session.query(OrderStatusHistoryModel)
        .filter(OrderStatusHistoryModel.order_id == order["id"])
        .all()
    )
    assert any((r.note or "").endswith("· Lo registró la hija") for r in rows)


def test_a_queued_order_keeps_its_client(client, db_session):
    """Paid and invoiced in SIFAC under its client: not ours to rewrite."""
    order = _order_with_banding(client, db_session)
    assert _patch_status(client, order["id"], "queued").status_code == 200
    second = _second_client(client)

    resp = _change_order(client, order["id"], second["id"])
    assert resp.status_code == 422
    assert "confirmada" in resp.json()["errors"][0]["message"]


def test_an_order_needs_a_client_with_a_phone(client, db_session):
    order = _order_with_banding(client, db_session)
    no_phone = _second_client(client, phone=None)

    assert _change_order(client, order["id"], no_phone["id"]).status_code == 422


def test_an_order_cannot_land_on_an_identical_active_one(client, db_session):
    """The dedupe key carries the client: moving would make a duplicate."""
    order = _order_with_banding(client, db_session)
    second = _second_client(client)
    # The same job, already ordered by the second client.
    original = db_session.get(OrderModel, order["id"])
    twin = OrderModel(
        **{
            col.name: getattr(original, col.name)
            for col in OrderModel.__table__.columns
            if col.name not in ("id", "code")
        }
    )
    twin.client_id = second["id"]
    db_session.add(twin)
    db_session.commit()

    resp = _change_order(client, order["id"], second["id"])
    assert resp.status_code == 409


def test_the_shop_floor_cannot_change_the_client(client, db_session):
    order = _order_with_banding(client, db_session)
    second = _second_client(client)
    operator = _token_for(client, db_session, "operador")

    resp = _change_order(client, order["id"], second["id"], headers=operator)
    assert resp.status_code == 403


# --------------------------------------------------------------------------- #
# Order lines with tax
# --------------------------------------------------------------------------- #


def test_order_lines_carry_their_price_with_the_frozen_tax(client, db_session):
    order = _order_with_banding(client, db_session)
    assert order["taxRate"] == 0.15
    for line in order["lines"]:
        net_unit, net_total = line["unitPriceSnapshot"], line["lineTotal"]
        assert line["unitPriceWithTax"] == round(
            net_unit + round(net_unit * 0.15, 2), 2
        )
        assert line["lineTotalWithTax"] == round(
            net_total + round(net_total * 0.15, 2), 2
        )
    # By hand: the half board at 25.03 net carries 3.75 of tax.
    board = next(line for line in order["lines"] if line["linearM"] is None)
    assert board["unitPriceSnapshot"] == 25.03
    assert board["unitPriceWithTax"] == 28.78


def test_a_rate_change_does_not_move_an_order_lines(client, db_session):
    """The order froze its rate: a later setting reprices quotes, not this."""
    order = _order_with_banding(client, db_session)
    client.patch("/api/v1/settings/taxes", json={"taxRate": 0.0})

    again = client.get(f"/api/v1/orders/{order['id']}").json()["data"]
    board = next(line for line in again["lines"] if line["linearM"] is None)
    assert board["unitPriceWithTax"] == 28.78
