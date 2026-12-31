from datetime import datetime
from typing import List, Literal, Optional

from pydantic import Field, model_validator

from src.modules.branches.schemas import BranchRefResponse
from src.modules.clients.schemas import ClientResponse
from src.modules.optimizations.pricing import gross_price
from src.modules.optimizations.schemas import (
    AdditionalServiceLine,
    CutSegment,
    LayoutAdjustment,
    MaterialInput,
    Remainder,
    Requirement,
    validate_material_graph,
)
from src.modules.orders.model import (
    ActivityStatus,
    ActivityType,
    OrderStatus,
    PauseReason,
    PaymentMethod,
)
from src.modules.orders.production import ActivityLiveState, LiveState
from src.shared.schemas import CamelModel


class OrderCreate(CamelModel):
    """Create an order: same shape as ``OptimizeRequest`` + metadata."""

    materials: List[MaterialInput] = Field(
        ...,
        min_length=1,
        description="Available materials (stock): catalog boards, offcuts or manual",
    )
    requirements: List[Requirement] = Field(
        ..., min_length=1, description="Cut list to optimize and freeze into the order"
    )
    additional_services: List[AdditionalServiceLine] = Field(
        default_factory=list,
        description="Billed additional services to freeze (inherited from the pre-order)",
    )
    client_id: int = Field(..., description="Client ID placing the order")
    branch_id: Optional[int] = Field(
        default=None,
        description="Owning branch (inherited from the pre-order on confirmation)",
    )
    price_level: int = Field(
        default=1,
        ge=1,
        le=3,
        description="Catalog price level to bill the marked boards at (1 = list)",
    )
    variant: int = Field(
        default=0,
        ge=0,
        le=1000,
        description=(
            "Alternative-solution seed to use when recomputing and freezing the "
            "snapshot. Inherited from the pre-order on confirmation."
        ),
    )
    layout_adjustments: Optional[List[LayoutAdjustment]] = Field(
        default=None,
        description=(
            "The seller's hand adjustments to the plan, inherited from the "
            "pre-order: the snapshot freezes the adjusted plan."
        ),
    )
    notes: Optional[str] = Field(default=None, max_length=512)
    source: Optional[str] = Field(default="web", max_length=32)
    status: Literal[OrderStatus.confirmed] = Field(
        default=OrderStatus.confirmed,
        description=(
            "Born status: the order is born 'confirmed'. The client's prior review "
            "(formerly 'quoted') now lives in the pre-order."
        ),
    )

    @model_validator(mode="after")
    def _validate_material_refs(self) -> "OrderCreate":
        """Same graph rules as ``OptimizeRequest``: this snapshot is recomputed."""
        validate_material_graph(self.materials, self.requirements)
        return self


class OrderPaymentInput(CamelModel):
    """Payment method (informational only), registered when moving to ``queued``.

    An order can be paid with several methods at once; the method used is
    inferred from which amount is > 0. Doesn't affect pricing or the order's billing.
    """

    cash_amount: Optional[float] = Field(
        default=None, ge=0, description="Amount paid in cash"
    )
    transfer_amount: Optional[float] = Field(
        default=None, ge=0, description="Amount paid by bank transfer"
    )
    credit_amount: Optional[float] = Field(
        default=None, ge=0, description="Amount paid on credit"
    )


class OrderPaymentCreate(CamelModel):
    """Money received after the sale, against the order's credit.

    Cash and transfer only: credit is what is owed, not a way of paying it. At
    least one amount > 0, and together no more than the balance.
    """

    cash_amount: Optional[float] = Field(
        default=None, ge=0, description="Amount received in cash"
    )
    transfer_amount: Optional[float] = Field(
        default=None, ge=0, description="Amount received by bank transfer"
    )
    note: Optional[str] = Field(
        default=None, max_length=255, description="Reference or comment"
    )


class OrderPaymentVoid(CamelModel):
    """Voids a payment registered by mistake. The row stays, with who and why."""

    reason: str = Field(..., min_length=1, max_length=255)


class OrderPaymentResponse(CamelModel):
    """One payment received after the sale."""

    id: int
    method: PaymentMethod
    amount: float
    paid_at: datetime
    note: Optional[str] = None
    received_by: Optional[int] = Field(
        default=None, description="User id who registered it"
    )
    received_by_label: Optional[str] = Field(
        default=None, description="Frozen name of who registered it"
    )
    voided_at: Optional[datetime] = Field(
        default=None, description="Set when the payment was voided: it no longer counts"
    )
    voided_by_label: Optional[str] = None
    void_reason: Optional[str] = None


class OrderStatusUpdate(CamelModel):
    """Requested state transition."""

    status: OrderStatus = Field(..., description="Target status to transition to")
    note: Optional[str] = Field(default=None, max_length=512)
    payment: Optional[OrderPaymentInput] = Field(
        default=None,
        description=(
            "Moving from 'confirmed' to 'queued': the payment method (cash / bank "
            "transfer / credit), required, at least one amount > 0. Moving to "
            "'dispatched': what the client pays of the credit on delivery (cash "
            "and/or transfer, optional, never more than the balance); if a "
            "balance remains, 'note' is required"
        ),
    )
    external_invoice_id: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=64,
        description=(
            "Invoice ID issued by the external billing provider. Required when "
            "moving from 'confirmed' to 'queued', unless the order already "
            "carries one. Same field as PATCH /orders/{id}/invoice"
        ),
    )


class OrderInvoiceUpdate(CamelModel):
    """Associates the invoice ID issued by the external billing provider."""

    external_invoice_id: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description="Invoice ID assigned by the external billing provider",
    )


class OrderBranchUpdate(CamelModel):
    """Reassigns the order to another branch (load rebalancing on saturation)."""

    branch_id: int = Field(..., description="Target branch to move the order to")
    note: Optional[str] = Field(default=None, max_length=512)


class OrderClientUpdate(CamelModel):
    """Corrects the client of a ``confirmed`` order (raised for the wrong one)."""

    client_id: int = Field(..., description="The client the order belongs to")
    note: Optional[str] = Field(
        default=None,
        max_length=512,
        description="Why it changed; lands in the order's history",
    )


class OrderPriorityUpdate(CamelModel):
    """Marks (or unmarks) the order for priority attention on the workshop board."""

    is_priority: bool = Field(
        ..., description="True puts the order at the head of the shop-floor board"
    )
    note: Optional[str] = Field(
        default=None,
        max_length=512,
        description="Why it was prioritized; lands in the order's history",
    )


class OrderExportLine(CamelModel):
    """Invoice line for the external provider (billed by product)."""

    description: str = Field(..., description="Human-readable line description")
    product_code: Optional[str] = None
    quantity: float = Field(
        ..., description="Units charged (linear meters for edge banding)"
    )
    unit_price: float
    line_total: float


class OrderExportResponse(CamelModel):
    """Neutral billing document: consumed by the billing provider."""

    order_code: Optional[str] = None
    status: OrderStatus
    issued_at: datetime = Field(..., description="When the order was frozen/confirmed")
    currency: str
    client: ClientResponse
    lines: List[OrderExportLine]
    subtotal: float = Field(
        ..., description="Net sum of the lines (boards + edge banding + services)"
    )
    price_level: int = Field(default=1, description="Frozen catalog price level")
    tax_rate: float = Field(default=0.0, description="Frozen tax rate (0.15 = 15%)")
    tax_amount: float = Field(default=0.0)
    total: float = Field(..., description="Subtotal plus tax")
    external_invoice_id: Optional[str] = None


class OrderLineResponse(CamelModel):
    id: int
    product_id: Optional[int] = None  # null if the material isn't from the catalog
    product_code: Optional[str] = None
    product_name: Optional[str] = None
    quantity: float = Field(
        ...,
        description=(
            "Units charged: boards for tableros, exact linear meters "
            "(net + waste factor, not rounded) for edge banding"
        ),
    )
    unit_price_snapshot: float
    line_total: float
    unit_price_with_tax: Optional[float] = Field(
        default=None,
        description=(
            "unit_price_snapshot with the order's frozen tax rate (filled by "
            "OrderResponse). Informative: the order's tax is rounded once on the "
            "subtotal, so the lines with tax can drift a cent from the total"
        ),
    )
    line_total_with_tax: Optional[float] = Field(
        default=None,
        description="line_total with the order's frozen tax rate (see above)",
    )
    avg_efficiency: Optional[float] = None
    total_area_m2: Optional[float] = None
    linear_m: Optional[float] = Field(
        default=None, description="Exact linear meters (incl. waste) for edge banding"
    )
    half_board: bool = Field(
        default=False, description="True if this board line was charged as a half board"
    )


class OrderPieceResponse(CamelModel):
    id: int
    material_key: Optional[str] = Field(
        default=None,
        description="Material this piece is cut from, as the optimization keys "
        "it. The only identity that survives a non-catalog material or two "
        "pools of the same board; NULL only on an order whose snapshot the "
        "backfill could not read",
    )
    product_id: Optional[int] = None  # null if the material isn't from the catalog
    product_code: Optional[str] = None
    product_name: Optional[str] = None
    label: Optional[str] = None
    height: int
    width: int
    quantity: int
    priority: int
    can_rotate: bool
    edges: Optional[dict] = Field(
        default=None, description="Edge banding spec (nominal sides + product)"
    )
    work_text: Optional[str] = Field(
        default=None, description="Workshop work, as the shop reads it (null = none)"
    )
    hinging_code: Optional[str] = Field(
        default=None, description="Abisagrado: workshop code (null = no such work)"
    )
    grooving_code: Optional[str] = Field(
        default=None, description="Ranurado: workshop code (null = no such work)"
    )
    assembly_code: Optional[str] = Field(
        default=None, description="Ensamble: workshop code (null = no such work)"
    )
    division_code: Optional[str] = Field(
        default=None, description="División: workshop code (null = no such work)"
    )


class OrderStatusHistoryResponse(CamelModel):
    id: int
    from_status: Optional[OrderStatus] = None
    to_status: OrderStatus
    actor: Optional[str] = Field(
        default=None, description="Actor type: staff | client | system"
    )
    actor_user_id: Optional[int] = Field(
        default=None, description="Staff user id (null for client/system)"
    )
    actor_label: Optional[str] = Field(
        default=None, description="Frozen actor name at the time of the action"
    )
    note: Optional[str] = None
    created_at: datetime


class CuttingProgress(CamelModel):
    """Cutting progress: pieces cut out of the total."""

    cut_pieces: int
    total_pieces: int


class ActivityPauseRequest(CamelModel):
    """Pauses an activity in progress, with the reason it cannot go on."""

    reason: PauseReason = Field(
        ...,
        description="One of the activity's ``pauseReasons``: no_boards | "
        "no_edge_banding | machine_failure | waiting_for_pieces. A reason that "
        "cannot stop THIS activity, or waiting for pieces with none owed, is a "
        "422 on ``reason``",
    )
    note: Optional[str] = Field(default=None, max_length=255)


class ActivityPauseResponse(CamelModel):
    """One pause of an activity. ``ended_at`` null: the pause in force."""

    id: int
    reason: PauseReason
    note: Optional[str] = None
    started_at: datetime
    started_by_label: Optional[str] = None
    ended_at: Optional[datetime] = None
    ended_by_label: Optional[str] = None


class OrderActivityResponse(CamelModel):
    """One activity of an order in process, with its clocks and its own progress.

    ``progress`` counts the pieces of THIS activity's set (every piece for the
    cut, the banded ones for the banding, the ones carrying a workshop code for
    the additional work), so
    the card can say how many are missing before the activity may close. It is
    optional because the order detail serializes these rows straight from the
    table; see the field.
    """

    type: ActivityType
    status: ActivityStatus
    ready_at: Optional[datetime] = Field(
        default=None,
        description="When the activity stopped being BLOCKED: the order reached "
        "the queue (cut) or the first piece of its set was cut (banding, "
        "additional). NULL while nobody is allowed to work yet -- which is the "
        "right answer, not missing data, so a pending clock never runs against "
        "somebody who could not have started",
    )
    started_at: Optional[datetime] = None
    started_by: Optional[int] = Field(
        default=None, description="User id who started it (null while pending)"
    )
    started_by_label: Optional[str] = Field(
        default=None, description="Frozen name of who started it"
    )
    finished_at: Optional[datetime] = None
    finished_by: Optional[int] = Field(
        default=None, description="User id who finished it"
    )
    finished_by_label: Optional[str] = Field(
        default=None, description="Frozen name of who finished it"
    )
    paused_at: Optional[datetime] = Field(
        default=None,
        description="Since when the activity is paused. NULL: not paused. The "
        "status stays 'in_progress' while paused; no piece can be marked and the "
        "activity cannot be finished until it is resumed",
    )
    pause_reason: Optional[PauseReason] = Field(
        default=None, description="Why it is paused (null when it is not)"
    )
    pauses: List[ActivityPauseResponse] = Field(
        default_factory=list, description="Every pause registered, oldest first"
    )
    pause_reasons: Optional[List[PauseReason]] = Field(
        default=None,
        description="The reasons THIS activity may pause for right now, in the "
        "order to offer them: what can stop it, less 'waiting_for_pieces' once "
        "no piece is owed to it. Filled where ``progress`` is (it is read off "
        "the same counts); NULL on the order detail",
    )
    progress: Optional[CuttingProgress] = Field(
        default=None,
        description="Cut pieces out of the total among THIS activity's pieces: "
        "every piece for cut, the banded ones for banding, the ones carrying a "
        "workshop code for additional. Filled "
        "by the three shop-floor surfaces (board, cutting plan, activity result), "
        "which is where it is the gate signal; NULL on the order detail, whose "
        "rows are serialized straight from the table and would each cost a count",
    )


class OrderResponse(CamelModel):
    id: int
    code: Optional[str] = None
    client: ClientResponse = Field(..., description="Client information")
    branch: BranchRefResponse = Field(..., description="Owning branch")
    status: OrderStatus
    currency: str
    subtotal: float = Field(
        ..., description="Net sum (boards + edge banding + services)"
    )
    price_level: int = Field(default=1, description="Frozen catalog price level")
    tax_rate: float = Field(default=0.0, description="Frozen tax rate (0.15 = 15%)")
    tax_amount: float = Field(default=0.0)
    additional_services: List[AdditionalServiceLine] = Field(
        default_factory=list,
        description="Frozen additional-service lines (unit price tax-included)",
    )
    additional_services_total: float = Field(
        default=0.0, description="Frozen NET sum of the additional services"
    )
    total: float = Field(..., description="Subtotal plus tax")
    total_boards_used: int
    optimization_hash: str
    external_invoice_id: Optional[str] = None
    source: Optional[str] = None
    notes: Optional[str] = None
    preorder_id: Optional[int] = Field(
        default=None,
        description="Quote this order was born from (null if it has none)",
    )
    preorder_code: Optional[str] = Field(
        default=None,
        description="Code of that quote, so the link can be labelled without a "
        "second request",
    )
    is_priority: bool = Field(
        default=False,
        description="Priority attention: the workshop board lists it first",
    )
    created_at: datetime
    created_by: Optional[int] = Field(
        default=None,
        description="The seller the order belongs to: who raised the quote",
    )
    created_by_name: Optional[str] = Field(
        default=None,
        description="That seller's name; null when the user is gone",
    )
    confirmed_at: Optional[datetime] = None
    status_changed_at: Optional[datetime] = Field(
        default=None,
        description="When the order entered its CURRENT status -- the clock the "
        "listing shows under the badge. Not moved by marking the order as "
        "priority or reassigning its branch (neither is a status change)",
    )
    queued_at: Optional[datetime] = Field(
        default=None,
        description="When the order entered the production queue (payment "
        "registered). NULL while still 'confirmed'",
    )
    assigned_to_id: Optional[int] = Field(
        default=None,
        description="Operator who self-assigned the order (set on cutting)",
    )
    assigned_at: Optional[datetime] = Field(
        default=None, description="When the operator took the order"
    )
    assigned_to_label: Optional[str] = Field(
        default=None, description="Frozen operator name at assignment time"
    )
    dispatched_at: Optional[datetime] = Field(
        default=None, description="When the order was dispatched (handed to client)"
    )
    dispatched_by: Optional[int] = Field(
        default=None, description="User id who registered the dispatch"
    )
    dispatched_by_label: Optional[str] = Field(
        default=None, description="Frozen name of who dispatched the order"
    )
    payment_cash_amount: Optional[float] = Field(
        default=None, description="Cash amount (registered on confirmed → queued)"
    )
    payment_transfer_amount: Optional[float] = Field(
        default=None,
        description="Bank transfer amount (registered on confirmed → queued)",
    )
    payment_credit_amount: Optional[float] = Field(
        default=None, description="Credit amount (registered on confirmed → queued)"
    )
    payments: List[OrderPaymentResponse] = Field(
        default_factory=list,
        description="Money received AFTER the sale against the credit (on "
        "dispatch or later), voided ones included and flagged",
    )
    credit_collected: float = Field(
        default=0.0, description="Sum of the payments standing (not voided)"
    )
    credit_balance: float = Field(
        default=0.0,
        description="What the client still owes: the credit sold less what came "
        "in since. 0 on a cancelled order",
    )
    activities: List[OrderActivityResponse] = Field(
        default_factory=list,
        description="The parallel work of an order in process: one entry per "
        "APPLICABLE activity (cut always; banding with edge banding; additional "
        "when a piece carries a workshop code -- never because of a billed "
        "service). A missing entry means the activity does not "
        "apply to this order",
    )
    lines: List[OrderLineResponse] = Field(default_factory=list)
    pieces: List[OrderPieceResponse] = Field(default_factory=list)
    edge_notation_by_length: bool = Field(
        default=False,
        description="True if the pieces' edge notation reads L as the sides along "
        "their LONGER measure; false on an order made before that rule, whose "
        "L is the pair along the height (its first measure)",
    )
    history: List[OrderStatusHistoryResponse] = Field(default_factory=list)

    @model_validator(mode="after")
    def _lines_with_tax(self) -> "OrderResponse":
        """Prices each line with tax at the rate this order froze.

        Here and not in the web, which never recomputes money (a cent of
        rounding between Python and JS), and not stored: it is a reading of two
        frozen numbers, the line and the rate.
        """
        for line in self.lines:
            line.unit_price_with_tax = gross_price(
                line.unit_price_snapshot, self.tax_rate
            )
            line.line_total_with_tax = gross_price(line.line_total, self.tax_rate)
        return self


class PlacedPieceResponse(CamelModel):
    """Piece placed on a physical board, with its cutting status."""

    id: int
    piece_id: str = Field(..., description="Instance identity from snapshot (label#N)")
    label: str
    x: float
    y: float
    width: float
    height: float
    original_width: float
    original_height: float
    rotated: bool
    edges: Optional[dict] = Field(
        default=None, description="Geometric edge-banded sides (as drawn)"
    )
    work_text: Optional[str] = Field(
        default=None, description="Workshop work, as the shop reads it (null = none)"
    )
    hinging_code: Optional[str] = Field(
        default=None, description="Abisagrado: workshop code (null = no such work)"
    )
    grooving_code: Optional[str] = Field(
        default=None, description="Ranurado: workshop code (null = no such work)"
    )
    assembly_code: Optional[str] = Field(
        default=None, description="Ensamble: workshop code (null = no such work)"
    )
    division_code: Optional[str] = Field(
        default=None, description="División: workshop code (null = no such work)"
    )
    cut: bool = Field(..., description="Whether the piece was already cut")
    cut_at: Optional[datetime] = None
    cut_by: Optional[int] = Field(
        default=None, description="User id who cut the piece (null while pending)"
    )
    cut_by_label: Optional[str] = Field(
        default=None, description="Frozen name of who cut the piece"
    )


class BoardUsage(CamelModel):
    """Board usage for ONE material, for the workshop card.

    One entry per ``material_key`` -- **not** per ``materials_summary`` line,
    which is keyed by ``(material_key, half_board)``. On the shop floor a
    material billed as full boards plus a half board is ONE product to fetch
    from the rack, so the split belongs in ``full_count``/``half_count`` rather
    than in two rows whose names differ by a suffix.
    """

    material_key: str
    name: str = Field(
        ..., description="Display name, WITHOUT the '(medio tablero)' suffix"
    )
    count: int = Field(
        ..., description="Physical sheets to fetch: a half board counts as one"
    )
    full_count: int = Field(..., description="Sheets used whole")
    half_count: int = Field(..., description="Sheets billed as a half board")


class BandingUsage(CamelModel):
    """Billed linear meters for one edge-banding type, for the workshop card."""

    name: str = Field(
        ..., description="Product name, WITHOUT the '(Suave)' parenthetical"
    )
    band_type: Optional[str] = Field(
        default=None, description="Canonical band type: 'Soft' / 'Hard'"
    )
    linear_m: float


class OrderBoardResponse(CamelModel):
    """Physical board of the cutting plan, with its pieces and progress."""

    id: int
    sheet_number: int = Field(..., description="Global sheet sequence within the order")
    material_key: str
    product_code: Optional[str] = None
    product_name: Optional[str] = None
    width: float
    height: float
    thickness: float
    half_board: bool = Field(
        default=False, description="True if this physical board is a half board"
    )
    progress: CuttingProgress
    pieces: List[PlacedPieceResponse] = Field(default_factory=list)
    remainders: List[Remainder] = Field(
        default_factory=list, description="Leftover rectangles (waste/offcuts)"
    )
    cuts: List[CutSegment] = Field(
        default_factory=list,
        description="Guillotine saw cuts; empty for orders frozen before this field",
    )


class CuttingPlanResponse(CamelModel):
    """Order's cutting plan: physical boards for the workshop view."""

    order_id: int
    order_code: Optional[str] = None
    branch_id: int = Field(
        ...,
        description="Whose saw it is on: the branch a blade changed from this "
        "screen is registered to",
    )
    status: OrderStatus
    client: ClientResponse = Field(
        ..., description="Whose job is on the saw, next to its reference"
    )
    notes: Optional[str] = Field(
        default=None,
        description="Commercial reference (project/site) frozen on the order",
    )
    progress: CuttingProgress
    activities: List[OrderActivityResponse] = Field(
        default_factory=list,
        description="The order's activities: with cutting and cut merged into one "
        "order status, this is what tells the touch view whether the cut is still "
        "open (and lets it show the banding track read-only)",
    )
    boards: List[OrderBoardResponse] = Field(default_factory=list)
    print_labels_enabled: bool = Field(
        ...,
        description="Whether the order's branch prints labels: gates the "
        "label dispatch that follows marking a piece cut",
    )


class PieceCutUpdate(CamelModel):
    """Marks (or unmarks, with ``cut=false``) a placed piece as cut."""

    cut: bool = Field(default=True, description="True = cut, False = undo")


class PieceCutResponse(CamelModel):
    """Result of marking a piece: piece status + updated progress."""

    piece: PlacedPieceResponse
    progress: CuttingProgress = Field(..., description="Order-level progress")
    board_progress: CuttingProgress = Field(..., description="Affected board progress")


class ActivityUpdate(CamelModel):
    """Activity transition requested from the shop floor."""

    status: ActivityStatus = Field(
        ..., description="Target status: in_progress (start) | done (finish)"
    )
    note: Optional[str] = Field(
        default=None,
        max_length=512,
        description="Rides on the order's history row when the activity derives "
        "a transition of the order itself",
    )


class ActivityResult(CamelModel):
    """Result of registering an activity, for the shop floor (no prices).

    Carries ``order_status`` because the order's own status is DERIVED from the
    activities: starting the first one moves the order to ``in_process`` and
    closing the last applicable one moves it to ``finished``. Whoever registered
    the activity has to learn about that without fetching the order -- the card
    leaves the board and the touch view turns read-only.
    """

    order_id: int
    order_code: Optional[str] = None
    order_status: OrderStatus = Field(
        ..., description="The order's status AFTER any derived transition"
    )
    activity: OrderActivityResponse


class AttachmentResponse(CamelModel):
    """Order attachment (anexo) metadata. Bytes are fetched via the download route."""

    id: int
    filename: str = Field(..., description="Original file name (display only)")
    content_type: str = Field(
        ..., description="MIME type: application/pdf | image/png | image/jpeg"
    )
    size_bytes: int = Field(..., description="File size in bytes")
    created_at: datetime
    created_by: Optional[int] = Field(
        default=None, description="User id who uploaded the file"
    )


class WorkshopQueueItem(CamelModel):
    """Shop-floor board item: orders from the queue up to "cut", for a card list.

    Self-sufficient (embeds client + board/banding usage) so the bander -- who
    lacks ``orders:read`` -- can drive both banding and completion from it.
    Carries no prices: it is a workshop surface, not a commercial one.
    """

    order_id: int
    order_code: Optional[str] = None
    status: OrderStatus = Field(..., description="Cutting-track status of the order")
    notes: Optional[str] = Field(
        default=None,
        description="Commercial reference (project/site): tells apart several "
        "orders of the same client on the board",
    )
    is_priority: bool = Field(
        default=False,
        description="Priority attention: listed first and highlighted on the board",
    )
    created_at: datetime
    queued_at: Optional[datetime] = Field(
        default=None,
        description="When the order entered the queue (payment registered) -- the "
        "shop's real arrival time, and what the board's FIFO orders by. The card "
        "measures the wait from here, NOT from createdAt",
    )
    status_changed_at: Optional[datetime] = Field(
        default=None,
        description="When the order entered its current status: what the card's "
        "'en corte hace 3 h' counts from. For a QUEUED order the card must keep "
        "using queuedAt instead -- the admin rollback cutting -> queued moves this "
        "one and would hide an order that has been waiting all day",
    )
    client: ClientResponse = Field(..., description="Client the order belongs to")
    board_usage: List[BoardUsage] = Field(
        default_factory=list,
        description="Sheet count per material used in the order, one entry per "
        "material (whole and half boards of one material share a row)",
    )
    banding_usage: List[BandingUsage] = Field(
        default_factory=list,
        description="Billed linear meters per edge-banding type to apply",
    )
    progress: CuttingProgress = Field(
        ..., description="Cut pieces out of the total (0/0 if not yet materialized)"
    )
    activities: List[OrderActivityResponse] = Field(
        default_factory=list,
        description="One entry per applicable activity, each with its own status, "
        "clocks and piece progress -- which is what drives the card's buttons and "
        "their blocked reasons. The bander cannot reach the cutting plan, so the "
        "per-activity counts have to ride here",
    )
    print_consolidated_enabled: bool = Field(
        ...,
        description="Whether the order's branch prints the consolidated packet: "
        "gates the dispatch that follows completing the order. Per item because "
        "the admin's board spans every branch",
    )


class ActivityLiveStatus(CamelModel):
    """What one branch's banding (or additional work) is doing right now.

    Read off the activities as registered: the bander marks no pieces, so an
    activity started and not closed IS being worked, and nothing tells a
    forgotten one apart -- ``since`` says how long it has been.
    """

    state: ActivityLiveState = Field(
        ...,
        description="'working': an activity in progress. 'paused': none being "
        "worked, some registered as paused. 'waiting': none in progress, some "
        "ready (a piece of its set already cut). 'idle': neither",
    )
    since: Optional[datetime] = Field(
        default=None,
        description="Working: the start of the oldest in progress. Paused: the "
        "oldest pause in force. Waiting: when the oldest ready one became "
        "ready. Idle: the last close (null: never closed)",
    )
    pause_reason: Optional[PauseReason] = Field(
        default=None, description="Paused: the reason of the oldest pause in force"
    )
    paused_order_codes: List[str] = Field(
        default_factory=list, description="Codes of the orders paused, oldest first"
    )
    order_codes: List[str] = Field(
        default_factory=list,
        description="Codes of the orders being worked, oldest start first",
    )
    waiting_count: int = Field(
        0, description="Activities ready and not started (orders waiting for it)"
    )
    last_finished_at: Optional[datetime] = Field(
        default=None, description="The branch's latest close of this activity"
    )


class BranchProductionStatus(CamelModel):
    """What one branch's shop floor is doing right now: the saw, the banding
    and the additional work."""

    branch_id: int
    branch_name: str
    state: LiveState = Field(
        ...,
        description="'cutting': a cutting event (piece marked, cut taken or "
        "closed) within the idle gap. 'paused': nothing within the gap and a cut "
        "registered as paused. 'stopped': nothing within the gap while there is "
        "work (an order queued or a cut in progress). 'idle': nothing within the "
        "gap and nothing to do",
    )
    since: Optional[datetime] = Field(
        default=None,
        description="When the current state began: the start of the continuous "
        "run while cutting, the oldest pause in force while paused, the last "
        "event otherwise (null: never cut)",
    )
    pause_reason: Optional[PauseReason] = Field(
        default=None, description="Paused: the reason of the oldest pause in force"
    )
    paused_order_codes: List[str] = Field(
        default_factory=list,
        description="Codes of the orders whose cut is paused, oldest pause first",
    )
    last_event_at: Optional[datetime] = Field(
        default=None, description="The branch's latest cutting event (null: never)"
    )
    queued_count: int = Field(..., description="Orders waiting in the queue")
    cutting_order_codes: List[str] = Field(
        default_factory=list,
        description="Codes of the orders whose cut is in progress, oldest first",
    )
    banding: ActivityLiveStatus = Field(..., description="The banding line")
    additional: ActivityLiveStatus = Field(
        ..., description="The additional work (abisagrado, ranurado, ...)"
    )


class ProductionStatusReport(CamelModel):
    """Live state of every branch the caller can see, in branch-id order."""

    idle_minutes: int = Field(
        ..., description="Minutes without a cutting event that make a stop"
    )
    branches: List[BranchProductionStatus]
