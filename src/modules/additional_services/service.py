from typing import List, Optional, Tuple

from fastapi import Depends
from sqlalchemy.orm import Session

from src.modules.additional_services.model import (
    AdditionalServiceModel,
    ServiceCharge,
)
from src.modules.additional_services.schemas import (
    AdditionalServiceCreate,
    AdditionalServiceUpdate,
)
from src.shared.crud import CRUDService, ListSort
from src.shared.database import get_db
from src.shared.exceptions import ConflictError, ValidationError


def settle_work_fields(service: AdditionalServiceModel) -> None:
    """Leaves the work fields consistent, or refuses what cannot be guessed.

    Run on the merged row, so a partial update is judged by what it results in.
    What the fields do not need is cleared (a plain charge has no code), and what
    is missing is a 422 on its field: a work with no code could never be written
    on the cut list, and an assembly with no layers would never be billed.
    """
    service.creates_work = bool(service.creates_work)
    if not service.creates_work:
        service.code = None
        service.charge_by = ServiceCharge.manual.value
        service.assembly_layers = None
        return
    # The payload brings the enum, the row its value.
    service.charge_by = ServiceCharge(service.charge_by or "manual").value
    if service.charge_by == ServiceCharge.assembly.value:
        # The assembly is written by its Ens code, which is not a service's.
        service.code = None
        if service.assembly_layers is None:
            raise ValidationError(
                "Indica cuántas capas une este ensamble", field="assemblyLayers"
            )
        return
    service.assembly_layers = None
    if service.code is None:
        raise ValidationError(
            "Un trabajo de taller necesita el código que se escribe en el despiece",
            field="code",
        )
    if (
        service.code in ("E", "EN")
        or "ENSAM" in service.code
        or service.code[:3] == "ENS"
    ):
        # ``E1`` and ``ENS 30MM`` name the rows of an assembly wherever they are
        # typed: a service with such a code could never be read, nor billed.
        raise ValidationError(
            "Ese código es el de los ensambles; elige otro, o cobra por ensamble",
            field="code",
        )


class AdditionalServiceService(
    CRUDService[
        AdditionalServiceModel, AdditionalServiceCreate, AdditionalServiceUpdate
    ]
):
    """Additional services CRUD + name search / active filter."""

    model = AdditionalServiceModel
    conflict_messages = {
        "uq_additional_services_code": "Otro servicio ya usa ese código",
        "uq_additional_services_assembly_layers": (
            "Otro servicio ya cobra los ensambles de esas capas"
        ),
        "name": "El servicio ya existe",
    }
    # Which field of the form each of those messages is about.
    conflict_fields = {
        "Otro servicio ya usa ese código": "code",
        "Otro servicio ya cobra los ensambles de esas capas": "assemblyLayers",
        "El servicio ya existe": "name",
    }

    def _persist(self, obj: AdditionalServiceModel) -> AdditionalServiceModel:
        try:
            settle_work_fields(obj)
        except ValidationError:
            # The row may already hold the refused values: none may be flushed.
            self.db.rollback()
            raise
        try:
            return super()._persist(obj)
        except ConflictError as exc:
            exc.field = self.conflict_fields.get(exc.detail)
            raise

    def search_paginated(
        self,
        search: Optional[str] = None,
        is_active: Optional[bool] = None,
        limit: int = 20,
        offset: int = 0,
        sort: ListSort = "name",
    ) -> Tuple[List[AdditionalServiceModel], int]:
        """Lists services filtered by name search and/or active flag; ``(items, total)``."""
        query = self.db.query(AdditionalServiceModel)
        if search:
            query = query.filter(AdditionalServiceModel.name.ilike(f"%{search}%"))
        if is_active is not None:
            query = query.filter(AdditionalServiceModel.is_active.is_(is_active))
        query = self._apply_sort(query, sort, AdditionalServiceModel.name)
        return self._paginate(query, limit, offset)


def additional_service_service(
    db: Session = Depends(get_db),
) -> AdditionalServiceService:
    """``AdditionalServiceService`` provider for route injection."""
    return AdditionalServiceService(db)
