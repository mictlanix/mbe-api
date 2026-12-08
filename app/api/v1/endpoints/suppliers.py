from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import CurrentUser, require_any_privilege, require_privilege
from app.core.errors import not_found
from app.db.session import get_db
from app.enums import AccessRight, SystemObject
from app.models.supplier import Supplier, SupplierAgreement
from app.schemas import ListResponse
from app.schemas.supplier import (
    SupplierAgreementCreate,
    SupplierAgreementResponse,
    SupplierAgreementUpdate,
    SupplierCreate,
    SupplierDetailResponse,
    SupplierResponse,
    SupplierUpdate,
)
from app.services import supplier_agreement_service, supplier_service

router = APIRouter()

_READ = require_privilege(SystemObject.SUPPLIERS, AccessRight.READ)
_CREATE = require_privilege(SystemObject.SUPPLIERS, AccessRight.CREATE)
_UPDATE = require_privilege(SystemObject.SUPPLIERS, AccessRight.UPDATE)
_DELETE = require_privilege(SystemObject.SUPPLIERS, AccessRight.DELETE)
# Also read from other modules' screens (spec 022 FR-005).
_LOOKUP = require_any_privilege(
    (SystemObject.SUPPLIERS, AccessRight.READ),
    (SystemObject.PRODUCTS, AccessRight.READ),
    (SystemObject.PRICING, AccessRight.READ),
)


@router.get('', response_model=ListResponse[SupplierResponse])
async def list_suppliers(
    search: str | None = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    _: CurrentUser = Depends(_LOOKUP),
    db: AsyncSession = Depends(get_db),
) -> ListResponse[SupplierResponse]:
    items, total = await supplier_service.list_suppliers(db, search=search, skip=skip, limit=limit)
    return ListResponse(items=list(items), total=total)


@router.post('', response_model=SupplierDetailResponse, status_code=status.HTTP_201_CREATED)
async def create_supplier(
    data: SupplierCreate,
    current: CurrentUser = Depends(_CREATE),
    db: AsyncSession = Depends(get_db),
) -> SupplierDetailResponse:
    supplier = await supplier_service.create_supplier(db, data, current)
    return SupplierDetailResponse.model_validate(supplier)


@router.get('/{supplier_id}', response_model=SupplierDetailResponse)
async def get_supplier(
    supplier_id: int,
    current: CurrentUser = Depends(_LOOKUP),
    db: AsyncSession = Depends(get_db),
) -> SupplierDetailResponse:
    supplier = await supplier_service.get_supplier_detail(db, supplier_id, current)
    if supplier is None:
        raise not_found(Supplier, supplier_id)
    return SupplierDetailResponse.model_validate(supplier)


@router.put('/{supplier_id}', response_model=SupplierDetailResponse)
async def update_supplier(
    supplier_id: int,
    data: SupplierUpdate,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> SupplierDetailResponse:
    supplier = await supplier_service.get_supplier(db, supplier_id)
    if supplier is None:
        raise not_found(Supplier, supplier_id)
    supplier = await supplier_service.update_supplier(db, supplier, data, current)
    return SupplierDetailResponse.model_validate(supplier)


@router.delete('/{supplier_id}', status_code=status.HTTP_204_NO_CONTENT)
async def delete_supplier(
    supplier_id: int,
    _: CurrentUser = Depends(_DELETE),
    db: AsyncSession = Depends(get_db),
) -> None:
    supplier = await supplier_service.get_supplier(db, supplier_id)
    if supplier is None:
        raise not_found(Supplier, supplier_id)
    await supplier_service.delete_supplier(db, supplier)


async def _require_supplier(db: AsyncSession, supplier_id: int) -> Supplier:
    supplier = await supplier_service.get_supplier(db, supplier_id)
    if supplier is None:
        raise not_found(Supplier, supplier_id)
    return supplier


async def _require_agreement(db: AsyncSession, supplier_id: int, agreement_id: int):
    supplier = await _require_supplier(db, supplier_id)
    agreement = await supplier_agreement_service.get_agreement(db, supplier_id, agreement_id)
    if agreement is None:
        raise not_found(SupplierAgreement, agreement_id, detail='Agreement not found')
    return supplier, agreement


def _agreement_response(
    supplier: Supplier, agreement: SupplierAgreement
) -> SupplierAgreementResponse:
    """The agreement with its supplier's name (#370), from the supplier the route already read."""
    response = SupplierAgreementResponse.model_validate(agreement)
    response.supplier_name = supplier.name
    return response


@router.get('/{supplier_id}/agreements', response_model=list[SupplierAgreementResponse])
async def list_agreements(
    supplier_id: int,
    _: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> list[SupplierAgreementResponse]:
    supplier = await _require_supplier(db, supplier_id)
    agreements = await supplier_agreement_service.list_agreements(db, supplier_id)
    return [_agreement_response(supplier, a) for a in agreements]


@router.post(
    '/{supplier_id}/agreements',
    response_model=SupplierAgreementResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_agreement(
    supplier_id: int,
    data: SupplierAgreementCreate,
    _: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> SupplierAgreementResponse:
    supplier = await _require_supplier(db, supplier_id)
    agreement = await supplier_agreement_service.create_agreement(db, supplier_id, data)
    return _agreement_response(supplier, agreement)


@router.put(
    '/{supplier_id}/agreements/{supplier_agreement_id}',
    response_model=SupplierAgreementResponse,
)
async def update_agreement(
    supplier_id: int,
    supplier_agreement_id: int,
    data: SupplierAgreementUpdate,
    _: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> SupplierAgreementResponse:
    supplier, agreement = await _require_agreement(db, supplier_id, supplier_agreement_id)
    agreement = await supplier_agreement_service.update_agreement(db, agreement, data)
    return _agreement_response(supplier, agreement)


@router.delete(
    '/{supplier_id}/agreements/{supplier_agreement_id}',
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_agreement(
    supplier_id: int,
    supplier_agreement_id: int,
    _: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> None:
    _, agreement = await _require_agreement(db, supplier_id, supplier_agreement_id)
    await supplier_agreement_service.delete_agreement(db, agreement)
