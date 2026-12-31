from enum import Enum
from typing import Optional

from sqlalchemy import Boolean, CheckConstraint, Float, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from src.shared.database import Base
from src.shared.mixins import AuditMixin, TimestampMixin


class ServiceCharge(str, Enum):
    """What a service that is work on the pieces is multiplied by."""

    # Nothing: the seller adds the line by hand, as every service used to be.
    manual = "manual"
    # The count its code says, per piece: ``2P (L)`` on 4 pieces is 8.
    count = "count"
    # Each piece that carries it.
    piece = "piece"
    # Each assembly of ``assembly_layers`` layers (``optimizations/assembly``).
    assembly = "assembly"


class AdditionalServiceModel(TimestampMixin, AuditMixin, Base):
    """Catalog of additional services billed on a quote on top of the cut materials.

    A service (perforación, armado, instalación de bisagras, …) is **not** cut
    geometry: it never feeds the optimizer. It carries a default ``price`` that a
    quote seeds and staff may override per line. ``is_active`` hides retired
    services from the quote picker without deleting their history.

    ``creates_work`` tells two kinds apart. Off, it is only a charge (a delivery)
    and lives in the quote's bill. On, it is work the shop does on a piece: the
    seller writes its ``code`` on the cut list, which both sends the work to the
    shop and bills it by ``charge_by`` (``optimizations/service_lines``).
    """

    __tablename__ = "additional_services"
    __table_args__ = (
        CheckConstraint("price >= 0", name="price_non_negative"),
        CheckConstraint(
            "charge_by IN ('manual', 'count', 'piece', 'assembly')",
            name="charge_by_valid",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    price: Mapped[float] = mapped_column(Float)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    creates_work: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    # What the seller writes: ``P``, ``RAN``, ``DIV``. Upper case, unique.
    code: Mapped[Optional[str]] = mapped_column(String(8), unique=True, nullable=True)
    charge_by: Mapped[str] = mapped_column(
        String(16),
        default=ServiceCharge.manual.value,
        server_default=text("'manual'"),
        nullable=False,
    )
    # Only with ``charge_by = assembly``: how many layers it glues. Unique, or an
    # assembly would have two prices.
    assembly_layers: Mapped[Optional[int]] = mapped_column(
        Integer, unique=True, nullable=True
    )
