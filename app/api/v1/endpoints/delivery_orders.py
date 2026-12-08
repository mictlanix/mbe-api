import os

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Query,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app import rendering
from app.core.config import settings
from app.core.deps import CurrentUser, can_see_every_facility, require_privilege
from app.core.error_codes import ErrorCode
from app.core.errors import DomainError, not_found
from app.db.session import get_db
from app.enums import AccessRight, DeliveryOrderStatus, FulfillmentType, SystemObject
from app.models.core import Warehouse
from app.models.logistics import DeliveryOrder, ProofOfDelivery
from app.schemas import ListResponse, LocalDateTime
from app.schemas.delivery_order import (
    DeliverableLineResponse,
    DeliveryOrderCreate,
    DeliveryOrderEventResponse,
    DeliveryOrderLineRequest,
    DeliveryOrderLineResponse,
    DeliveryOrderLineUpdate,
    DeliveryOrderResponse,
    DeliveryOrderSummary,
    DeliveryOrderUpdate,
    ProofOfDeliveryResponse,
    ReasonRequest,
)
from app.services import delivery_order_service, image_service, print_contexts

router = APIRouter()

_READ = require_privilege(SystemObject.DELIVERY_ORDERS, AccessRight.READ)
_CREATE = require_privilege(SystemObject.DELIVERY_ORDERS, AccessRight.CREATE)
_UPDATE = require_privilege(SystemObject.DELIVERY_ORDERS, AccessRight.UPDATE)
_APPROVAL_READ = require_privilege(SystemObject.DELIVERY_ORDER_APPROVAL, AccessRight.READ)
_APPROVAL_UPDATE = require_privilege(SystemObject.DELIVERY_ORDER_APPROVAL, AccessRight.UPDATE)


async def _order_or_404(db: AsyncSession, delivery_order_id: int):  # noqa: ANN202
    order = await delivery_order_service.get_order(db, delivery_order_id)
    if order is None:
        raise not_found(DeliveryOrder, delivery_order_id)
    return order


async def _sees_every_facility(db: AsyncSession, current: CurrentUser) -> bool:
    """Another facility's delivery orders are open to SearchCreditsFromAllStores (101), as its
    sales are, or DeliveryItineraries (87): a trip carries several facilities' orders (#314)."""
    return await can_see_every_facility(
        db, current, SystemObject.SEARCH_CREDITS_FROM_ALL_STORES
    ) or await can_see_every_facility(db, current, SystemObject.DELIVERY_ITINERARIES)


async def _visible_order_or_404(  # noqa: ANN202
    db: AsyncSession, current: CurrentUser, delivery_order_id: int
):
    """404 rather than 403 for another facility's order, so the id's existence is not revealed."""
    order = await _order_or_404(db, delivery_order_id)
    if order.facility != current.facility_id and not await _sees_every_facility(db, current):
        raise not_found(DeliveryOrder, delivery_order_id)
    return order


async def _with_lines(db: AsyncSession, order) -> DeliveryOrderResponse:  # noqa: ANN001
    await delivery_order_service.attach_sales_orders(db, [order])
    await delivery_order_service.attach_names(db, [order])
    body = DeliveryOrderResponse.model_validate(order)
    lines = await delivery_order_service.lines_of(db, order.delivery_order_id)
    await delivery_order_service.attach_line_names(db, lines)
    body.lines = [DeliveryOrderLineResponse.model_validate(line) for line in lines]
    return body


# ── Approval queue ────────────────────────────────────────────────────────────
#
# Registered before `/{delivery_order_id}` so FastAPI does not match "approval" as an id — the
# same trap the existing `/sales-orders/product-lookup` route avoids.


@router.get('/approval', response_model=ListResponse[DeliveryOrderSummary])
async def list_approval_queue(
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    current: CurrentUser = Depends(_APPROVAL_READ),
    db: AsyncSession = Depends(get_db),
) -> ListResponse[DeliveryOrderSummary]:
    """Exactly the orders awaiting a decision (FR-021)."""
    items, total = await delivery_order_service.list_orders(
        db,
        current=current,
        order_status=[DeliveryOrderStatus.PENDING_APPROVAL],
        skip=skip,
        limit=limit,
    )
    await delivery_order_service.attach_sales_orders(db, items)
    await delivery_order_service.attach_names(db, items)
    return ListResponse(items=[DeliveryOrderSummary.model_validate(o) for o in items], total=total)


@router.post('/approval/{delivery_order_id}/approve', response_model=DeliveryOrderResponse)
async def approve_delivery_order(
    delivery_order_id: int,
    current: CurrentUser = Depends(_APPROVAL_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> DeliveryOrderResponse:
    order = await _visible_order_or_404(db, current, delivery_order_id)
    order = await delivery_order_service.approve(db, order, current=current)
    return await _with_lines(db, order)


@router.post('/approval/{delivery_order_id}/reject', response_model=DeliveryOrderResponse)
async def reject_delivery_order(
    delivery_order_id: int,
    data: ReasonRequest,
    current: CurrentUser = Depends(_APPROVAL_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> DeliveryOrderResponse:
    order = await _visible_order_or_404(db, current, delivery_order_id)
    order = await delivery_order_service.reject(db, order, data.reason, current=current)
    return await _with_lines(db, order)


# ── Deliverable lines ─────────────────────────────────────────────────────────
#
# Registered before `/{delivery_order_id}`, for the same reason as the approval queue.


@router.get('/deliverable-lines', response_model=ListResponse[DeliverableLineResponse])
async def list_deliverable_lines(
    customer: int = Query(),
    sales_order: int | None = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    _: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> ListResponse[DeliverableLineResponse]:
    """What `POST /{id}/lines` would accept for this customer, and how much of each (#313).

    Every facility's sales: a consolidated shipment may draw on any of them.
    """
    rows, total = await delivery_order_service.deliverable_lines(
        db, customer=customer, sales_order=sales_order, skip=skip, limit=limit
    )
    return ListResponse(
        items=[DeliverableLineResponse.model_validate(row) for row in rows], total=total
    )


# ── Delivery orders ───────────────────────────────────────────────────────────


@router.get('', response_model=ListResponse[DeliveryOrderSummary])
async def list_delivery_orders(
    order_status: list[DeliveryOrderStatus] | None = Query(None, alias='status'),
    customer: int | None = Query(None),
    facility: int | None = Query(None),
    fulfillment_type: FulfillmentType | None = Query(None),
    sales_order: int | None = Query(None),
    date_from: LocalDateTime | None = Query(None),
    date_to: LocalDateTime | None = Query(None),
    mine: bool = Query(False),
    search: str | None = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    current: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> ListResponse[DeliveryOrderSummary]:
    """`mine` is how an author finds a rejected draft — no notification is sent (FR-067).

    `sales_order` answers "which deliveries belong to this sale?" in one call (#147).

    `status` repeats (`?status=0&status=2`), so every order still in play is one paginated
    request (#312).
    """
    if (
        facility is not None
        and facility != current.facility_id
        and not await _sees_every_facility(db, current)
    ):
        raise DomainError(
            ErrorCode.FACILITY_OTHER_FACILITY,
            "Another facility's delivery orders require SearchCreditsFromAllStores or "
            'DeliveryItineraries read',
            {
                'resource': 'delivery_order',
                'required': [
                    {
                        'system_object': SystemObject.SEARCH_CREDITS_FROM_ALL_STORES,
                        'right': AccessRight.READ,
                    },
                    {'system_object': SystemObject.DELIVERY_ITINERARIES, 'right': AccessRight.READ},
                ],
            },
        )
    items, total = await delivery_order_service.list_orders(
        db,
        current=current,
        order_status=order_status,
        customer=customer,
        facility=facility,
        fulfillment_type=fulfillment_type,
        sales_order=sales_order,
        date_from=date_from,
        date_to=date_to,
        mine=mine,
        search=search,
        skip=skip,
        limit=limit,
    )
    await delivery_order_service.attach_sales_orders(db, items)
    await delivery_order_service.attach_names(db, items)
    return ListResponse(items=[DeliveryOrderSummary.model_validate(o) for o in items], total=total)


@router.post('', response_model=DeliveryOrderResponse, status_code=status.HTTP_201_CREATED)
async def create_delivery_order(
    data: DeliveryOrderCreate,
    current: CurrentUser = Depends(_CREATE),
    db: AsyncSession = Depends(get_db),
) -> DeliveryOrderResponse:
    order = await delivery_order_service.create_from_sales_order(
        db,
        data.sales_order,
        current=current,
        fulfillment_type=data.fulfillment_type,
        lines=data.lines,
        ship_to=data.ship_to,
        contact=data.contact,
        date=data.date,
        comment=data.comment,
    )
    return await _with_lines(db, order)


@router.get('/{delivery_order_id}', response_model=DeliveryOrderResponse)
async def get_delivery_order(
    delivery_order_id: int,
    current: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> DeliveryOrderResponse:
    return await _with_lines(db, await _visible_order_or_404(db, current, delivery_order_id))


@router.put('/{delivery_order_id}', response_model=DeliveryOrderResponse)
async def update_delivery_order(
    delivery_order_id: int,
    data: DeliveryOrderUpdate,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> DeliveryOrderResponse:
    order = await _visible_order_or_404(db, current, delivery_order_id)
    order = await delivery_order_service.update_order(db, order, data, current=current)
    return await _with_lines(db, order)


@router.post(
    '/{delivery_order_id}/lines',
    response_model=DeliveryOrderResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_delivery_order_line(
    delivery_order_id: int,
    data: DeliveryOrderLineRequest,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> DeliveryOrderResponse:
    """Add one of the sale's lines to an existing draft (#163)."""
    order = await _visible_order_or_404(db, current, delivery_order_id)
    await delivery_order_service.add_line(db, order, data)
    return await _with_lines(db, order)


@router.put('/{delivery_order_id}/lines/{line_id}', response_model=DeliveryOrderResponse)
async def update_delivery_order_line(
    delivery_order_id: int,
    line_id: int,
    data: DeliveryOrderLineUpdate,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> DeliveryOrderResponse:
    order = await _visible_order_or_404(db, current, delivery_order_id)
    await delivery_order_service.update_line(db, order, line_id, data.quantity)
    return await _with_lines(db, order)


@router.delete('/{delivery_order_id}/lines/{line_id}', response_model=DeliveryOrderResponse)
async def delete_delivery_order_line(
    delivery_order_id: int,
    line_id: int,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> DeliveryOrderResponse:
    order = await _visible_order_or_404(db, current, delivery_order_id)
    await delivery_order_service.delete_line(db, order, line_id)
    return await _with_lines(db, order)


@router.post('/{delivery_order_id}/confirm', response_model=DeliveryOrderResponse)
async def confirm_delivery_order(
    delivery_order_id: int,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> DeliveryOrderResponse:
    order = await _visible_order_or_404(db, current, delivery_order_id)
    order = await delivery_order_service.confirm(db, order, current=current)
    return await _with_lines(db, order)


@router.post('/{delivery_order_id}/cancel', response_model=DeliveryOrderResponse)
async def cancel_delivery_order(
    delivery_order_id: int,
    data: ReasonRequest,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> DeliveryOrderResponse:
    order = await _visible_order_or_404(db, current, delivery_order_id)
    order = await delivery_order_service.cancel(db, order, data.reason, current=current)
    return await _with_lines(db, order)


@router.post('/{delivery_order_id}/requeue', response_model=DeliveryOrderResponse)
async def requeue_delivery_order(
    delivery_order_id: int,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> DeliveryOrderResponse:
    order = await _visible_order_or_404(db, current, delivery_order_id)
    order = await delivery_order_service.requeue(db, order, current=current)
    return await _with_lines(db, order)


@router.get('/{delivery_order_id}/events', response_model=list[DeliveryOrderEventResponse])
async def list_delivery_order_events(
    delivery_order_id: int,
    current: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> list[DeliveryOrderEventResponse]:
    await _visible_order_or_404(db, current, delivery_order_id)
    events = await delivery_order_service.events_of(db, delivery_order_id)
    await delivery_order_service.attach_event_names(db, events)
    return [DeliveryOrderEventResponse.model_validate(e) for e in events]


# ── Printed documents (spec 026) ──────────────────────────────────────────────


def _assert_approved(order) -> None:  # noqa: ANN001
    if order.status in (DeliveryOrderStatus.DRAFT, DeliveryOrderStatus.PENDING_APPROVAL):
        raise DomainError(
            ErrorCode.DELIVERY_ORDER_NOT_APPROVED,
            'Delivery order is not approved',
            {'status': DeliveryOrderStatus(order.status)},
        )


@router.get(
    '/{delivery_order_id}/ticket', response_class=Response, responses=rendering.PDF_RESPONSE
)
async def print_delivery_order_ticket(
    delivery_order_id: int,
    warehouse: int | None = Query(None, description='Print only the lines from this warehouse'),
    current: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """The 72 mm ticket: the delivery ticket, or the counter ticket for a pickup. A cancelled
    order prints stamped; a draft or one awaiting approval is refused."""
    order = await _visible_order_or_404(db, current, delivery_order_id)
    _assert_approved(order)
    if warehouse is not None:
        if await db.get(Warehouse, warehouse) is None:
            raise DomainError(
                ErrorCode.DELIVERY_ORDER_UNKNOWN_WAREHOUSE,
                'Unknown warehouse',
                {'warehouse_id': warehouse},
            )
        lines = await delivery_order_service.lines_of(db, order.delivery_order_id)
        if not any(line.warehouse == warehouse for line in lines):
            raise DomainError(
                ErrorCode.DELIVERY_ORDER_NO_LINES_FROM_WAREHOUSE,
                'No line of this order comes from that warehouse',
                {'warehouse_id': warehouse},
            )
    template, context = await print_contexts.delivery_ticket_context(db, order, warehouse=warehouse)
    pdf = await rendering.render_pdf(template, context)
    return rendering.pdf_response(pdf, f'entrega-{order.delivery_order_id:08d}.pdf')


@router.get(
    '/{delivery_order_id}/document', response_class=Response, responses=rendering.PDF_RESPONSE
)
async def print_delivery_order_document(
    delivery_order_id: int,
    current: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """The letter-size delivery order. No warehouse filter: a `warehouse` query is ignored."""
    order = await _visible_order_or_404(db, current, delivery_order_id)
    _assert_approved(order)
    template, context = await print_contexts.delivery_order_document_context(db, order)
    pdf = await rendering.render_pdf(template, context)
    return rendering.pdf_response(pdf, f'orden-entrega-{order.delivery_order_id:08d}.pdf')


# ── Counter pickup ────────────────────────────────────────────────────────────


@router.post('/{delivery_order_id}/ready-for-pickup', response_model=DeliveryOrderResponse)
async def mark_ready_for_pickup(
    delivery_order_id: int,
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> DeliveryOrderResponse:
    order = await _visible_order_or_404(db, current, delivery_order_id)
    order = await delivery_order_service.mark_ready_for_pickup(db, order, current=current)
    return await _with_lines(db, order)


@router.post('/{delivery_order_id}/pickup', response_model=DeliveryOrderResponse)
async def confirm_pickup(
    delivery_order_id: int,
    receiver_name: str = Form(...),
    receiver_id_shown: str = Form(...),
    image: UploadFile = File(...),
    current: CurrentUser = Depends(_UPDATE),
    db: AsyncSession = Depends(get_db),
) -> DeliveryOrderResponse:
    """Same evidentiary standard as a delivery — this is what settles disputes (v2 §5)."""
    order = await _visible_order_or_404(db, current, delivery_order_id)
    filename = await image_service.save_proof_image(await image.read(), settings.pod_dir)

    order = await delivery_order_service.confirm_pickup(
        db,
        order,
        receiver_name=receiver_name,
        receiver_id_shown=receiver_id_shown,
        image_file=filename,
        current=current,
    )
    return await _with_lines(db, order)


# ── Proof of delivery ─────────────────────────────────────────────────────────


async def _proof_or_404(db: AsyncSession, order) -> ProofOfDelivery:  # noqa: ANN001
    if order.proof_of_delivery is None:
        raise not_found(
            'proof_of_delivery',
            order.delivery_order_id,
            'This delivery order has no proof of delivery yet',
        )
    proof = await db.get(ProofOfDelivery, order.proof_of_delivery)
    if proof is None:
        raise not_found(ProofOfDelivery, order.proof_of_delivery, 'Proof not found')
    return proof


@router.get('/{delivery_order_id}/proof', response_model=ProofOfDeliveryResponse)
async def get_proof(
    delivery_order_id: int,
    current: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> ProofOfDeliveryResponse:
    order = await _visible_order_or_404(db, current, delivery_order_id)
    return ProofOfDeliveryResponse.model_validate(await _proof_or_404(db, order))


@router.get(
    '/{delivery_order_id}/proof/image',
    response_class=FileResponse,
    responses=image_service.PNG_RESPONSE,
)
async def get_proof_image(
    delivery_order_id: int,
    current: CurrentUser = Depends(_READ),
    db: AsyncSession = Depends(get_db),
) -> FileResponse:
    """Streamed behind the privilege check, never a static URL.

    A signature paired with a name and an address is personal data. The `/images` mount is
    unauthenticated — correct for product photos, wrong for this (FR-044a).
    """
    order = await _visible_order_or_404(db, current, delivery_order_id)
    proof = await _proof_or_404(db, order)

    path = os.path.join(settings.pod_dir, proof.image_file)
    if not os.path.exists(path):
        raise not_found(
            'proof_of_delivery_image', delivery_order_id, 'Proof image is missing from storage'
        )
    return FileResponse(path, media_type='image/png')
