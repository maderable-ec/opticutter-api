import dataclasses
import hashlib
import json
import logging
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from fastapi import Depends
from sqlalchemy import func
from sqlalchemy.orm import Session

from src.cutting import (
    ENGINE_VERSION,
    BinSpec,
    CuttingLayout,
    CuttingParameters,
    ExactConfig,
    Piece,
    PlacedPiece,
    Rectangle,
    SearchBudget,
    exact_available,
)
from src.cutting.sheet_check import (
    Placement,
    leftover_extensions,
    placement_candidates,
    realize_sheet,
)
from src.modules.clients.model import ClientModel
from src.modules.optimizations.assembly import (
    AssemblyMismatchError,
    assembly_groups,
    assembly_issues,
    requirement_cut_sizes,
    requirement_layers,
)
from src.modules.optimizations.cut_rules import CutRules, rules_in_play
from src.modules.optimizations.engine_info import backend_name
from src.modules.optimizations.labels import (
    EDGE_NOTATION_BY_LENGTH,
    SPECIAL_SIDE_ORDER,
    edge_notation,
    length_changes_notation,
    payload_reads_by_length,
)
from src.modules.optimizations.layout_adjustments import (
    EDITING,
    LENIENT,
    STRICT,
    PoolSpec,
    RealizedPool,
    SheetBin,
    apply_layout_adjustments,
    group_by_pool,
    group_unplaced,
    placed_pieces,
    realize_adjustments,
    sheets_from_layouts,
    whole_offcut_rects,
)
from src.modules.optimizations.materials import MaterialResolver, ResolvedMaterial
from src.modules.optimizations.parallel import (
    PoolJob,
    PoolResult,
    run_pool_jobs,
    runs_in_process,
)
from src.modules.optimizations.patterns import (
    base_label,
    group_layouts,
    order_sheets,
    piece_instance_ids,
)
from src.modules.optimizations.pieces_spreadsheet import (
    board_label,
    build_pieces_template,
)
from src.modules.optimizations.price_levels import (
    apply_price_level,
    half_board_price,
    level_discount,
    price_at_level,
)
from src.modules.optimizations.pricing import build_pricing
from src.modules.optimizations.schemas import (
    WORKSHOP_CODE_FIELDS,
    AdjustedSheet,
    EdgeBandingSpec,
    EditablePiece,
    EditablePool,
    EditableSheet,
    LayoutCandidatesRequest,
    LayoutEvaluateResponse,
    OptimizeRequest,
    OptimizeResponse,
    PricingSummary,
    Requirement,
    SheetBinInfo,
    SpecialEdge,
)
from src.modules.optimizations.summary import build_materials_summary
from src.modules.optimizations.unplaced import (
    PoolGeometry,
    UnplacedPiecesError,
    explain_unplaced,
    format_mm,
    unplaced_message,
)
from src.modules.optimizations.whole_boards import apply_whole_boards
from src.modules.optimizations.workshop_codes import with_piece_workshop_codes
from src.modules.products.model import ProductModel, ProductType
from src.modules.products.service import ProductService
from src.modules.products.types.board import BoardSubtype, HalfBoardSplit
from src.modules.settings.service import SettingsService
from src.shared.cache import cache
from src.shared.config import config
from src.shared.database import get_db
from src.shared.exceptions import (
    BusinessRuleError,
    EntityNotFoundError,
    ValidationError,
)

logger = logging.getLogger(__name__)

# Edge relocation when a piece comes out rotated from the optimizer. Convention:
# 90° clockwise rotation (top→right→bottom→left→top). The optimizer only swaps
# width↔height, so we fix this convention to draw the edge band on the correct
# physical side of the already-rotated piece.
_CW_ROTATION = {"top": "right", "right": "bottom", "bottom": "left", "left": "top"}

# Inverse of the above: geometric side → the piece's own (nominal) side. Derived
# rather than written out, so the two can never disagree.
CCW_ROTATION = {v: k for k, v in _CW_ROTATION.items()}

# Canonical order the banded sides are listed in, whichever frame they're in.
_SIDE_ORDER = ("top", "bottom", "left", "right")


def _requirement_dump(requirement: Requirement) -> dict:
    """A requirement as the hash and the cached payload both see it.

    The workshop codes and works are always left out, ``special_edges`` whenever it is
    empty, ``hard_edge_cut`` while it is on and ``assembly_allowance`` while it
    is off -- the device ``skip_trim`` uses in ``_compute_hash``: a piece at
    those defaults dumps byte-identically to what it did before the fields
    existed, so the deploy invalidated no Redis entry. An opted-out piece
    carries ``hard_edge_cut: false`` into the payload, and a layer of an
    assembly ``assembly_allowance: true``, which is how the order freezes them.
    """
    exclude = {"work", *WORKSHOP_CODE_FIELDS}
    if not requirement.special_edges:
        exclude.add("special_edges")
    if requirement.hard_edge_cut:
        exclude.add("hard_edge_cut")
    if not requirement.assembly_allowance:
        exclude.add("assembly_allowance")
    return requirement.model_dump(mode="json", exclude=exclude)


def notation_reads_by_length(requirements: Sequence[Requirement]) -> bool:
    """Whether some row's notation reads otherwise now that ``L`` is the longer
    side (``labels.length_changes_notation``); each canto especial is told
    apart by its product, which is all the comparison needs of a tape."""
    return any(
        length_changes_notation(
            [s.value for s in r.edge_banding.sides] if r.edge_banding else [],
            [
                {"side": e.side.value, "alias": str(e.product_id)}
                for e in r.special_edges
            ],
            r.height,
            r.width,
        )
        for r in requirements
    )


def hashable_requirements(requirements: Sequence[Requirement]) -> List[dict]:
    """The requirements as the optimization hash sees them: without the codes.

    The workshop codes move no piece and no price, and editing one must not
    re-run a search that costs seconds with the client at the counter. Excluded
    rather than defaulted, which is also what keeps the canonical JSON of every
    quote byte-identical to the one this hash produced before the codes existed
    -- a new ``null`` key would have invalidated every Redis entry on deploy.
    The special edges ARE in (they move metres and money), but only when set.

    The assembly code is the one code that moves geometry (``assembly``): the
    rows sharing it are cut alike. What the hash keeps of it is which rows go
    together -- ``assembly_group``, an index by first appearance, only on the
    marked rows -- never the text, so renaming an assembly re-runs nothing.
    """
    groups = assembly_groups(requirement_layers(requirements))
    return [
        _requirement_dump(r)
        if group is None
        else {**_requirement_dump(r), "assembly_group": group}
        for r, group in zip(requirements, groups)
    ]


def _exact_config() -> ExactConfig:
    """Runtime settings of the CP-SAT endgame, as the search will actually see them.

    ``enabled`` folds in whether OR-Tools is importable at all, so the value that
    salts the cache hash describes the geometry this process can really produce:
    a deployment without the solver never serves — nor poisons — the cache
    entries of one that has it.
    """
    return ExactConfig(
        enabled=config.OPT_EXACT_ENABLED and exact_available(),
        max_pieces=config.OPT_EXACT_MAX_PIECES,
        max_calls=config.OPT_EXACT_MAX_CALLS,
        deterministic_time=config.OPT_EXACT_DETERMINISTIC_TIME,
        root_deterministic_time=config.OPT_EXACT_ROOT_DETERMINISTIC_TIME,
        root_patience=config.OPT_EXACT_ROOT_PATIENCE,
    )


def _editable_piece(piece: Piece, spec: PoolSpec) -> EditablePiece:
    """One instance as the editor gets it: the cut size it is placed at, and
    the size the seller typed (they differ only under a hard tape)."""
    original_height, original_width = spec.finals.get(
        piece.id, (piece.height, piece.width)
    )
    return EditablePiece(
        piece_id=piece.id,
        label=base_label(piece.id),
        width=piece.width,
        height=piece.height,
        original_width=original_width,
        original_height=original_height,
        can_rotate=piece.can_rotate,
    )


def edge_banding_salt(eb_products: Dict[int, ProductModel]) -> dict:
    """The per-product edge-banding signature that salts ``_compute_hash``.

    Three fields, and the two non-price ones are here because they are baked
    into what the documents PRINT (the ``2L1C CS CSH`` notation) without moving
    a millimetre of geometry: without them a catalog edit would stay invisible
    for a whole ``OPT_RESULT_TTL_SECONDS``. ``family`` is deliberately absent —
    it coordinates but is never printed.

    Extracted from ``_compute_hash`` so it can be pinned by a test. When ``alias``
    moved out of the ``attributes`` bag into a column of its own, this dict is
    the one place where that could have changed a cached quote: the digest is
    ``json.dumps(..., sort_keys=True)`` over it, so the same strings under the
    same keys must keep producing the same bytes. They do — the migration copies
    the alias verbatim — which is why no Redis entry was invalidated and why
    ``ENGINE_VERSION`` did not move.
    """
    return {
        str(pid): {
            "price": p.price,
            "band_type": (p.attributes or {}).get("bandType"),
            "alias": p.alias,
        }
        for pid, p in eb_products.items()
    }


def _material_label(material: ResolvedMaterial) -> str:
    """How the seller names a material: its product, its label, or its size."""
    return material.name or material.code or f"{material.width:g}×{material.height:g}"


def _sheet_bin(material: ResolvedMaterial, *, pooled: bool) -> SheetBin:
    """A material's whole sheet as a bin, with the supply the engine gives it.

    An offcut is a physical piece: finite, ``quantity`` or 1 of them, which is
    also how ``pool`` feeds a pooled one to the search whatever its source.
    """
    finite = pooled or material.is_finite
    return SheetBin(
        material_key=material.key,
        half_board=False,
        width=material.width,
        height=material.height,
        thickness=material.thickness,
        cost_per_unit=material.cost_per_unit,
        count=(material.quantity or 1) if finite else None,
        label=_material_label(material),
    )


@dataclass
class _Prepared:
    """A request resolved against the DB: what the search and the adjustments share."""

    requirements_by_key: Dict[str, List[Requirement]]
    cutting_params: CuttingParameters
    waste_factor: float
    half_board_markup_pct: float
    resolved: Dict[str, ResolvedMaterial]
    pools: Dict[str, List[ResolvedMaterial]]
    eb_products: Dict[int, ProductModel]
    optimization_hash: str
    # ``(height, width)`` the saw cuts for each requirement, parallel to
    # ``requirements_by_key``: worked out once over the WHOLE cut list, since
    # an assembly may span materials (``assembly``).
    cut_sizes: Dict[str, List[Tuple[int, int]]]
    # The cut rules some row is under, with the settings' values
    # (``cut_rules.rules_in_play``): in the hash, and in the payload.
    cut_rules: dict

    @property
    def pool_of(self) -> Dict[str, str]:
        """Material key -> the pool (anchor key) its sheets belong to."""
        out = {key: key for key in self.requirements_by_key}
        for anchor, offcuts in self.pools.items():
            for offcut in offcuts:
                out[offcut.key] = anchor
        return out

    @property
    def finite_keys(self) -> set:
        """Materials that are physical offcuts: not boards the client buys."""
        return {key for key, rm in self.resolved.items() if rm.is_finite}


def _codes_source(request: OptimizeRequest) -> Tuple[List[dict], Dict[str, str]]:
    """Where a live response reads its workshop codes from: the request's own
    cut list, and each material's anchor (a pooled retazo cuts its anchor's
    pieces), as ``with_piece_workshop_codes`` takes them."""
    return (
        [{**r.model_dump(), "work_text": r.work_text} for r in request.requirements],
        {m.key: getattr(m, "pool_key", None) or m.key for m in request.materials},
    )


def _payload_fields(
    payload: dict,
    requirements: Iterable[dict],
    anchor_of: Optional[Dict[str, str]] = None,
) -> dict:
    """The ``OptimizeResponse`` fields read straight off a computed payload.

    Shared by the live response and the frozen one, so an order's snapshot is
    served with exactly the fields a fresh computation would carry.

    The one thing laid on top is each placed piece's workshop codes, from the
    ``requirements`` the response answers: they never enter the payload
    (``WORKSHOP_CODE_FIELDS``), and the seller's diagram prints them under the
    canto the way the workshop canvas does -- with an assembly's ``MF`` under
    them. On ``layout_groups`` too, since that is what the diagram draws: each
    group's representative sheet gets its own pieces' codes.
    """
    groups = payload["layout_groups"]
    group_layouts = with_piece_workshop_codes(
        [g["layout"] for g in groups], requirements, anchor_of
    )
    return dict(
        variant=payload.get("variant", 0),
        total_boards_used=payload["total_boards_used"],
        total_boards_cost=payload["total_boards_cost"],
        total_edge_banding_cost=payload.get("total_edge_banding_cost", 0.0),
        total_cut_linear_m=payload.get("total_cut_linear_m", 0.0),
        total_edge_banding_linear_m=payload.get("total_edge_banding_linear_m", 0.0),
        layouts=with_piece_workshop_codes(payload["layouts"], requirements, anchor_of),
        materials_summary=payload["materials_summary"],
        edge_bandings_summary=payload.get("edge_bandings_summary"),
        layout_groups=[
            g if laid is g["layout"] else {**g, "layout": laid}
            for g, laid in zip(groups, group_layouts)
        ],
        layout_issues=payload.get("layout_issues") or [],
        adjustment_summary=payload.get("adjustment_summary"),
        layout_adjustments=payload.get("layout_adjustments"),
        edge_notation_by_length=payload_reads_by_length(payload),
    )


@dataclass
class _Computed:
    """One computation, with what the layout editor needs besides the payload."""

    payload: dict
    plan_hash: str
    base: dict
    prepared: _Prepared
    specs: Dict[str, PoolSpec] = field(default_factory=dict)
    realized: Dict[str, RealizedPool] = field(default_factory=dict)


class OptimizationService:
    """Orchestrates the cutting domain (``cutting``) and caches the result by hash.

    The computation is deterministic and ephemeral: it's cached by a hash of the
    inputs and is **not** persisted to the DB (the order is the durable source of
    truth). The hash is the identifier used to retrieve the result. The material
    is source-agnostic: a ``MaterialResolver`` translates catalog/offcut/manual into
    dimensions and cost before optimizing, so ``cutting`` only ever sees geometry.
    """

    def __init__(self, db: Session):
        self.db = db
        self.product_service = ProductService(db)
        self.material_resolver = MaterialResolver(db)
        self.settings_service = SettingsService(db)

    def cut_rules(self) -> CutRules:
        """The cut rules' millimetres, as the next computation will read them."""
        settings = self.settings_service.get_or_init()
        return CutRules(
            hard_edge_cut_mm=settings.hard_edge_cut_mm,
            assembly_allowance_mm=settings.assembly_allowance_mm,
        )

    def pieces_template(self) -> bytes:
        """The Excel template a seller hands to a client to write a cut list in.

        Built on every request: its Material list is today's active MDP boards,
        by name, as the web's import resolves them (``board_label``). Only MDP,
        by business decision: it is what a client orders cut; the rest of the
        catalog (MDF, OSB, plywood...) is still quoted, but the seller picks it.
        A board with no subtype (registered by hand) is left out too. Not a
        rule on the import: a client may still type another board, and the
        seller maps it there.
        """
        boards = (
            self.db.query(ProductModel.name, ProductModel.code)
            .filter(
                ProductModel.type == ProductType.BOARD.value,
                ProductModel.is_active.is_(True),
                # Lower-cased like the catalog listing's subtype filter.
                func.lower(ProductModel.attributes["subtype"].as_string())
                == BoardSubtype.MDP.value.lower(),
            )
            .order_by(ProductModel.name)
            .all()
        )
        return build_pieces_template([board_label(n, c) for n, c in boards])

    def optimize_response(
        self,
        request: OptimizeRequest,
        additional_services: list | None = None,
        mode: str = LENIENT,
    ) -> OptimizeResponse:
        """Computes (cache-first) and builds the ``POST /optimize`` response.

        The computation is client-agnostic: the client is only resolved (and
        validated) when the request carries a ``client_id``. Without it, the
        response is anonymous. ``additional_services`` (billed services, not cut
        geometry) are folded into the ``pricing`` block; the raw ``/optimize``
        endpoint passes none.
        """
        computed = self._compute(request, mode)
        return OptimizeResponse(
            **self._response_fields(computed, request, additional_services)
        )

    def _response_fields(
        self,
        computed: "_Computed",
        request: OptimizeRequest,
        additional_services: list | None,
    ) -> dict:
        payload = computed.payload
        client = None
        if request.client_id is not None:
            client = self.db.get(ClientModel, request.client_id)
            if client is None:
                raise EntityNotFoundError("Client", request.client_id)
        # ``compute`` already re-priced the marked boards at the requested level
        # (outside the geometry cache, so every level reuses the same cut plan),
        # leaving only the services and the tax to add on top.
        pricing = build_pricing(
            payload,
            request.price_level,
            additional_services,
            self.settings_service.get_tax_rate(),
        )
        return dict(
            id=None,
            client=client,
            optimization_hash=computed.plan_hash,
            **_payload_fields(payload, *_codes_source(request)),
            pricing=PricingSummary(**pricing),
            # Explained here, per response and never in the cache: the name, the
            # useful area and the reason are derived from the same pools the
            # search ran on, so the payload (and its hash) stay what they were.
            unplaced=self._explain_unplaced(computed),
        )

    @staticmethod
    def frozen_response(
        payload: dict,
        *,
        client: ClientModel | None,
        plan_hash: str | None,
        anchor_of: Optional[Dict[str, str]] = None,
    ) -> OptimizeResponse:
        """The response for a plan already frozen, such as an order's snapshot.

        Computes nothing and never touches the cache: the plan and the money are
        the ones stored with the payload (``pricing``). ``unplaced`` is empty
        because an order is only minted from a plan that cuts every piece. The
        workshop codes come off the snapshot's own requirements, which the order
        froze with them; ``anchor_of`` names a pooled retazo's anchor, since the
        payload does not keep ``pool_key``.
        """
        return OptimizeResponse(
            id=None,
            client=client,
            optimization_hash=plan_hash,
            **_payload_fields(payload, payload.get("requirements") or [], anchor_of),
            pricing=PricingSummary(**payload["pricing"]),
            unplaced=[],
        )

    def evaluate_layout(
        self, request: OptimizeRequest, additional_services: list | None = None
    ) -> LayoutEvaluateResponse:
        """The plan with the editor's working adjustment, and the editor's context.

        ``editing`` mode: a sheet that cannot be cut is refused (422, the reason
        in Spanish), but pieces may wait in the pending tray. Besides the usual
        response it carries, per pool, the working sheets IN THE ORDER THE EDITOR
        SENT THEM (so its indices hold across calls) with the layout derived for
        each, the pieces, what is pending and which sheet types can be added.
        Nothing is cached and nothing is written.
        """
        computed = self._compute(request, EDITING)
        prepared = computed.prepared
        specs = self._pool_specs(prepared)
        base_by_pool = group_by_pool(
            computed.base.get("layouts") or [],
            list(prepared.requirements_by_key),
            prepared.pool_of,
        )
        codes_source = _codes_source(request)
        pools = []
        for key, spec in specs.items():
            realized = computed.realized.get(key)
            if realized is not None:
                entries = realized.entries
            else:
                layouts = base_by_pool.get(key, [])
                entries = list(zip(sheets_from_layouts(layouts), layouts))
            # The editor draws these sheets, not the response's: they carry the
            # codes the same way, so the seller's canto and codes stay on screen
            # while pieces move.
            laid = with_piece_workshop_codes(
                [layout for _, layout in entries], *codes_source
            )
            on_sheets = {p.piece_id for sheet, _ in entries for p in sheet.pieces}
            used = Counter(sheet.material_key for sheet, _ in entries if sheet.pieces)
            pools.append(
                EditablePool(
                    pool_key=key,
                    label=spec.label.strip("«»"),
                    bins=[
                        SheetBinInfo(
                            material_key=b.material_key,
                            half_board=b.half_board,
                            width=b.width,
                            height=b.height,
                            cost_per_unit=b.cost_per_unit,
                            label=b.label,
                            remaining=(
                                None
                                if b.count is None
                                else max(0, b.count - used[b.material_key])
                            ),
                        )
                        for b in spec.bins.values()
                    ],
                    pieces=[
                        _editable_piece(piece, spec) for piece in spec.pieces.values()
                    ],
                    pending=[pid for pid in spec.pieces if pid not in on_sheets],
                    sheets=[
                        EditableSheet(**sheet.model_dump(), layout=layout)
                        for (sheet, _), layout in zip(entries, laid, strict=True)
                    ],
                    adjusted=realized is not None,
                    finite=spec.finite,
                )
            )
        return LayoutEvaluateResponse(
            **self._response_fields(computed, request, additional_services),
            pools=pools,
        )

    def layout_candidates(self, request: LayoutCandidatesRequest) -> dict:
        """Answers the editor's probe: where a piece fits, how far an offcut can
        grow, which sizes a sheet can take. Read-only; the plan is the cached one
        with the request's working adjustment for the probed pool.
        """
        prepared = self._prepare(request)
        probe = request.probe
        spec = self._pool_specs(prepared, [probe.pool_key]).get(probe.pool_key)
        if spec is None:
            raise ValidationError(
                f"El material «{probe.pool_key}» no está en la cotización",
                field="probe.poolKey",
            )
        pinned = next(
            (
                a
                for a in request.layout_adjustments or []
                if a.pool_key == spec.pool_key
            ),
            None,
        )
        if pinned is not None:
            sheets = pinned.sheets
        else:
            base = self._base_payload(request, prepared, time.perf_counter())
            sheets = sheets_from_layouts(
                group_by_pool(
                    base.get("layouts") or [],
                    list(prepared.requirements_by_key),
                    prepared.pool_of,
                ).get(spec.pool_key, [])
            )

        def sheet_at(index: int) -> Tuple[AdjustedSheet, SheetBin]:
            if not 0 <= index < len(sheets):
                raise ValidationError("La hoja no existe", field="probe.sheetIndex")
            sheet = sheets[index]
            sheet_bin = spec.bins.get((sheet.material_key, sheet.half_board))
            if sheet_bin is None:
                raise ValidationError(
                    "La hoja usa un tablero que ya no está disponible",
                    field="probe.sheetIndex",
                )
            return sheet, sheet_bin

        min_usable = config.OPT_MIN_USABLE_OFFCUT_MM
        if probe.kind == "piece":
            piece = spec.pieces.get(probe.piece_id)
            if piece is None:
                raise ValidationError(
                    f"La pieza «{probe.piece_id}» no está en el despiece",
                    field="probe.pieceId",
                )
            targets = (
                [probe.sheet_index]
                if probe.sheet_index is not None
                else range(len(sheets))
            )
            fits = []
            for index in targets:
                sheet, sheet_bin = sheet_at(index)
                placed = placed_pieces(sheet, spec)
                others = [pp for pp in placed if pp.piece.id != piece.id]
                here = next((pp for pp in placed if pp.piece.id == piece.id), None)
                placements, free = placement_candidates(
                    sheet_bin.material(),
                    others,
                    piece,
                    spec.params,
                    whole_offcut_rects(sheet),
                    first_only=probe.sheet_index is None,
                    # Back where it was must always work (see ``current``).
                    current=(Placement(here.x, here.y, here.rotated) if here else None),
                    min_usable_offcut=min_usable,
                )
                detailed = probe.sheet_index is not None
                fits.append(
                    {
                        "sheet_index": index,
                        "fits": any(not p.rotated for p in placements),
                        "fits_rotated": any(p.rotated for p in placements),
                        "positions": (
                            [
                                {
                                    "x": p.x,
                                    "y": p.y,
                                    "rotated": p.rotated,
                                    "uses_whole_offcuts": list(p.uses_whole_offcuts),
                                }
                                for p in placements
                            ]
                            if detailed
                            else []
                        ),
                        "free_rects": (
                            [
                                {
                                    "x": b[0],
                                    "y": b[1],
                                    "width": b[2] - b[0],
                                    "height": b[3] - b[1],
                                }
                                for b in free
                            ]
                            if detailed
                            else []
                        ),
                    }
                )
            return {"sheets": fits, "extensions": [], "conversions": []}

        sheet, sheet_bin = sheet_at(probe.sheet_index)
        if probe.kind == "leftover":
            extensions = leftover_extensions(
                sheet_bin.material(),
                placed_pieces(sheet, spec),
                spec.params,
                whole_offcut_rects(sheet),
                Rectangle(probe.x, probe.y, probe.width, probe.height),
                min_usable_offcut=min_usable,
            )
            return {
                "sheets": [],
                "extensions": [
                    {
                        "direction": direction,
                        "x": rect.x,
                        "y": rect.y,
                        "width": rect.width,
                        "height": rect.height,
                    }
                    for direction, rect in extensions
                ],
                "conversions": [],
            }
        return {
            "sheets": [],
            "extensions": [],
            "conversions": self._sheet_conversions(sheet, spec),
        }

    @staticmethod
    def _sheet_conversions(sheet: AdjustedSheet, spec: PoolSpec) -> List[dict]:
        """Which other size an anchor sheet can take with its pieces on it.

        A whole board can become the half when everything fits the half's own
        usable area — as it lies, or shifted into the other half, which is the
        same physical rip taken from the other side. A half can always try the
        whole board. Offcut sheets have no other size.
        """
        if sheet.material_key != spec.pool_key:
            return []
        current = spec.bins.get((spec.pool_key, sheet.half_board))
        target = spec.bins.get((spec.pool_key, not sheet.half_board))
        if current is None or target is None:
            return []
        shifts = [(0.0, 0.0)]
        if target.half_board:
            dx = current.width - target.width
            dy = current.height - target.height
            if dx > 1e-6 or dy > 1e-6:
                shifts.append((-dx, -dy))
        placed = placed_pieces(sheet, spec)
        whole = whole_offcut_rects(sheet)
        options = []
        for sx, sy in shifts:
            layout, _ = realize_sheet(
                target.material(),
                [
                    PlacedPiece(
                        piece=pp.piece,
                        x=pp.x + sx,
                        y=pp.y + sy,
                        width=pp.width,
                        height=pp.height,
                        rotated=pp.rotated,
                    )
                    for pp in placed
                ],
                spec.params,
                [Rectangle(r.x + sx, r.y + sy, r.width, r.height) for r in whole],
                min_usable_offcut=spec.min_usable_offcut,
            )
            if layout is not None:
                options.append(
                    {"half_board": target.half_board, "shift_x": sx, "shift_y": sy}
                )
        return options

    def validate_layout_adjustments(self, request: OptimizeRequest) -> None:
        """Refuses (422) a hand adjustment that does not hold: for writes.

        Checked against the inputs it is being saved with, sheet by sheet, and
        with no pending piece on a pool that can open another board.
        """
        if not request.layout_adjustments:
            return
        prepared = self._prepare(request)
        realize_adjustments(
            request.layout_adjustments, self._pool_specs(prepared), {}, STRICT
        )

    def prune_layout_adjustments(
        self, request: OptimizeRequest
    ) -> Optional[List[dict]]:
        """The stored adjustments that still hold against new inputs.

        For a quote whose cut list or materials changed without the seller
        touching the layout: the pools that no longer hold are dropped instead of
        failing the edit, the rest are kept as they were.
        """
        if not request.layout_adjustments:
            return None
        prepared = self._prepare(request)
        realized, _ = realize_adjustments(
            request.layout_adjustments, self._pool_specs(prepared), {}, LENIENT
        )
        kept = [
            a.model_dump(mode="json")
            for a in request.layout_adjustments
            if a.pool_key in realized
        ]
        return kept or None

    def compute(
        self,
        request: OptimizeRequest,
        mode: str = LENIENT,
        require_complete: bool = False,
    ) -> Tuple[dict, str]:
        """Computes (or retrieves from cache) the optimization result.

        Cache-first via a deterministic hash of the inputs (resolved materials +
        requirements + cutting parameters + edge-banding prices). Doesn't write to
        the DB: the orders module reuses it to freeze the snapshot without depending
        on the cache. Returns ``(payload, optimization_hash)``.

        The hand adjustments (``layout_adjustments``) are laid over the result
        after the cache, like the commercial flags; ``mode`` says how strictly
        (see ``layout_adjustments``). The hash returned is the plan's identity:
        the cache key, salted with the adjustments actually applied, so two
        orders that differ only by a hand adjustment are not deduplicated.

        ``require_complete`` is for the writes (a quote saved or sent, an order
        minted): a plan that leaves any piece uncut is refused with
        ``UnplacedPiecesError``, naming every piece, its board and why. Checked
        on the final plan, hand adjustments included, since a pending piece is
        just as uncut as one the engine could not place. An assembly that does
        not hold together (``assembly_issues``) is refused first, with
        ``AssemblyMismatchError``: it is read off the cut list alone, so no
        search runs for a write that cannot go through.

        Timed from here — before the cache lookup, not around the search — because
        the question the log has to answer is "why was that quote slow", and a
        Redis that has started failing open (``src/shared/cache.py`` swallows every
        ``RedisError``) turns every request into a cold compute without any other
        symptom.
        """
        if require_complete:
            issues = assembly_issues(requirement_layers(request.requirements))
            if issues:
                raise AssemblyMismatchError(" · ".join(issues))
        computed = self._compute(request, mode)
        if require_complete and computed.payload.get("unplaced"):
            raise UnplacedPiecesError(
                unplaced_message(self._explain_unplaced(computed))
            )
        return computed.payload, computed.plan_hash

    def _explain_unplaced(self, computed: "_Computed") -> List[dict]:
        """The payload's ``unplaced`` with each group's board, useful area and reason."""
        # ``get``, not ``[]``: a payload cached before this field existed is
        # still served for a whole OPT_RESULT_TTL_SECONDS after the deploy.
        unplaced = computed.payload.get("unplaced") or []
        if not unplaced:
            return []
        return explain_unplaced(
            unplaced, self._pool_geometry(computed.prepared, set(computed.realized))
        )

    def _pool_geometry(
        self, prepared: "_Prepared", adjusted: set
    ) -> Dict[str, PoolGeometry]:
        """Per pool, the sheets and trims its pieces were packed under.

        Read off the objects the search got: the anchor plus its pooled offcuts,
        and ``_pool_params``, so ``skipTrim`` counts exactly as it did there.
        ``adjusted`` names the pools a hand adjustment was laid over.
        """
        out: Dict[str, PoolGeometry] = {}
        for key, requirements in prepared.requirements_by_key.items():
            anchor = prepared.resolved[key]
            params = self._pool_params(anchor, prepared.cutting_params)
            sheets = [anchor, *(prepared.pools.get(key) or ())]
            kind = "retazo" if anchor.is_finite else "tablero"
            out[key] = PoolGeometry(
                name=anchor.name
                or anchor.code
                or f"{kind} {format_mm(anchor.height)}×{format_mm(anchor.width)} mm",
                sheets=tuple((m.height, m.width) for m in sheets),
                trims=(
                    params.top_trim,
                    params.bottom_trim,
                    params.left_trim,
                    params.right_trim,
                ),
                # At the CUT size, the one ``unplaced`` is measured at.
                rotatable=frozenset(
                    cut
                    for r, cut in zip(requirements, prepared.cut_sizes[key])
                    if r.can_rotate
                ),
                adjusted=key in adjusted,
            )
        return out

    def _compute(self, request: OptimizeRequest, mode: str) -> "_Computed":
        started = time.perf_counter()
        prepared = self._prepare(request)
        base = self._base_payload(request, prepared, started)
        return self._finish(base, request, prepared, mode)

    def _prepare(self, request: OptimizeRequest) -> "_Prepared":
        """Everything the search and the adjustments share, resolved once.

        The only part that touches the DB (settings, catalog, tapacantos), so it
        runs in the parent before anything crosses a process boundary.
        """
        if not request.requirements:
            raise ValidationError("La lista de piezas no puede estar vacía")

        requirements_by_key = self._group_requirements_by_material_key(
            request.requirements
        )

        settings = self.settings_service.get_or_init()
        cutting_params = CuttingParameters(
            kerf=settings.kerf,
            top_trim=settings.top_trim,
            bottom_trim=settings.bottom_trim,
            left_trim=settings.left_trim,
            right_trim=settings.right_trim,
        )
        waste_factor = settings.edge_banding_waste_factor
        half_board_markup_pct = settings.half_board_markup_pct
        rules = self.cut_rules()

        # Resolves only the materials actually referenced into dimensions+cost,
        # agnostic of source (catalog/offcut/manual). This is the only point that
        # knows about the catalog; ``cutting`` only ever sees geometry.
        materials_by_key = {m.key: m for m in request.materials}
        resolved: Dict[str, ResolvedMaterial] = {
            key: self.material_resolver.resolve(materials_by_key[key])
            for key in requirements_by_key
        }

        # Pooled offcuts: extra finite stock attached to a referenced catalog
        # board via ``pool_key``. Resolved and added to ``resolved`` so they feed
        # the hash, the materials summary and the order mapping; grouped by the
        # catalog key they supplement so the pool solver can consume them.
        pools: Dict[str, List[ResolvedMaterial]] = defaultdict(list)
        for material in request.materials:
            pool_key = getattr(material, "pool_key", None)
            if pool_key is None or pool_key not in resolved:
                continue
            rm = self.material_resolver.resolve(material)
            resolved[material.key] = rm
            pools[pool_key].append(rm)

        eb_products = self._resolve_edge_banding_products(request.requirements)
        # Grouped exactly as ``_group_requirements_by_material_key`` groups the
        # requirements (by key, in request order), so each list runs parallel.
        cut_sizes: Dict[str, List[Tuple[int, int]]] = defaultdict(list)
        for req, cut in zip(
            request.requirements,
            requirement_cut_sizes(request.requirements, eb_products, rules),
        ):
            cut_sizes[req.material_key].append(cut)
        cut_rules = rules_in_play(request.requirements, eb_products, rules)

        optimization_hash = self._compute_hash(
            request,
            cutting_params,
            resolved,
            eb_products,
            waste_factor,
            half_board_markup_pct,
            cut_rules,
        )
        return _Prepared(
            requirements_by_key=requirements_by_key,
            cutting_params=cutting_params,
            waste_factor=waste_factor,
            half_board_markup_pct=half_board_markup_pct,
            resolved=resolved,
            pools=pools,
            eb_products=eb_products,
            optimization_hash=optimization_hash,
            cut_sizes=cut_sizes,
            cut_rules=cut_rules,
        )

    def _base_payload(
        self, request: OptimizeRequest, prepared: "_Prepared", started: float
    ) -> dict:
        """The optimizer's own plan: from the cache, or searched and cached."""
        requirements_by_key = prepared.requirements_by_key
        resolved = prepared.resolved
        optimization_hash = prepared.optimization_hash

        cached = cache.get_json(optimization_hash)
        if cached is not None:
            self._log_compute(optimization_hash, started, hit=True, jobs=(), results=())
            return cached

        exact_config = _exact_config()

        # The pools are independent, so the request should cost the MAX over its
        # materials rather than the sum. Three phases, and the split is what keeps
        # it safe: (a) build every job in the parent — cheap, pure, and the only
        # place that may touch the DB; (b) run them, in processes or in-process;
        # (c) recombine. Order is preserved *structurally* (one pass builds both
        # lists, ``zip`` pairs them again) rather than restored from completion
        # order, because ``_build_result_payload`` flattens ``results`` in order
        # and the payload is cached under a hash of the inputs.
        jobs: List[PoolJob] = []
        maps: List[Tuple[Dict[str, EdgeBandingSpec], Dict[str, float]]] = []
        finals: List[Dict[str, Tuple[int, int]]] = []
        for key, reqs in requirements_by_key.items():
            pieces, edge_map, net_map, pool_finals = self._build_pieces(
                reqs, prepared.cut_sizes[key]
            )
            if not pieces:
                # Raised here so no domain error ever crosses a process boundary.
                raise ValidationError("La lista de piezas no puede estar vacía")
            jobs.append(
                PoolJob(
                    material_key=key,
                    pieces=tuple(pieces),
                    material=resolved[key],
                    # Pooled offcuts: extra finite stock for this catalog board.
                    offcuts=tuple(prepared.pools.get(key) or ()),
                    cutting_params=self._pool_params(
                        resolved[key], prepared.cutting_params
                    ),
                    half_spec=self._half_spec(
                        resolved[key], prepared.half_board_markup_pct
                    ),
                    budget=SearchBudget.scaled(
                        len(pieces),
                        tries_per_board=config.OPT_TRIES_PER_BOARD,
                        iterations=config.OPT_SEARCH_ITERATIONS,
                    ),
                    seed=request.variant,
                    exact_config=exact_config,
                    min_usable_offcut=config.OPT_MIN_USABLE_OFFCUT_MM,
                )
            )
            # The edge/net maps stay in the parent: cheap to build, pure, and the
            # optimizer has no use for them.
            maps.append((edge_map, net_map))
            finals.append(pool_finals)

        pool_results = run_pool_jobs(jobs)
        results = [
            (edge_map, net_map, pool_finals, pool.layouts)
            for (edge_map, net_map), pool_finals, pool in zip(
                maps, finals, pool_results
            )
        ]

        payload = self._build_result_payload(
            request,
            results,
            resolved,
            prepared.eb_products,
            prepared.waste_factor,
            self._build_unplaced(jobs, pool_results, finals),
            prepared.cut_rules,
        )
        # Cached BEFORE the overrides: Redis has to hold the canonical payload
        # for this hash, or the next request with the flag off would be served a
        # whole board nobody asked for, for a whole OPT_RESULT_TTL_SECONDS.
        cache.set_json(optimization_hash, payload)
        self._log_compute(
            optimization_hash, started, hit=False, jobs=jobs, results=pool_results
        )
        return payload

    @staticmethod
    def _pool_params(
        anchor: ResolvedMaterial, cutting_params: CuttingParameters
    ) -> CuttingParameters:
        """The cutting parameters one pool is packed (and checked) under.

        ``skipTrim`` is the one cutting parameter the seller sets per job. One
        ``CuttingParameters`` per pool is all it takes: ``PoolJob`` already
        carries its own, and ``_optimize_job`` hands that same object to the
        anchor, to every attached offcut and to the consolidation pass — which is
        why the flag covers the whole group without ``src/cutting/`` (or the Rust
        kernel) learning about it. A hand-adjusted sheet is checked under the
        very same object, from here.
        """
        if not anchor.skip_trim:
            return cutting_params
        return dataclasses.replace(
            cutting_params,
            top_trim=0.0,
            bottom_trim=0.0,
            left_trim=0.0,
            right_trim=0.0,
        )

    def _finish(
        self,
        base: dict,
        request: OptimizeRequest,
        prepared: "_Prepared",
        mode: str,
    ) -> "_Computed":
        """Lays the hand adjustments, then the commercial flags, over the plan.

        The ORDER is the point: the adjustments decide which sheets exist, and
        every commercial pass after them (the level, ``wholeBoard``, the
        discount) prices sheets — so they have to be priced as adjusted.
        """
        adjustments = request.layout_adjustments or []
        specs = self._pool_specs(prepared) if adjustments else {}
        adjusted, realized, _ = apply_layout_adjustments(
            base,
            adjustments,
            specs,
            list(prepared.requirements_by_key),
            prepared.pool_of,
            prepared.finite_keys,
            mode,
        )
        payload = self._apply_commercial_overrides(adjusted, request, prepared.resolved)
        plan_hash = prepared.optimization_hash
        if realized:
            reference = self._apply_commercial_overrides(
                base, request, prepared.resolved
            )
            payload = {
                **payload,
                "adjustment_summary": {
                    "moved_pieces": sum(
                        1
                        for layout in payload["layouts"]
                        for p in layout.get("placed_pieces") or []
                        if p.get("adjusted")
                    ),
                    "boards_delta": payload["total_boards_used"]
                    - reference["total_boards_used"],
                    "board_cost_delta": round(
                        payload["total_boards_cost"] - reference["total_boards_cost"],
                        2,
                    ),
                    "whole_offcuts": sum(
                        1
                        for layout in payload["layouts"]
                        for r in layout.get("remainders") or []
                        if r.get("kept_whole")
                    ),
                },
            }
            applied = json.dumps(
                payload["layout_adjustments"], sort_keys=True, separators=(",", ":")
            )
            plan_hash = hashlib.sha256(
                f"{prepared.optimization_hash}:{applied}".encode("utf-8")
            ).hexdigest()
        return _Computed(
            payload=payload,
            plan_hash=plan_hash,
            base=base,
            prepared=prepared,
            specs=specs,
            realized=realized,
        )

    def _pool_specs(
        self, prepared: "_Prepared", keys: Optional[Iterable[str]] = None
    ) -> Dict[str, PoolSpec]:
        """What a hand-adjusted pool is checked against, per pool.

        Built from the objects ``_base_payload`` hands the engine — the same
        instance ids, the same per-pool ``CuttingParameters``, the same half-board
        spec and offcut supply — so a sheet the seller arranged is held to the
        constraints the search packed it under, and nothing else.
        """
        specs: Dict[str, PoolSpec] = {}
        for key in keys if keys is not None else prepared.requirements_by_key:
            reqs = prepared.requirements_by_key.get(key)
            if not reqs:
                continue
            pieces, edge_map, net_map, finals = self._build_pieces(
                reqs, prepared.cut_sizes[key]
            )
            anchor = prepared.resolved[key]
            bins: Dict[Tuple[str, bool], SheetBin] = {
                (key, False): _sheet_bin(anchor, pooled=False)
            }
            half = self._half_spec(anchor, prepared.half_board_markup_pct)
            if half is not None:
                bins[(key, True)] = SheetBin(
                    material_key=key,
                    half_board=True,
                    width=half.width,
                    height=half.height,
                    thickness=half.thickness,
                    cost_per_unit=half.cost_per_unit,
                    count=None,
                    label=f"{_material_label(anchor)} (medio tablero)",
                )
            for offcut in prepared.pools.get(key) or ():
                bins[(offcut.key, False)] = _sheet_bin(offcut, pooled=True)

            def serialize(layout, edge_map=edge_map, net_map=net_map, finals=finals):
                return self._serialize_layout(
                    layout, edge_map, net_map, prepared.eb_products, finals
                )

            specs[key] = PoolSpec(
                pool_key=key,
                label=f"«{_material_label(anchor)}»",
                pieces={piece.id: piece for piece in pieces},
                params=self._pool_params(anchor, prepared.cutting_params),
                bins=bins,
                finite=anchor.is_finite,
                serialize=serialize,
                min_usable_offcut=config.OPT_MIN_USABLE_OFFCUT_MM,
                finals=finals,
            )
        return specs

    @staticmethod
    def _apply_commercial_overrides(
        payload: dict,
        request: OptimizeRequest,
        resolved: Dict[str, ResolvedMaterial],
    ) -> dict:
        """Reshapes the cached plan for the flags that live outside the hash.

        Applied on BOTH paths (cache hit and cold compute) through this single
        helper so the two can't drift, and after ``_log_compute`` so a bug here
        can never break the log's promise that it never fails a quote. Two
        passes that move money, and the ORDER MATTERS: the price level first,
        because ``apply_whole_boards`` reads a material's ``cost_per_unit`` as
        the whole sheet's price when it promotes a half, and that has to already
        be the level's price. Then the discount, which moves nothing and only
        measures what those two did.

        A half board is billed off the LIST price at every level (see
        ``price_levels``), so the only half that ever sees a level here is one
        the client took whole — which by then is a full sheet.

        ``resolved`` carries the levels (never serialized into the payload, so
        they can't go stale behind the cache); the tax is added afterwards, by
        ``build_pricing`` over the summary these rebuilt.
        """
        leveled = request.leveled_material_keys
        # Resolved once: what these boards are billed at and what they would have
        # been billed at are the same selection read two ways, and a predicate
        # written twice is how the level and its discount would drift apart.
        marked = {
            key: material
            for key, material in resolved.items()
            if material.is_catalog and key in leveled
        }
        level_prices = {
            key: price_at_level(
                material.cost_per_unit,
                material.price_2,
                material.price_3,
                request.price_level,
            )
            for key, material in marked.items()
        }
        payload = apply_price_level(payload, level_prices)
        payload = apply_whole_boards(payload, request.whole_board_material_keys)

        # Informative, and measured LAST: the promotion above re-bills a half
        # sheet as a whole board at the level's price, so the discount on a
        # board the client took whole is only visible once the plan is final.
        # A copy rather than a key written in place, because on the cache-hit
        # path both passes above return the very object they were handed when
        # they are no-ops. The cache was written before any of this, so the key
        # never reaches Redis.
        discount = level_discount(
            payload,
            {key: material.cost_per_unit for key, material in marked.items()},
        )
        if not discount:
            return payload
        return {**payload, "price_level_discount": discount}

    def _log_compute(
        self,
        optimization_hash: str,
        started: float,
        *,
        hit: bool,
        jobs: Sequence[PoolJob],
        results: Sequence[PoolResult],
    ) -> None:
        """One greppable line per optimization: where the time went, and why.

        Emitted on both the cache hit and the cold compute, because the ratio
        between them is the first thing worth knowing when quotes get slow — a
        collapsed hit rate and a genuinely heavier job look identical from the
        outside, and only one of them is fixed by touching the engine.

        Level is INFO normally and WARNING past ``OPT_SLOW_LOG_SECONDS``:
        production runs at ``LOG_LEVEL=WARNING``, so the slow tail has to raise
        its own level or it is never seen. Never let this raise — a broken log
        line must not fail a computed quote.
        """
        try:
            elapsed = time.perf_counter() - started
            pools = " ".join(
                f"{job.material_key}={len(job.pieces)}pzs/{result.seconds:.1f}s"
                for job, result in zip(jobs, results)
            )
            threshold = config.OPT_SLOW_LOG_SECONDS
            slow = threshold > 0 and elapsed >= threshold
            logger.log(
                logging.WARNING if slow else logging.INFO,
                "optimize %s cache=%s pools=%d path=%s backend=%s %.2fs%s",
                optimization_hash[:12],
                "hit" if hit else "miss",
                len(jobs),
                "-" if hit else ("in-process" if runs_in_process(jobs) else "pool"),
                backend_name(),
                elapsed,
                f" · {pools}" if pools else "",
            )
        except Exception:  # noqa: BLE001 - observability must never break a quote
            logger.debug("could not log the optimization timing", exc_info=True)

    def _resolve_edge_banding_products(
        self, requirements: List[Requirement]
    ) -> Dict[int, ProductModel]:
        """Resolves and validates the edge-banding products referenced by the pieces.

        Same contract as board validation: 404 if it doesn't exist, business rule
        error if the product isn't of type ``edge_banding``.
        """
        eb_products: Dict[int, ProductModel] = {}
        for req in requirements:
            # The auto tape and every canto especial get the same check: a
            # special edge's product is just as able to be a board by mistake.
            pids = [req.edge_banding.product_id] if req.edge_banding else []
            pids += [e.product_id for e in req.special_edges]
            for pid in pids:
                # Geometry-only edge banding (no product): contributes length but
                # isn't resolved or charged until a product is assigned at
                # quoting time.
                if pid is None or pid in eb_products:
                    continue
                product = self.product_service.get(pid)
                if product is None:
                    raise EntityNotFoundError("Product", pid)
                if product.type != ProductType.EDGE_BANDING.value:
                    raise BusinessRuleError(
                        f"El producto {product.code} no es un tapacanto"
                    )
                eb_products[pid] = product
        return eb_products

    def _compute_hash(
        self,
        request: OptimizeRequest,
        cutting_params: CuttingParameters,
        resolved: Dict[str, ResolvedMaterial],
        eb_products: Dict[int, ProductModel],
        waste_factor: float,
        half_board_markup_pct: float,
        cut_rules: dict,
    ) -> str:
        """Deterministic sha256 hash of the inputs that affect the result.

        Doesn't include ``client_id`` (the computation doesn't depend on the
        client); order dedupe does combine ``client_id`` with this hash. Computed
        over the resolved materials (source, dimensions and cost), the
        requirements, the cutting parameters and the edge bandings, so the
        cache is invalidated whenever any of them changes.

        The edge-banding signature covers price **and** the attributes frozen
        into the payload (band type, alias): they don't move the geometry, but
        they're baked into the notation the PDFs print, so a catalog edit that
        isn't in the hash would stay invisible for a whole
        ``OPT_RESULT_TTL_SECONDS`` — exactly during the setup pass when those
        fields get edited.
        """
        materials = {
            key: {
                "source": rm.source,
                "width": rm.width,
                "height": rm.height,
                "thickness": rm.thickness,
                "cost_per_unit": rm.cost_per_unit,
                "product_id": rm.product_id,
                "quantity": rm.quantity,
                "pool_key": rm.pool_key,
                "fill_order": rm.fill_order.value,
                # Emitted ONLY when set, so the canonical JSON of every quote
                # that trims normally stays byte-identical to the one this hash
                # produced before the flag existed — a new key with a ``False``
                # value would invalidate every entry in Redis on deploy for a
                # geometry that did not move. ``ENGINE_VERSION`` stays put for
                # the same reason.
                **({"skip_trim": True} if rm.skip_trim else {}),
                # Same device, same reason: only a board whose half board is
                # gone or is now ripped along the other axis emits this, so
                # every quote on an MDP/MDF — and every inline material, which
                # never had a half — hashes byte-identically to what this
                # produced before the policy existed and keeps reading its
                # Redis entry. It is in the hash at all (rather than riding an
                # ``ENGINE_VERSION`` bump) because the policy is read from the
                # catalog: correcting a product's subtype has to show up on the
                # next quote, not after ``OPT_RESULT_TTL_SECONDS``.
                **(
                    {"half_split": rm.half_split.value}
                    if rm.is_catalog and rm.half_split is not HalfBoardSplit.LONG_SIDE
                    else {}
                ),
            }
            for key, rm in resolved.items()
        }
        edge_bandings = edge_banding_salt(eb_products)
        digest_input = {
            "materials": materials,
            "requirements": hashable_requirements(request.requirements),
            "params": {
                "kerf": cutting_params.kerf,
                "top_trim": cutting_params.top_trim,
                "bottom_trim": cutting_params.bottom_trim,
                "left_trim": cutting_params.left_trim,
                "right_trim": cutting_params.right_trim,
                "edge_banding_waste_factor": waste_factor,
                "half_board_markup_pct": half_board_markup_pct,
                # Anything that changes the produced geometry must invalidate
                # cached results: the engine version, the search budget knobs
                # and the alternative-solution seed.
                "engine_version": ENGINE_VERSION,
                "tries_per_board": config.OPT_TRIES_PER_BOARD,
                "search_iterations": config.OPT_SEARCH_ITERATIONS,
                "exact": dataclasses.asdict(_exact_config()),
                "variant": request.variant,
                # Never moves a piece or a board, but it does decide the cut
                # tree and therefore the leftovers this payload reports.
                "min_usable_offcut": config.OPT_MIN_USABLE_OFFCUT_MM,
                # The cut rules (``cut_rules``: the hard tape's millimetres, the
                # assembly's allowance) move the geometry, and their values are
                # settings. The tapes, their band types and which rows go
                # together are already in (the requirements and the salt); the
                # values go in ONLY for the rules some row is under, like
                # ``skip_trim``: every quote with no hard tape and no marked row
                # keeps its canonical JSON and its Redis entry, and
                # ``ENGINE_VERSION`` stays put, since no hashed input changes its
                # plan. A quote saved before the rule, whatever its codes, has
                # no marked row.
                **cut_rules,
                # The ``L`` of the notation is the pair of sides along the
                # LONGER measure (``labels.long_sides``), and the payload bakes
                # the notation into every placed piece. It used to be the pair
                # along the height, so a quote cached before that reads such a
                # row the old way. Only a quote with a row the two readings
                # write differently emits this (``notation_reads_by_length``),
                # like ``skip_trim``: every other quote keeps its canonical JSON
                # and its Redis entry, and ``ENGINE_VERSION`` stays put, since
                # no piece moves.
                **(
                    {"edge_notation": EDGE_NOTATION_BY_LENGTH}
                    if notation_reads_by_length(request.requirements)
                    else {}
                ),
            },
            "edge_bandings": edge_bandings,
        }
        canonical = json.dumps(digest_input, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _group_requirements_by_material_key(
        self, requirements: List[Requirement]
    ) -> Dict[str, List[Requirement]]:
        """Groups the requirements by the key of the material to optimize."""
        requirements_by_key = defaultdict(list)
        for req in requirements:
            requirements_by_key[req.material_key].append(req)
        return requirements_by_key

    @staticmethod
    def _half_spec(
        material: ResolvedMaterial, half_board_markup_pct: float
    ) -> Optional[BinSpec]:
        """Half-board bin for a catalog material (``None`` when there is none).

        The single place the half board's geometry is built. Handing it to the
        search as a cheaper sibling bin makes the half an optimization objective
        instead of a post-hoc billing check — and it is also what keeps the
        engine out of this decision entirely: ``src/cutting/`` re-packs against
        whatever spec it is given and never derives one, so both the axis and
        the "this material has no half" case are settled here.

        Which axis (and whether there is a half at all) is the material's own
        policy, ``ResolvedMaterial.half_split``, derived from the product's
        subtype: a cut parallel to the largo halves the width (what every board
        used to do), one parallel to the lado corto halves the height, and the
        materials the shop only sells whole get ``None``.

        The price is the same either way — half the sheet is half the sheet —
        ``price/2 * (1 + markup)``.
        """
        if not material.is_catalog:
            return None
        if material.half_split is HalfBoardSplit.SHORT_SIDE:
            width, height = material.width, material.height / 2.0
        elif material.half_split is HalfBoardSplit.LONG_SIDE:
            width, height = material.width / 2.0, material.height
        else:
            return None
        return BinSpec(
            key=material.key,
            width=width,
            height=height,
            thickness=material.thickness,
            cost_per_unit=half_board_price(
                material.cost_per_unit, half_board_markup_pct
            ),
            half_board=True,
        )

    def _build_pieces(
        self, reqs: List[Requirement], cuts: Sequence[Tuple[int, int]]
    ) -> Tuple[
        List[Piece],
        Dict[str, Requirement],
        Dict[str, float],
        Dict[str, Tuple[int, int]],
    ]:
        """Expands the requirements into domain pieces with a unique id per instance.

        The piece id is the identity used to attribute edge banding and length to
        each placed piece, so it **must** be unique: two distinct requirements with
        the same label (e.g. several "Puerta" with different edge banding) no longer
        collapse into a single entry. A ``#N`` suffix is added when a base label has
        more than one physical instance in the group — whether from ``quantity > 1``
        or repeated labels — unifying both cases under a single rule (previously the
        optimizer only suffixed the ``quantity > 1`` case). Returns
        ``(pieces, edge_map, net_map)`` with the maps indexed by that unique id; the
        net length is per instance (``width`` for ``top/bottom``, ``height`` for
        ``left/right``, independent of rotation), not multiplied by quantity.
        ``edge_map`` holds the whole requirement of every banded piece, since
        its banding is two fields (``edge_banding`` + ``special_edges``).

        The piece is built at its CUT size (``cuts``, parallel to ``reqs``,
        from ``_Prepared.cut_sizes``): the final size the seller typed, short
        per side with a hard tape (``hard_edges.cut_size``) and large on each
        measure for a layer of an assembly (``assembly``), by the settings'
        millimetres (``cut_rules``), which is what the engine packs and the
        editor checks. The net length stays the final
        one -- the tape covers the finished edge. ``finals`` maps the id of
        every piece whose cut differs to its final ``(height, width)``, for
        whatever shows the piece as it was ordered.
        """
        pieces: List[Piece] = []
        edge_map: Dict[str, Requirement] = {}
        net_map: Dict[str, float] = {}
        finals: Dict[str, Tuple[int, int]] = {}
        for i, uid in piece_instance_ids([(p.label, p.quantity) for p in reqs]):
            p = reqs[i]
            height, width = cuts[i]
            if (height, width) != (p.height, p.width):
                finals[uid] = (p.height, p.width)
            try:
                pieces.append(
                    Piece(
                        id=uid,
                        width=width,
                        height=height,
                        quantity=1,
                        can_rotate=p.can_rotate,
                        priority=p.priority,
                    )
                )
            except ValueError as e:
                raise ValidationError(f"Pieza {i} tiene valores inválidos: {e}")
            if p.edge_banding is not None or p.special_edges:
                edge_map[uid] = p
                net_map[uid] = sum(p.side_length(side) for side in p.side_products())
        return pieces, edge_map, net_map, finals

    def _geometric_edges(
        self,
        spec: Optional[EdgeBandingSpec],
        eb_products: Dict[int, ProductModel],
        rotated: bool,
        special: Sequence[SpecialEdge] = (),
        height: Optional[int] = None,
        width: Optional[int] = None,
    ) -> dict:
        """Translates the nominal sides to the geometric sides of the drawn piece.

        Not rotated: identity. Rotated: the optimizer only swaps width↔height (a
        bounding box, with no sense of rotation direction), so we adopt the
        convention of a 90° clockwise turn and relocate each edge band
        (``_CW_ROTATION``). A pure rotation is always physically realizable, so
        asymmetric edge banding doesn't prevent rotation: the sides are simply
        swapped.

        Both frames ship: ``sides`` is the drawn one (paint the band on the right
        physical edge) and ``nominal_sides`` the piece's own (the one the
        requested measurements and the ``L``/``C`` notation refer to). A consumer
        that shows a piece as the client ordered it wants the latter — deriving
        it from ``sides`` means re-implementing this rotation convention.
        ``height``/``width`` are the piece's final measures, which decide which
        pair of sides the notation calls ``L`` (``labels.long_sides``).

        Cantos especiales (``special``) add their sides to both frames, and each
        one ships in ``special`` with its own product fields, since a side can
        carry a tape the rest of the piece does not. The top-level product
        fields keep describing the AUTO tape, and go ``None`` when every one of
        its sides went special. With no special edge the dict is exactly the
        one this produced before they existed -- same keys, same order.
        """
        turn = _CW_ROTATION.get if rotated else (lambda s: s)
        auto = {s.value for s in spec.sides} if spec is not None else set()
        taken = {e.side.value for e in special}
        nominal = auto | taken
        sides = {turn(s) for s in nominal}
        geo = [s for s in _SIDE_ORDER if s in sides]
        pid = spec.product_id if spec is not None and auto - taken else None
        product = eb_products.get(pid)
        attrs = (product.attributes if product else None) or {}
        special_edges = [
            self._special_edge(e, eb_products, turn(e.side.value))
            for e in sorted(
                special, key=lambda e: SPECIAL_SIDE_ORDER.index(e.side.value)
            )
        ]
        edges = {
            "sides": geo,
            "nominal_sides": [s for s in _SIDE_ORDER if s in nominal],
            "product_id": pid,
            "code": product.code if product else None,
            "color": attrs.get("color"),
            # Canonical type (``Soft``/``Hard``) to differentiate the band in the
            # diagram (soft = solid, hard = hatched). ``None`` in older snapshots.
            "band_type": attrs.get("bandType"),
            # Short alias (``CSH``) so the workshop tells two banded designs
            # apart. ``None`` when the product has no alias configured, and when
            # there is no product at all (geometry-only banding, ``pid is None``)
            # — hence the guard rather than a bare ``product.alias``.
            # Independent of the family, which stays the coordination key.
            "alias": (product.alias if product else None),
            # Workshop notation computed from the NOMINAL sides (stable under
            # rotation); ``geo`` is only used to draw the bands on the right side.
            # ``attributes`` is persisted in camelCase → ``bandType``; the alias
            # is a column of its own (the sync rewrites the bag wholesale, so it
            # could not survive there).
            "notation": edge_notation(
                auto,
                attrs.get("bandType"),
                (product.alias if product else None),
                # The notation speaks the piece's own frame, like ``auto``.
                [{**e, "side": e["nominal_side"]} for e in special_edges],
                height=height,
                width=width,
            ),
        }
        if special_edges:
            edges["special"] = special_edges
        return edges

    @staticmethod
    def _special_edge(
        edge: SpecialEdge, eb_products: Dict[int, ProductModel], geometric_side: str
    ) -> dict:
        """One canto especial of a placed piece, in both frames and with its tape.

        Carries the same product fields as the top level of ``edges`` (see
        ``_geometric_edges``) so a consumer reads a side's tape the same way
        whether it is the auto one or not.
        """
        product = eb_products.get(edge.product_id)
        attrs = (product.attributes if product else None) or {}
        return {
            "side": geometric_side,
            "nominal_side": edge.side.value,
            "product_id": edge.product_id,
            "code": product.code if product else None,
            "color": attrs.get("color"),
            "band_type": attrs.get("bandType"),
            "alias": (product.alias if product else None),
        }

    def _enrich_layout_pieces(
        self,
        layout_dict: dict,
        edge_map: Dict[str, Requirement],
        eb_products: Dict[int, ProductModel],
        finals: Optional[Dict[str, Tuple[int, int]]] = None,
    ) -> None:
        """Adds ``edges`` (geometric banded sides) to each placed piece.

        ``edge_map`` is indexed by the piece's unique id (see ``_build_pieces``), so
        the lookup uses the exact ``piece_id`` of the placed piece.

        A piece placed at a cut size other than its final one (a hard tape, a
        layer of an assembly) would echo the cut in ``original_width``/
        ``original_height``: they are set back to the size the seller typed
        (``finals``), which is what every consumer reads them as (the label,
        the hover, the review, the ``MF`` under an assembly code).
        ``width``/``height`` stay the cut. Every other piece comes out exactly
        as before.
        """
        finals = finals or {}
        for placed in layout_dict.get("placed_pieces", []):
            piece_id = str(placed.get("piece_id", ""))
            final = finals.get(piece_id)
            if final is not None:
                placed["original_height"] = float(final[0])
                placed["original_width"] = float(final[1])
            req = edge_map.get(piece_id)
            if req is None:
                continue
            placed["edges"] = self._geometric_edges(
                req.edge_banding,
                eb_products,
                bool(placed.get("rotated")),
                req.special_edges,
                req.height,
                req.width,
            )

    def _build_edge_bandings_summary(
        self,
        requirements: List[Requirement],
        eb_products: Dict[int, ProductModel],
        waste_factor: float,
    ) -> Tuple[List[dict], float]:
        """Aggregates edge-banding length by type and returns ``(summary, total)``.

        The net length is the sum of the banded sides (``width`` for
        ``top/bottom``, ``height`` for ``left/right``) times the quantity; it's
        independent of rotation. The configured waste factor is applied and the
        result is billed exactly (net + waste), with no rounding up to a whole
        meter.

        Each side is billed to the tape it actually gets (``side_products``: a
        canto especial wins on its side), grouped per product within the piece
        before multiplying by the quantity -- for a piece with no special edge
        that is one group, summed in the same order as always, so its rows
        come out identical.
        """
        waste = waste_factor
        net_mm: Dict[Optional[int], float] = defaultdict(float)
        for req in requirements:
            per_piece: Dict[Optional[int], int] = defaultdict(int)
            for side, pid in req.side_products().items():
                per_piece[pid] += req.side_length(side)
            for pid, mm in per_piece.items():
                net_mm[pid] += mm * req.quantity

        summary: List[dict] = []
        total_cost = 0.0
        for pid, mm in net_mm.items():
            # ``pid is None`` = geometry-only edge banding: length is reported but
            # without product identity or price (pending assignment at quoting time).
            product = eb_products.get(pid)
            attrs = (product.attributes if product else None) or {}
            price = product.price if product else 0.0
            net_m = mm / 1000.0
            billed = round(net_m * (1 + waste), 2)
            cost = round(billed * price, 2)
            total_cost += cost
            summary.append(
                {
                    "product_id": pid,
                    "product_code": product.code if product else None,
                    "product_name": product.name if product else None,
                    "thickness": attrs.get("thickness"),
                    "color": attrs.get("color"),
                    "band_type": attrs.get("bandType"),
                    "alias": (product.alias if product else None),
                    "net_linear_m": round(net_m, 2),
                    "linear_m": billed,
                    "billed_linear_m": billed,
                    "price_per_m": price,
                    "total_cost": cost,
                }
            )
        return summary, round(total_cost, 2)

    @staticmethod
    def _dump_requirement(
        req: Requirement,
        resolved: Dict[str, ResolvedMaterial],
        eb_products: Dict[int, ProductModel],
    ) -> dict:
        """Dumps a requirement to the payload with the edge-banding display attributes.

        ``product_code`` carries the material's label (catalog code, or
        name/key for inline sources) that the documents show in the "Tablero"
        column. ``band_type`` and ``alias`` live in the product's attributes,
        not in the ``EdgeBandingSpec``; they're injected here so the documents can
        build the edge notation (``2L1C CS CSH``) without re-resolving the
        product at render time. Each canto especial gets the same two fields,
        and ``special_edges`` is present only when the piece has one.
        """
        rm = resolved.get(req.material_key)
        material_label = (rm.code or rm.name) if rm else None
        data = {
            # The workshop codes never enter the cached payload: they are not
            # in the hash, so a cache hit would hand back another request's.
            # The order adds its own (``OrderService.create``).
            **_requirement_dump(req),
            "product_code": material_label or req.material_key,
            "product_name": (rm.name if rm else None),
        }
        if req.edge_banding is not None and data.get("edge_banding"):
            product = eb_products.get(req.edge_banding.product_id)
            attrs = (product.attributes if product else None) or {}
            # ``attributes`` is persisted in camelCase → ``bandType``; the alias
            # is its own column.
            data["edge_banding"]["band_type"] = attrs.get("bandType")
            data["edge_banding"]["alias"] = product.alias if product else None
        for edge in data.get("special_edges") or []:
            product = eb_products.get(edge["product_id"])
            attrs = (product.attributes if product else None) or {}
            edge["band_type"] = attrs.get("bandType")
            edge["alias"] = product.alias if product else None
        return data

    @staticmethod
    def _build_unplaced(
        jobs: Sequence[PoolJob],
        results: Sequence[PoolResult],
        finals: Sequence[Dict[str, Tuple[int, int]]],
    ) -> List[dict]:
        """Pieces no sheet could hold, grouped by size (``group_unplaced``).

        Almost always empty: only a pool of finite offcuts can actually run out
        of material. A catalog-anchored quote lands here only for a piece larger
        than the board itself — which used to vanish from the plan in silence.
        ``finals`` runs parallel to ``jobs`` (``_build_pieces`` of each pool).
        """
        out: List[dict] = []
        for job, result, pool_finals in zip(jobs, results, finals):
            out.extend(group_unplaced(job.material_key, result.unplaced, pool_finals))
        return out

    def _serialize_layout(
        self,
        layout: CuttingLayout,
        edge_map: Dict[str, Requirement],
        net_map: Dict[str, float],
        eb_products: Dict[int, ProductModel],
        finals: Optional[Dict[str, Tuple[int, int]]] = None,
    ) -> dict:
        """One sheet as the payload carries it: geometry, edges and its metrics.

        The single serializer for a sheet, whether the engine or the seller laid
        it out: the cut metres come off its cuts (saw travel) and the edge-banding
        metres off the net length of the pieces on it. ``finals`` as
        ``_build_pieces`` returns it.
        """
        layout_dict = layout.to_dict()
        if edge_map or finals:
            self._enrich_layout_pieces(layout_dict, edge_map, eb_products, finals)
        eb_mm = sum(
            net_map.get(str(p.get("piece_id", "")), 0.0)
            for p in layout_dict.get("placed_pieces", [])
        )
        stats = layout_dict["statistics"]
        stats["cut_linear_m"] = round(layout.cut_length / 1000.0, 2)
        stats["edge_banding_linear_m"] = round(eb_mm / 1000.0, 2)
        return layout_dict

    def _build_result_payload(
        self,
        request: OptimizeRequest,
        results: List[
            Tuple[
                Dict[str, EdgeBandingSpec],
                Dict[str, float],
                Dict[str, Tuple[int, int]],
                List[CuttingLayout],
            ]
        ],
        resolved: Dict[str, ResolvedMaterial],
        eb_products: Dict[int, ProductModel],
        waste_factor: float,
        unplaced: Optional[List[dict]] = None,
        cut_rules: Optional[dict] = None,
    ) -> dict:
        """Builds the cacheable/serializable payload for the optimization result.

        Same keys consumed by ``documents`` and the order snapshot. ``results``
        groups by material as ``(edge_map, net_map, finals, layouts)`` (maps
        indexed by the unique piece id from ``_build_pieces``) to enrich each
        placed piece with its banded sides, length and final size without id
        collisions.

        ``cut_rules`` (``cut_rules.rules_in_play``, the same dict the hash keys
        on) is what the plan was cut with, for the PDF's legend and the order's
        export; absent when no row is under either rule, so such a payload is
        byte-identical to what it always was.

        ``edge_notation`` marks a plan with some row that reads ``L`` by length
        otherwise than by height (the same test the hash keys on). It is what
        lets an order frozen before the rule keep printing what the shop read:
        whatever rebuilds a notation from a payload's sides reads by length
        only on a marked one (``labels.payload_reads_by_length``). Absent
        everywhere the two readings agree, so such a payload is byte-identical.
        """
        all_layouts = [layout for *_, layouts in results for layout in layouts]

        # "Boards used" is what the client BUYS, so it counts catalog boards and
        # manual measurements. An offcut is material somebody already owns —
        # whether it hangs off a board or anchors its own pool — and telling a
        # client he used four tableros when he walked in with his own retazos is
        # wrong on the document. The cost is a separate question and is summed
        # over EVERY sheet: a client's retazo is free by definition (the schema
        # coerces its cost to 0) and a workshop retazo with a price is billed the
        # same wherever it sits. The previous rule keyed on ``pool_key``, which
        # counted a standalone retazo as a board AND let a priced pooled one
        # through for free.
        def _is_purchased_board(layout: CuttingLayout) -> bool:
            rm = resolved.get(layout.material.id)
            return rm is None or not rm.is_finite

        total_boards_used = sum(1 for lay in all_layouts if _is_purchased_board(lay))
        total_boards_cost = sum(layout.material.cost_per_unit for layout in all_layouts)

        # Per-sheet metrics (cut = saw travel; edge banding = net length of the
        # placed pieces) accumulated into overall totals. Injected into the layout
        # statistics before ``group_layouts`` so deduplicated patterns inherit them.
        layout_dicts: List[dict] = []
        total_cut_linear_m = 0.0
        total_edge_banding_linear_m = 0.0
        for edge_map, net_map, finals, layouts in results:
            # Each `results` entry is one material's pool, so ordering inside
            # the loop puts a material's half board last without interleaving
            # two materials. See `order_sheets`.
            for layout in order_sheets(layouts):
                layout_dict = self._serialize_layout(
                    layout, edge_map, net_map, eb_products, finals
                )
                stats = layout_dict["statistics"]
                total_cut_linear_m += stats["cut_linear_m"]
                total_edge_banding_linear_m += stats["edge_banding_linear_m"]
                layout_dicts.append(layout_dict)

        edge_bandings_summary, total_edge_banding_cost = (
            self._build_edge_bandings_summary(
                request.requirements, eb_products, waste_factor
            )
        )
        # Serialized once: the payload carries them AND the summary aggregates
        # over them (``build_materials_summary`` reads dicts so it can also run
        # after a cache read, where no ``CuttingLayout`` exists).
        material_dicts = [rm.to_dict() for rm in resolved.values()]
        return {
            "variant": request.variant,
            "total_boards_used": total_boards_used,
            "total_boards_cost": total_boards_cost,
            "total_edge_banding_cost": total_edge_banding_cost,
            "total_cut_linear_m": round(total_cut_linear_m, 2),
            "total_edge_banding_linear_m": round(total_edge_banding_linear_m, 2),
            "materials": material_dicts,
            "requirements": [
                self._dump_requirement(r, resolved, eb_products)
                for r in request.requirements
            ],
            "layouts": layout_dicts,
            "materials_summary": build_materials_summary(layout_dicts, material_dicts),
            "edge_bandings_summary": edge_bandings_summary,
            "layout_groups": group_layouts(layout_dicts),
            "unplaced": unplaced or [],
            **({"cut_rules": cut_rules} if cut_rules else {}),
            **(
                {"edge_notation": EDGE_NOTATION_BY_LENGTH}
                if notation_reads_by_length(request.requirements)
                else {}
            ),
        }


def optimization_service(db: Session = Depends(get_db)) -> OptimizationService:
    """``OptimizationService`` provider for route injection."""
    return OptimizationService(db)
