"""Unit: the bill's service lines counted off the cut list (``service_lines``).

What is load-bearing: the count itself (work was being given away), that a quote
saved with a hand-typed line is never billed twice, and that the seller's price
survives every recount.
"""

from types import SimpleNamespace

import pytest

from src.modules.optimizations.schemas import AdditionalServiceLine, Requirement
from src.modules.optimizations.service_lines import piece_quantities, with_piece_lines

HINGE, GROOVE, GLUE2, GLUE3, SAW = 1, 6, 3, 2, 5
SERVICES = {
    id: SimpleNamespace(name=name, price=price, charge_by=by, assembly_layers=layers)
    for id, name, price, by, layers in [
        (HINGE, "Abisagrado", 0.25, "count", None),
        (GROOVE, "RANURADO", 2.0, "piece", None),
        (GLUE2, "Ensamble 2 piezas", 5.0, "assembly", 2),
        (GLUE3, "Ensamble 3 piezas", 7.0, "assembly", 3),
        (SAW, "CORTE DE TABLERO", 1.0, "manual", None),
    ]
}


def _req(quantity=1, work=(), ens=None, **over) -> Requirement:
    return Requirement(
        priority=0,
        height=700,
        width=400,
        quantity=quantity,
        material_key="b1",
        work=[{"service_id": s, "text": t, "units": u} for s, t, u in work],
        assembly_code=ens,
        assembly_allowance=ens is not None,
        **over,
    )


def _line(service_id, quantity=1, price=9.0, from_pieces=False):
    return AdditionalServiceLine(
        service_id=service_id,
        name="x",
        unit_price=price,
        quantity=quantity,
        from_pieces=from_pieces,
    )


def _seen(lines):
    return [(x.service_id, x.quantity, x.unit_price, x.from_pieces) for x in lines]


@pytest.mark.parametrize(
    "rows, expected",
    [
        # ``2P (L)`` on 4 pieces, plus ``3P (C)`` on 2 more.
        (
            [_req(4, [(HINGE, "2P (L)", 2)]), _req(2, [(HINGE, "3P (C)", 3)])],
            {HINGE: 14},
        ),
        # A groove is per piece, whatever units came with it.
        ([_req(15, [(GROOVE, "RAN 3MM", 4)])], {GROOVE: 15}),
        # Two works on one row bill each its own service.
        (
            [_req(2, [(HINGE, "2P", 2), (GROOVE, "RAN", 1)])],
            {HINGE: 4, GROOVE: 2},
        ),
        # Two layers of 3 units are 3 assemblies, not 6; the code is normalized.
        ([_req(3, ens="E1"), _req(3, ens="e 1")], {GLUE2: 3}),
        ([_req(ens="E1"), _req(ens="E1"), _req(ens="E1")], {GLUE3: 1}),
        # Four layers: no service glues them.
        ([_req(ens="E1") for _ in range(4)], {}),
        # Work with no service, with one that is gone, with one billed by hand.
        ([_req(2, [(None, "FILO 45°", 1), (99, "Z", 1), (SAW, "C", 1)])], {}),
    ],
)
def test_what_the_pieces_bill(rows, expected):
    assert piece_quantities(rows, SERVICES) == expected


def test_a_code_from_before_the_assembly_rule_bills_nothing():
    old = Requirement(
        priority=0, height=1, width=1, material_key="b1", assembly_code="E1"
    )
    assert piece_quantities([old, old], SERVICES) == {}


def test_a_missing_line_is_added_at_the_catalog_price():
    lines = with_piece_lines([_line(SAW)], [_req(4, [(HINGE, "2P", 2)])], SERVICES)
    assert _seen(lines) == [(SAW, 1, 9.0, False), (HINGE, 8, 0.25, True)]
    assert lines[1].name == "Abisagrado"


def test_the_quantity_is_the_pieces_and_the_price_is_the_sellers():
    sent = [_line(HINGE, quantity=1, price=0.0, from_pieces=True)]
    lines = with_piece_lines(sent, [_req(4, [(HINGE, "2P", 2)])], SERVICES)
    assert _seen(lines) == [(HINGE, 8, 0.0, True)]


def test_a_line_typed_by_hand_becomes_the_pieces_one_instead_of_billing_twice():
    lines = with_piece_lines(
        [_line(GLUE2, quantity=1, price=3.75)],
        [_req(2, ens="E1"), _req(2, ens="E1")],
        SERVICES,
    )
    assert _seen(lines) == [(GLUE2, 2, 3.75, True)]


def test_a_second_line_of_the_service_is_the_sellers_own():
    rows = [_req(4, [(HINGE, "2P", 2)])]
    for sent in (
        [_line(HINGE, 5, from_pieces=True), _line(HINGE, 3)],
        [_line(HINGE, 3), _line(HINGE, 5, from_pieces=True)],
    ):
        lines = with_piece_lines(sent, rows, SERVICES)
        assert sorted(_seen(lines)) == [(HINGE, 3, 9.0, False), (HINGE, 8, 9.0, True)]


def test_the_line_goes_away_with_its_work():
    sent = [_line(HINGE, from_pieces=True), _line(SAW)]
    assert _seen(with_piece_lines(sent, [_req()], SERVICES)) == [(SAW, 1, 9.0, False)]


def test_with_nothing_on_the_pieces_the_lines_are_untouched():
    sent = [_line(HINGE, 3), _line(SAW), _line(None, 2)]
    assert with_piece_lines(sent, [_req()], SERVICES) == sent
