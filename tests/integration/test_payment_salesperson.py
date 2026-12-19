"""Payment rows name their salesperson, the cash session's cashier, and the list filters on it
(#394), as analytics reads a payment's `salesperson` (spec 037)."""

from httpx import AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import PaymentMethod


async def _payment(client: AsyncClient) -> dict:
    created = await client.post(
        '/api/v1/customer-payments',
        json={'customer': 1, 'amount': '10.00', 'method': PaymentMethod.CASH},
    )
    assert created.status_code == 201, created.text
    return created.json()


async def test_a_payment_in_a_session_names_its_cashier(client: AsyncClient, seeded: None) -> None:
    outside = await _payment(client)
    opened = await client.post(
        '/api/v1/cash-sessions', json={'cash_drawer': 1, 'opening_amount': '0'}
    )
    assert opened.status_code == 201, opened.text
    inside = await _payment(client)

    assert (outside['salesperson'], outside['salesperson_name']) == (None, None)
    assert inside['cash_session'] == opened.json()['cash_session_id']
    assert (inside['salesperson'], inside['salesperson_name']) == (1, 'Ana Ruiz')
    read = await client.get(f'/api/v1/customer-payments/{inside["customer_payment_id"]}')
    assert read.json()['salesperson_name'] == 'Ana Ruiz'
    for path in ('', '/search', '/unverified'):
        listed = await client.get(f'/api/v1/customer-payments{path}')
        assert listed.status_code == 200, listed.text
        rows = {p['customer_payment_id']: p for p in listed.json()['items']}
        assert rows[inside['customer_payment_id']]['salesperson'] == 1
        assert rows[outside['customer_payment_id']]['salesperson'] is None


async def test_the_list_filters_on_the_salesperson(client: AsyncClient, seeded: None) -> None:
    outside = await _payment(client)
    await client.post('/api/v1/cash-sessions', json={'cash_drawer': 1, 'opening_amount': '0'})
    inside = await _payment(client)

    mine = await client.get('/api/v1/customer-payments', params={'salesperson': 1})
    nobody = await client.get('/api/v1/customer-payments', params={'salesperson': 999})

    ids = [p['customer_payment_id'] for p in mine.json()['items']]
    assert inside['customer_payment_id'] in ids
    assert outside['customer_payment_id'] not in ids
    assert mine.json()['total'] == len(ids)
    assert nobody.json() == {'items': [], 'total': 0}


async def test_the_salespeople_load_once_per_page(
    client: AsyncClient, db: AsyncSession, seeded: None
) -> None:
    await client.post('/api/v1/cash-sessions', json={'cash_drawer': 1, 'opening_amount': '0'})
    for _ in range(3):
        await _payment(client)

    selects: list[str] = []

    def _record(_conn, _cursor, statement, _params, _context, _many) -> None:  # noqa: ANN001
        head = statement.lstrip().upper()
        if head.startswith('SELECT') and ('FROM CASH_SESSION' in head or 'FROM EMPLOYEE' in head):
            selects.append(statement)

    engine = db.get_bind()
    event.listen(engine, 'before_cursor_execute', _record)
    try:
        listed = await client.get('/api/v1/customer-payments')
    finally:
        event.remove(engine, 'before_cursor_execute', _record)

    assert [p['salesperson_name'] for p in listed.json()['items']] == ['Ana Ruiz'] * 3
    # One for the sessions, one for their cashiers' names, whatever the page's size.
    assert len(selects) == 2, selects
