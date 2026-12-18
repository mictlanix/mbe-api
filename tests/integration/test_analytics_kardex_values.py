"""#387, items 3–5: the kardex's values and units, the movements' value measures, and turnover by
warehouse. The ledger keeps no cost per entry, so every value is at the current cost (list 0),
as the stock value is.
"""

from collections.abc import Iterator
from datetime import datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.sales import SalesOrderDetail
from app.services.analytics import cache
from tests.integration.analytics_seed import L, sale
from tests.integration.inventory_seed import cost, product, warehouse
from tests.integration.stock_seed import T, entry

pytestmark = pytest.mark.usefixtures('seeded')

URL = '/api/v1/analytics'
JUNE = {'start': '2026-06-01', 'end': '2026-06-30'}
W = 1  # the baseline's warehouse, facility 1


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    cache.responses.clear()
    yield
    cache.responses.clear()


async def _query(client: AsyncClient, *measures: str, **body: object) -> dict:
    response = await client.post(
        f'{URL}/query', json={'measures': list(measures), **JUNE, **body}
    )
    assert response.status_code == 200, response.text
    return response.json()


def _product_filter(*products: int) -> list[dict]:
    return [{'dimension': 'product', 'values': [str(p) for p in products]}]


async def test_the_kardex_values_each_entry_and_gives_units_in_and_out(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Opening value + each entry's value = closing value, at the current cost; units in and out
    cover the whole range, whatever the page."""
    k = await product(db, code='KV')
    await cost(db, k, '2.5')
    await entry(db, k, W, '10', datetime(2026, 5, 20))  # before the range: opening 10
    await entry(db, k, W, '4', datetime(2026, 6, 2))
    await entry(db, k, W, '-3', datetime(2026, 6, 10), source=T.SALES_ORDER)
    await entry(db, k, W, '-1.5', datetime(2026, 6, 20), source=T.INVENTORY_ISSUE)

    response = await client.get(
        f'{URL}/kardex', params={'product': k, 'warehouse': W, **JUNE, 'limit': 1}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body['opening'], body['closing']) == ('10.0000', '9.5000')
    assert (body['units_in'], body['units_out']) == ('4.0000', '4.5000')
    assert (body['opening_value'], body['closing_value']) == ('25.00', '23.75')
    [row] = body['rows']
    assert (row['quantity'], row['movement_value'], row['value']) == ('4.0000', '10.00', '35.00')

    everything = await client.get(f'{URL}/kardex', params={'product': k, 'warehouse': W, **JUNE})
    values = [row['movement_value'] for row in everything.json()['rows']]
    assert values == ['10.00', '-7.50', '-3.75']


async def test_an_uncosted_kardex_has_no_values(client: AsyncClient, db: AsyncSession) -> None:
    u = await product(db, code='KU')
    await entry(db, u, W, '3', datetime(2026, 6, 2))

    body = (
        await client.get(f'{URL}/kardex', params={'product': u, 'warehouse': W, **JUNE})
    ).json()

    assert (body['units_in'], body['units_out']) == ('3.0000', '0.0000')
    assert body['opening_value'] is None and body['closing_value'] is None
    assert body['rows'][0]['movement_value'] is None


async def test_movement_values_by_type_are_at_the_current_cost(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Legacy §32: per movement type, units and their value; an uncosted product adds units only."""
    m = await product(db, code='MV')
    await cost(db, m, '3')
    u = await product(db, code='MU')
    await entry(db, m, W, '10', datetime(2026, 6, 2), source=T.INVENTORY_RECEIPT)
    await entry(db, m, W, '-4', datetime(2026, 6, 10), source=T.SALES_ORDER)
    await entry(db, u, W, '5', datetime(2026, 6, 3), source=T.INVENTORY_RECEIPT)

    body = await _query(
        client, 'units_in', 'units_in_value', 'units_out', 'units_out_value',
        dimensions=['movement_type'], filters=_product_filter(m, u),
    )  # fmt: skip

    rows = {row['keys'][0]['value']: row['values'] for row in body['rows']}
    assert rows[str(int(T.INVENTORY_RECEIPT))] == {
        'units_in': '15.0000', 'units_in_value': '30.00',
        'units_out': '0.0000', 'units_out_value': '0.00',
    }  # fmt: skip
    assert rows[str(int(T.SALES_ORDER))] == {
        'units_in': '0.0000', 'units_in_value': '0.00',
        'units_out': '4.0000', 'units_out_value': '12.00',
    }  # fmt: skip


async def test_turnover_and_days_of_inventory_by_warehouse(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Cost of sales by the line's warehouse ÷ that warehouse's average stock value."""
    other = await warehouse(db, facility=1, code='W3')
    tv = await product(db, code='TW')
    await cost(db, tv, '10')
    await entry(db, tv, W, '100', datetime(2026, 5, 10))
    await entry(db, tv, W, '-40', datetime(2026, 6, 10), source=T.SALES_ORDER)
    await entry(db, tv, other, '50', datetime(2026, 5, 10))
    await entry(db, tv, other, '-10', datetime(2026, 6, 11), source=T.SALES_ORDER)
    await sale(db, datetime(2026, 6, 10, 9), [L('40', '20', cost='10', product=tv)])
    _, [line] = await sale(db, datetime(2026, 6, 11, 9), [L('10', '20', cost='10', product=tv)])
    await db.execute(
        update(SalesOrderDetail)
        .where(SalesOrderDetail.sales_order_detail_id == line)
        .values(warehouse=other)
    )
    await db.commit()

    body = await _query(
        client, 'turnover', 'days_of_inventory', dimensions=['warehouse'],
        filters=_product_filter(tv),
    )  # fmt: skip
    by_warehouse = {row['keys'][0]['value']: row['values'] for row in body['rows']}

    # W: value 1,000 then 600, average 800, cost of sales 400. Other: 500 then 400, average 450,
    # cost of sales 100.
    assert by_warehouse == {
        str(W): {'turnover': '0.5000', 'days_of_inventory': '60.0'},
        str(other): {'turnover': '0.2222', 'days_of_inventory': '135.0'},
    }
    filtered = await _query(
        client, 'turnover', filters=[*_product_filter(tv), {'dimension': 'warehouse',
                                                            'values': [str(other)]}],
    )  # fmt: skip
    assert filtered['totals']['values'] == {'turnover': '0.2222'}


async def test_sales_by_warehouse_follow_the_line_and_flag_the_overlap(
    client: AsyncClient, db: AsyncSession
) -> None:
    """An order with lines in two warehouses counts in both rows, so the response says so."""
    other = await warehouse(db, facility=1, code='W4')
    a, b = await product(db, code='SA'), await product(db, code='SB')
    _, [_, second] = await sale(
        db, datetime(2026, 6, 12, 9), [L('1', '100', product=a), L('1', '50', product=b)]
    )
    await db.execute(
        update(SalesOrderDetail)
        .where(SalesOrderDetail.sales_order_detail_id == second)
        .values(warehouse=other)
    )
    await db.commit()

    body = await _query(client, 'gross_sales', 'orders', dimensions=['warehouse'])
    by_warehouse = {row['keys'][0]['value']: row['values'] for row in body['rows']}

    assert body['overlapping'] is True
    assert by_warehouse[str(other)] == {'gross_sales': '43.10', 'orders': '1'}  # 50 with VAT
