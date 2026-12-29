"""#414: a past receivable month-end never written reads as null with `analytics.history_missing`,
not as 0.00, on every route that reads one. A month-end written with no open order is a real 0.

One credit order of 1000, confirmed 2026-02-10 and still open. January's month-end is written
before it existed (a marker, no rows), March's with it; February's is never written.
"""

import csv
import io
from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal

import openpyxl
import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import local_now
from app.jobs import snapshot_receivables as job
from app.models.customer import Customer
from app.services.analytics import cache
from tests.analytics_export import export
from tests.integration.receivable_seed import credit_order

pytestmark = pytest.mark.usefixtures('seeded')

URL = '/api/v1/analytics'
AR = '/api/v1/accounts-receivable'
TODAY = local_now().date()
JANUARY = {'start': '2026-01-01', 'end': '2026-01-31'}
FEBRUARY = {'start': '2026-02-01', 'end': '2026-02-28'}
MARCH = {'start': '2026-03-01', 'end': '2026-03-31'}
MISSING = {
    'code': 'analytics.history_missing',
    'detail': 'No receivable history is written for 2026-02-28',
    'params': {'month_ends': ['2026-02-28']},
}


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    cache.responses.clear()
    yield
    cache.responses.clear()


@pytest.fixture(autouse=True)
async def history(db: AsyncSession) -> None:
    await db.execute(
        update(Customer).where(Customer.customer_id == 1).values(credit_limit=5000, salesperson=1)
    )
    await db.commit()
    await credit_order(db, confirmed=datetime(2026, 2, 10, 9), due=datetime(2026, 3, 12, 9))
    written = datetime(2026, 4, 2, 6)
    assert await job.write_month(db, date(2026, 1, 31), now=written) == 0
    assert await job.write_month(db, date(2026, 3, 31), now=written) == 1


async def _query(client: AsyncClient, *measures: str, **body: object) -> dict:
    response = await client.post(f'{URL}/query', json={'measures': list(measures), **body})
    assert response.status_code == 200, response.text
    return response.json()


async def _get(client: AsyncClient, url: str, **params: object) -> dict:
    response = await client.get(url, params=params)
    assert response.status_code == 200, response.text
    return response.json()


async def _detail(client: AsyncClient, **period: str) -> dict:
    response = await client.post(f'{URL}/detail', json={'kind': 'receivables', **period})
    assert response.status_code == 200, response.text
    return response.json()


# ── The query ─────────────────────────────────────────────────────────────────


async def test_an_unwritten_month_end_is_null_with_the_warning(client: AsyncClient) -> None:
    measures = ('receivable', 'receivable_current', 'receivable_overdue', 'credit_utilization')
    body = await _query(client, *measures, **FEBRUARY)
    by_bucket = await _query(client, 'receivable', dimensions=['aging_bucket'], **FEBRUARY)

    assert body['totals']['values'] == dict.fromkeys(measures)
    assert body['warnings'] == [MISSING]
    assert {row['values']['receivable'] for row in by_bucket['rows']} == {None}
    assert by_bucket['totals']['values']['receivable'] is None
    assert by_bucket['warnings'] == [MISSING]


async def test_a_flow_beside_it_keeps_its_value(client: AsyncClient) -> None:
    body = await _query(client, 'receivable', 'credit_sales', **FEBRUARY)

    assert body['totals']['values'] == {'receivable': None, 'credit_sales': '1000.00'}
    assert body['warnings'] == [MISSING]


async def test_by_month_only_the_unwritten_bucket_is_null(client: AsyncClient) -> None:
    body = await _query(
        client, 'receivable', dimensions=['date'], grain='month', start='2026-01-01',
        end='2026-03-31',
    )  # fmt: skip

    rows = {row['keys'][0]['value']: row['values']['receivable'] for row in body['rows']}
    assert rows == {'2026-01-01': '0.00', '2026-02-01': None, '2026-03-01': '1000.00'}
    assert body['totals']['values']['receivable'] == '1000.00'
    assert body['warnings'] == [MISSING]


async def test_an_unwritten_comparison_is_null_and_named(client: AsyncClient) -> None:
    body = await _query(client, 'receivable', comparison='previous_period', **MARCH)

    totals = body['totals']
    assert body['comparison_end'] == '2026-02-28'
    assert totals['values']['receivable'] == '1000.00'
    assert (totals['comparison'], totals['change'], totals['change_pct']) == (
        {'receivable': None}, {'receivable': None}, {'receivable': None},
    )  # fmt: skip
    assert body['warnings'] == [MISSING]


async def test_a_month_end_marked_written_without_orders_is_an_honest_zero(
    client: AsyncClient,
) -> None:
    body = await _query(client, 'receivable', 'receivable_overdue', **JANUARY)

    assert body['totals']['values'] == {'receivable': '0.00', 'receivable_overdue': '0.00'}
    assert body['warnings'] == []


async def test_a_written_month_end_with_rows_is_unchanged(client: AsyncClient) -> None:
    body = await _query(client, 'receivable', 'receivable_overdue', **MARCH)

    assert body['totals']['values'] == {'receivable': '1000.00', 'receivable_overdue': '1000.00'}
    assert body['warnings'] == []


async def test_today_is_read_live_without_a_warning(client: AsyncClient) -> None:
    today = TODAY.isoformat()
    body = await _query(client, 'receivable', start=today, end=today)

    assert body['totals']['values']['receivable'] == '1000.00'
    assert body['warnings'] == []


# ── The other routes ──────────────────────────────────────────────────────────


async def test_the_dashboard_nulls_only_the_receivable_tiles(client: AsyncClient) -> None:
    body = await _get(client, f'{URL}/dashboard', **FEBRUARY)

    kpis = {kpi['key']: kpi for kpi in body['kpis']}
    series = {one['key']: one['query'] for one in body['series']}
    assert kpis['receivable_overdue']['value'] is None
    assert kpis['net_sales']['value'] is not None, 'the sales tiles are unaffected'
    assert series['sales_over_time']['warnings'] == []
    debtors = series['top_debtors']
    assert debtors['totals']['values']['receivable'] is None
    assert debtors['warnings'] == [MISSING]
    (warning,) = body['warnings']
    assert warning['code'] == 'analytics.history_missing'
    assert '2026-02-28' in warning['params']['month_ends']
    assert '2026-01-31' not in warning['params']['month_ends']


async def test_the_receivables_detail_warns(client: AsyncClient) -> None:
    missing = await _detail(client, **FEBRUARY)
    empty = await _detail(client, **JANUARY)
    written = await _detail(client, **MARCH)

    assert (missing['items'], missing['warnings']) == ([], [MISSING])
    assert (empty['items'], empty['warnings']) == ([], [])
    assert (written['total'], written['warnings']) == (1, [])


async def test_the_customer_route_warns_and_nulls_the_credit_figures(client: AsyncClient) -> None:
    missing = await _get(client, f'{URL}/customers/1', **FEBRUARY)
    written = await _get(client, f'{URL}/customers/1', **MARCH)

    assert missing['receivable']['totals']['values']['receivable'] is None
    assert missing['receivable']['warnings'] == missing['warnings'] == [MISSING]
    assert (missing['credit_utilization'], missing['owed_company']) == (None, None)
    assert Decimal(missing['credit_limit']) == 5000
    assert written['warnings'] == []
    assert (written['owed_company'], written['credit_utilization']) == ('1000.00', '0.2000')


async def test_accounts_receivable_as_of_an_unwritten_month_end_warns(
    client: AsyncClient,
) -> None:
    missing = await _get(client, AR, as_of='2026-02-28')
    empty = await _get(client, AR, as_of='2026-01-31')
    written = await _get(client, AR, as_of='2026-03-31')
    live = await _get(client, AR)

    assert missing['as_of'] == '2026-02-28'
    assert (missing['items'], missing['warnings']) == ([], [MISSING])
    assert (empty['items'], empty['warnings']) == ([], [])
    assert [row['owed'] for row in written['items']] == ['1000.00']
    assert written['warnings'] == live['warnings'] == []
    assert Decimal(live['totals']['owed']) == Decimal('1000.00')


# ── Totals beside the warning (#435) ──────────────────────────────────────────


async def test_the_receivables_detail_sum_is_null_with_the_warning(client: AsyncClient) -> None:
    missing = await _detail(client, **FEBRUARY)
    empty = await _detail(client, **JANUARY)
    written = await _detail(client, **MARCH)

    assert missing['sums'] == {'amount': None}
    assert empty['sums'] == {'amount': '0.00'}
    assert written['sums'] == {'amount': '1000.00'}


async def test_the_receivables_export_total_is_blank_with_the_warning(
    client: AsyncClient,
) -> None:
    detail = {'kind': 'receivables', **FEBRUARY}
    csv_file, xlsx_file, pdf_file = [
        await export(client, {'format': f, 'detail': detail}) for f in ('csv', 'xlsx', 'pdf')
    ]

    assert [f.status_code for f in (csv_file, xlsx_file, pdf_file)] == [200, 200, 200]
    (total,) = csv.DictReader(io.StringIO(csv_file.content.decode('utf-8-sig')))
    assert (total['document_id'], total['amount']) == ('TOTAL', '')
    sheet = openpyxl.load_workbook(io.BytesIO(xlsx_file.content))['Datos']
    header, line = [[cell.value for cell in row] for row in sheet.iter_rows(max_row=2)]
    assert line[0] == 'TOTAL'
    assert line[header.index('Importe')] is None


async def test_accounts_receivable_totals_are_null_with_the_warning(client: AsyncClient) -> None:
    missing = await _get(client, AR, as_of='2026-02-28')
    empty = await _get(client, AR, as_of='2026-01-31')
    written = await _get(client, AR, as_of='2026-03-31')

    assert missing['totals'] == {'owed': None, 'overdue': None, 'buckets': None}
    assert Decimal(empty['totals']['owed']) == Decimal(empty['totals']['buckets']['current']) == 0
    assert Decimal(written['totals']['owed']) == Decimal(written['totals']['overdue']) == 1000
    assert Decimal(written['totals']['buckets']['1-30']) == 1000
