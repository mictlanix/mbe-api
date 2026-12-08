from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app import rendering
from app.core.deps import CurrentUser, can_see_every_facility, require_privilege
from app.core.error_codes import ErrorCode
from app.core.errors import DomainError, not_found
from app.db.session import get_db
from app.enums import AccessRight, OrderOrigin, SystemObject
from app.schemas import ListResponse, LocalDateTime
from app.schemas.customer_payment import OrderApplicationResponse
from app.schemas.sales_order import (
    ProductLookupResponse,
    SalesOrderCreate,
    SalesOrderLineCreate,
    SalesOrderLineUpdate,
    SalesOrderResponse,
    SalesOrderSummary,
    SalesOrderUpdate,
)
from app.services import customer_payment_service, print_contexts, sales_order_service

router = APIRouter()

_READ = require_privilege(SystemObject.SALES_ORDERS, AccessRight.READ)
_CREATE = require_privilege(SystemObject.SALES_ORDERS, AccessRight.CREATE)
_UPDATE = require_privilege(SystemObject.SALES_ORDERS, AccessRight.UPDATE)
# Payment data, so it answers to the payments privilege rather than the order's own (#134).
_PAYMENTS_READ = require_privilege(SystemObject.CUSTOMER_PAYMENTS, AccessRight.READ)


async def _order_or_404(db: AsyncSession, sales_order_id: int):  # noqa: ANN202
    order = await sales_order_service.get_order(db, sales_order_id)
    if order is None:
        raise not_found('sales_order', sales_order_id)
    return order


async def _writable_order_or_404(  # noqa: ANN202
    db: AsyncSession, current: CurrentUser, sales_order_id: int
):
    """An order the caller may change: their facility's, unless they hold SearchCreditsFromAllStores
    (101) read (spec 034, FR-011). 404 rather than 403, so the id's existence isn't revealed.
    Reads stay open by id, as in the current system, for lookups and cross-facility collections."""
    order = await _order_or_404(db, sales_order_id)
    if order.facility != current.facility_id and not await can_see_every_facility(
        db, current, SystemObject.SEARCH_CREDITS_FROM_ALL_STORES
    ):
        raise not_found('sales_order', sales_order_id)
    return order


async def _response(db: AsyncSession, order) -> SalesOrderResponse:  # noqa: ANN001
    """The order with the names beside its ids (#370)."""
    await sales_order_service.attach_names(db, order)
    return SalesOrderResponse.model_validate(order)


@router.get('', response_model=ListResponse[SalesOrderSummary])
async def list_sales_orders(
    mine: bool = Query(False),
    customer: int | None = Query(None),
    salesperson: int | None = Query(None),
    order_status: str | None = Query(None, alias='status'),
    date_from: LocalDateTime | None = Query(None),
    date_to: LocalDateTime | None = Query(None),
    facility: int | None = Query(None),
    point_sale: int | None = Query(None),
    origin: OrderOrigin | None = Query(None),
    exclude_origin: OrderOrigin | None = Query(
        None,
        description=(
            "Every order except this workflow's, including orders that recorded no origin — "
            "which is every order raised before #209. The register's own list is the caller "
            'this exists for: asking for its own workflow instead would drop its whole history.'
        ),
    ),
    search: str | None = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    current: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> ListResponse[SalesOrderSummary]:
    if (
        facility is not None
        and facility != current.facility_id
        and not await can_see_every_facility(
            db, current, SystemObject.SEARCH_CREDITS_FROM_ALL_STORES
        )
    ):
        raise DomainError(
            ErrorCode.FACILITY_OTHER_FACILITY,
            "Another facility's sales orders require SearchCreditsFromAllStores read",
            {
                'resource': 'sales_order',
                'required': [
                    {
                        'system_object': SystemObject.SEARCH_CREDITS_FROM_ALL_STORES,
                        'right': AccessRight.READ,
                    }
                ],
            },
        )
    items, total = await sales_order_service.list_orders(
        db,
        current=current,
        mine=mine,
        customer=customer,
        salesperson=salesperson,
        order_status=order_status,
        date_from=date_from,
        date_to=date_to,
        facility=facility,
        point_sale=point_sale,
        origin=origin,
        exclude_origin=exclude_origin,
        search=search,
        skip=skip,
        limit=limit,
    )
    return ListResponse(items=[SalesOrderSummary.model_validate(o) for o in items], total=total)


#: Ids a single batch lookup accepts — a sale's distinct products, with room to spare (#237).
PRODUCT_LOOKUP_MAX_IDS = 100


@router.get('/product-lookup', response_model=list[ProductLookupResponse])
async def lookup_products(
    pattern: str | None = Query(None, min_length=1),
    products: list[int] | None = Query(None),
    customer: int = Query(...),
    warehouse: int | None = Query(None),
    _: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> list[ProductLookupResponse]:
    if not pattern and not products:
        raise DomainError(
            ErrorCode.PRODUCT_LOOKUP_CRITERIA_REQUIRED, 'Either pattern or products is required'
        )
    if products and len(products) > PRODUCT_LOOKUP_MAX_IDS:
        raise DomainError(
            ErrorCode.PRODUCT_LOOKUP_TOO_MANY,
            f'At most {PRODUCT_LOOKUP_MAX_IDS} products per lookup',
            {'max': PRODUCT_LOOKUP_MAX_IDS},
        )
    rows = await sales_order_service.lookup_products(
        db, pattern=pattern, products=products, customer_id=customer, warehouse=warehouse
    )
    return [ProductLookupResponse.model_validate(r) for r in rows]


@router.post('', response_model=SalesOrderResponse, status_code=status.HTTP_201_CREATED)
async def create_sales_order(
    data: SalesOrderCreate,
    current: CurrentUser = Depends(_CREATE),
    db: AsyncSession = Depends(get_db),
) -> SalesOrderResponse:
    order = await sales_order_service.create_order(db, data, current=current)
    return await _response(db, order)


@router.get('/{sales_order_id}', response_model=SalesOrderResponse)
async def get_sales_order(
    sales_order_id: int,
    _: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> SalesOrderResponse:
    order = await _order_or_404(db, sales_order_id)
    await sales_order_service.attach_derived(db, order)
    return await _response(db, order)


@router.put('/{sales_order_id}', response_model=SalesOrderResponse)
async def update_sales_order(
    sales_order_id: int,
    data: SalesOrderUpdate,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> SalesOrderResponse:
    order = await _writable_order_or_404(db, current, sales_order_id)
    order = await sales_order_service.update_order(db, order, data, current=current)
    return await _response(db, order)


@router.get('/{sales_order_id}/payments', response_model=list[OrderApplicationResponse])
async def list_sales_order_payments(
    sales_order_id: int,
    _: CurrentUser = Depends(_PAYMENTS_READ),
    db: AsyncSession = Depends(get_db),
) -> list[OrderApplicationResponse]:
    """Includes cancelled applications — reversals stay visible, as on the payment side (#134)."""
    order = await _order_or_404(db, sales_order_id)
    rows = await customer_payment_service.list_order_applications(db, order.sales_order_id)
    return [OrderApplicationResponse.model_validate(r) for r in rows]


@router.get('/{sales_order_id}/ticket', response_class=Response, responses=rendering.PDF_RESPONSE)
async def print_sales_order_ticket(
    sales_order_id: int,
    _: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """The pre-payment ticket before the order is completed, the final receipt after (#230)."""
    order = await _order_or_404(db, sales_order_id)
    await sales_order_service.attach_derived(db, order)
    template, context = await print_contexts.sale_ticket_context(db, order)
    pdf = await rendering.render_pdf(template, context)
    return rendering.pdf_response(pdf, f'ticket-{order.sales_order_id:08d}.pdf')


@router.get('/{sales_order_id}/document', response_class=Response, responses=rendering.PDF_RESPONSE)
async def print_sales_order_document(
    sales_order_id: int,
    _: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """The letter-size pedido, for an order in any state (#230)."""
    order = await _order_or_404(db, sales_order_id)
    await sales_order_service.attach_derived(db, order)
    template, context = await print_contexts.sales_order_context(db, order)
    pdf = await rendering.render_pdf(template, context)
    return rendering.pdf_response(pdf, f'pedido-{order.sales_order_id:08d}.pdf')


@router.post('/{sales_order_id}/confirm', response_model=SalesOrderResponse)
async def confirm_sales_order(
    sales_order_id: int,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> SalesOrderResponse:
    order = await _writable_order_or_404(db, current, sales_order_id)
    order = await sales_order_service.confirm_order(db, order, current=current)
    return await _response(db, order)


@router.post('/{sales_order_id}/cancel', response_model=SalesOrderResponse)
async def cancel_sales_order(
    sales_order_id: int,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> SalesOrderResponse:
    order = await _writable_order_or_404(db, current, sales_order_id)
    order = await sales_order_service.cancel_order(db, order, current=current)
    return await _response(db, order)


@router.post('/{sales_order_id}/lines', response_model=SalesOrderResponse)
async def add_sales_order_line(
    sales_order_id: int,
    data: SalesOrderLineCreate,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> SalesOrderResponse:
    order = await _writable_order_or_404(db, current, sales_order_id)
    order = await sales_order_service.add_line(db, order, data, current=current)
    return await _response(db, order)


@router.put('/{sales_order_id}/lines/{line_id}', response_model=SalesOrderResponse)
async def update_sales_order_line(
    sales_order_id: int,
    line_id: int,
    data: SalesOrderLineUpdate,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> SalesOrderResponse:
    order = await _writable_order_or_404(db, current, sales_order_id)
    line = await sales_order_service.get_line(db, order, line_id)
    if line is None:
        raise not_found('sales_order_line', line_id, detail='Line not found')
    order = await sales_order_service.update_line(db, order, line, data, current=current)
    return await _response(db, order)


@router.delete('/{sales_order_id}/lines/{line_id}', response_model=SalesOrderResponse)
async def remove_sales_order_line(
    sales_order_id: int,
    line_id: int,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> SalesOrderResponse:
    order = await _writable_order_or_404(db, current, sales_order_id)
    line = await sales_order_service.get_line(db, order, line_id)
    if line is None:
        raise not_found('sales_order_line', line_id, detail='Line not found')
    order = await sales_order_service.remove_line(db, order, line, current=current)
    return await _response(db, order)
