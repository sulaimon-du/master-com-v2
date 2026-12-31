"""A master's services and prices (R-037): up to 20 lines in the master's own words and order.

The price is a guide for the client, not an offer (terms §3), so nothing here is compared,
sorted or averaged. Callers pass the signed-in user's own profile and commit.
"""

from collections.abc import Iterable
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import MasterProfile, MasterService
from app.models.master import PRICE_KINDS, PRICED_KINDS
from app.schemas.master import ServiceInput, ServiceView
from app.services.requests import money_ok
from app.services.search_index import refresh_search

NAME_MAX = 60
PriceListCode = Literal["name", "price", "limit", "not_found"]


class PriceListError(Exception):
    def __init__(self, code: PriceListCode) -> None:
        super().__init__(code)
        self.code = code


def _view(row: MasterService) -> ServiceView:
    return ServiceView(
        id=row.id,
        name=row.name,
        kind=row.price_kind,
        amount=row.price_amount,
        unit=row.price_unit,
    )


def _rows(db: Session, master_ids: Iterable[int]) -> list[MasterService]:
    return list(
        db.scalars(
            select(MasterService)
            .where(MasterService.master_id.in_(master_ids))
            .order_by(MasterService.master_id, MasterService.position, MasterService.id)
        )
    )


def services_of(db: Session, master_id: int) -> list[ServiceView]:
    return [_view(row) for row in _rows(db, [master_id])]


def services_by_master(db: Session, master_ids: Iterable[int]) -> dict[int, list[ServiceView]]:
    found: dict[int, list[ServiceView]] = {}
    for row in _rows(db, master_ids):
        found.setdefault(row.master_id, []).append(_view(row))
    return found


def _own(db: Session, master: MasterProfile, service_id: int) -> MasterService:
    row = db.scalar(
        select(MasterService).where(
            MasterService.id == service_id, MasterService.master_id == master.id
        )
    )
    if row is None:
        raise PriceListError("not_found")
    return row


def _lock(db: Session, master: MasterProfile) -> None:
    """One change of a list at a time: two tabs must not pass the limit, share a position or
    change a line that is being removed. The account may be deleted while this waits."""
    owned = select(MasterProfile.id).where(
        MasterProfile.id == master.id, MasterProfile.user_id == master.user_id
    )
    if db.scalar(owned.with_for_update()) is None:
        raise PriceListError("not_found")


def save(
    db: Session, master: MasterProfile, data: ServiceInput, *, service_id: int | None = None
) -> ServiceView:
    """Add a line at the end, or change the master's own line `service_id`."""
    name = " ".join(data.name.split())
    if not 1 <= len(name) <= NAME_MAX or "\x00" in name:
        raise PriceListError("name")
    if data.kind not in PRICE_KINDS:
        raise PriceListError("price")
    amount = unit = None
    if data.kind in PRICED_KINDS:
        amount, unit = data.amount, data.unit
        if amount is None or not money_ok(amount, unit):
            raise PriceListError("price")
    _lock(db, master)
    if service_id is not None:
        row = _own(db, master, service_id)
    else:
        count, last = db.execute(
            select(func.count(), func.max(MasterService.position)).where(
                MasterService.master_id == master.id
            )
        ).one()
        if count >= get_settings().limit("services"):
            raise PriceListError("limit")
        row = MasterService(master_id=master.id, position=(last or 0) + 1)
        db.add(row)
    row.name, row.price_kind, row.price_amount, row.price_unit = name, data.kind, amount, unit
    db.flush()
    refresh_search(db, master)
    return _view(row)


def remove(db: Session, master: MasterProfile, service_id: int) -> None:
    _lock(db, master)
    db.delete(_own(db, master, service_id))
    db.flush()
    refresh_search(db, master)


def move_up(db: Session, master: MasterProfile, service_id: int) -> None:
    """Swap the line with the one above it; the first one stays."""
    _lock(db, master)
    row = _own(db, master, service_id)
    above = db.scalar(
        select(MasterService)
        .where(MasterService.master_id == master.id, MasterService.position < row.position)
        .order_by(MasterService.position.desc())
        .limit(1)
    )
    if above is not None:
        row.position, above.position = above.position, row.position
        db.flush()
