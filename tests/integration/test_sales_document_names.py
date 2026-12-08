"""Sales documents and their lines carry the names beside their ids (#370).

The seed's facility 1 is "Matriz", point of sale 1 "Caja 1", warehouse 1 "Almacén", employee 1
"Ana Ruiz" (the caller) and customer 1 "Cliente Uno".
"""

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.sales import SalesOrderDetail
from tests.integration.seed import seed_fiscal_document, seed_sales_order
from tests.integration.test_refund_payout import URL as REFUNDS
from tests.integration.test_refund_payout import _confirm, _draft, session  # noqa: F401

FACILITY = 'Matriz'
EMPLOYEE = 'Ana Ruiz'
WAREHOUSE = 'Almacén'
CUSTOMER = 'Cliente Uno'


def _sales_order_names(body: dict) -> tuple:
    return (
        body['facility_name'],
        body['point_sale_name'],
        body['salesperson_name'],
        [line['warehouse_name'] for line in body['lines']],
    )


async def test_a_sales_order_names_its_facility_point_of_sale_salesperson_and_warehouses(
    client: AsyncClient, db: AsyncSession, seeded: None
) -> None:
    order = await seed_sales_order(db)

    read = await client.get(f'/api/v1/sales-orders/{order}')
    cancelled = await client.post(f'/api/v1/sales-orders/{order}/cancel')

    assert read.status_code == 200, read.text
    assert cancelled.status_code == 200, cancelled.text
    expected = (FACILITY, 'Caja 1', EMPLOYEE, [WAREHOUSE])
    assert _sales_order_names(read.json()) == expected
    assert _sales_order_names(cancelled.json()) == expected


async def test_a_sales_order_line_without_a_warehouse_has_no_warehouse_name(
    client: AsyncClient, db: AsyncSession, seeded: None
) -> None:
    order = await seed_sales_order(db)
    await db.execute(
        update(SalesOrderDetail).where(SalesOrderDetail.sales_order == order).values(warehouse=None)
    )
    await db.commit()

    body = (await client.get(f'/api/v1/sales-orders/{order}')).json()

    assert [line['warehouse_name'] for line in body['lines']] == [None]


async def test_a_sales_quote_names_its_customer_facility_and_salesperson(
    client: AsyncClient, seeded: None
) -> None:
    created = await client.post('/api/v1/sales-quotes', json={'customer': 1})
    assert created.status_code == 201, created.text
    read = await client.get(f'/api/v1/sales-quotes/{created.json()["sales_quote_id"]}')

    for body in (created.json(), read.json()):
        assert (body['customer_display_name'], body['facility_name'], body['salesperson_name']) == (
            CUSTOMER,
            FACILITY,
            EMPLOYEE,
        )


async def test_a_refund_names_its_facility_and_line_warehouses(
    client: AsyncClient, db: AsyncSession, seeded: None
) -> None:
    refund = await _draft(client, db)

    body = (await client.get(f'{REFUNDS}/{refund}')).json()

    assert body['facility_name'] == FACILITY
    assert [line['warehouse_name'] for line in body['lines']] == [WAREHOUSE]


@pytest.mark.usefixtures('session')
async def test_a_credit_note_names_its_facility(client: AsyncClient, db: AsyncSession) -> None:
    refund = await _confirm(client, db, 'credit_note')
    note = refund['credit_note']

    read = await client.get(f'/api/v1/credit-notes/{note}')
    listed = await client.get('/api/v1/credit-notes')

    assert read.json()['facility_name'] == FACILITY
    row = next(n for n in listed.json()['items'] if n['credit_note_id'] == note)
    assert row['facility_name'] == FACILITY


async def test_every_payment_response_names_its_facility(client: AsyncClient, seeded: None) -> None:
    created = await client.post(
        '/api/v1/customer-payments', json={'customer': 1, 'amount': '10.00', 'method': 1}
    )
    assert created.status_code == 201, created.text
    payment = created.json()['customer_payment_id']

    assert created.json()['facility_name'] == FACILITY
    read = await client.get(f'/api/v1/customer-payments/{payment}')
    assert read.json()['facility_name'] == FACILITY
    for path in ('', '/search', '/unverified'):
        listed = await client.get(f'/api/v1/customer-payments{path}')
        assert listed.status_code == 200, listed.text
        row = next(p for p in listed.json()['items'] if p['customer_payment_id'] == payment)
        assert row['facility_name'] == FACILITY


async def test_an_expense_voucher_names_its_facility(client: AsyncClient, seeded: None) -> None:
    opened = await client.post(
        '/api/v1/cash-sessions', json={'cash_drawer': 1, 'opening_amount': '0'}
    )
    assert opened.status_code == 201, opened.text
    created = await client.post('/api/v1/expense-vouchers', json={})
    assert created.status_code == 201, created.text

    read = await client.get(f'/api/v1/expense-vouchers/{created.json()["expense_voucher_id"]}')

    assert created.json()['facility_name'] == FACILITY
    assert read.json()['facility_name'] == FACILITY


async def test_a_fiscal_document_names_its_customer_and_facility(
    client: AsyncClient, db: AsyncSession, seeded: None
) -> None:
    document = await seed_fiscal_document(db, 'invoice')

    body = (await client.get(f'/api/v1/fiscal-documents/{document}')).json()

    assert (body['customer_display_name'], body['facility_name']) == (CUSTOMER, FACILITY)


async def test_a_delivery_order_names_its_line_warehouses_and_event_employees(
    client: AsyncClient, db: AsyncSession, seeded: None
) -> None:
    sale = await seed_sales_order(db, completed=True, paid=True)
    raised = await client.post('/api/v1/delivery-orders', json={'sales_order': sale})
    assert raised.status_code == 201, raised.text
    delivery = raised.json()['delivery_order_id']

    read = await client.get(f'/api/v1/delivery-orders/{delivery}')
    events = await client.get(f'/api/v1/delivery-orders/{delivery}/events')

    assert [line['warehouse_name'] for line in raised.json()['lines']] == [WAREHOUSE]
    assert [line['warehouse_name'] for line in read.json()['lines']] == [WAREHOUSE]
    assert events.status_code == 200, events.text
    assert {event['employee_name'] for event in events.json()} == {EMPLOYEE}


async def test_a_deliverable_line_names_its_warehouse(
    client: AsyncClient, db: AsyncSession, seeded: None
) -> None:
    named = await seed_sales_order(db, completed=True, paid=True)
    unnamed = await seed_sales_order(db, completed=True, paid=True)
    await db.execute(
        update(SalesOrderDetail)
        .where(SalesOrderDetail.sales_order == unnamed)
        .values(warehouse=None)
    )
    await db.commit()

    response = await client.get('/api/v1/delivery-orders/deliverable-lines', params={'customer': 1})

    assert response.status_code == 200, response.text
    names = {row['sales_order']: row['warehouse_name'] for row in response.json()['items']}
    assert (names[named], names[unnamed]) == (WAREHOUSE, None)
