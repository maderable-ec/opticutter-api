from datetime import date
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, Query

from src.modules.preorders.model import PreOrderModel, PreOrderStatus
from src.modules.preorders.review_service import (
    PreOrderReviewService,
    preorder_review_service,
)
from src.modules.preorders.schemas import (
    PreOrderBranchUpdate,
    PreOrderClientUpdate,
    PreOrderCreate,
    PreOrderResponse,
    PreOrderSummaryResponse,
    PreOrderUpdate,
    ReviewLinkInfoResponse,
    ReviewLinkResponse,
)
from src.modules.preorders.service import PreOrderService, preorder_service
from src.modules.users.dependencies import (
    get_branch_scope,
    get_current_user,
    require_permission,
)
from src.modules.users.model import UserModel
from src.shared.audit import staff_actor
from src.shared.pagination import PageParams
from src.shared.responses import (
    ERROR_RESPONSES,
    DataResponse,
    PaginatedResponse,
    ok,
    page,
)

# Pre-orders (internal quote): "administrador" and "vendedor"
# (RESOURCE_ROLES["preorders"]). The public client flow lives in
# ``public_router.py`` and authenticates solely via the link token.
router = APIRouter(
    prefix="/preorders",
    tags=["preorders"],
    responses=ERROR_RESPONSES,
    dependencies=[Depends(require_permission("preorders"))],
)


def _detail(svc: PreOrderService, preorder: PreOrderModel) -> PreOrderResponse:
    """Pre-order detail with its optimization.

    Recomputed at live prices, except a confirmed quote, which shows the plan and
    prices its order froze (``optimizationSource`` says which).
    """
    optimization, source = svc.build_optimize_response(preorder)
    return PreOrderResponse(
        id=preorder.id,
        code=preorder.code,
        client=preorder.client,
        branch=preorder.branch,
        status=PreOrderStatus(preorder.status),
        price_level=preorder.price_level,
        variant=preorder.variant,
        layout_adjustments=preorder.layout_adjustments,
        notes=preorder.notes,
        client_note=preorder.client_note,
        source=preorder.source,
        order_id=preorder.order_id,
        order_code=preorder.order_code,
        project_id=preorder.project_id,
        created_at=preorder.created_at,
        updated_at=preorder.updated_at,
        sent_at=preorder.sent_at,
        confirmed_at=preorder.confirmed_at,
        expires_at=preorder.expires_at,
        materials=preorder.materials,
        requirements=preorder.requirements,
        additional_services=preorder.additional_services,
        optimization=optimization,
        optimization_source=source,
        history=preorder.history,
    )


@router.post("/", response_model=DataResponse[PreOrderResponse], status_code=201)
def create_preorder(
    data: PreOrderCreate,
    svc: PreOrderService = Depends(preorder_service),
    current_user: UserModel = Depends(get_current_user),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Creates a pre-order (mutable quote) with the optimizer inputs.

    The operator creates it in their own branch; the seller defaults to their
    base branch (can override it with ``branchId``); the admin must provide
    ``branchId``.
    """
    return ok(
        _detail(
            svc,
            svc.create(
                data,
                actor=staff_actor(current_user),
                branch_scope=branch_scope,
                default_branch_id=current_user.branch_id,
            ),
        )
    )


@router.get("/", response_model=PaginatedResponse[PreOrderSummaryResponse])
def list_preorders(
    status: Optional[List[PreOrderStatus]] = Query(
        default=None,
        description="Filter pre-orders by one or more statuses (repeat the parameter)",
    ),
    client_id: Optional[int] = Query(
        default=None, alias="clientId", description="Filter by client"
    ),
    branch_id: Optional[int] = Query(
        default=None,
        alias="branchId",
        description="Global roles only (admin/seller): narrows the listing to a "
        "branch (empty = all)",
    ),
    search: Optional[str] = Query(
        default=None,
        description="Search by quote code or id, or by client identifier/name",
    ),
    created_from: Optional[date] = Query(
        default=None,
        alias="createdFrom",
        description="Only pre-orders created on or after this day (business day, America/Guayaquil, inclusive)",
    ),
    created_to: Optional[date] = Query(
        default=None,
        alias="createdTo",
        description="Only pre-orders created on or before this day (business day, America/Guayaquil, inclusive)",
    ),
    sort: Literal["oldest", "recent"] = Query(
        default="recent",
        description="Listing order: 'recent' first (the default this listing has "
        "always had) or 'oldest' first",
    ),
    paging: PageParams = Depends(),
    svc: PreOrderService = Depends(preorder_service),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Lists pre-orders (lightweight summary) with optional filters and pagination.

    The operator only sees the ones in their branch; global roles (admin/seller)
    see all of them (or filter with ``branchId``).
    """
    items, total = svc.list_preorders(
        status=status,
        client_id=client_id,
        branch_scope=branch_scope,
        branch_filter=branch_id,
        limit=paging.limit,
        offset=paging.offset,
        search=search,
        created_from=created_from,
        created_to=created_to,
        sort=sort,
    )
    return page(items, total, paging.limit, paging.offset)


@router.get("/{preorder_id}", response_model=DataResponse[PreOrderResponse])
def get_preorder(
    preorder_id: int,
    svc: PreOrderService = Depends(preorder_service),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Gets a pre-order by ID with its optimization (the order's once confirmed)."""
    return ok(_detail(svc, svc.get_scoped_or_404(preorder_id, branch_scope)))


@router.put("/{preorder_id}", response_model=DataResponse[PreOrderResponse])
def update_preorder(
    preorder_id: int,
    data: PreOrderUpdate,
    svc: PreOrderService = Depends(preorder_service),
    current_user: UserModel = Depends(get_current_user),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Edits an open pre-order (draft/sent/changes_requested)."""
    return ok(
        _detail(
            svc,
            svc.update(
                preorder_id,
                data,
                actor=staff_actor(current_user),
                branch_scope=branch_scope,
            ),
        )
    )


@router.patch("/{preorder_id}/client", response_model=DataResponse[PreOrderResponse])
def change_preorder_client(
    preorder_id: int,
    data: PreOrderClientUpdate,
    svc: PreOrderService = Depends(preorder_service),
    current_user: UserModel = Depends(get_current_user),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Corrects the client of an open pre-order (draft/sent/changes_requested).

    Keeps the status and the review link: the same link shows the new client.
    Once the quote left ``draft`` the new client needs a phone, and the
    per-client cap on open quotes applies to it. Leaves a history entry.
    """
    return ok(
        _detail(
            svc,
            svc.change_client(
                preorder_id,
                data.client_id,
                actor=staff_actor(current_user),
                branch_scope=branch_scope,
            ),
        )
    )


@router.patch("/{preorder_id}/branch", response_model=DataResponse[PreOrderResponse])
def change_preorder_branch(
    preorder_id: int,
    data: PreOrderBranchUpdate,
    svc: PreOrderService = Depends(preorder_service),
    current_user: UserModel = Depends(get_current_user),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Corrects the branch of an open pre-order (draft/sent/changes_requested).

    Keeps the status and the review link; the order a confirm creates is born
    in the new branch. The target must be active, and the per-client cap on
    open quotes is counted there. Leaves a history entry.
    """
    return ok(
        _detail(
            svc,
            svc.change_branch(
                preorder_id,
                data.branch_id,
                actor=staff_actor(current_user),
                branch_scope=branch_scope,
            ),
        )
    )


@router.post(
    "/{preorder_id}/duplicate",
    response_model=DataResponse[PreOrderSummaryResponse],
    status_code=201,
)
def duplicate_preorder(
    preorder_id: int,
    svc: PreOrderService = Depends(preorder_service),
    current_user: UserModel = Depends(get_current_user),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Creates a new quote from a closed one (expired/rejected/cancelled/confirmed).

    Copies the optimizer inputs, the services, the price level, the variant and
    the commercial reference into a fresh ``draft`` in the same branch; the copy
    re-optimizes on read, so it quotes at today's prices.

    Answers with the SUMMARY and not the detail on purpose: the detail recomputes
    the optimization, which costs tens of seconds on a big job. The caller only
    needs the id to redirect, and the destination page computes it once, behind
    its own loading state, instead of leaving a button hanging.
    """
    return ok(
        svc.duplicate(
            preorder_id,
            actor=staff_actor(current_user),
            branch_scope=branch_scope,
        )
    )


@router.delete("/{preorder_id}", status_code=204)
def delete_preorder(
    preorder_id: int,
    svc: PreOrderService = Depends(preorder_service),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Deletes a pre-order (unless already confirmed)."""
    svc.delete(preorder_id, branch_scope=branch_scope)


@router.post(
    "/{preorder_id}/review-link",
    response_model=DataResponse[ReviewLinkResponse],
    status_code=201,
)
def create_review_link(
    preorder_id: int,
    svc: PreOrderReviewService = Depends(preorder_review_service),
    current_user: UserModel = Depends(get_current_user),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Generates the client review link (revokes the previous one, if any).

    Transitions the pre-order to ``sent``. The token is only exposed in this
    response; if lost, it must be regenerated.
    """
    link, raw_token = svc.generate(
        preorder_id, actor=staff_actor(current_user), branch_scope=branch_scope
    )
    return ok(
        ReviewLinkResponse(
            token=raw_token,
            url=svc.build_url(raw_token),
            status=link.status,
            expires_at=link.expires_at,
            created_at=link.created_at,
        )
    )


@router.get(
    "/{preorder_id}/review-link", response_model=DataResponse[ReviewLinkInfoResponse]
)
def get_review_link_info(
    preorder_id: int,
    svc: PreOrderReviewService = Depends(preorder_review_service),
    branch_scope: Optional[int] = Depends(get_branch_scope),
):
    """Metadata of the latest review link (without the token, unrecoverable)."""
    return ok(svc.get_latest_info(preorder_id, branch_scope=branch_scope))
