from datetime import datetime
from enum import Enum
from typing import Optional

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.modules.optimizations.labels import payload_reads_by_length
from src.modules.users.enums import UserRole
from src.shared.database import Base
from src.shared.mixins import AuditMixin, TimestampMixin


class OrderStatus(str, Enum):
    """States of an order's production process.

    An order is born ``confirmed`` and from there only advances: ``queued`` is
    the workshop queue (the order is paid and waiting for the shop),
    ``in_process`` is the shop floor working on it, ``finished`` means every
    activity is closed, ``dispatched`` that the goods reached the client.

    ``in_process`` is an UMBRELLA, not a task: the work itself runs as up to
    three parallel ACTIVITIES (cut / banding / additional -- see
    ``OrderActivityModel``), each with its own status, clocks and actor. The
    order's status is DERIVED from them: starting the first activity moves the
    order here, closing the last applicable one moves it to ``finished``.

    ``cutting`` and ``cut`` are LEGACY and read-only -- the two states
    ``in_process`` absorbed. They have no entry in ``TRANSITIONS``, so nothing
    can reach them; they survive because ``order_status_history`` still says
    them for every order cut before the change, and
    ``OrderStatusHistoryResponse`` validates those rows against this enum.
    """

    confirmed = "confirmed"
    queued = "queued"
    in_process = "in_process"
    finished = "finished"
    dispatched = "dispatched"
    cancelled = "cancelled"

    # Legacy, history only (see the docstring): never a target of a transition.
    cutting = "cutting"
    cut = "cut"


# Statuses that only exist to keep old history rows readable: excluded from the
# listing's filter options and from the analytics breakdown, which would
# otherwise always carry two rows at zero.
LEGACY_STATUSES = {OrderStatus.cutting, OrderStatus.cut}

LIVE_STATUSES = [s for s in OrderStatus if s not in LEGACY_STATUSES]


class ActivityType(str, Enum):
    """The parallel activities of an order in process.

    ``cutting`` is on every order; ``banding`` only when it carries edge
    banding; ``additional`` only when some piece of its cut list carries a
    workshop code (abisagrado, ranurado, ensamble, división). The billed additional
    services have nothing to do with it: they are lines on the bill, not work
    on the shop floor. The operator cuts; the bander does banding AND
    additional.
    """

    cutting = "cutting"
    banding = "banding"
    additional = "additional"


# User-facing name of each activity, for the error messages the shop floor reads.
ACTIVITY_LABELS: dict["ActivityType", str] = {
    ActivityType.cutting: "corte",
    ActivityType.banding: "canteado",
    ActivityType.additional: "adicionales",
}


class ActivityStatus(str, Enum):
    """Status of one activity. Forward-only; re-applying the current one is a no-op."""

    pending = "pending"
    in_progress = "in_progress"
    done = "done"


# Valid moves of an activity (forward-only). ``not_applicable`` has no value
# here on purpose: an activity that does not apply has NO ROW.
ACTIVITY_TRANSITIONS: dict[ActivityStatus, set[ActivityStatus]] = {
    ActivityStatus.pending: {ActivityStatus.in_progress},
    ActivityStatus.in_progress: {ActivityStatus.done},
    ActivityStatus.done: set(),
}


class PauseReason(str, Enum):
    """Why an activity in progress was stopped by something outside the worker.

    A pause takes its stretch out of the worker's time: an order waiting on
    boards is not an operator being slow. Each activity pauses only for what
    can actually stop IT (``PAUSE_REASONS_BY_ACTIVITY``): the saw runs out of
    boards, the bander out of tape -- and the bander whose saw ran out of
    boards is not out of boards, they are ``waiting_for_pieces``.

    The enum keeps every value ever stored: a row paused under the old "any
    reason on any activity" rule still reads. Only a NEW pause is checked.
    """

    no_boards = "no_boards"
    no_edge_banding = "no_edge_banding"
    machine_failure = "machine_failure"
    # The station before has not handed over more pieces. The only reason the
    # system can check and lift by itself -- see ``orders/pauses.py``.
    waiting_for_pieces = "waiting_for_pieces"


# What the shop floor, the history and the notification read.
PAUSE_REASON_LABELS: dict["PauseReason", str] = {
    PauseReason.no_boards: "Sin tableros",
    PauseReason.no_edge_banding: "Sin canto",
    PauseReason.machine_failure: "Daño de máquina",
    PauseReason.waiting_for_pieces: "Esperando piezas",
}


class PaymentMethod(str, Enum):
    """How money arrived AFTER the sale. Credit is not one: it is what is owed."""

    cash = "cash"
    transfer = "transfer"


PAYMENT_METHOD_LABELS: dict["PaymentMethod", str] = {
    PaymentMethod.cash: "efectivo",
    PaymentMethod.transfer: "transferencia",
}

# A balance under a cent is rounding, not a debt.
BALANCE_TOLERANCE = 0.01


# Who registers each activity: the operator cuts, the bander bands and does the
# additional work. Same two-layer scheme as the order's own machine -- the
# ``orders:activities`` permission opens the endpoint, this filters the activity.
ACTIVITY_ROLES: dict[ActivityType, tuple[UserRole, ...]] = {
    ActivityType.cutting: (UserRole.ADMIN, UserRole.OPERATOR),
    ActivityType.banding: (UserRole.ADMIN, UserRole.BANDER),
    ActivityType.additional: (UserRole.ADMIN, UserRole.BANDER),
}

# What can stop each activity, in the order the dialog offers them. The saw uses
# no tape and the bander no boards; a machine can fail anywhere. Nothing is
# upstream of the cut, so it never waits for pieces. ``waiting_for_pieces`` is
# further gated on the pieces themselves (``pauses.owes_pieces``).
PAUSE_REASONS_BY_ACTIVITY: dict[ActivityType, tuple[PauseReason, ...]] = {
    ActivityType.cutting: (PauseReason.no_boards, PauseReason.machine_failure),
    ActivityType.banding: (
        PauseReason.waiting_for_pieces,
        PauseReason.no_edge_banding,
        PauseReason.machine_failure,
    ),
    ActivityType.additional: (
        PauseReason.waiting_for_pieces,
        PauseReason.machine_failure,
    ),
}

# Which placed pieces each activity works on: every piece, only the banded ones,
# or only the ones carrying a workshop code. It is the set the two floors below
# are measured against, and it is what keeps the tracks PARALLEL: banding closes
# once every BANDED piece is cut, the additional work once every WORKED piece
# is, even with plain pieces still on the saw.
ACTIVITY_PIECES: dict[ActivityType, str] = {
    ActivityType.cutting: "all",
    ActivityType.banding: "banded",
    ActivityType.additional: "worked",
}

# Starting needs at least ONE piece of that set cut: there has to be something
# to work on. Cutting is exempt -- it IS the cut.
ACTIVITY_START_NEEDS_A_CUT_PIECE: dict[ActivityType, bool] = {
    ActivityType.cutting: False,
    ActivityType.banding: True,
    ActivityType.additional: True,
}

# Finishing needs EVERY piece of that set cut: nobody hinges, assembles or
# grooves a piece still on the saw. ``additional`` used to close free, on the
# bander's word, because nothing said which pieces carried the work; the
# workshop codes say exactly that now.
ACTIVITY_FINISH_NEEDS_EVERY_PIECE: dict[ActivityType, bool] = {
    ActivityType.cutting: True,
    ActivityType.banding: True,
    ActivityType.additional: True,
}

# Order statuses in which an activity can be registered -- just one, now that
# ``cutting``/``cut`` are a single state. Starting the CUT is the exception: it
# is what moves the order here from the queue.
ACTIVITY_MUTABLE_ORDER_STATUSES = {OrderStatus.in_process}

# Statuses shown on the shared workshop board (operator + bander): the queue and
# the work. Excludes ``confirmed`` (not yet in the shop) and the closed states.
WORKSHOP_QUEUE_STATUSES = {OrderStatus.queued, OrderStatus.in_process}

# Statuses with no outgoing transition: the order no longer changes.
# ``dispatched`` (goods handed to the client) is the real end of the cycle;
# ``finished`` is no longer terminal in the graph (it advances to
# ``dispatched``) but still counts as "not active" for duplicate
# detection/pending-order cap purposes.
TERMINAL_STATUSES = {
    OrderStatus.finished,
    OrderStatus.dispatched,
    OrderStatus.cancelled,
}

# Map of valid state-machine transitions. The two moves the shop floor makes
# (into ``in_process``, into ``finished``) are normally DERIVED from an
# activity rather than requested here; they stay in the table because the
# derivation goes through the same choke point, and because an admin can still
# drive them by hand once the gates pass.
TRANSITIONS: dict[OrderStatus, set[OrderStatus]] = {
    OrderStatus.confirmed: {OrderStatus.queued, OrderStatus.cancelled},
    # Cancelling from the QUEUE is the exceptional exit: the order is already
    # paid for (the payment gates the way in) but nobody has touched it yet --
    # no operator assigned, no piece cut -- so it is still a single write.
    OrderStatus.queued: {OrderStatus.in_process, OrderStatus.cancelled},
    OrderStatus.in_process: {OrderStatus.finished, OrderStatus.queued},
    OrderStatus.finished: {OrderStatus.dispatched},
    OrderStatus.dispatched: set(),
    OrderStatus.cancelled: set(),
}

# Which roles can execute each transition (from, to) → allowed roles.
TRANSITION_ROLES: dict[tuple[OrderStatus, OrderStatus], tuple[UserRole, ...]] = {
    (OrderStatus.confirmed, OrderStatus.queued): (
        UserRole.ADMIN,
        UserRole.SELLER,
    ),
    (OrderStatus.confirmed, OrderStatus.cancelled): (UserRole.ADMIN, UserRole.SELLER),
    # Cancelling an order the client already paid for is the exception, not the
    # normal way out: the seller who raised it does not undo it, and the shop
    # floor does not cancel work. This row is NOT optional -- the gate reads
    # ``if allowed and ...``, so a pair MISSING from this table skips the role
    # check entirely and is open to every role holding ``orders:transition``,
    # the bander included.
    (OrderStatus.queued, OrderStatus.cancelled): (UserRole.ADMIN,),
    # Normally derived from starting the cut (the operator taking the order).
    (OrderStatus.queued, OrderStatus.in_process): (
        UserRole.ADMIN,
        UserRole.OPERATOR,
    ),
    (OrderStatus.in_process, OrderStatus.queued): (UserRole.ADMIN,),
    # Normally derived from closing the LAST applicable activity, which any of
    # the shop-floor roles may do; the gate (every activity ``done``) is what
    # makes the manual path safe.
    (OrderStatus.in_process, OrderStatus.finished): (
        UserRole.ADMIN,
        UserRole.SELLER,
        UserRole.OPERATOR,
        UserRole.BANDER,
    ),
    # Dispatch (physical handover to the client) is a commercial act: only
    # admin/seller register it, never the shop floor (operator/bander).
    (OrderStatus.finished, OrderStatus.dispatched): (
        UserRole.ADMIN,
        UserRole.SELLER,
    ),
}


class OrderModel(TimestampMixin, AuditMixin, Base):
    """Aggregate root: order with an immutable snapshot and a state machine."""

    __tablename__ = "orders"
    __table_args__ = (
        # The workshop board and every status check filter by branch + status;
        # the composite also serves branch-only filters via its leftmost column
        # (so no separate branch_id index is needed).
        Index("ix_orders_branch_status", "branch_id", "status"),
        # A client's order list / pending-cap / duplicate-detection queries.
        Index("ix_orders_client_id", "client_id"),
        CheckConstraint("subtotal >= 0", name="subtotal_non_negative"),
        CheckConstraint("total >= 0", name="total_non_negative"),
        CheckConstraint(
            "additional_services_total >= 0",
            name="additional_services_total_non_negative",
        ),
        CheckConstraint("tax_amount >= 0", name="tax_amount_non_negative"),
        CheckConstraint("tax_rate >= 0 AND tax_rate <= 1", name="tax_rate_ratio"),
        CheckConstraint("price_level BETWEEN 1 AND 3", name="price_level_in_range"),
        CheckConstraint("payment_cash_amount >= 0", name="payment_cash_non_negative"),
        CheckConstraint(
            "payment_transfer_amount >= 0", name="payment_transfer_non_negative"
        ),
        CheckConstraint(
            "payment_credit_amount >= 0", name="payment_credit_non_negative"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    code: Mapped[Optional[str]] = mapped_column(String(32), unique=True, nullable=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"))
    # Branch that owns the order: inherited from the pre-order on confirmation.
    # Reassigning a seller's branch doesn't move their past orders. Admin/seller
    # can reassign it (load rebalancing) while the order is 'confirmed'/'queued'
    # via change_branch(); frozen once the shop floor starts. Indexed via the
    # composite (branch_id, status) in __table_args__.
    branch_id: Mapped[int] = mapped_column(ForeignKey("branches.id"))
    status: Mapped[str] = mapped_column(String(32), default=OrderStatus.confirmed.value)

    optimization_snapshot: Mapped[dict] = mapped_column(JSON)
    optimization_hash: Mapped[str] = mapped_column(String(64))

    currency: Mapped[str] = mapped_column(String(8), default="USD")
    # subtotal = NET sum of everything the document prints (boards + edge
    # banding + services); total = subtotal + tax_amount. The catalog's price
    # level chosen when quoting is already baked into the line prices, so it is
    # frozen here only for the record. The tax rate is frozen with it: the rate
    # changes by law, and a document already issued must keep the one it was
    # billed at.
    subtotal: Mapped[float] = mapped_column(Float)
    total: Mapped[float] = mapped_column(Float)
    price_level: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    tax_rate: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    tax_amount: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    # Frozen NET sum of additional services (registered tax-included, stored net
    # so it adds up to ``subtotal``). The per-line breakdown lives in
    # ``optimization_snapshot["additional_services"]``.
    additional_services_total: Mapped[float] = mapped_column(
        Float, default=0.0, server_default="0"
    )
    total_boards_used: Mapped[int] = mapped_column(Integer)

    external_invoice_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True
    )
    source: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)

    # Priority attention: breaks the workshop board's FIFO on business request (an
    # urgent client). Purely a queue-ordering concern -- it touches neither the
    # status machine nor a single price. Named ``is_priority`` and not ``priority``
    # because ``OrderPieceModel.priority`` already means the optimizer's cutting
    # priority, which is a different thing entirely.
    is_priority: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )

    confirmed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # When the order entered the status it is in RIGHT NOW -- the clock the listing
    # and the shop-floor board show under the badge ("en corte hace 3 h"), which is
    # how the office pushes an order that stopped moving. There is a timestamp for
    # some transitions but not for ``cut``/``completed``/``cancelled``, and deriving
    # it from ``order_status_history`` costs a query per row; this is the same
    # denormalization ``queued_at`` already is. Written in ``_apply_transition``,
    # the single choke point of every real status change -- which is why marking an
    # order as priority (a history row with from == to, written outside it) does
    # NOT restart the clock.
    status_changed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True
    )

    # When the order actually entered the production queue (``confirmed -> queued``),
    # which is gated on registering the payment. This -- not ``created_at`` -- is the
    # workshop's arrival time: a quote raised on Monday and paid on Friday reaches the
    # shop AFTER one raised on Wednesday and paid on Thursday, so ordering the board by
    # creation jumps the line for whoever asked first rather than whoever paid first.
    # Frozen once, on the FIRST entry: the admin rollback ``cutting -> queued`` undoes
    # somebody taking the wrong order, and must not cost the client their place.
    queued_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # Self-assigned operator: filled in when transitioning to ``cutting``.
    assigned_to_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    assigned_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    assigned_to_label: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)

    # Dispatch (physical handover to the client): frozen when transitioning to
    # ``dispatched``. The dispatch sheet shows this date and who handed it over.
    dispatched_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    dispatched_by: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    dispatched_by_label: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )

    # Payment method (informational only): captured when transitioning from
    # ``confirmed`` to ``queued``. An order can be paid with several methods at
    # once; the method used is inferred from which amount is > 0. Doesn't affect
    # pricing or billing.
    payment_cash_amount: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    payment_transfer_amount: Mapped[Optional[float]] = mapped_column(
        Float, nullable=True
    )
    payment_credit_amount: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    client: Mapped["ClientModel"] = relationship("ClientModel")  # noqa: F821
    branch: Mapped["BranchModel"] = relationship("BranchModel")  # noqa: F821
    # Who the order belongs to: the seller who raised the quote (``created_by``,
    # see ``OrderService.create``). The order carries four FKs to ``users``,
    # hence ``foreign_keys``; ``viewonly`` because the column is written by the
    # audit mixin, never through this.
    creator: Mapped[Optional["UserModel"]] = relationship(  # noqa: F821
        "UserModel",
        foreign_keys="OrderModel.created_by",
        viewonly=True,
    )
    lines: Mapped[list["OrderLineModel"]] = relationship(
        "OrderLineModel", back_populates="order", cascade="all, delete-orphan"
    )
    pieces: Mapped[list["OrderPieceModel"]] = relationship(
        "OrderPieceModel", back_populates="order", cascade="all, delete-orphan"
    )
    history: Mapped[list["OrderStatusHistoryModel"]] = relationship(
        "OrderStatusHistoryModel",
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="OrderStatusHistoryModel.id",
    )
    boards: Mapped[list["OrderBoardModel"]] = relationship(
        "OrderBoardModel",
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="OrderBoardModel.id",
    )
    # The parallel work of ``in_process``: one row per APPLICABLE activity, so a
    # missing row is the old ``not_applicable``. Ordered by type for a stable
    # response (the shop-floor card and the order detail both render the list).
    activities: Mapped[list["OrderActivityModel"]] = relationship(
        "OrderActivityModel",
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="OrderActivityModel.type",
    )
    attachments: Mapped[list["OrderAttachmentModel"]] = relationship(
        "OrderAttachmentModel",
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="OrderAttachmentModel.id",
    )
    # Money received after the sale (see ``OrderPaymentModel``), oldest first.
    payments: Mapped[list["OrderPaymentModel"]] = relationship(
        "OrderPaymentModel",
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="OrderPaymentModel.id",
    )
    # Back-reference over the FK the quote already carries (``preorders.order_id``):
    # the order itself stores nothing, so there is no column and no migration. A
    # LIST and not a scalar because the link is N:1 -- ``create()`` dedupes, so two
    # distinct quotes of the same client, branch, hash and totals resolve to ONE
    # order and both write its id. ``viewonly`` because the quote owns the link
    # (``PreOrderReviewService.confirm`` is the single writer), and by STRING so
    # ``orders`` keeps not importing ``preorders`` -- the dependency runs the other
    # way and must stay that way.
    preorders: Mapped[list["PreOrderModel"]] = relationship(  # noqa: F821
        "PreOrderModel",
        viewonly=True,
        order_by="PreOrderModel.id",
    )

    @property
    def preorder(self) -> Optional["PreOrderModel"]:  # noqa: F821
        """The quote that minted this order: the OLDEST one pointing at it.

        With the dedupe above, a second quote can land on an order that already
        existed; the one that actually created it is the first, which is what the
        order's own detail should link back to.
        """
        return self.preorders[0] if self.preorders else None

    @property
    def preorder_id(self) -> Optional[int]:
        preorder = self.preorder
        return preorder.id if preorder is not None else None

    @property
    def preorder_code(self) -> Optional[str]:
        preorder = self.preorder
        return preorder.code if preorder is not None else None

    @property
    def credit_collected(self) -> float:
        """What came in after the sale: the payments standing (not voided)."""
        return round(sum(p.amount for p in self.payments if p.voided_at is None), 2)

    @property
    def credit_balance(self) -> float:
        """What the client still owes: the credit sold less what came in since.

        A cancelled order owes nothing: its amounts survive as a record of
        what was agreed, not as a debt. The same figure as
        ``payments.credit_balance_expr`` reads in SQL.
        """
        if self.status == OrderStatus.cancelled.value:
            return 0.0
        owed = (self.payment_credit_amount or 0.0) - self.credit_collected
        return round(owed, 2) if owed > BALANCE_TOLERANCE else 0.0

    @property
    def created_by_name(self) -> Optional[str]:
        """The seller's name, or ``None`` when the user is gone (or never was)."""
        user = self.creator
        return (user.full_name or user.email) if user is not None else None

    @property
    def additional_services(self) -> list:
        """Frozen additional-service lines, read from the immutable snapshot.

        The per-line breakdown lives in the snapshot (not a table); the rolled-up
        ``additional_services_total`` is a column. Empty for pre-feature orders.
        """
        return (self.optimization_snapshot or {}).get("additional_services") or []

    @property
    def edge_notation_by_length(self) -> bool:
        """Whether the notation of these pieces reads ``L`` off their longer
        measure (``labels.payload_reads_by_length`` of the snapshot). False on
        an order frozen before the rule, which keeps the reading it was
        printed with."""
        return payload_reads_by_length(self.optimization_snapshot or {})


class OrderActivityModel(TimestampMixin, AuditMixin, Base):
    """One unit of shop-floor work on an order in process, with its own clocks.

    There is a row per APPLICABLE activity and only per applicable activity:
    ``cutting`` always, ``banding`` when the order carries edge banding,
    ``additional`` when a piece carries a workshop code. A missing row is what
    the old ``BandingStatus.not_applicable`` used to say, which is why nothing
    here has such a value -- an activity that does not apply cannot be started,
    cannot be finished and does not hold the order back.

    The three run in PARALLEL: the bander works on the pieces the operator
    releases instead of waiting for the whole board. Parallel is not
    independent, though -- see ``ACTIVITY_START_NEEDS_A_CUT_PIECE`` /
    ``ACTIVITY_FINISH_NEEDS_EVERY_PIECE`` for the floors, which are measured
    against the activity's own piece set so plain pieces never hold the banding
    or the additional work back.
    """

    __tablename__ = "order_activities"
    __table_args__ = (
        # One row per activity per order, and the lookup the service does on
        # every registration ("this order's <type> row").
        UniqueConstraint("order_id", "type", name="uq_order_activities_order_type"),
        # The workshop board and the listing's activity filter read by type +
        # status across orders; the analytics stage durations group by type.
        Index("ix_order_activities_type_status", "type", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"))
    type: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(
        String(16),
        default=ActivityStatus.pending.value,
        server_default=ActivityStatus.pending.value,
    )

    # When the activity stopped being BLOCKED, which is the honest origin for
    # "pending for how long": counting from the order's creation would run the
    # clock while nobody was allowed to work, and would light up in red somebody
    # who was not late. ``cutting`` is ready when the order reaches the queue
    # (it is paid); ``banding``/``additional`` when the first piece of their set
    # is cut. Sealed ONCE: unmarking that piece does not give the bander back the
    # time they already waited, for the same reason ``queued_at`` survives the
    # rollback.
    ready_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    started_by: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    started_by_label: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    finished_by: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    finished_by_label: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)

    # The pause in force right now, mirrored off ``pauses`` so the board, the
    # listing and the live state filter on real columns. NULL = not paused.
    # ``status`` stays ``in_progress`` throughout: a pause is a property of work
    # under way, not a step of the activity's own machine.
    paused_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    pause_reason: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    order: Mapped["OrderModel"] = relationship(
        "OrderModel", back_populates="activities"
    )
    pauses: Mapped[list["OrderActivityPauseModel"]] = relationship(
        "OrderActivityPauseModel",
        back_populates="activity",
        cascade="all, delete-orphan",
        order_by="OrderActivityPauseModel.started_at",
    )


class OrderActivityPauseModel(TimestampMixin, AuditMixin, Base):
    """One pause of an activity: why, from when to when, and who registered it.

    The record behind ``OrderActivityModel.paused_at``. ``ended_at`` null is the
    pause in force; the partial unique index keeps it to one per activity.
    ``order_id`` is denormalized for the reports, which read pauses by range and
    branch without walking through the activity.
    """

    __tablename__ = "order_activity_pauses"
    __table_args__ = (
        Index("ix_order_activity_pauses_activity_id", "activity_id"),
        Index("ix_order_activity_pauses_order_id", "order_id"),
        Index("ix_order_activity_pauses_started_at", "started_at"),
        Index(
            "uq_order_activity_pauses_open",
            "activity_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    activity_id: Mapped[int] = mapped_column(
        ForeignKey("order_activities.id", ondelete="CASCADE")
    )
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"))
    reason: Mapped[str] = mapped_column(String(32))
    note: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime)
    started_by: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    started_by_label: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    ended_by: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    ended_by_label: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)

    activity: Mapped["OrderActivityModel"] = relationship(
        "OrderActivityModel", back_populates="pauses"
    )


class OrderPaymentModel(TimestampMixin, AuditMixin, Base):
    """Money received AFTER the sale, against the order's credit.

    The sale's own terms stay where they were, frozen on the order
    (``payment_cash_amount`` / ``payment_transfer_amount`` /
    ``payment_credit_amount``). This is what comes in later -- on dispatch, or
    whenever the client pays -- so the credit sold stops reading as owed for
    ever. Never deleted: a mistake is voided, with who and why.
    """

    __tablename__ = "order_payments"
    __table_args__ = (
        Index("ix_order_payments_order_id", "order_id"),
        Index("ix_order_payments_paid_at", "paid_at"),
        CheckConstraint("amount > 0", name="amount_positive"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"))
    method: Mapped[str] = mapped_column(String(16))
    amount: Mapped[float] = mapped_column(Float)
    paid_at: Mapped[datetime] = mapped_column(DateTime)
    note: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    received_by: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    received_by_label: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    voided_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    voided_by: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    voided_by_label: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    void_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    order: Mapped["OrderModel"] = relationship("OrderModel", back_populates="payments")


class OrderLineModel(TimestampMixin, AuditMixin, Base):
    """BILLING line: a charged product (quantity × frozen price).

    Today billing is by boards used; the model supports any product (board,
    edge banding, hardware) for future mixed orders.

    ``product_id`` is null for materials outside the catalog (offcuts or
    manual measurements): those are identified by ``product_code``/``product_name``.
    """

    __tablename__ = "order_lines"
    __table_args__ = (
        Index("ix_order_lines_order_id", "order_id"),
        CheckConstraint("quantity > 0", name="quantity_positive"),
        CheckConstraint("unit_price_snapshot >= 0", name="unit_price_non_negative"),
        CheckConstraint("line_total >= 0", name="line_total_non_negative"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"))
    product_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("products.id"), nullable=True
    )
    # 64, like ``order_boards.product_code``: a non-catalog line is identified by
    # the optimization's material ``key``, which the contract allows up to 64.
    product_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    product_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    # Boards: whole units. Edge banding: net linear meters + waste factor, billed
    # exactly (no rounding up to a whole meter) — same value as ``linear_m``.
    quantity: Mapped[float] = mapped_column(Float)
    unit_price_snapshot: Mapped[float] = mapped_column(Float)
    line_total: Mapped[float] = mapped_column(Float)
    avg_efficiency: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    total_area_m2: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # Edge banding: linear meters incl. waste (mirrors ``quantity``). Null for boards.
    linear_m: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # Half board: the line was charged at half (width/2, cost/2). False for
    # full boards and edge banding.
    half_board: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )

    order: Mapped["OrderModel"] = relationship("OrderModel", back_populates="lines")


class OrderPieceModel(TimestampMixin, AuditMixin, Base):
    """Piece of the CUT LIST (production input; not billed).

    ``product_id`` references the board (``board``-type product) it's cut
    from; it's null when the material is outside the catalog (offcut or
    manual measurement).

    Which is why the material's own identity is frozen here too, exactly as
    ``OrderBoardModel`` freezes it: ``product_id`` cannot name a client's
    offcut or a manual measurement, and it cannot tell two pools of the SAME
    board apart either (one cut with the trims, one without, are two materials
    sharing a product). ``material_key`` is the identity the rest of the
    optimization uses, and the requirement carries all three -- they were
    simply dropped on the way in until the order detail had to group its cut
    list by material.
    """

    __tablename__ = "order_pieces"
    __table_args__ = (
        Index("ix_order_pieces_order_id", "order_id"),
        CheckConstraint("quantity > 0", name="quantity_positive"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"))
    # Nullable, unlike ``order_boards.material_key``: an order frozen before
    # this column existed is backfilled from its snapshot, and one whose
    # snapshot has no requirements has nothing to recover.
    material_key: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    product_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("products.id"), nullable=True
    )
    product_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    product_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    label: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    height: Mapped[int] = mapped_column(Integer)
    width: Mapped[int] = mapped_column(Integer)
    quantity: Mapped[int] = mapped_column(Integer)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    can_rotate: Mapped[bool] = mapped_column(Boolean, default=True)
    # The hard-edge rule (``hard_edges``) as the seller left it: False = cut at
    # the final size, whatever the tapes. The export recomputes the cut size off
    # ``edges``, so it has to know.
    hard_edge_cut: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    # The ensamble rule (``assembly``): True = a layer of the assembly its
    # ``assembly_code`` names, cut 5 mm large and alike its other layers. The
    # export recomputes the cut size, so it has to know; False for every order
    # frozen before the rule, whatever its codes.
    assembly_allowance: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    # Piece edge banding (nominal sides + product), e.g.
    # ``{"product_id": 42, "sides": ["top", "left"]}``. Null if not banded.
    edges: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    # What the shop reads of the piece: ``Requirement.work`` flattened to one text,
    # and the codes (an order from before the works has only these). NULL = no such
    # work; a blank never reaches the table.
    work_text: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    hinging_code: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    grooving_code: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    assembly_code: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    division_code: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    order: Mapped["OrderModel"] = relationship("OrderModel", back_populates="pieces")


class OrderBoardModel(TimestampMixin, AuditMixin, Base):
    """PHYSICAL board of the cutting plan, materialized from the snapshot.

    Each row is a real sheet to cut (the snapshot's ``layout_groups`` only
    deduplicate the view). ``sheet_number`` is the global 1..N sequence
    within the order (the snapshot's ``sheet_number`` resets per material).
    ``product_id`` is null for materials outside the catalog (offcut/manual).
    """

    __tablename__ = "order_boards"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), index=True
    )
    sheet_number: Mapped[int] = mapped_column(Integer)
    material_key: Mapped[str] = mapped_column(String(64))
    product_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("products.id"), nullable=True
    )
    product_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    product_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    width: Mapped[float] = mapped_column(Float)
    height: Mapped[float] = mapped_column(Float)
    thickness: Mapped[float] = mapped_column(Float)
    # Physical half board: the operator cuts/uses a half (width/2). ``width``
    # already arrives split; this flag makes it explicit for the workshop view.
    half_board: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    # Leftover rectangles from the snapshot (display + future offcut inventory).
    remainders: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    # Guillotine saw cuts, used to draw the cut lines. Null in orders whose
    # snapshot predates the serialization of ``cuts``.
    cuts: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)

    order: Mapped["OrderModel"] = relationship("OrderModel", back_populates="boards")
    pieces: Mapped[list["OrderPlacedPieceModel"]] = relationship(
        "OrderPlacedPieceModel",
        back_populates="board",
        cascade="all, delete-orphan",
        order_by="OrderPlacedPieceModel.id",
    )


class OrderPlacedPieceModel(TimestampMixin, AuditMixin, Base):
    """Piece PLACED on a physical board: the unit the operator marks.

    Geometry is already rotated (x, y, width, height) and ready to draw; the
    nominal dims (``original_*``) are used to group identical pieces on the
    frontend. ``piece_id`` preserves the snapshot's instance identity
    (``label#N``). ``cut_at`` null = pending cut; with a date = cut.
    """

    __tablename__ = "order_placed_pieces"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), index=True
    )
    board_id: Mapped[int] = mapped_column(
        ForeignKey("order_boards.id", ondelete="CASCADE"), index=True
    )
    piece_id: Mapped[str] = mapped_column(String(160))
    label: Mapped[str] = mapped_column(String(128))
    x: Mapped[float] = mapped_column(Float)
    y: Mapped[float] = mapped_column(Float)
    width: Mapped[float] = mapped_column(Float)
    height: Mapped[float] = mapped_column(Float)
    original_width: Mapped[float] = mapped_column(Float)
    original_height: Mapped[float] = mapped_column(Float)
    rotated: Mapped[bool] = mapped_column(Boolean, default=False)
    # Geometric banded sides, as-is from the snapshot (null if not banded).
    edges: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    # The workshop codes of the cut-list row this instance comes from. Columns
    # and not a JSON bag: the additional work's floors count these pieces in
    # SQL, and a plain ``IS NOT NULL`` is only correct on a real column (see
    # ``_is_banded`` for what the JSON version of that check does).
    work_text: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    hinging_code: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    grooving_code: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    assembly_code: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    division_code: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    cut_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # Who marked the piece as cut: FK to the operator + frozen label.
    # NULL while pending (in sync with ``cut_at``).
    cut_by: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    cut_by_label: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)

    order: Mapped["OrderModel"] = relationship("OrderModel")
    board: Mapped["OrderBoardModel"] = relationship(
        "OrderBoardModel", back_populates="pieces"
    )


class OrderAttachmentModel(TimestampMixin, AuditMixin, Base):
    """File annex (anexo) attached to an order: a PDF or a screenshot.

    Only metadata lives here; the bytes are on local disk under
    ``config.ATTACHMENTS_DIR`` at ``stored_key`` (``{order_id}/{uuid}.{ext}``).
    Attachments can only be added/removed while the order isn't in a terminal
    state (not completed/dispatched/cancelled).
    """

    __tablename__ = "order_attachments"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), index=True
    )
    # Original client-supplied file name (display only; never used as a path).
    filename: Mapped[str] = mapped_column(String(255))
    # Relative on-disk key, unique per file: ``{order_id}/{uuid4}.{ext}``.
    stored_key: Mapped[str] = mapped_column(String(255), unique=True)
    content_type: Mapped[str] = mapped_column(String(128))
    size_bytes: Mapped[int] = mapped_column(Integer)

    order: Mapped["OrderModel"] = relationship(
        "OrderModel", back_populates="attachments"
    )


class OrderStatusHistoryModel(TimestampMixin, AuditMixin, Base):
    """Audit trail of an order's state transitions.

    ``actor`` is the actor TYPE (``staff``/``client``/``system``);
    ``actor_user_id`` is the FK to the staff user (NULL for client/system) and
    ``actor_label`` is the human-readable name snapshot at the time of the event.
    """

    __tablename__ = "order_status_history"
    __table_args__ = (Index("ix_order_status_history_order_id", "order_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"))
    from_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    to_status: Mapped[str] = mapped_column(String(32))
    actor: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    actor_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    actor_label: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    note: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)

    order: Mapped["OrderModel"] = relationship("OrderModel", back_populates="history")
