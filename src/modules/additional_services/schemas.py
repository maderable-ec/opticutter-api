from typing import Optional

from pydantic import Field, field_validator

from src.modules.additional_services.model import ServiceCharge
from src.shared.schemas import CamelModel

_CODE = dict(
    max_length=8,
    pattern=r"^[A-ZÑ]+$",
    description="What the seller writes on the cut list for this work (`P`, `RAN`)",
)


def _clean_code(value):
    """Upper case and trimmed; a blank one is no code."""
    if isinstance(value, str):
        return value.strip().upper() or None
    return value


class AdditionalServiceBase(CamelModel):
    name: str = Field(
        ..., min_length=1, max_length=128, description="Additional service name"
    )
    price: float = Field(
        ..., ge=0, description="Default unit price (editable per line on the quote)"
    )
    is_active: bool = Field(
        default=True, description="Whether it appears in the quote's service picker"
    )
    creates_work: bool = Field(
        default=False,
        description=(
            "True = work the shop does on a piece, written on the cut list by "
            "its `code`; false = only a charge, added on the bill"
        ),
    )
    code: Optional[str] = Field(default=None, **_CODE)
    charge_by: ServiceCharge = Field(
        default=ServiceCharge.manual,
        description=(
            "What the work bills by: `count` (the number in the code, per "
            "piece), `piece`, `assembly` (per assembly of `assemblyLayers`) or "
            "`manual` (never on its own)"
        ),
    )
    assembly_layers: Optional[int] = Field(
        default=None, ge=2, le=6, description="Layers of the assembly it bills"
    )

    _code = field_validator("code", mode="before")(_clean_code)


class AdditionalServiceCreate(AdditionalServiceBase):
    """Schema for creating an additional service."""


class AdditionalServiceUpdate(CamelModel):
    """Schema for updating an additional service (all fields optional)."""

    name: Optional[str] = Field(None, min_length=1, max_length=128)
    price: Optional[float] = Field(None, ge=0)
    is_active: Optional[bool] = None
    creates_work: Optional[bool] = None
    code: Optional[str] = Field(default=None, **_CODE)
    charge_by: Optional[ServiceCharge] = None
    assembly_layers: Optional[int] = Field(default=None, ge=2, le=6)

    _code = field_validator("code", mode="before")(_clean_code)


class AdditionalServiceResponse(AdditionalServiceBase):
    """Schema for additional service responses."""

    id: int = Field(..., description="Additional service ID")
