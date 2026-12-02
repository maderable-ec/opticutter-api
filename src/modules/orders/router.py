from datetime import date
from typing import List, Literal, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Query, UploadFile
from fastapi.responses import Response, StreamingResponse

from src.modules.optimizations.carrier import DocumentCarrier
from src.modules.optimizations.cut_rules import payload_cut_rules
from src.modules.optimizations.documents import build_order_packet, pdf_response
from src.modules.optimizations.labels import payload_reads_by_length
from src.modules.orders import attachment_storage
from src.modules.orders.attachment_service import (
    AttachmentService,
    attachment_service,
)
from src.modules.orders.model import ActivityStatus, ActivityType, OrderStatus
from src.modules.orders.order_events import OrderEvent
from src.modules.orders.pieces_export import customer_name, pieces_csv, pieces_xml
from src.modules.orders.production_service import (
    ProductionService,
    production_service,
)
from src.modules.orders.schemas import (
    ActivityPauseRequest,
    ActivityResult,
    ActivityUpdate,
    AttachmentResponse,
    CuttingPlanResponse,
    OrderBranchUpdate,
    OrderClientUpdate,
    OrderExportResponse,
    OrderInvoiceUpdate,
    OrderPaymentCreate,
    OrderPaymentVoid,
    OrderPriorityUpdate,
    OrderResponse,
    OrderStatusUpdate,
    PieceCutResponse,
    PieceCutUpdate,
    ProductionStatusReport,
    WorkshopQueueItem,
)
from src.modules.orders.service import OrderService, order_service
from src.modules.settings.service import SettingsService, settings_service
from src.modules.users.dependencies import get_branch_scope, require_permission
from src.modules.users.model import UserModel
from src.shared.audit import staff_actor
from src.shared.exceptions import ValidationError
from src.shared.pagination import PageParams
from src.shared.responses import (
    ERROR_RESPONSES,
    DataResponse,
    PaginatedResponse,
    ok,
    page,
)

router = APIRouter(prefix="/orders", tags=["orders"], responses=ERROR_RESPONSES)

# Read/document: admin + seller + operator. Write (invoice, export, attachments,
# branch, priority): admin + seller — an order is not created here, it is born
# when a client confirms a pre-order's review. State transition: admin + seller +
# operator (TRANSITION_ROLES filters by specific transition in the service).
# Cutting plan: admin + seller + operator. Marking pieces: admin + operator.
# Activities: the whole shop floor (ACTIVITY_ROLES filters by activity).
_READ = Depends(require_permission("orders:read"))
_WRITE = Depends(require_permission("orders:write"))
_CUTTING = Depends(require_permission("cutting_plan"))
_WORKSHOP = Depends(require_permission("orders:workshop"))

_FORMAT_QUERY = Query(
    default="pdf",
    description="Output format: 'pdf' (file) or 'base64' (JSON)",
    pattern="^(pdf|base64)$",
)


@router.get("/", response_model=PaginatedResponse[OrderResponse], dependencies=[_READ])
def list_orders(
    status: Optional[List[OrderStatus]] = Query(
        default=None,
        description="Filter orders by one or more statuses (repeat the parameter)",
    ),
    branch_id: Optional[int] = Query(
        default=None,
        alias="branchId",
        description="Global roles only (admin/seller): narrows the listing to a "
        "branch (empty = all)",
    ),
    client_id: Optional[int] = Query(
        default=None,
        alias="clientId",
        description="Narrows the listing to one client",
    ),
    search: Optional[str] = Query(
        default=None,
        description="Search by order code or id, or by client identifier/name",
    ),
    date_field: OrderEvent = Query(
        default=OrderEvent.created,
        alias="dateField",
        description="The moment `dateFrom`/`dateTo` and `actorId` read: created, "
        "paid (entered the queue), in_process (entered the shop), cut_done, "
        "banding_done, additional_done (each activity closed), finished, "
        "dispatched or cancelled. Alone it filters nothing",
    ),
    date_from: Optional[date] = Query(
        default=None,
        alias="dateFrom",
        description="Only orders whose `dateField` happened on or after this day "
        "(business day, America/Guayaquil, inclusive)",
    ),
    date_to: Optional[date] = Query(
        default=None,
        alias="dateTo",
        description="Only orders whose `dateField` happened on or before this day "
        "(business day, America/Guayaquil, inclusive)",
    ),
    actor_id: Optional[int] = Query(
        default=None,
        alias="actorId",
        description="Only orders whose `dateField` was done by this user: the "
        "seller for `created`, who registered the payment for `paid`, who closed "
        "the activity for the `*_done` ones, and the history row's actor for the "
        "rest. Works without dates",
    ),
    # The old spelling of a `created` range, out of the schema: kept for one
    # release so a web still on it keeps working, then deleted.
    created_from: Optional[date] = Query(
        default=None, alias="createdFrom", include_in_schema=False
    ),
    created_to: Optional[date] = Query(
        default=None, alias="createdTo", include_in_schema=False
    ),
    sort: Literal["oldest", "recent", "stalest"] = Query(
        default="oldest",
        description="Listing order: 'oldest' first (FIFO, the workshop's view), "
        "'recent' first (the back office's), or 'stalest' -- longest sitting in "
        "its current status first, closed orders last (the control view)",
    ),
    is_priority: Optional[bool] = Query(
        default=None,
        alias="isPriority",
        description="Only prioritized orders (true) or only regular ones (false); "
        "omit for both. Filters, never reorders: floating them to the top is the "
        "shop-floor board's rule",
    ),
    activity: Optional[ActivityType] = Query(
        default=None,
        alias="activity",
        description="Narrows to the orders that carry this parallel activity "
        "(cutting | banding | additional)",
    ),
    activity_status: Optional[ActivityStatus] = Query(
        default=None,
        alias="activityStatus",
        description="Narrows to one stage of that activity (e.g. everything "
        "still to band). Works with or without ``activity``",
    ),
    paused: Optional[bool] = Query(
        default=None,
        description="Only orders with an activity paused right now (true) or "
        "with none (false). Reads ``activity`` too: every cut waiting on boards",
    ),
    has_balance: Optional[bool] = Query(
        default=None,
        alias="hasBalance",
        description="Only orders the client still owes on (true) or the settled "
        "ones (false): the credit sold less the payments received since",
    ),
    paging: PageParams = Depends(),
    svc: OrderService = Depends(order_service),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Lists orders with optional filters, search, ordering and pagination.

    The operator only sees their branch's orders; global roles (admin/seller)
    see all of them (or filter with ``branchId``).
    """
    if date_from is not None and date_to is not None and date_from > date_to:
        raise ValidationError(
            "'dateFrom' debe ser menor o igual que 'dateTo'", field="dateFrom"
        )
    items, total = svc.list_orders(
        status=status,
        branch_scope=branch_scope,
        branch_filter=branch_id,
        limit=paging.limit,
        offset=paging.offset,
        search=search,
        client_filter=client_id,
        date_field=date_field,
        date_from=date_from,
        date_to=date_to,
        actor_id=actor_id,
        created_from=created_from,
        created_to=created_to,
        sort=sort,
        is_priority=is_priority,
        activity=activity,
        activity_status=activity_status,
        paused=paused,
        has_balance_due=has_balance,
    )
    return page(items, total, paging.limit, paging.offset)


@router.get(
    "/workshop-queue",
    response_model=DataResponse[List[WorkshopQueueItem]],
    dependencies=[_WORKSHOP],
)
def get_workshop_queue(
    svc: OrderService = Depends(order_service),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Shared shop-floor board (operator + bander): orders queued → cut, their branch.

    Self-sufficient card list (embeds client + board names + progress). Declared
    before ``/{order_id}`` so the parametric route doesn't capture it.
    """
    return ok(svc.list_workshop_queue(branch_scope=branch_scope))


@router.get(
    "/production-status",
    response_model=DataResponse[ProductionStatusReport],
    dependencies=[_READ],
)
def get_production_status(
    branch_id: Optional[int] = Query(
        default=None,
        alias="branchId",
        description="Global roles only (admin/seller): one branch (empty = all)",
    ),
    svc: ProductionService = Depends(production_service),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Live state of each branch's saw: cutting, stopped (with work) or idle.

    Read off the cutting events by the same idle gap as the statistics. The
    operator sees their branch; global roles see every active branch, or the one
    in ``branchId``. Declared before ``/{order_id}``.
    """
    scope = branch_scope if branch_scope is not None else branch_id
    return ok(svc.status(branch_ids=None if scope is None else [scope]))


@router.get(
    "/{order_id}", response_model=DataResponse[OrderResponse], dependencies=[_READ]
)
def get_order(
    order_id: int,
    svc: OrderService = Depends(order_service),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Gets an order by ID (404 if it belongs to another branch and you're not admin)."""
    return ok(svc.get_scoped_or_404(order_id, branch_scope))


@router.patch(
    "/{order_id}/status",
    response_model=DataResponse[OrderResponse],
)
def update_order_status(
    order_id: int,
    data: OrderStatusUpdate,
    svc: OrderService = Depends(order_service),
    current_user: UserModel = Depends(require_permission("orders:transition")),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Transitions an order's state, validating the state machine."""
    return ok(
        svc.transition(
            order_id,
            data.status,
            actor=staff_actor(current_user),
            note=data.note,
            payment=data.payment,
            external_invoice_id=data.external_invoice_id,
            branch_scope=branch_scope,
        )
    )


@router.patch(
    "/{order_id}/activities/{activity_type}",
    response_model=DataResponse[ActivityResult],
)
def update_order_activity(
    order_id: int,
    activity_type: ActivityType,
    data: ActivityUpdate,
    svc: OrderService = Depends(order_service),
    current_user: UserModel = Depends(require_permission("orders:activities")),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Registers the start/finish of one activity: the shop floor's endpoint.

    ``in_progress`` (start) → ``done`` (finish), forward-only and idempotent.
    The permission opens the endpoint for the whole shop floor;
    ``ACTIVITY_ROLES`` decides who may move THIS activity (the operator cuts,
    the bander bands and does the additional work).

    The order's own status is derived from here: starting the cut takes the
    order out of the queue, and closing the last applicable activity finishes
    it. The response carries ``orderStatus`` so the caller sees that.
    """
    return ok(
        svc.transition_activity(
            order_id,
            activity_type,
            data.status,
            actor=staff_actor(current_user),
            note=data.note,
            branch_scope=branch_scope,
        )
    )


@router.post(
    "/{order_id}/activities/{activity_type}/pause",
    response_model=DataResponse[ActivityResult],
)
def pause_order_activity(
    order_id: int,
    activity_type: ActivityType,
    data: ActivityPauseRequest,
    svc: OrderService = Depends(order_service),
    current_user: UserModel = Depends(require_permission("orders:activities")),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Pauses an activity in progress with the reason it cannot go on.

    No boards, no edge banding or a machine down: the stretch stays out of the
    worker's time, and the office is told. The activity keeps its
    ``in_progress`` status; ``pausedAt``/``pauseReason`` say it is paused.
    Idempotent. ``ACTIVITY_ROLES`` decides who may pause THIS activity.
    """
    return ok(
        svc.pause_activity(
            order_id,
            activity_type,
            data.reason,
            note=data.note,
            actor=staff_actor(current_user),
            branch_scope=branch_scope,
        )
    )


@router.post(
    "/{order_id}/activities/{activity_type}/resume",
    response_model=DataResponse[ActivityResult],
)
def resume_order_activity(
    order_id: int,
    activity_type: ActivityType,
    svc: OrderService = Depends(order_service),
    current_user: UserModel = Depends(require_permission("orders:activities")),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Lifts the pause of an activity. Idempotent: a no-op when it is not paused."""
    return ok(
        svc.resume_activity(
            order_id,
            activity_type,
            actor=staff_actor(current_user),
            branch_scope=branch_scope,
        )
    )


@router.post(
    "/{order_id}/payments",
    response_model=DataResponse[OrderResponse],
)
def add_order_payment(
    order_id: int,
    data: OrderPaymentCreate,
    svc: OrderService = Depends(order_service),
    current_user: UserModel = Depends(require_permission("orders:write")),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Registers money received after the sale, against the order's credit.

    Cash and/or transfer, never more than the balance. Works in every status
    after the queue, dispatched included: the client pays when they pay.
    """
    return ok(
        svc.add_payment(
            order_id,
            data,
            actor=staff_actor(current_user),
            branch_scope=branch_scope,
        )
    )


@router.post(
    "/{order_id}/payments/{payment_id}/void",
    response_model=DataResponse[OrderResponse],
)
def void_order_payment(
    order_id: int,
    payment_id: int,
    data: OrderPaymentVoid,
    svc: OrderService = Depends(order_service),
    current_user: UserModel = Depends(require_permission("orders:payments-void")),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Voids a payment registered by mistake (admin only). The row stays."""
    return ok(
        svc.void_payment(
            order_id,
            payment_id,
            data.reason,
            actor=staff_actor(current_user),
            branch_scope=branch_scope,
        )
    )


@router.get(
    "/{order_id}/cutting-plan",
    response_model=DataResponse[CuttingPlanResponse],
    dependencies=[_CUTTING],
)
def get_cutting_plan(
    order_id: int,
    svc: OrderService = Depends(order_service),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Cutting plan for the workshop view: physical boards, pieces and progress."""
    return ok(svc.get_cutting_plan(order_id, branch_scope=branch_scope))


@router.patch(
    "/{order_id}/cutting-plan/pieces/{piece_id}",
    response_model=DataResponse[PieceCutResponse],
)
def mark_piece_cut(
    order_id: int,
    piece_id: int,
    data: PieceCutUpdate,
    svc: OrderService = Depends(order_service),
    current_user: UserModel = Depends(require_permission("orders:cut")),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Marks (or unmarks, ``cut=false``) a placed piece as cut.

    Only with the order in ``cutting``. Idempotent: re-marking changes nothing.
    """
    return ok(
        svc.mark_piece_cut(
            order_id,
            piece_id,
            data.cut,
            actor=staff_actor(current_user),
            branch_scope=branch_scope,
        )
    )


@router.patch(
    "/{order_id}/invoice",
    response_model=DataResponse[OrderResponse],
    dependencies=[_WRITE],
)
def set_order_invoice(
    order_id: int,
    data: OrderInvoiceUpdate,
    svc: OrderService = Depends(order_service),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Associates the external invoice ID (stitches with the billing provider)."""
    return ok(
        svc.set_external_invoice_id(
            order_id, data.external_invoice_id, branch_scope=branch_scope
        )
    )


@router.patch(
    "/{order_id}/branch",
    response_model=DataResponse[OrderResponse],
)
def change_order_branch(
    order_id: int,
    data: OrderBranchUpdate,
    svc: OrderService = Depends(order_service),
    current_user: UserModel = Depends(require_permission("orders:write")),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Reassigns the order to another branch (load rebalancing on saturation).

    Admin/seller only; allowed while the order is ``confirmed``/``queued`` (before
    the shop floor starts). Documents reprint under the new branch's letterhead.
    """
    return ok(
        svc.change_branch(
            order_id,
            data.branch_id,
            actor=staff_actor(current_user),
            note=data.note,
            branch_scope=branch_scope,
        )
    )


@router.patch(
    "/{order_id}/client",
    response_model=DataResponse[OrderResponse],
)
def change_order_client(
    order_id: int,
    data: OrderClientUpdate,
    svc: OrderService = Depends(order_service),
    current_user: UserModel = Depends(require_permission("orders:write")),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Corrects the client of an order raised for the wrong one.

    Admin/seller only, and only while ``confirmed``: from the queue on the order
    is paid and invoiced under its client. The quote that minted it moves along.
    """
    return ok(
        svc.change_client(
            order_id,
            data.client_id,
            actor=staff_actor(current_user),
            note=data.note,
            branch_scope=branch_scope,
        )
    )


@router.patch(
    "/{order_id}/priority",
    response_model=DataResponse[OrderResponse],
)
def set_order_priority(
    order_id: int,
    data: OrderPriorityUpdate,
    svc: OrderService = Depends(order_service),
    current_user: UserModel = Depends(require_permission("orders:write")),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Marks (or unmarks) the order for priority attention on the workshop board.

    Admin/seller only: the shop floor sees the highlight and gets the order
    first, but must not be able to jump its own queue. Allowed while the order
    is open; idempotent.
    """
    return ok(
        svc.set_priority(
            order_id,
            data.is_priority,
            actor=staff_actor(current_user),
            note=data.note,
            branch_scope=branch_scope,
        )
    )


@router.get(
    "/{order_id}/billing-export",
    response_model=DataResponse[OrderExportResponse],
    dependencies=[_WRITE],
)
def export_order(
    order_id: int,
    svc: OrderService = Depends(order_service),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Neutral billing document for the external provider (billing=boards)."""
    return ok(svc.build_export(order_id, branch_scope=branch_scope))


# Exempt from the JSON envelope: PDF file transport (StreamingResponse) and its
# base64 variant are "the file, transported", not domain JSON resources.
@router.get("/{order_id}/document", dependencies=[_READ])
def get_order_document(
    order_id: int,
    format: str = _FORMAT_QUERY,
    svc: OrderService = Depends(order_service),
    att_svc: AttachmentService = Depends(attachment_service),
    settings_svc: SettingsService = Depends(settings_service),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """The order's ONLY document, as one PDF ready for the printer.

    Merges the ORDEN DE PEDIDO (frozen prices from the snapshot, plus the
    delivery block the client signs), the cut diagram on its own landscape pages,
    and every attachment (PDFs as-is, screenshots wrapped one per page).

    It is a committed document, not a proforma: the mutable quote lives on the
    pre-order and has no PDF of its own.
    """
    order = svc.get_scoped_or_404(order_id, branch_scope)
    carrier = DocumentCarrier.from_order(order, company=settings_svc.get_company())
    packet = build_order_packet(
        carrier, att_svc.iter_annex_bytes(order_id, branch_scope=branch_scope)
    )
    return pdf_response(packet, f"orden_pedido_{order.code or order.id}.pdf", format)


_PIECES_MEDIA_TYPES = {"csv": "text/csv; charset=utf-8", "xml": "application/xml"}


# Exempt from the JSON envelope: the file itself, for another program to read.
@router.get("/{order_id}/pieces/export", dependencies=[_READ])
def export_order_pieces(
    order_id: int,
    format: Literal["csv", "xml"] = Query(
        ...,
        description="'csv' or 'xml', both in the commercial cutting program's shape",
    ),
    svc: OrderService = Depends(order_service),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """The order's cut list, to load into the workshop's commercial cutting program.

    The inverse of the web's piece import: the frozen pieces, with the banding,
    the piece's own text and its workshop codes in the label.
    """
    order = svc.get_scoped_or_404(order_id, branch_scope)
    # The millimetres the order's plan was cut with, not today's settings, and
    # the reading of ``L`` it was printed with.
    snapshot = order.optimization_snapshot or {}
    rules = payload_cut_rules(snapshot)
    by_length = payload_reads_by_length(snapshot)
    if format == "csv":
        content = pieces_csv(order.pieces, rules, by_length)
    else:
        content = pieces_xml(
            order.pieces, rules, customer_name(order.client), by_length
        )
    filename = f"piezas_{order.code or order.id}.{format}"
    return Response(
        content,
        media_type=_PIECES_MEDIA_TYPES[format],
        headers={"Content-Disposition": _content_disposition(filename, "attachment")},
    )


# --------------------------------------------------------------------------- #
# Attachments (anexos): PDFs/screenshots attached while the order is still open
# (not completed/dispatched/cancelled). Upload/delete = admin+seller
# (orders:write); listing/download = anyone who reads the order (orders:read).
# --------------------------------------------------------------------------- #
@router.post(
    "/{order_id}/attachments",
    response_model=DataResponse[AttachmentResponse],
    status_code=201,
)
def add_order_attachment(
    order_id: int,
    file: UploadFile = File(..., description="PDF or image (PNG/JPEG) to attach"),
    svc: AttachmentService = Depends(attachment_service),
    current_user: UserModel = Depends(require_permission("orders:write")),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Attaches a PDF or screenshot to an order (only while it's not closed)."""
    return ok(
        svc.add_attachment(
            order_id, file, actor=staff_actor(current_user), branch_scope=branch_scope
        )
    )


@router.get(
    "/{order_id}/attachments",
    response_model=DataResponse[List[AttachmentResponse]],
    dependencies=[_READ],
)
def list_order_attachments(
    order_id: int,
    svc: AttachmentService = Depends(attachment_service),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Lists an order's attachments (metadata only; bytes via the download route)."""
    return ok(svc.list_attachments(order_id, branch_scope=branch_scope))


def _content_disposition(filename: str, disposition: str = "inline") -> str:
    """Builds a ``Content-Disposition`` header safe for any filename.

    HTTP header values must be latin-1 encodable, but user filenames can carry
    other characters (e.g. macOS screenshots use U+202F). Emits an ASCII-only
    ``filename`` fallback plus the RFC 5987 ``filename*`` with the real UTF-8 name.
    """
    ascii_fallback = filename.encode("ascii", "ignore").decode("ascii").replace('"', "")
    ascii_fallback = ascii_fallback or "archivo"
    encoded = quote(filename, safe="")
    return f"{disposition}; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}"


# Exempt from the JSON envelope: this streams the raw file bytes.
@router.get("/{order_id}/attachments/{attachment_id}", dependencies=[_READ])
def download_order_attachment(
    order_id: int,
    attachment_id: int,
    svc: AttachmentService = Depends(attachment_service),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Downloads (inline) the attachment's bytes with its original content type."""
    att = svc.get_attachment(order_id, attachment_id, branch_scope=branch_scope)
    return StreamingResponse(
        attachment_storage.open_stream(att.stored_key),
        media_type=att.content_type,
        headers={"Content-Disposition": _content_disposition(att.filename, "inline")},
    )


@router.delete("/{order_id}/attachments/{attachment_id}", status_code=204)
def delete_order_attachment(
    order_id: int,
    attachment_id: int,
    svc: AttachmentService = Depends(attachment_service),
    current_user: UserModel = Depends(require_permission("orders:write")),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Removes an attachment (only while the order is not closed)."""
    svc.delete_attachment(
        order_id,
        attachment_id,
        actor=staff_actor(current_user),
        branch_scope=branch_scope,
    )
