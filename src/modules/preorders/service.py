import logging
from datetime import date, datetime, timedelta
from typing import List, Optional, Tuple

from fastapi import Depends
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.orm import Session, joinedload

from src.modules.additional_services.model import AdditionalServiceModel
from src.modules.branches.model import BranchModel
from src.modules.branches.service import resolve_branch_for_create
from src.modules.clients.model import ClientModel
from src.modules.clients.service import client_label, require_phone
from src.modules.optimizations.pricing import build_pricing
from src.modules.optimizations.schemas import (
    AdditionalServiceLine,
    OptimizeRequest,
    OptimizeResponse,
    Requirement,
    validate_material_graph,
)
from src.modules.optimizations.service import OptimizationService
from src.modules.optimizations.service_lines import with_piece_lines

# Model only (never ``orders.service``): the listing reads the order's code, and
# the two modules' models import neither each other nor any service.
from src.modules.orders.model import OrderModel
from src.modules.preorders.model import (
    OPEN_STATUSES,
    TERMINAL_STATUSES,
    PreOrderModel,
    PreOrderStatus,
    PreOrderStatusHistoryModel,
)
from src.modules.preorders.schemas import (
    OptimizationSource,
    PreOrderCreate,
    PreOrderUpdate,
)
from src.modules.projects.model import (
    QUOTABLE_STATUSES,
    STATUS_LABELS,
    ProjectModel,
    ProjectStatus,
)
from src.modules.settings.service import SettingsService
from src.shared.audit import Actor, system_actor
from src.shared.branch_scope import BranchScopedMixin
from src.shared.business_time import local_midnight_utc
from src.shared.database import get_db
from src.shared.exceptions import (
    BusinessRuleError,
    EntityNotFoundError,
    ValidationError,
)

logger = logging.getLogger(__name__)

_OPEN_VALUES = [s.value for s in OPEN_STATUSES]
_TERMINAL_VALUES = [s.value for s in TERMINAL_STATUSES]


class PreOrderService(BranchScopedMixin):
    """Manages pre-orders: mutable CRUD, cache-first recompute and anti-abuse.

    Freezes nothing: stores the inputs (``materials`` + ``requirements``) and
    delegates the computation to ``OptimizationService.compute`` (cache-first)
    every time the quote needs to be shown. The immutable Order is minted
    separately, when the client confirms (see ``PreOrderReviewService``), and
    from then on a confirmed quote shows the plan and the money its order froze
    (``_frozen_order``): an engine upgrade or a catalog price change must never
    rewrite what was confirmed and cut.

    Branch-scoped (``BranchScopedMixin``): staff only sees/edits the ones in their
    branch; the admin (scope ``None``) sees all of them.
    """

    model = PreOrderModel

    def __init__(self, db: Session):
        self.db = db
        self.optimization_service = OptimizationService(db)
        self.settings_service = SettingsService(db)

    def get_or_404(self, preorder_id: int) -> PreOrderModel:
        preorder = self.db.get(PreOrderModel, preorder_id)
        if preorder is None:
            raise EntityNotFoundError("PreOrder", preorder_id)
        if self._expire_if_stale(preorder):
            self.db.commit()
            self.db.refresh(preorder)
        return preorder

    def list_preorders(
        self,
        status: Optional[List[PreOrderStatus]] = None,
        client_id: Optional[int] = None,
        branch_scope: Optional[int] = None,
        branch_filter: Optional[int] = None,
        limit: int = 20,
        offset: int = 0,
        search: Optional[str] = None,
        created_from: Optional[date] = None,
        created_to: Optional[date] = None,
        sort: str = "recent",
    ) -> Tuple[List[PreOrderModel], int]:
        """Lists pre-orders with a count: ``(items, total)``.

        ``status`` filters by one or more statuses (empty list/``None`` = all).
        ``branch_scope`` confines staff to their branch; the admin (``None``) sees
        all of them and can narrow with ``branch_filter``.

        ``search`` matches the quote code or the client (identifier/first/last
        name), and also the pre-order id when the term is all digits -- the same
        contract the orders listing offers.

        ``sort`` defaults to ``recent``: unlike orders, nothing reads this
        listing FIFO, and newest-first is what it has always returned.
        """
        self._sweep_expired()
        # ``PreOrderSummaryResponse`` embeds the client, the branch and now the
        # order's code, so without this every row fires three lazy loads.
        # ``load_only`` on the order is load-bearing: an order carries the frozen
        # cutting plan in ``optimization_snapshot``, the heaviest JSON in the
        # system, and all this needs from it is the code.
        query = self.db.query(PreOrderModel).options(
            joinedload(PreOrderModel.client),
            joinedload(PreOrderModel.branch),
            joinedload(PreOrderModel.order).load_only(OrderModel.id, OrderModel.code),
        )
        if status:
            query = query.filter(PreOrderModel.status.in_([s.value for s in status]))
        if client_id is not None:
            query = query.filter(PreOrderModel.client_id == client_id)
        if search:
            pattern = f"%{search}%"
            # Outer join: a pre-order always has a client, but the join must not
            # silently drop rows if that ever stops holding.
            query = query.outerjoin(
                ClientModel, PreOrderModel.client_id == ClientModel.id
            )
            term = (
                PreOrderModel.code.ilike(pattern)
                | ClientModel.identifier.ilike(pattern)
                | ClientModel.first_name.ilike(pattern)
                | ClientModel.last_name.ilike(pattern)
            )
            if search.strip().isdigit():
                term = term | (PreOrderModel.id == int(search.strip()))
            query = query.filter(term)
        # The days are the business's (``business_time``), not UTC's: ``created_at``
        # is stored UTC-naive and a UTC day runs 19:00 to 19:00 in Ecuador, so a
        # quote raised at 20:00 used to land on the next day. ``created_to`` is
        # inclusive: compare against the next local midnight.
        if created_from is not None:
            query = query.filter(
                PreOrderModel.created_at >= local_midnight_utc(created_from)
            )
        if created_to is not None:
            query = query.filter(
                PreOrderModel.created_at
                < local_midnight_utc(created_to + timedelta(days=1))
            )
        query = self._apply_branch_scope(query, branch_scope, branch_filter)
        total = query.count()
        order_by = (
            PreOrderModel.id.asc() if sort == "oldest" else PreOrderModel.id.desc()
        )
        items = query.order_by(order_by).offset(offset).limit(limit).all()
        return items, total

    def create(
        self,
        data: PreOrderCreate,
        actor: Optional[Actor] = None,
        branch_scope: Optional[int] = None,
        default_branch_id: Optional[int] = None,
        note: str = "Pre-orden creada",
        require_complete: bool = True,
    ) -> PreOrderModel:
        """Creates an open (``draft``) pre-order with the optimizer inputs.

        The branch is resolved from ``branch_scope``: the operator is pinned to
        their own; global roles (admin/seller) use ``data.branch_id`` if given,
        otherwise ``default_branch_id`` (the creator's base branch — the seller
        defaults to one, the admin has none and must provide ``branchId``). The
        anti-abuse cap is per branch.

        ``note`` is what the birth entry of the history says; ``duplicate``
        overrides it to name the quote this one was copied from, which is the
        whole of the copy's traceability (there is no ``duplicated_from`` column).

        A quote whose plan leaves a piece uncut is refused (``_require_complete``);
        only ``duplicate`` turns that off, see there.

        ``project_id`` links the quote to the designer's project it was made
        from, which must be ready (``_quotable_project``) and becomes ``quoted``
        in the same commit.
        """
        actor = actor or system_actor()
        if self.db.get(ClientModel, data.client_id) is None:
            raise EntityNotFoundError("Client", data.client_id)
        project = self._quotable_project(data.project_id)
        branch_id = resolve_branch_for_create(
            self.db, branch_scope, data.branch_id, default_branch_id
        )
        self._enforce_open_cap(data.client_id, branch_id)
        if data.layout_adjustments:
            self.optimization_service.validate_layout_adjustments(
                OptimizeRequest(
                    materials=data.materials,
                    requirements=data.requirements,
                    variant=data.variant,
                    layout_adjustments=data.layout_adjustments,
                )
            )
        if require_complete:
            self._require_complete(
                data.materials,
                data.requirements,
                data.variant,
                data.layout_adjustments,
            )
        validity_days = self.settings_service.get_preorder_config()[
            "preorder_validity_days"
        ]
        now = datetime.utcnow()
        preorder = PreOrderModel(
            client_id=data.client_id,
            branch_id=branch_id,
            status=PreOrderStatus.draft.value,
            materials=[m.model_dump(mode="json") for m in data.materials],
            requirements=[r.model_dump(mode="json") for r in data.requirements],
            additional_services=self._service_lines(
                data.additional_services, data.requirements
            ),
            price_level=data.price_level,
            variant=data.variant,
            layout_adjustments=(
                [a.model_dump(mode="json") for a in data.layout_adjustments]
                if data.layout_adjustments
                else None
            ),
            source=data.source,
            notes=data.notes,
            project_id=data.project_id,
            created_at=now,
            expires_at=now + timedelta(days=validity_days),
            created_by=actor.user_id,
        )
        self._record_transition(preorder, None, PreOrderStatus.draft, actor, note=note)
        if project is not None and project.status == ProjectStatus.ready.value:
            project.status = ProjectStatus.quoted.value
            if actor.user_id is not None:
                project.updated_by = actor.user_id
        self.db.add(preorder)
        self.db.flush()  # assigns the id needed to build the readable code
        preorder.code = f"PRE-{now.year}-{preorder.id:04d}"
        self.db.commit()
        self.db.refresh(preorder)
        return preorder

    def _service_lines(
        self,
        lines: List[AdditionalServiceLine],
        requirements: List[Requirement],
    ) -> List[dict]:
        """The service lines a quote is saved with, the pieces' own counted off
        its cut list (``service_lines``) whatever quantity was sent."""
        services = {s.id: s for s in self.db.query(AdditionalServiceModel)}
        return [
            s.model_dump(mode="json")
            for s in with_piece_lines(lines, requirements, services)
        ]

    def _quotable_project(self, project_id: Optional[int]) -> Optional[ProjectModel]:
        """The project a quote is made from, checked before anything is written.

        It must have been handed to the sellers (``ready``) or quoted already (a
        rejected quote is re-quoted from the same project). One in progress is
        still being drawn, and an archived one was shelved by its designer.
        """
        if project_id is None:
            return None
        project = self.db.get(ProjectModel, project_id)
        if project is None:
            raise EntityNotFoundError("Project", project_id)
        status = ProjectStatus(project.status)
        if status not in QUOTABLE_STATUSES:
            raise ValidationError(
                f"El proyecto está {STATUS_LABELS[status]}: solo se cotiza un "
                "proyecto listo.",
                field="projectId",
            )
        return project

    def duplicate(
        self,
        preorder_id: int,
        actor: Optional[Actor] = None,
        branch_scope: Optional[int] = None,
    ) -> PreOrderModel:
        """Creates a fresh quote from a closed one, with the same inputs.

        The case is the expired quote: once past its validity a pre-order is
        dead for good (``_ensure_open`` blocks every edit, the review link
        cannot be reissued and the public confirm answers "solicita una nueva"),
        so re-quoting means a NEW row rather than reopening this one. The same
        applies to a ``rejected``/``cancelled`` one, and to a ``confirmed`` one
        when the client orders the same job again.

        Nothing is frozen on the way: the copy re-optimizes on every read like
        any other pre-order, so it quotes itself at today's catalog prices and
        the current tax rate.
        """
        source = self.get_scoped_or_404(preorder_id, branch_scope)
        # After ``get_scoped_or_404``, never before: that getter runs the lazy
        # expiry, so a quote that just crossed its validity is marked ``expired``
        # here and becomes duplicable in this same call.
        if source.status not in _TERMINAL_VALUES:
            raise BusinessRuleError(
                "Solo se puede duplicar una cotización cerrada (vencida, "
                "rechazada, cancelada o confirmada); una cotización abierta se "
                "edita."
            )
        # Rebuilt as a ``PreOrderCreate`` rather than copied column by column:
        # the stored JSON is ``model_dump(mode="json")``, the same round trip
        # ``build_request`` does on every read, and going through the schema
        # brings back ``validate_material_graph`` plus everything ``create``
        # owns (client check, branch resolution, the open cap, the new
        # ``expires_at`` and the new ``code``).
        data = PreOrderCreate(
            materials=source.materials,
            requirements=source.requirements,
            additional_services=source.additional_services,
            client_id=source.client_id,
            branch_id=source.branch_id,
            price_level=source.price_level,
            variant=source.variant or 0,
            # Pruned, not copied: the source may have closed long ago, and a
            # hand adjustment today's catalog no longer admits (a half board it
            # stopped selling, a changed kerf) must not make the copy fail.
            layout_adjustments=self.optimization_service.prune_layout_adjustments(
                self.build_request(source)
            ),
            notes=source.notes,
            source=source.source,
        )
        return self.create(
            data,
            actor=actor,
            branch_scope=branch_scope,
            # The copy stays in the source's branch. ``branch_id`` covers the
            # global roles (the only ones that reach this router) and the
            # default covers the admin, who has no base branch to fall back to.
            default_branch_id=source.branch_id,
            note=f"Duplicada desde {source.code}",
            # Not checked for pieces left uncut, on purpose: copying a closed quote
            # is how one that has them gets fixed, and the copy is a draft that can
            # be neither saved nor sent until it is. It also keeps this endpoint
            # from running the optimization (see the router).
            require_complete=False,
        )

    def update(
        self,
        preorder_id: int,
        data: PreOrderUpdate,
        actor: Optional[Actor] = None,
        branch_scope: Optional[int] = None,
    ) -> PreOrderModel:
        """Edits an open pre-order; rejects it if already terminal (confirmed/etc.)."""
        actor = actor or system_actor()
        preorder = self.get_scoped_or_404(preorder_id, branch_scope)
        self._ensure_open(preorder)
        fields = data.model_dump(exclude_unset=True)
        # The same gates as ``change_client``, so a client sent here is no
        # second door with laxer rules; checked now, assigned with the rest.
        new_client = (
            self._client_change_target(preorder, data.client_id)
            if data.client_id is not None
            else None
        )
        inputs_changed = data.materials is not None or data.requirements is not None
        next_materials = (
            [m.model_dump(mode="json") for m in data.materials]
            if data.materials is not None
            else preorder.materials
        )
        next_requirements = (
            [r.model_dump(mode="json") for r in data.requirements]
            if data.requirements is not None
            else preorder.requirements
        )
        if inputs_changed:
            # Validated on the MERGED pair and BEFORE anything is assigned. Merged,
            # because an update that only sends materials can still orphan a stored
            # requirement; before, because raising afterwards would leave the
            # rejected lists on the instance, and this session goes on to serve the
            # rest of the request from its identity map. Without this check the
            # pre-order was saved and only failed on the next READ, as a 500:
            # ``build_request`` re-validates and raises a raw Pydantic error.
            try:
                validate_material_graph(next_materials, next_requirements)
            except ValueError as exc:
                raise ValidationError(str(exc))
        # The hand adjustments are checked against the inputs they will be read
        # with, and before anything is assigned, for the same two reasons. Sent
        # explicitly they must hold (422 otherwise); left out while the cut list
        # or the materials change, the pools the change broke are dropped
        # instead of failing an edit the seller made somewhere else.
        next_adjustments = preorder.layout_adjustments
        if "layout_adjustments" in fields:
            next_adjustments = (
                [a.model_dump(mode="json") for a in data.layout_adjustments]
                if data.layout_adjustments
                else None
            )
            if next_adjustments:
                self.optimization_service.validate_layout_adjustments(
                    OptimizeRequest(
                        materials=next_materials,
                        requirements=next_requirements,
                        variant=(
                            data.variant
                            if data.variant is not None
                            else preorder.variant or 0
                        ),
                        layout_adjustments=next_adjustments,
                    )
                )
        elif inputs_changed and next_adjustments:
            next_adjustments = self.optimization_service.prune_layout_adjustments(
                OptimizeRequest(
                    materials=next_materials,
                    requirements=next_requirements,
                    layout_adjustments=next_adjustments,
                )
            )
        # On every edit, not only one that touches the cut list: a quote saved
        # before this rule existed with pieces left out (pre-order 157) must not
        # be saved again as it is. Costs nothing extra, since the detail the
        # router answers with computes this same plan right after.
        self._require_complete(
            next_materials,
            next_requirements,
            data.variant if data.variant is not None else preorder.variant or 0,
            next_adjustments,
        )
        if new_client is not None:
            self._apply_client_change(preorder, new_client, actor)
        if inputs_changed:
            preorder.materials = next_materials
            preorder.requirements = next_requirements
        preorder.layout_adjustments = next_adjustments
        # On an edit of the cut list too: the lines its pieces carry follow it.
        # Any other edit leaves the lines exactly as they were saved.
        if data.additional_services is not None or data.requirements is not None:
            preorder.additional_services = self._service_lines(
                data.additional_services
                if data.additional_services is not None
                else [
                    AdditionalServiceLine.model_validate(s)
                    for s in preorder.additional_services or []
                ],
                [Requirement.model_validate(r) for r in next_requirements],
            )
        if data.price_level is not None:
            preorder.price_level = data.price_level
        if data.variant is not None:
            preorder.variant = data.variant
        if "notes" in fields:
            preorder.notes = data.notes
        if "source" in fields:
            preorder.source = data.source
        # If the client had requested changes, editing = "addressed": the pre-order
        # goes back to 'sent' (the ball returns to the client) and the request is cleared.
        if preorder.status == PreOrderStatus.changes_requested.value:
            self._record_transition(
                preorder,
                preorder.status,
                PreOrderStatus.sent,
                actor,
                note="Cambios atendidos; reenviada al cliente",
            )
            preorder.status = PreOrderStatus.sent.value
            preorder.client_note = None
        preorder.updated_by = actor.user_id
        self.db.commit()
        self.db.refresh(preorder)
        return preorder

    def change_client(
        self,
        preorder_id: int,
        client_id: int,
        actor: Optional[Actor] = None,
        branch_scope: Optional[int] = None,
    ) -> PreOrderModel:
        """Corrects the client of an open pre-order: the seller picked the wrong one.

        Leaves the status and the review link alone on purpose. The seller sends
        that link by hand to the person they are dealing with, so what was wrong
        is the record, not who holds the link -- and the public review reads the
        client live, so the same link now shows the right one. Nothing is
        recomputed either: the client is not in the optimization hash and carries
        no price level. Idempotent: the same client changes nothing.
        """
        actor = actor or system_actor()
        preorder = self.get_scoped_or_404(preorder_id, branch_scope)
        self._ensure_open(preorder)
        new_client = self._client_change_target(preorder, client_id)
        if new_client is None:
            return preorder
        self._apply_client_change(preorder, new_client, actor)
        preorder.updated_by = actor.user_id
        self.db.commit()
        self.db.refresh(preorder)
        return preorder

    def _client_change_target(
        self, preorder: PreOrderModel, client_id: int
    ) -> Optional[ClientModel]:
        """The client an open pre-order may move to, or ``None`` if it is the same.

        Gates only (rule 7: nothing is assigned here):

        - the client exists;
        - once the quote left ``draft`` it was sent through a review link, which
          is only issued to a client with a phone (``review_service.generate``),
          so the new one needs one too;
        - the per-client cap on open quotes counts this one for the new client.
        """
        if client_id == preorder.client_id:
            return None
        client = self.db.get(ClientModel, client_id)
        if client is None:
            raise EntityNotFoundError("Client", client_id)
        if preorder.status != PreOrderStatus.draft.value:
            require_phone(client)
        self._enforce_open_cap(client_id, preorder.branch_id)
        return client

    def _apply_client_change(
        self, preorder: PreOrderModel, client: ClientModel, actor: Actor
    ) -> None:
        """Moves the pre-order to ``client`` with an audit row (the caller commits).

        A history row with ``from == to``, the shape a non-transition takes in
        the orders' history too: the status does not move, the note says what did.
        """
        previous = preorder.client
        status = PreOrderStatus(preorder.status)
        self._record_transition(
            preorder,
            status.value,
            status,
            actor,
            note=f"Cliente cambiado: {client_label(previous)} → {client_label(client)}",
        )
        preorder.client = client

    def change_branch(
        self,
        preorder_id: int,
        branch_id: int,
        actor: Optional[Actor] = None,
        branch_scope: Optional[int] = None,
    ) -> PreOrderModel:
        """Corrects the branch of an open pre-order: it was raised in the wrong one.

        Same shape as ``change_client``, and for the same reasons it leaves the
        status and the review link alone: the public review reads the branch
        live (the letterhead too), and the order a confirm mints is born in the
        branch the quote is in by then. Nothing is recomputed: the branch is not
        in the optimization hash. Idempotent: the same branch changes nothing.

        Gates first, all of them before anything is assigned (rule 7):

        - the quote is open;
        - the target exists and is active (``resolve_branch_for_create``, the
          rule a creation follows);
        - the per-client cap on open quotes is counted per branch, so it is
          counted in the target for this quote's client.
        """
        actor = actor or system_actor()
        preorder = self.get_scoped_or_404(preorder_id, branch_scope)
        self._ensure_open(preorder)
        target_id = resolve_branch_for_create(self.db, None, branch_id)
        if target_id == preorder.branch_id:
            return preorder
        self._enforce_open_cap(preorder.client_id, target_id)
        # In the identity map already: the resolver fetched it.
        target = self.db.get(BranchModel, target_id)
        status = PreOrderStatus(preorder.status)
        self._record_transition(
            preorder,
            status.value,
            status,
            actor,
            note=(
                f"Sucursal cambiada: {_branch_label(preorder.branch)} → "
                f"{_branch_label(target)}"
            ),
        )
        preorder.branch = target
        preorder.updated_by = actor.user_id
        self.db.commit()
        self.db.refresh(preorder)
        return preorder

    def delete(self, preorder_id: int, branch_scope: Optional[int] = None) -> None:
        """Deletes a pre-order (unless already confirmed: it has a live order)."""
        preorder = self.get_scoped_or_404(preorder_id, branch_scope)
        if preorder.status == PreOrderStatus.confirmed.value:
            raise BusinessRuleError(
                "No se puede eliminar una pre-orden ya confirmada; la orden generada "
                "es la fuente de verdad."
            )
        self.db.delete(preorder)
        self.db.commit()

    def build_request(self, preorder: PreOrderModel) -> OptimizeRequest:
        """Rebuilds the ``OptimizeRequest`` from the stored inputs.

        Carries the price level so ``compute`` re-prices the marked boards and
        ``optimize_response`` attaches the ``pricing`` block (it doesn't affect
        geometry or the hash) and the stored ``variant`` to reproduce the same
        layout (this one does affect geometry and the hash). The stored hand
        adjustments ride along and are laid over the result leniently: one that
        no longer holds is dropped and reported, never an error on a read.
        """
        return OptimizeRequest(
            materials=preorder.materials,
            requirements=preorder.requirements,
            client_id=preorder.client_id,
            price_level=preorder.price_level,
            variant=preorder.variant or 0,
            layout_adjustments=preorder.layout_adjustments,
        )

    def _require_complete(
        self, materials, requirements, variant: int, layout_adjustments
    ) -> None:
        """Refuses (422 ``UNPLACED_PIECES``) inputs whose plan leaves a piece uncut.

        Cache-first like every read: the wizard optimized these same inputs a
        moment ago, so on a create this is a cache hit.
        """
        self.optimization_service.compute(
            OptimizeRequest(
                materials=materials,
                requirements=requirements,
                variant=variant,
                layout_adjustments=layout_adjustments,
            ),
            require_complete=True,
        )

    @staticmethod
    def _frozen_order(preorder: PreOrderModel) -> Optional[OrderModel]:
        """The order whose snapshot a confirmed pre-order shows, if it has one.

        Only ``confirmed``: every other status still quotes live. The FK is
        ``SET NULL``, so a confirmed pre-order may have lost its order, and a
        snapshot without ``layouts`` or ``pricing`` is no quote to show; all of
        those recompute.
        """
        if preorder.status != PreOrderStatus.confirmed.value:
            return None
        order = preorder.order
        snapshot = (order.optimization_snapshot if order is not None else None) or {}
        if not snapshot.get("layouts") or not snapshot.get("pricing"):
            return None
        return order

    def quoted_payload(self, preorder: PreOrderModel) -> Tuple[dict, dict]:
        """The payload and money block the quote shows: ``(payload, pricing)``.

        A confirmed quote reads its order's snapshot, whose ``pricing`` is the
        money frozen with it; any other recomputes (cache-first) at live prices.
        """
        order = self._frozen_order(preorder)
        if order is not None:
            snapshot = order.optimization_snapshot
            return snapshot, snapshot["pricing"]
        payload, _ = self.compute_payload(preorder)
        return payload, self.build_pricing_for(preorder, payload)

    def compute_payload(self, preorder: PreOrderModel) -> Tuple[dict, str]:
        """Optimizer payload (cache-first) for the pre-order."""
        return self.optimization_service.compute(self.build_request(preorder))

    def build_pricing_for(self, preorder: PreOrderModel, payload: dict) -> dict:
        """Live money block for the pre-order (incl. services and tax).

        ``payload`` must come from ``compute_payload``, which already re-priced
        the marked boards at the stored level; this only adds the services and
        the current tax rate on top.
        """
        return build_pricing(
            payload,
            preorder.price_level,
            preorder.additional_services,
            self.settings_service.get_tax_rate(),
        )

    def build_optimize_response(
        self, preorder: PreOrderModel
    ) -> Tuple[OptimizeResponse, OptimizationSource]:
        """Optimization response (with client) for the internal detail view.

        A confirmed quote answers with its order's snapshot (``"order"``).
        Otherwise it recomputes (``"live"``), threading the stored services so
        ``optimization.pricing`` already reflects the services-inclusive total.
        A snapshot that no longer validates falls back to the recompute: a read
        never raises (rule 4).
        """
        order = self._frozen_order(preorder)
        if order is not None:
            try:
                return (
                    self.optimization_service.frozen_response(
                        order.optimization_snapshot,
                        client=preorder.client,
                        plan_hash=order.optimization_hash,
                        # Read off the stored JSON, never re-validated: a
                        # snapshot read must not raise (rule 4).
                        anchor_of={
                            m.get("key"): m.get("pool_key") or m.get("key")
                            for m in preorder.materials or []
                        },
                    ),
                    "order",
                )
            except (PydanticValidationError, KeyError):
                logger.warning(
                    "preorder %s: the snapshot of order %s does not validate; "
                    "recomputing the quote live",
                    preorder.id,
                    order.id,
                    exc_info=True,
                )
        return (
            self.optimization_service.optimize_response(
                self.build_request(preorder),
                additional_services=preorder.additional_services,
            ),
            "live",
        )

    def _record_transition(
        self,
        preorder: PreOrderModel,
        from_status: Optional[str],
        to_status: PreOrderStatus,
        actor: Actor,
        note: Optional[str] = None,
    ) -> None:
        """Appends a transition history entry (the caller persists it)."""
        preorder.history.append(
            PreOrderStatusHistoryModel(
                from_status=from_status,
                to_status=to_status.value,
                actor=actor.type,
                actor_user_id=actor.user_id,
                actor_label=actor.label,
                note=note,
            )
        )

    def _ensure_open(self, preorder: PreOrderModel) -> None:
        if preorder.status not in _OPEN_VALUES:
            raise BusinessRuleError(
                f"La pre-orden está en estado '{preorder.status}' y ya no puede "
                "editarse."
            )

    def _sweep_expired(self) -> None:
        """Expires (and persists) any open ones past their validity before count/page."""
        stale = (
            self.db.query(PreOrderModel)
            .filter(
                PreOrderModel.status.in_(_OPEN_VALUES),
                PreOrderModel.expires_at < datetime.utcnow(),
            )
            .all()
        )
        if any([self._expire_if_stale(p) for p in stale]):
            self.db.commit()

    def _expire_if_stale(self, preorder: PreOrderModel) -> bool:
        """Marks an open pre-order as ``expired`` once its validity period is over."""
        if (
            preorder.expires_at is not None
            and preorder.status in _OPEN_VALUES
            and preorder.expires_at < datetime.utcnow()
        ):
            self._record_transition(
                preorder,
                preorder.status,
                PreOrderStatus.expired,
                system_actor(),
                note="Vigencia vencida",
            )
            preorder.status = PreOrderStatus.expired.value
            return True
        return False

    def _enforce_open_cap(self, client_id: int, branch_id: int) -> None:
        """Blocks if the client exceeds the open pre-orders cap for the branch.

        The cap is counted per ``(branch, client)``: the same client can have open
        quotes in different branches without them interfering with each other.
        """
        candidates = (
            self.db.query(PreOrderModel)
            .filter(
                PreOrderModel.client_id == client_id,
                PreOrderModel.branch_id == branch_id,
                PreOrderModel.status.in_(_OPEN_VALUES),
            )
            .all()
        )
        if any([self._expire_if_stale(p) for p in candidates]):
            self.db.commit()
        active = sum(1 for p in candidates if p.status in _OPEN_VALUES)
        cap = self.settings_service.get_preorder_config()[
            "max_open_preorders_per_client"
        ]
        if active >= cap:
            raise BusinessRuleError(
                f"El cliente ya tiene {active} pre-orden(es) abierta(s); "
                "ciérrelas o espere a que expiren antes de crear otra."
            )


def _branch_label(branch: BranchModel) -> str:
    """How a branch reads in a history note: name and code, like ``client_label``."""
    return f"{branch.name} ({branch.code})"


def preorder_service(db: Session = Depends(get_db)) -> PreOrderService:
    """Provider for ``PreOrderService`` injection in routes."""
    return PreOrderService(db)
