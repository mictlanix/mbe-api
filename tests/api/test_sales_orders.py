"""Tests for the /sales-orders endpoints.

Follows the established pattern: dependency_overrides swap out auth and the database, and the
service is patched, so these assert the HTTP contract rather than re-testing the service logic
covered in tests/unit/test_sales_order_service.py.
"""

from collections.abc import Generator, Iterator
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException, status
from httpx import ASGITransport, AsyncClient

from app.core.deps import CurrentUser, get_current_user
from app.core.error_codes import ErrorCode
from app.core.errors import DomainError
from app.db.session import get_db
from app.main import app
from tests.problem import assert_problem

# ── Fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _clear_overrides() -> Generator[None, None, None]:
    yield
    app.dependency_overrides.clear()


def _auth(*, employee_id: int = 7, point_sale_id: int | None = 3) -> None:
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        user_id='tester',
        session_version=1,
        administrator=True,
        facility_id=1,
        employee_id=employee_id,
        point_sale_id=point_sale_id,
    )

    async def _noop_db():
        yield None

    app.dependency_overrides[get_db] = _noop_db


async def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url='http://test')


def _order(**overrides) -> SimpleNamespace:
    base = dict(
        sales_order_id=1,
        facility=1,
        serial=None,
        point_sale=3,
        salesperson=7,
        customer=2,
        customer_name=None,
        sales_quote=None,
        payment_terms=0,
        date='2026-07-25T00:00:00',
        promise_date='2026-08-01T00:00:00',
        due_date='2026-07-25T00:00:00',
        contact=None,
        ship_to=None,
        recipient=None,
        recipient_name=None,
        currency=0,
        exchange_rate=Decimal('1'),
        priority=1,
        comment=None,
        status='draft',
        lines=[],
        subtotal=Decimal('0.00'),
        tax_total=Decimal('0.00'),
        total=Decimal('0.00'),
        balance=Decimal('0.00'),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


# ── Authentication and authorization ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_requires_authentication() -> None:
    async with await _client() as client:
        response = await client.get('/api/v1/sales-orders')

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.asyncio
async def test_create_requires_authentication() -> None:
    async with await _client() as client:
        response = await client.post('/api/v1/sales-orders', json={})

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.asyncio
async def test_confirm_requires_authentication() -> None:
    async with await _client() as client:
        response = await client.post('/api/v1/sales-orders/1/confirm')

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


# ── Happy paths ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_returns_a_draft() -> None:
    _auth()
    with patch(
        'app.services.sales_order_service.create_order', AsyncMock(return_value=_order())
    ):
        async with await _client() as client:
            response = await client.post('/api/v1/sales-orders', json={})

    assert response.status_code == status.HTTP_201_CREATED
    body = response.json()
    assert body['status'] == 'draft'
    assert body['serial'] is None


@pytest.mark.asyncio
async def test_create_accepts_an_empty_body_and_uses_defaults() -> None:
    """FR-010 — an empty body opens a draft on configured defaults."""
    _auth()
    create = AsyncMock(return_value=_order())
    with patch('app.services.sales_order_service.create_order', create):
        async with await _client() as client:
            await client.post('/api/v1/sales-orders', json={})

    passed = create.await_args.args[1]
    assert passed.customer is None
    assert passed.currency is None


@pytest.mark.asyncio
async def test_get_returns_the_order_with_derived_money() -> None:
    _auth()
    order = _order(total=Decimal('232.00'), balance=Decimal('232.00'))
    with patch('app.services.sales_order_service.get_order', AsyncMock(return_value=order)), patch(
        'app.services.sales_order_service.attach_derived', AsyncMock(return_value=order)
    ):
        async with await _client() as client:
            response = await client.get('/api/v1/sales-orders/1')

    assert response.status_code == status.HTTP_200_OK
    assert response.json()['total'] == '232.00'
    assert response.json()['balance'] == '232.00'


@pytest.mark.asyncio
async def test_list_returns_paginated_envelope() -> None:
    _auth()
    with patch(
        'app.services.sales_order_service.list_orders',
        AsyncMock(return_value=([_order()], 1)),
    ):
        async with await _client() as client:
            response = await client.get('/api/v1/sales-orders')

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body['total'] == 1
    assert len(body['items']) == 1


@pytest.mark.asyncio
async def test_list_passes_explicit_filters_through() -> None:
    """FR-009 — narrowing is explicit; there is no wildcard and no implicit default."""
    _auth()
    listing = AsyncMock(return_value=([], 0))
    with patch('app.services.sales_order_service.list_orders', listing):
        async with await _client() as client:
            await client.get('/api/v1/sales-orders?mine=true&customer=5&status=completed')

    kwargs = listing.await_args.kwargs
    assert kwargs['mine'] is True
    assert kwargs['customer'] == 5
    assert kwargs['order_status'] == 'completed'


@pytest.mark.asyncio
async def test_confirm_returns_the_completed_order() -> None:
    _auth()
    confirmed = _order(serial=42, status='completed')
    with patch(
        'app.services.sales_order_service.get_order', AsyncMock(return_value=_order())
    ), patch(
        'app.services.sales_order_service.confirm_order', AsyncMock(return_value=confirmed)
    ):
        async with await _client() as client:
            response = await client.post('/api/v1/sales-orders/1/confirm')

    assert response.status_code == status.HTTP_200_OK
    assert response.json()['serial'] == 42
    assert response.json()['status'] == 'completed'


# ── Not found ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_unknown_order_is_404() -> None:
    _auth()
    with patch('app.services.sales_order_service.get_order', AsyncMock(return_value=None)):
        async with await _client() as client:
            response = await client.get('/api/v1/sales-orders/999')

    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.asyncio
async def test_confirm_unknown_order_is_404() -> None:
    _auth()
    with patch('app.services.sales_order_service.get_order', AsyncMock(return_value=None)):
        async with await _client() as client:
            response = await client.post('/api/v1/sales-orders/999/confirm')

    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.asyncio
async def test_unknown_line_is_404() -> None:
    _auth()
    with patch(
        'app.services.sales_order_service.get_order', AsyncMock(return_value=_order())
    ), patch('app.services.sales_order_service.get_line', AsyncMock(return_value=None)):
        async with await _client() as client:
            response = await client.put(
                '/api/v1/sales-orders/1/lines/999', json={'quantity': '2'}
            )

    assert response.status_code == status.HTTP_404_NOT_FOUND


# ── Lifecycle conflicts ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_editing_a_completed_order_is_409() -> None:
    _auth()
    conflict = HTTPException(status_code=status.HTTP_409_CONFLICT, detail='Document is completed')
    with patch(
        'app.services.sales_order_service.get_order', AsyncMock(return_value=_order())
    ), patch('app.services.sales_order_service.update_order', AsyncMock(side_effect=conflict)):
        async with await _client() as client:
            response = await client.put('/api/v1/sales-orders/1', json={'comment': 'nope'})

    assert response.status_code == status.HTTP_409_CONFLICT


@pytest.mark.asyncio
async def test_cancelling_a_paid_order_is_409_and_points_at_refund() -> None:
    """SC-010 — the refusal has to tell the caller which route to take instead."""
    _auth()
    conflict = HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail='A paid order cannot be cancelled — refund it instead',
    )
    with patch(
        'app.services.sales_order_service.get_order', AsyncMock(return_value=_order())
    ), patch('app.services.sales_order_service.cancel_order', AsyncMock(side_effect=conflict)):
        async with await _client() as client:
            response = await client.post('/api/v1/sales-orders/1/cancel')

    assert response.status_code == status.HTTP_409_CONFLICT
    assert 'refund' in response.json()['detail'].lower()


@pytest.mark.asyncio
async def test_confirming_with_zero_priced_lines_names_them() -> None:
    """FR-017 — the caller has to learn which lines blocked it, not just that something did."""
    _auth()
    conflict = DomainError(
        ErrorCode.SALES_ORDER_ZERO_PRICED_LINES,
        {'message': 'Order has lines priced at zero', 'lines': ['Widget (line 5)']},
        errors=[
            {
                'code': ErrorCode.SALES_ORDER_LINE_ZERO_PRICED,
                'params': {'sales_order_detail_id': 5, 'product_id': 7, 'product_code': 'W-1'},
            }
        ],
    )
    with patch(
        'app.services.sales_order_service.get_order', AsyncMock(return_value=_order())
    ), patch('app.services.sales_order_service.confirm_order', AsyncMock(side_effect=conflict)):
        async with await _client() as client:
            response = await client.post('/api/v1/sales-orders/1/confirm')

    body = assert_problem(response, status.HTTP_409_CONFLICT, 'sales_order.zero_priced_lines')
    assert body['detail'] == {
        'message': 'Order has lines priced at zero',
        'lines': ['Widget (line 5)'],
    }
    assert 'params' not in body
    assert body['errors'] == [
        {
            'code': 'sales_order_line.zero_priced',
            'params': {'sales_order_detail_id': 5, 'product_id': 7, 'product_code': 'W-1'},
        }
    ]


@pytest.mark.asyncio
async def test_confirming_without_stock_serializes_decimal_params_as_strings() -> None:
    _auth()
    conflict = DomainError(
        ErrorCode.SALES_ORDER_INSUFFICIENT_STOCK,
        {'message': 'Insufficient stock', 'lines': ['Product 2 needs 8 in warehouse 5']},
        errors=[
            {
                'code': ErrorCode.SALES_ORDER_LINE_INSUFFICIENT_STOCK,
                'params': {
                    'product_id': 2,
                    'product_code': 'P2',
                    'warehouse_id': 5,
                    'requested': Decimal('8.000'),
                    'available': Decimal('6'),
                },
            }
        ],
    )
    with patch(
        'app.services.sales_order_service.get_order', AsyncMock(return_value=_order())
    ), patch('app.services.sales_order_service.confirm_order', AsyncMock(side_effect=conflict)):
        async with await _client() as client:
            response = await client.post('/api/v1/sales-orders/1/confirm')

    body = assert_problem(response, status.HTTP_409_CONFLICT, 'sales_order.insufficient_stock')
    assert body['errors'][0]['code'] == 'sales_order_line.insufficient_stock'
    assert body['errors'][0]['params']['requested'] == '8.000'
    assert body['errors'][0]['params']['available'] == '6'


# ── Missing user context ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_without_a_point_of_sale_is_422_distinguishably() -> None:
    """FR-004a — `sales_order.point_sale` is NOT NULL but the user's setting is optional."""
    _auth(point_sale_id=None)
    error = DomainError(
        ErrorCode.USER_NO_POINT_OF_SALE,
        'No point of sale is configured for your user; set one or supply it explicitly',
    )
    with patch('app.services.sales_order_service.create_order', AsyncMock(side_effect=error)):
        async with await _client() as client:
            response = await client.post('/api/v1/sales-orders', json={})

    body = assert_problem(response, status.HTTP_422_UNPROCESSABLE_CONTENT, 'user.no_point_of_sale')
    detail = body['detail'].lower()
    assert 'point of sale' in detail
    assert 'employee' not in detail


# ── Validation ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_negative_discount_is_rejected_by_the_schema() -> None:
    _auth()
    with patch(
        'app.services.sales_order_service.get_order', AsyncMock(return_value=_order())
    ):
        async with await _client() as client:
            response = await client.post(
                '/api/v1/sales-orders/1/lines',
                json={'product': 1, 'discount_rate': '-0.5'},
            )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


@pytest.mark.asyncio
async def test_discount_above_one_is_rejected_by_the_schema() -> None:
    _auth()
    with patch(
        'app.services.sales_order_service.get_order', AsyncMock(return_value=_order())
    ):
        async with await _client() as client:
            response = await client.post(
                '/api/v1/sales-orders/1/lines',
                json={'product': 1, 'discount_rate': '1.5'},
            )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


@pytest.mark.asyncio
async def test_a_line_tax_rate_reaches_the_service() -> None:
    """#135 — the product's rate is the default, and a caller may override it per line."""
    _auth()
    adding = AsyncMock(return_value=_order())
    with patch(
        'app.services.sales_order_service.get_order', AsyncMock(return_value=_order())
    ), patch('app.services.sales_order_service.add_line', adding):
        async with await _client() as client:
            response = await client.post(
                '/api/v1/sales-orders/1/lines',
                json={'product': 1, 'tax_rate': '0.08'},
            )

    assert response.status_code == status.HTTP_200_OK
    assert adding.await_args.args[2].tax_rate == Decimal('0.08')


@pytest.mark.asyncio
async def test_a_tax_rate_above_one_is_rejected_by_the_schema() -> None:
    """A rate, not a percentage — 16 would mean 1600%."""
    _auth()
    with patch(
        'app.services.sales_order_service.get_order', AsyncMock(return_value=_order())
    ):
        async with await _client() as client:
            response = await client.post(
                '/api/v1/sales-orders/1/lines',
                json={'product': 1, 'tax_rate': '16'},
            )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


# ── Product lookup ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_product_lookup_returns_price_and_stock() -> None:
    _auth()
    row = {
        'product': 1,
        'code': 'W-1',
        'name': 'Widget',
        'sku': None,
        'brand': None,
        'model': None,
        'bar_code': '1234567890123',
        'price': Decimal('99.00'),
        'tax_rate': Decimal('0.16'),
        'tax_included': False,
        'min_order_qty': 1,
        'stock_required': True,
        'stockable': True,
        'stock': [{'warehouse': 2, 'on_hand': Decimal('5'), 'available': Decimal('2')}],
    }
    with patch(
        'app.services.sales_order_service.lookup_products', AsyncMock(return_value=[row])
    ):
        async with await _client() as client:
            response = await client.get(
                '/api/v1/sales-orders/product-lookup?pattern=widget&customer=2'
            )

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body[0]['price'] == '99.00'
    assert body[0]['stock'][0]['on_hand'] == '5'
    # Availability is the figure confirmation checks, so it is the one that predicts a sale:
    # five on the shelf, three already reserved by other orders, two actually sellable.
    assert body[0]['stock'][0]['available'] == '2'


@pytest.mark.asyncio
async def test_product_lookup_requires_a_pattern() -> None:
    _auth()
    async with await _client() as client:
        response = await client.get('/api/v1/sales-orders/product-lookup?customer=2')

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


@pytest.mark.asyncio
async def test_product_lookup_accepts_product_ids_instead_of_a_pattern() -> None:
    """#237 — stock for lines already on a sale, which a text search cannot reliably find."""
    _auth()
    lookup = AsyncMock(return_value=[])
    with patch('app.services.sales_order_service.lookup_products', lookup):
        async with await _client() as client:
            response = await client.get(
                '/api/v1/sales-orders/product-lookup?customer=2&products=12&products=40'
            )

    assert response.status_code == status.HTTP_200_OK
    assert lookup.await_args.kwargs['products'] == [12, 40]
    assert lookup.await_args.kwargs['pattern'] is None


@pytest.mark.asyncio
async def test_product_lookup_refuses_more_ids_than_the_cap() -> None:
    _auth()
    ids = '&'.join(f'products={i}' for i in range(1, 102))
    async with await _client() as client:
        response = await client.get(f'/api/v1/sales-orders/product-lookup?customer=2&{ids}')

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


# ── Point-of-sale scoping and applied payments ────────────────────────────────


@pytest.mark.asyncio
async def test_list_passes_the_point_sale_filter_through() -> None:
    """#136 — a register's own open sales, not every sale this employee touched here."""
    _auth()
    listing = AsyncMock(return_value=([], 0))
    with patch('app.services.sales_order_service.list_orders', listing):
        async with await _client() as client:
            await client.get('/api/v1/sales-orders?point_sale=3')

    assert listing.await_args.kwargs['point_sale'] == 3


@pytest.mark.asyncio
async def test_list_leaves_point_sale_unset_when_not_asked_for() -> None:
    _auth()
    listing = AsyncMock(return_value=([], 0))
    with patch('app.services.sales_order_service.list_orders', listing):
        async with await _client() as client:
            await client.get('/api/v1/sales-orders')

    assert listing.await_args.kwargs['point_sale'] is None


@pytest.mark.asyncio
async def test_list_passes_both_origin_filters_through() -> None:
    """#209 — selection and exclusion are independent parameters, not one modifier."""
    _auth()
    listing = AsyncMock(return_value=([], 0))
    with patch('app.services.sales_order_service.list_orders', listing):
        async with await _client() as client:
            await client.get('/api/v1/sales-orders?origin=1&exclude_origin=0')

    assert listing.await_args.kwargs['origin'] == 1
    assert listing.await_args.kwargs['exclude_origin'] == 0


@pytest.mark.asyncio
async def test_list_leaves_both_origin_filters_unset_when_not_asked_for() -> None:
    """An unfiltered list is every order, including the ones recording nothing — which is every
    order raised before #209."""
    _auth()
    listing = AsyncMock(return_value=([], 0))
    with patch('app.services.sales_order_service.list_orders', listing):
        async with await _client() as client:
            await client.get('/api/v1/sales-orders')

    assert listing.await_args.kwargs['origin'] is None
    assert listing.await_args.kwargs['exclude_origin'] is None


@pytest.mark.asyncio
async def test_list_refuses_a_workflow_outside_the_vocabulary() -> None:
    _auth()
    listing = AsyncMock(return_value=([], 0))
    with patch('app.services.sales_order_service.list_orders', listing):
        async with await _client() as client:
            response = await client.get('/api/v1/sales-orders?origin=7')

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    listing.assert_not_awaited()


@pytest.mark.asyncio
async def test_order_payments_flatten_each_payment_onto_its_application() -> None:
    """#134 — one request renders the applied-payments panel, cancelled rows included."""
    _auth()
    rows = [
        {
            'sales_order_payment_id': 9,
            'sales_order': 1,
            'customer_payment': 4,
            'amount': Decimal('100.00'),
            'amount_change': Decimal('0'),
            'applier': 7,
            'date': '2026-07-26T00:00:00',
            'cancelled': False,
            'method': 4,
            'currency': 0,
            'reference': 'AUTH-771',
            'payment_date': '2026-07-25T00:00:00',
            'payment_type': 1,
            'verifier': None,
        },
        {
            'sales_order_payment_id': 10,
            'sales_order': 1,
            'customer_payment': 5,
            'amount': Decimal('32.00'),
            'amount_change': Decimal('0'),
            'applier': 7,
            'date': '2026-07-26T00:00:00',
            'cancelled': True,
            'method': 1,
            'currency': 0,
            'reference': None,
            'payment_date': '2026-07-26T00:00:00',
            'payment_type': 1,
            'verifier': 8,
        },
    ]
    with patch(
        'app.services.sales_order_service.get_order', AsyncMock(return_value=_order())
    ), patch(
        'app.services.customer_payment_service.list_order_applications',
        AsyncMock(return_value=rows),
    ):
        async with await _client() as client:
            response = await client.get('/api/v1/sales-orders/1/payments')

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert [a['cancelled'] for a in body] == [False, True]
    assert body[0]['reference'] == 'AUTH-771'
    # The application's date and its payment's are distinct fields, because they differ.
    assert body[0]['date'] == '2026-07-26T00:00:00'
    assert body[0]['payment_date'] == '2026-07-25T00:00:00'


@pytest.mark.asyncio
async def test_order_payments_404_when_the_order_does_not_exist() -> None:
    _auth()
    with patch('app.services.sales_order_service.get_order', AsyncMock(return_value=None)):
        async with await _client() as client:
            response = await client.get('/api/v1/sales-orders/999/payments')

    assert response.status_code == status.HTTP_404_NOT_FOUND


# ── Unit of measurement (#145) ─────────────────────────────────────────────────


def _unit() -> dict:
    return {'id': 'H87', 'name': 'Pieza', 'description': None, 'symbol': None}


def _sales_line(**overrides) -> SimpleNamespace:
    base = dict(
        sales_order_detail_id=11,
        product=1,
        product_code='W-1',
        product_name='Widget',
        unit_of_measurement=_unit(),
        photo='/images/widget.png',
        quantity=Decimal('2'),
        cost=Decimal('50'),
        price=Decimal('100'),
        discount_rate=Decimal('0'),
        tax_rate=Decimal('0.16'),
        tax_included=False,
        currency=0,
        exchange_rate=Decimal('1'),
        warehouse=2,
        comment=None,
        subtotal=Decimal('200.00'),
        tax_total=Decimal('32.00'),
        total=Decimal('232.00'),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_a_line_reports_the_products_unit() -> None:
    """The capture grid shows a unit column, and a resumed sale reads its lines from here."""
    _auth()
    order = _order(lines=[_sales_line()])
    with patch('app.services.sales_order_service.get_order', AsyncMock(return_value=order)), patch(
        'app.services.sales_order_service.attach_derived', AsyncMock(return_value=order)
    ):
        async with await _client() as client:
            response = await client.get('/api/v1/sales-orders/1')

    assert response.status_code == status.HTTP_200_OK
    assert response.json()['lines'][0]['unit_of_measurement']['name'] == 'Pieza'


@pytest.mark.asyncio
async def test_product_lookup_reports_the_unit() -> None:
    """So a scanned row shows its unit without a second call to `/products` per product."""
    _auth()
    row = {
        'product': 1,
        'code': 'W-1',
        'name': 'Widget',
        'sku': None,
        'brand': None,
        'model': None,
        'bar_code': None,
        'unit_of_measurement': _unit(),
        'photo': '/images/widget.png',
        'price': Decimal('99.00'),
        'tax_rate': Decimal('0.16'),
        'tax_included': False,
        'min_order_qty': 1,
        'stock_required': True,
        'stockable': True,
        'stock': [],
    }
    with patch(
        'app.services.sales_order_service.lookup_products', AsyncMock(return_value=[row])
    ):
        async with await _client() as client:
            response = await client.get(
                '/api/v1/sales-orders/product-lookup?pattern=widget&customer=2'
            )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()[0]['unit_of_measurement']['id'] == 'H87'


@pytest.mark.asyncio
async def test_a_line_with_no_unit_attached_serialises_as_null_rather_than_failing() -> None:
    """The field is derived, so an unattached one answers `null` instead of breaking the read."""
    _auth()
    bare = _sales_line()
    del bare.unit_of_measurement
    order = _order(lines=[bare])
    with patch('app.services.sales_order_service.get_order', AsyncMock(return_value=order)), patch(
        'app.services.sales_order_service.attach_derived', AsyncMock(return_value=order)
    ):
        async with await _client() as client:
            response = await client.get('/api/v1/sales-orders/1')

    assert response.status_code == status.HTTP_200_OK
    assert response.json()['lines'][0]['unit_of_measurement'] is None


# ── Product photo (#157) ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_line_reports_the_products_photo() -> None:
    """The capture grid reserves a thumbnail per line, and a resumed sale reads its lines here."""
    _auth()
    order = _order(lines=[_sales_line()])
    with patch('app.services.sales_order_service.get_order', AsyncMock(return_value=order)), patch(
        'app.services.sales_order_service.attach_derived', AsyncMock(return_value=order)
    ):
        async with await _client() as client:
            response = await client.get('/api/v1/sales-orders/1')

    assert response.status_code == status.HTTP_200_OK
    assert response.json()['lines'][0]['photo'] == '/images/widget.png'


@pytest.mark.asyncio
async def test_product_lookup_reports_the_photo() -> None:
    """So a scanned row shows its thumbnail without a `/products` call the cashier may not hold."""
    _auth()
    row = {
        'product': 1,
        'code': 'W-1',
        'name': 'Widget',
        'sku': None,
        'brand': None,
        'model': None,
        'bar_code': None,
        'unit_of_measurement': _unit(),
        'photo': '/images/widget.png',
        'price': Decimal('99.00'),
        'tax_rate': Decimal('0.16'),
        'tax_included': False,
        'min_order_qty': 1,
        'stock_required': True,
        'stockable': True,
        'stock': [],
    }
    with patch('app.services.sales_order_service.lookup_products', AsyncMock(return_value=[row])):
        async with await _client() as client:
            response = await client.get(
                '/api/v1/sales-orders/product-lookup?pattern=widget&customer=2'
            )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()[0]['photo'] == '/images/widget.png'


@pytest.mark.asyncio
async def test_a_line_with_no_photo_attached_serialises_as_null_rather_than_failing() -> None:
    """The field is derived, so an unattached one answers `null` instead of breaking the read."""
    _auth()
    bare = _sales_line()
    del bare.photo
    order = _order(lines=[bare])
    with patch('app.services.sales_order_service.get_order', AsyncMock(return_value=order)), patch(
        'app.services.sales_order_service.attach_derived', AsyncMock(return_value=order)
    ):
        async with await _client() as client:
            response = await client.get('/api/v1/sales-orders/1')

    assert response.status_code == status.HTTP_200_OK
    assert response.json()['lines'][0]['photo'] is None


# ── Datetimes are business wall-clock time (#228) ─────────────────────────────


@pytest.mark.asyncio
async def test_a_utc_date_reaches_the_service_as_business_wall_clock_time() -> None:
    """The driver drops an offset without converting it, so the boundary has to convert first."""
    _auth()
    create = AsyncMock(return_value=_order())
    with patch('app.services.sales_order_service.create_order', create):
        async with await _client() as client:
            await client.post(
                '/api/v1/sales-orders',
                json={'date': '2026-09-27T18:00:00Z', 'promise_date': '2026-09-27T12:00:00'},
            )

    passed = create.await_args.args[1]
    assert passed.date == datetime(2026, 9, 27, 12, 0)
    assert passed.date.tzinfo is None
    assert passed.promise_date == datetime(2026, 9, 27, 12, 0)


@pytest.mark.asyncio
async def test_any_offset_is_converted_not_only_utc() -> None:
    _auth()
    create = AsyncMock(return_value=_order())
    with patch('app.services.sales_order_service.create_order', create):
        async with await _client() as client:
            await client.post('/api/v1/sales-orders', json={'date': '2026-09-27T12:00:00-05:00'})

    passed = create.await_args.args[1]
    assert passed.date == datetime(2026, 9, 27, 11, 0)
    assert passed.date.tzinfo is None


@pytest.mark.asyncio
async def test_a_utc_list_filter_is_converted_before_it_reaches_the_query() -> None:
    _auth()
    listing = AsyncMock(return_value=([], 0))
    with patch('app.services.sales_order_service.list_orders', listing):
        async with await _client() as client:
            await client.get(
                '/api/v1/sales-orders', params={'date_from': '2026-09-27T06:00:00Z'}
            )

    date_from = listing.await_args.kwargs['date_from']
    assert date_from == datetime(2026, 9, 27, 0, 0)
    assert date_from.tzinfo is None


# ── Facility scope (spec 034, FR-011) ─────────────────────────────────────────


def _clerk(*, all_stores: bool):  # noqa: ANN202
    """A non-administrator at facility 1 with sales-order read and update, and
    SearchCreditsFromAllStores (101) read only when `all_stores`."""
    from app.api.v1.endpoints import sales_orders

    clerk = CurrentUser(
        user_id='clerk', session_version=1, administrator=False, facility_id=1, employee_id=7
    )
    for dependency in (sales_orders._READ, sales_orders._UPDATE):
        app.dependency_overrides[dependency] = lambda: clerk

    async def _noop_db():
        yield None

    app.dependency_overrides[get_db] = _noop_db
    return patch('app.core.deps.has_any_privilege', AsyncMock(return_value=all_stores))


_REACHED = HTTPException(status_code=status.HTTP_418_IM_A_TEAPOT, detail='reached the service')

_ORDER_WRITES = [
    ('put', '/api/v1/sales-orders/1', {}, 'update_order'),
    ('post', '/api/v1/sales-orders/1/lines', {'product': 1, 'quantity': '1'}, 'add_line'),
    ('put', '/api/v1/sales-orders/1/lines/5', {'quantity': '2'}, 'update_line'),
    ('delete', '/api/v1/sales-orders/1/lines/5', None, 'remove_line'),
    ('post', '/api/v1/sales-orders/1/confirm', None, 'confirm_order'),
    ('post', '/api/v1/sales-orders/1/cancel', None, 'cancel_order'),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(('method', 'path', 'body', 'service'), _ORDER_WRITES)
@pytest.mark.parametrize('all_stores', [False, True])
async def test_another_facilitys_order_is_not_written_without_101(
    method: str, path: str, body: dict | None, service: str, all_stores: bool
) -> None:
    with (
        _clerk(all_stores=all_stores),
        patch(
            'app.services.sales_order_service.get_order',
            AsyncMock(return_value=_order(facility=51)),
        ),
        patch(
            'app.services.sales_order_service.get_line',
            AsyncMock(return_value=SimpleNamespace(sales_order_detail_id=5)),
        ),
        patch(f'app.services.sales_order_service.{service}', AsyncMock(side_effect=_REACHED)),
    ):
        async with await _client() as client:
            kwargs = {} if body is None else {'json': body}
            response = await client.request(method.upper(), path, **kwargs)

    expected = status.HTTP_418_IM_A_TEAPOT if all_stores else status.HTTP_404_NOT_FOUND
    assert response.status_code == expected, response.text


@pytest.mark.asyncio
async def test_another_facilitys_order_is_still_read_without_101() -> None:
    """Reads stay open by id, as in the current system (clarified)."""
    with (
        _clerk(all_stores=False),
        patch(
            'app.services.sales_order_service.get_order',
            AsyncMock(return_value=_order(facility=51)),
        ),
        patch('app.services.sales_order_service.attach_derived', AsyncMock(side_effect=_REACHED)),
    ):
        async with await _client() as client:
            response = await client.get('/api/v1/sales-orders/1')

    assert response.status_code == status.HTTP_418_IM_A_TEAPOT


@pytest.mark.asyncio
@pytest.mark.parametrize('all_stores', [False, True])
async def test_another_facilitys_list_needs_101(all_stores: bool) -> None:
    """Spec 034, FR-011: naming another facility, as `GET /customer-payments?facility=` does."""
    listing = AsyncMock(return_value=([], 0))
    with (
        _clerk(all_stores=all_stores),
        patch('app.services.sales_order_service.list_orders', listing),
    ):
        async with await _client() as client:
            other = await client.get('/api/v1/sales-orders', params={'facility': 51})
            own = await client.get('/api/v1/sales-orders', params={'facility': 1})

    assert other.status_code == (status.HTTP_200_OK if all_stores else status.HTTP_403_FORBIDDEN)
    assert own.status_code == status.HTTP_200_OK
    if not all_stores:
        body = assert_problem(other, status.HTTP_403_FORBIDDEN, 'facility.other_facility')
        assert body['params'] == {
            'resource': 'sales_order',
            'required': [{'system_object': 101, 'right': 2}],
        }


@pytest.mark.asyncio
async def test_product_lookup_needs_a_pattern_or_products() -> None:
    _auth()
    async with await _client() as client:
        response = await client.get('/api/v1/sales-orders/product-lookup', params={'customer': 1})

    body = assert_problem(
        response, status.HTTP_422_UNPROCESSABLE_CONTENT, 'product.lookup_criteria_required'
    )
    assert 'params' not in body


@pytest.mark.asyncio
async def test_product_lookup_caps_the_ids() -> None:
    _auth()
    async with await _client() as client:
        response = await client.get(
            '/api/v1/sales-orders/product-lookup',
            params={'customer': 1, 'products': list(range(1, 102))},
        )

    body = assert_problem(
        response, status.HTTP_422_UNPROCESSABLE_CONTENT, 'product.lookup_too_many'
    )
    assert body['params'] == {'max': 100}


@pytest.fixture(autouse=True)
def _no_name_lookup() -> Iterator[None]:
    """Stub the #370 name lookups: the database here is `None`. Their query counts are in
    tests/unit/test_list_query_counts.py, the names in
    tests/integration/test_sales_document_names.py."""
    with patch('app.services.sales_order_service.attach_names', AsyncMock()):
        yield
