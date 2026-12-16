"""Correcting the branch a quote was raised in: ``PATCH /preorders/{id}/branch``.

Only while the quote is open, like the client. Nothing is recomputed (the
branch is not in the hash) and the review link survives; the order the client's
confirm mints is born in the branch the quote is in by then.
"""

from src.modules.orders.model import OrderModel
from src.modules.preorders.model import PreOrderModel, PreOrderStatusHistoryModel
from tests.order_helpers import _token_for

from .test_change_client import _link, _quote
from .test_order_change_branch import _make_branch
from .test_orders import _create_board, _create_client, _order_payload


def _change(client, preorder_id, branch_id, **kw):
    return client.patch(
        f"/api/v1/preorders/{preorder_id}/branch", json={"branchId": branch_id}, **kw
    )


def _branch_notes(db_session, preorder_id):
    rows = (
        db_session.query(PreOrderStatusHistoryModel)
        .filter(PreOrderStatusHistoryModel.preorder_id == preorder_id)
        .all()
    )
    return [r for r in rows if "Sucursal cambiada" in (r.note or "")]


def test_a_draft_quote_moves_to_another_branch(client, db_session):
    pre, _ = _quote(client)
    macas = _make_branch(db_session, code="MACAS", name="Macas")

    resp = _change(client, pre["id"], macas.id)
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["branch"]["id"] == macas.id
    assert data["branch"]["code"] == "MACAS"
    assert data["status"] == "draft"
    # Same plan: the branch is not part of what was computed.
    assert (
        data["optimization"]["optimizationHash"]
        == pre["optimization"]["optimizationHash"]
    )

    [row] = _branch_notes(db_session, pre["id"])
    assert row.from_status == row.to_status == "draft"
    assert row.note == "Sucursal cambiada: Casa Matriz (MATRIZ) → Macas (MACAS)"

    listed = client.get("/api/v1/preorders/", params={"branchId": macas.id}).json()
    assert [p["id"] for p in listed["data"]] == [pre["id"]]


def test_the_same_branch_changes_nothing(client, db_session):
    pre, _ = _quote(client)

    resp = _change(client, pre["id"], pre["branch"]["id"])
    assert resp.status_code == 200
    assert resp.json()["data"]["branch"]["id"] == pre["branch"]["id"]
    assert _branch_notes(db_session, pre["id"]) == []


def test_an_unknown_branch_is_404(client):
    pre, _ = _quote(client)
    assert _change(client, pre["id"], 9999).status_code == 404


def test_an_inactive_branch_is_refused(client, db_session):
    pre, _ = _quote(client)
    closed = _make_branch(db_session, code="CERR", name="Cerrada", active=False)

    resp = _change(client, pre["id"], closed.id)
    assert resp.status_code == 422
    assert resp.json()["errors"][0]["field"] == "branchId"
    assert db_session.get(PreOrderModel, pre["id"]).branch_id == pre["branch"]["id"]


def test_a_sent_quote_keeps_its_link_and_its_order_is_born_in_the_new_branch(
    client, db_session
):
    pre, _ = _quote(client)
    token = _link(client, pre["id"])["token"]
    macas = _make_branch(db_session, code="MACAS", name="Macas")

    resp = _change(client, pre["id"], macas.id)
    assert resp.status_code == 200
    assert resp.json()["data"]["status"] == "sent"

    assert client.get(f"/api/v1/public/review/{token}").status_code == 200
    assert client.post(f"/api/v1/public/review/{token}/confirm").status_code == 200
    order_id = client.get(f"/api/v1/preorders/{pre['id']}").json()["data"]["orderId"]
    assert db_session.get(OrderModel, order_id).branch_id == macas.id


def test_the_open_quote_cap_counts_it_in_the_target_branch(client, db_session):
    client.patch("/api/v1/settings/preorders", json={"maxOpenPreordersPerClient": 1})
    macas = _make_branch(db_session, code="MACAS", name="Macas")
    first = _create_client(client)
    board = _create_board(client)
    pre = client.post(
        "/api/v1/preorders/", json=_order_payload(first["id"], board["id"])
    ).json()["data"]
    there = _order_payload(first["id"], board["id"], width=500)
    there["branchId"] = macas.id
    assert client.post("/api/v1/preorders/", json=there).status_code == 201

    resp = _change(client, pre["id"], macas.id)
    assert resp.status_code == 422
    assert "abierta" in resp.json()["errors"][0]["message"]
    assert _branch_notes(db_session, pre["id"]) == []


def test_a_closed_quote_keeps_its_branch(client, db_session):
    pre, _ = _quote(client)
    macas = _make_branch(db_session, code="MACAS", name="Macas")
    db_session.get(PreOrderModel, pre["id"]).status = "rejected"
    db_session.commit()

    resp = _change(client, pre["id"], macas.id)
    assert resp.status_code == 422
    assert "ya no puede editarse" in resp.json()["errors"][0]["message"]


def test_the_shop_floor_cannot_change_the_branch(client, db_session):
    pre, _ = _quote(client)
    macas = _make_branch(db_session, code="MACAS", name="Macas")
    operator = _token_for(client, db_session, "operador")

    assert _change(client, pre["id"], macas.id, headers=operator).status_code == 403
