"""Catalog responses carry the names beside their ids (#370): supplier agreements, commissions and
the analytics kardex.

The seed's warehouse 1 is "Almacén" and employee 1 "Ana Ruiz"; the commission seed adds employee 2,
"Beto Luna".
"""

from datetime import datetime
from unittest.mock import patch

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import CurrentUser
from app.services import commission_service
from tests.integration.commission_seed import AGENT_A, AGENT_B, order, setup_commissions

NAMES = {AGENT_A: 'Ana Ruiz', AGENT_B: 'Beto Luna'}
COMMISSIONS = '/api/v1/commissions'
USER = CurrentUser(
    user_id='tester', session_version=1, administrator=True, facility_id=1, employee_id=1
)


async def test_every_agreement_route_names_its_supplier(client: AsyncClient, seeded: None) -> None:
    supplier = await client.post('/api/v1/suppliers', json={'code': 'S-370', 'name': 'Proveedora'})
    assert supplier.status_code == 201, supplier.text
    base = f'/api/v1/suppliers/{supplier.json()["supplier_id"]}'
    period = {'start': '2026-01-01', 'end': '2026-12-31'}

    created = await client.post(f'{base}/agreements', json=period)
    assert created.status_code == 201, created.text
    agreement = created.json()['supplier_agreement_id']
    updated = await client.put(f'{base}/agreements/{agreement}', json={'comment': 'renewed'})
    listed = await client.get(f'{base}/agreements')
    detail = await client.get(base)

    assert created.json()['supplier_name'] == 'Proveedora'
    assert updated.json()['supplier_name'] == 'Proveedora'
    assert [a['supplier_name'] for a in listed.json()] == ['Proveedora']
    assert [a['supplier_name'] for a in detail.json()['agreements']] == ['Proveedora']


async def test_every_agent_rate_route_names_its_salesperson(
    client: AsyncClient, db: AsyncSession, seeded: None
) -> None:
    await setup_commissions(db)

    listed = await client.get(f'{COMMISSIONS}/agent-rates')
    rate = listed.json()[0]
    updated = await client.put(
        f'{COMMISSIONS}/agent-rates/{rate["commission_salesperson_id"]}',
        json={'participation_rate': '0.4'},
    )
    deleted = await client.delete(f'{COMMISSIONS}/agent-rates/{rate["commission_salesperson_id"]}')
    assert deleted.status_code == 204, deleted.text
    created = await client.post(
        f'{COMMISSIONS}/agent-rates',
        json={
            'salesperson': rate['salesperson'],
            'commission': rate['commission'],
            'commission_participation': rate['commission_participation'],
            'participation_rate': '0.3',
        },
    )

    assert listed.status_code == 200, listed.text
    assert {(r['salesperson'], r['salesperson_name']) for r in listed.json()} == set(NAMES.items())
    assert updated.json()['salesperson_name'] == NAMES[rate['salesperson']]
    assert created.status_code == 201, created.text
    assert created.json()['salesperson_name'] == NAMES[rate['salesperson']]


def _named(body: dict) -> None:
    """Every line's and total's salesperson ids carry the matching names."""
    assert body['lines'] and body['totals']
    for line in body['lines']:
        for key in ('salesperson', 'order_salesperson', 'customer_salesperson'):
            assert line[f'{key}_name'] == NAMES[line[key]]
    for total in body['totals']:
        assert total['salesperson_name'] == NAMES[total['salesperson']]


async def test_an_open_and_a_closed_month_name_their_salespeople(
    client: AsyncClient, db: AsyncSession, seeded: None
) -> None:
    await setup_commissions(db)
    # The order's salesperson (Beto) is not the customer's (Ana), so a line names both.
    await order(db, salesperson=AGENT_B, paid=True, zeroed=datetime(2026, 3, 9))

    live = await client.get(f'{COMMISSIONS}/periods/2026/3')
    with patch.object(commission_service, 'local_now', return_value=datetime(2026, 4, 2)):
        await commission_service.close(db, 2026, 3, current=USER)
    stored = await client.get(f'{COMMISSIONS}/periods/2026/3')

    assert live.status_code == 200, live.text
    assert live.json()['final'] is False
    _named(live.json())
    assert stored.status_code == 200, stored.text
    assert stored.json()['final'] is True
    _named(stored.json())


async def test_the_analytics_kardex_names_its_warehouse(client: AsyncClient, seeded: None) -> None:
    response = await client.get(
        '/api/v1/analytics/kardex',
        params={'product': 1, 'warehouse': 1, 'start': '2026-01-01', 'end': '2026-01-31'},
    )

    assert response.status_code == 200, response.text
    assert response.json()['warehouse_name'] == 'Almacén'
