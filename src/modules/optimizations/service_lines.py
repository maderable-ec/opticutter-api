"""The bill's service lines that the pieces themselves carry.

A service with ``creates_work`` is written on the cut list, so its line on the
bill is counted off it: ``2P (L)`` on a row of 4 is 8 perforations, a groove on
15 pieces is 15, two layers under one Ens code are one assembly per unit. The
seller never types that quantity -- measured on the 977 confirmed quotes of
2026-12-30, 34 of the 42 with a hinging code billed fewer perforations than the
shop made, or none -- and only the price is theirs, 0 included.

Run when a quote is saved, never when it is read: a quote keeps the lines it was
saved with, and the order freezes those. The web's ``pieceServiceLines.ts`` is the
same function, for the preview.

Pure: no DB, no framework. ``services`` is any mapping of id to an object with
``name``, ``price``, ``charge_by`` and ``assembly_layers``.
"""

from collections import defaultdict
from typing import Dict, List, Mapping, Sequence

from src.modules.additional_services.model import ServiceCharge
from src.modules.optimizations.assembly import requirement_layers
from src.modules.optimizations.schemas import AdditionalServiceLine, Requirement


def piece_quantities(
    requirements: Sequence[Requirement], services: Mapping[int, object]
) -> Dict[int, int]:
    """``{service_id: quantity}`` the cut list carries, by first appearance.

    A work whose service is unknown (deleted), or never bills on its own, counts
    nothing. An assembly bills the service of its exact number of layers, once
    per unit: its layers share their quantity (``assembly_issues`` refuses the
    write otherwise).
    """
    out: Dict[int, int] = defaultdict(int)
    for r in requirements:
        for work in r.work:
            charge = getattr(services.get(work.service_id), "charge_by", None)
            if charge == ServiceCharge.count.value:
                out[work.service_id] += work.units * r.quantity
            elif charge == ServiceCharge.piece.value:
                out[work.service_id] += r.quantity
    by_layers = {
        s.assembly_layers: service_id
        for service_id, s in services.items()
        if s.charge_by == ServiceCharge.assembly.value
    }
    assemblies: Dict[str, List[int]] = defaultdict(list)
    for layer in requirement_layers(requirements):
        if layer.key is not None:
            assemblies[layer.key].append(layer.quantity)
    for quantities in assemblies.values():
        service_id = by_layers.get(len(quantities))
        if service_id is not None:
            out[service_id] += quantities[0]
    return dict(out)


def with_piece_lines(
    lines: Sequence[AdditionalServiceLine],
    requirements: Sequence[Requirement],
    services: Mapping[int, object],
) -> List[AdditionalServiceLine]:
    """``lines`` with the ones the pieces carry counted off the cut list.

    - A line already marked ``from_pieces`` keeps its place and its price, and
      takes today's quantity; it goes away with its work.
    - With none marked, the seller's own line of that service becomes it, price
      and all: a quote saved before the pieces billed themselves must not be
      billed twice.
    - With no line at all, one is added at the catalog's price.
    - Every other line is the seller's and is left alone, a second one of the
      same service included.
    """
    due = piece_quantities(requirements, services)
    marked = {line.service_id for line in lines if line.from_pieces}
    out: List[AdditionalServiceLine] = []
    for line in lines:
        service_id = line.service_id
        counted = service_id in due and (line.from_pieces or service_id not in marked)
        if counted:
            out.append(
                line.model_copy(
                    update={"quantity": due.pop(service_id), "from_pieces": True}
                )
            )
        elif not line.from_pieces:
            out.append(line)
    out.extend(
        AdditionalServiceLine(
            service_id=service_id,
            name=services[service_id].name,
            unit_price=services[service_id].price,
            quantity=quantity,
            from_pieces=True,
        )
        for service_id, quantity in due.items()
    )
    return out
