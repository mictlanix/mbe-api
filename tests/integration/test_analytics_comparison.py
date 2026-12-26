"""#401 and #402: the comparison period, and series by date with every bucket (SQLite).

Each sale is one line of 116 with VAT, 100 of net sales, so a total counts the sales it read.
"""

from collections.abc import Iterator
from datetime import date, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.analytics import cache, dashboard
from tests.integration.analytics_seed import L, payment, sale, seed_catalog

pytestmark = pytest.mark.usefixtures('seeded')

URL = '/api/v1/analytics'


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    cache.responses.clear()
    yield
    cache.responses.clear()


async def _sales(db: AsyncSession, *days: date) -> None:
    await seed_catalog(db)
    for day in days:
        await sale(db, datetime(day.year, day.month, day.day, 10), [L('1', '116')])


async def _query(client: AsyncClient, start: str, end: str, **definition: object) -> dict:
    body = {'measures': ['net_sales'], 'start': start, 'end': end, **definition}
    body.setdefault('comparison', 'previous_period')
    response = await client.post(f'{URL}/query', json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _compared(answer: dict) -> tuple[str, str, str]:
    """The comparison period read and its net sales."""
    totals = answer['totals']['comparison']['net_sales']
    return answer['comparison_start'], answer['comparison_end'], totals


# ── #401: the comparison period ───────────────────────────────────────────────


async def test_november_compares_with_the_whole_of_october(
    client: AsyncClient, db: AsyncSession
) -> None:
    # October 1 was outside the 30 days before November.
    await _sales(db, date(2026, 10, 1), date(2026, 10, 31), date(2026, 11, 2))

    answer = await _query(client, '2026-11-01', '2026-11-30')

    assert _compared(answer) == ('2026-10-01', '2026-10-31', '200.00')


async def test_march_compares_with_february_in_a_common_and_a_leap_year(
    client: AsyncClient, db: AsyncSession
) -> None:
    # January's last days were in the 31 days before March.
    await _sales(
        db, date(2025, 1, 31), date(2025, 2, 1), date(2028, 1, 31), date(2028, 2, 1),
        date(2028, 2, 29),
    )  # fmt: skip

    common = await _query(client, '2025-03-01', '2025-03-31')
    leap = await _query(client, '2028-03-01', '2028-03-31')

    assert _compared(common) == ('2025-02-01', '2025-02-28', '100.00')
    assert _compared(leap) == ('2028-02-01', '2028-02-29', '200.00')


async def test_a_quarter_compares_with_the_quarter_before(
    client: AsyncClient, db: AsyncSession
) -> None:
    await _sales(db, date(2025, 12, 31), date(2026, 1, 1), date(2026, 3, 31))

    answer = await _query(client, '2026-04-01', '2026-06-30')

    assert _compared(answer) == ('2026-01-01', '2026-03-31', '200.00')


async def test_a_year_compares_with_the_year_before(client: AsyncClient, db: AsyncSession) -> None:
    await _sales(db, date(2024, 12, 31), date(2025, 1, 1), date(2025, 12, 31))

    answer = await _query(client, '2026-01-01', '2026-12-31')

    assert _compared(answer) == ('2025-01-01', '2025-12-31', '200.00')


async def test_months_across_a_new_year_compare_with_the_months_before(
    client: AsyncClient, db: AsyncSession
) -> None:
    # November 1 and 2 were outside the 59 days before January.
    await _sales(db, date(2025, 10, 31), date(2025, 11, 1), date(2025, 12, 31))

    answer = await _query(client, '2026-01-01', '2026-02-28')

    assert _compared(answer) == ('2025-11-01', '2025-12-31', '200.00')


async def test_month_to_date_compares_with_the_same_days_of_the_month_before(
    client: AsyncClient, db: AsyncSession
) -> None:
    await _sales(db, date(2026, 11, 1), date(2026, 11, 24), date(2026, 11, 25))

    to_date = await _query(client, '2026-12-01', '2026-12-24')
    clamped = await _query(client, '2026-03-01', '2026-03-30')
    year = await _query(client, '2026-01-01', '2026-12-24')

    assert _compared(to_date) == ('2026-11-01', '2026-11-24', '200.00')
    assert _compared(clamped)[:2] == ('2026-02-01', '2026-02-28')
    assert _compared(year)[:2] == ('2025-01-01', '2025-12-24')


async def test_any_other_range_compares_with_as_many_days_before(
    client: AsyncClient, db: AsyncSession
) -> None:
    await _sales(db, date(2026, 10, 29), date(2026, 10, 30), date(2026, 11, 9))

    answer = await _query(client, '2026-11-10', '2026-11-20')

    assert _compared(answer) == ('2026-10-30', '2026-11-09', '200.00')


async def test_the_dashboard_compares_a_month_with_the_month_before(
    client: AsyncClient, db: AsyncSession
) -> None:
    await _sales(db, date(2026, 10, 1))

    response = await client.get(
        f'{URL}/dashboard', params={'start': '2026-11-01', 'end': '2026-11-30'}
    )

    body = response.json()
    assert (body['comparison_start'], body['comparison_end']) == ('2026-10-01', '2026-10-31')
    net = next(k for k in body['kpis'] if k['key'] == 'net_sales')
    assert net['comparison'] == '100.00'


async def test_collected_today_on_the_1st_compares_with_yesterday(
    client: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A single day is against the day before, the 1st of a month too, not the 1st before."""
    await _sales(db)
    await payment(db, datetime(2026, 11, 1, 10), '40')
    await payment(db, datetime(2026, 11, 30, 10), '75')
    await payment(db, datetime(2026, 12, 1, 9), '20')
    monkeypatch.setattr(dashboard, 'local_now', lambda: datetime(2026, 12, 1, 12))

    response = await client.get(
        f'{URL}/dashboard', params={'start': '2026-12-01', 'end': '2026-12-01'}
    )

    body = response.json()
    assert (body['comparison_start'], body['comparison_end']) == ('2026-11-30', '2026-11-30')
    today = next(k for k in body['kpis'] if k['key'] == 'collected_today')
    assert (today['value'], today['comparison']) == ('20.00', '75.00')


# ── #402: every bucket ────────────────────────────────────────────────────────


async def test_sales_over_time_has_every_day_with_its_comparison(
    client: AsyncClient, db: AsyncSession
) -> None:
    """Four sale days in November; last year's on other days, and in the period's last week."""
    await _sales(
        db, *(date(2026, 11, d) for d in (5, 14, 15, 19)),
        *(date(2025, 11, d) for d in (1, 2, 5, 20, 30, 30)),
    )  # fmt: skip

    response = await client.get(
        f'{URL}/dashboard',
        params={'start': '2026-11-01', 'end': '2026-11-30', 'comparison': 'same_period_last_year'},
    )

    series = next(s for s in response.json()['series'] if s['key'] == 'sales_over_time')['query']
    rows = series['rows']
    first = date(2026, 11, 1)
    assert [r['keys'][0]['value'] for r in rows] == [
        (first + timedelta(days=i)).isoformat() for i in range(30)
    ]
    empty = rows[0]
    assert empty['values']['net_sales'] == '0.00'
    assert empty['values']['average_ticket'] is None
    assert empty['values']['margin_pct'] is None
    assert empty['comparison']['net_sales'] == '100.00'
    assert rows[29]['comparison']['net_sales'] == '200.00'
    compared = sum(float(r['comparison']['net_sales']) for r in rows)
    assert compared == float(series['totals']['comparison']['net_sales']) == 600
    assert sum(float(r['values']['net_sales']) for r in rows) == 400


async def test_buckets_past_a_shorter_comparison_have_none(
    client: AsyncClient, db: AsyncSession
) -> None:
    """March against February: the 29th to the 31st have no day to compare with."""
    await _sales(db, date(2026, 2, 28), date(2026, 3, 31))

    answer = await _query(
        client, '2026-03-01', '2026-03-31', measures=['net_sales', 'orders'],
        dimensions=['date'], fill_dates=True,
    )  # fmt: skip

    rows = answer['rows']
    assert len(rows) == 31
    assert rows[27]['comparison'] == {'net_sales': '100.00', 'orders': '1'}
    for row in rows[28:]:
        assert row['comparison'] == {'net_sales': None, 'orders': None}
        assert row['change'] == {'net_sales': None, 'orders': None}
    assert rows[30]['values']['net_sales'] == '100.00'


async def test_the_query_fills_dates_only_when_asked(
    client: AsyncClient, db: AsyncSession
) -> None:
    await _sales(db, date(2026, 10, 3), date(2026, 10, 9), date(2026, 12, 2))

    plain = await _query(client, '2026-11-01', '2026-12-31', dimensions=['date'], grain='week')
    filled = await _query(
        client, '2026-11-01', '2026-12-31', dimensions=['date'], grain='week', fill_dates=True
    )
    months = await _query(
        client, '2026-01-01', '2026-12-31', dimensions=['date'], grain='month', fill_dates=True
    )

    assert [r['keys'][0]['value'] for r in plain['rows']] == ['2026-11-30']
    assert plain['definition']['fill_dates'] is False
    assert filled['definition']['fill_dates'] is True
    weeks = filled['rows']
    assert len(weeks) == 10  # the Mondays from October 26 to December 28
    assert weeks[0]['keys'][0]['value'] == '2026-10-26'
    # September and October touch nine weeks: the tenth has nothing to compare with.
    assert weeks[9]['comparison']['net_sales'] is None
    assert sum(float(r['comparison']['net_sales']) for r in weeks[:9]) == 200
    assert filled['totals']['comparison']['net_sales'] == '200.00'
    assert [r['keys'][0]['value'][:7] for r in months['rows']] == [
        f'2026-{m:02}' for m in range(1, 13)
    ]


async def test_a_saved_view_keeps_fill_dates(client: AsyncClient, db: AsyncSession) -> None:
    definition = {'measures': ['net_sales'], 'dimensions': ['date'], 'fill_dates': True}
    body = {
        'name': 'Ventas por día', 'kind': 'query', 'definition': definition,
        'period': {'key': 'last_month'}, 'shared_with': [],
    }  # fmt: skip

    response = await client.post(f'{URL}/views', json=body)

    assert response.status_code == 201, response.text
    assert response.json()['definition'] == definition
