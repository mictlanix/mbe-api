"""The spec 038 analytics routes: authentication, privileges per family, scope and the tiles.

As in `test_analytics.py`, these run the real engine on the integration database, so a missing
privilege is seen in a real response rather than a mocked one.
"""

import csv
import io
import json
from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from typing import Any

import openpyxl
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import local_now
from app.core.deps import CurrentUser, get_current_user
from app.db.session import get_db
from app.enums import AccessRight, SystemObject
from app.main import app
from app.models.inventory import InventoryReceipt
from app.models.purchases import SupplierBalanceCutoff
from app.models.user import AccessPrivilege
from app.schemas.analytics import MeasureKey
from app.services.analytics import cache, detail
from app.services.analytics.catalog import (
    FAMILY_PRIVILEGES,
    MEASURE_FAMILIES,
    MEASURES,
    Family,
)
from tests.analytics_export import export
from tests.integration import inventory_seed
from tests.integration.conftest import db, engine, seeded, sessions  # noqa: F401  (fixtures)
from tests.integration.inventory_seed import Inventory, cost, product, setup_inventory
from tests.integration.receivable_seed import credit_order
from tests.integration.seed import seed_facility
from tests.integration.stock_seed import T, entry
from tests.problem import assert_problem

BASE = '/api/v1/analytics'
MAY = {'start': '2026-05-01', 'end': '2026-05-31'}
COST = (37, 38, 39)
INVENTORY = (67, 32, 99)
STOCK_REPORT = SystemObject.WAREHOUSE_STOCK_REPORT
SALES = SystemObject.SALES_BY_CUSTOMER
CLERK = CurrentUser(
    user_id='tester', session_version=1, administrator=False, facility_id=1, employee_id=1
)


@pytest.fixture
async def http(sessions: async_sessionmaker, seeded: None) -> AsyncIterator[AsyncClient]:  # noqa: F811
    async def _db() -> AsyncIterator[AsyncSession]:
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_db] = _db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            yield client
    finally:
        app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    cache.responses.clear()
    yield
    cache.responses.clear()


@pytest.fixture(autouse=True)
def _clerk() -> Iterator[None]:
    """Every test runs as a non-administrator of facility 1."""
    app.dependency_overrides[get_current_user] = lambda: CLERK
    yield


async def grant(db: AsyncSession, *objects: int) -> None:  # noqa: F811
    for system_object in objects:
        db.add(
            AccessPrivilege(
                user_id='tester', system_object=int(system_object), privileges=AccessRight.READ
            )
        )
    await db.commit()


@pytest.fixture
async def stock(db: AsyncSession) -> Inventory:  # noqa: F811
    """At the end of May: a stock-out in facility 1, a dead and an uncosted pair, and stock in
    facility 2."""
    site = await setup_inventory(db)
    sold_out = await product(db, code='OUT')
    dead = await product(db, code='DEAD')
    uncosted = await product(db, code='UC')
    await cost(db, dead, '3')
    await cost(db, site.stockable, '2')
    await entry(db, sold_out, site.a.warehouse, '5', datetime(2026, 5, 2))
    await entry(db, sold_out, site.a.warehouse, '-5', datetime(2026, 5, 20), source=T.SALES_ORDER)
    await entry(db, dead, site.a.warehouse, '4', datetime(2025, 3, 1))
    await entry(db, uncosted, site.a.warehouse, '6', datetime(2026, 5, 3))
    await entry(db, site.stockable, site.b.warehouse, '10', datetime(2026, 5, 3))
    return site


def query(*measures: str, **definition: object) -> dict:
    return {'measures': list(measures), **MAY, **definition}


async def test_the_kardex_needs_a_token(http: AsyncClient) -> None:
    app.dependency_overrides.pop(get_current_user)

    response = await http.get(f'{BASE}/kardex', params={'product': 1, 'warehouse': 1, **MAY})

    assert_problem(response, 401, 'auth.not_authenticated')


async def test_inventory_measures_need_an_inventory_privilege(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
) -> None:
    await grant(db, SALES)

    answered = await http.post(f'{BASE}/query', json=query('on_hand'))
    kardex = await http.get(f'{BASE}/kardex', params={'product': 1, 'warehouse': 1, **MAY})

    body = assert_problem(answered, 403, 'auth.forbidden')
    assert sorted(g['system_object'] for g in body['params']['required']) == sorted(INVENTORY)
    assert_problem(kardex, 403, 'auth.forbidden')


async def test_stock_value_needs_the_cost_privilege(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
) -> None:
    await grant(db, STOCK_REPORT)

    on_hand = await http.post(f'{BASE}/query', json=query('on_hand'))
    value = await http.post(f'{BASE}/query', json=query('on_hand', 'stock_value'))

    assert on_hand.status_code == 200, on_hand.text
    body = assert_problem(value, 403, 'auth.forbidden')
    assert sorted(g['system_object'] for g in body['params']['required']) == list(COST)


async def test_sorting_stock_by_value_needs_the_cost_privilege(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
) -> None:
    """The order alone would tell the values apart (#387)."""
    await grant(db, STOCK_REPORT)
    body = {'kind': 'stock', **MAY}

    by_cover = await http.post(f'{BASE}/detail', json=body | {'sort': '-cover'})
    by_value = await http.post(f'{BASE}/detail', json=body | {'sort': '-value'})

    assert by_cover.status_code == 200, by_cover.text
    problem = assert_problem(by_value, 403, 'auth.forbidden')
    assert sorted(g['system_object'] for g in problem['params']['required']) == list(COST)


async def test_facility_scope_is_the_warehouses_facility(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
    stock: Inventory,
) -> None:
    """A clerk of facility 1 sees the stock in facility 1's warehouses only, and can't open a
    kardex of another facility's warehouse."""
    await grant(db, STOCK_REPORT)

    answered = await http.post(f'{BASE}/query', json=query('on_hand', dimensions=['warehouse']))
    other = await http.get(
        f'{BASE}/kardex',
        params={'product': stock.stockable, 'warehouse': stock.b.warehouse, **MAY},
    )
    own = await http.get(
        f'{BASE}/kardex',
        params={'product': stock.stockable, 'warehouse': stock.a.warehouse, **MAY},
    )

    assert answered.status_code == 200, answered.text
    warehouses = {row['keys'][0]['value'] for row in answered.json()['rows']}
    assert warehouses == {str(stock.a.warehouse)}
    assert answered.json()['totals']['values']['on_hand'] == '10.0000'
    assert_problem(other, 403, 'facility.other_facility')
    assert own.status_code == 200, own.text
    assert 'unit_cost' not in own.json()


async def _dashboard(http: AsyncClient, **params: Any) -> dict:
    response = await http.get(f'{BASE}/dashboard', params=MAY | params)
    assert response.status_code == 200, response.text
    return response.json()


def _tiles(body: dict) -> tuple[set[str], set[str], set[str]]:
    return (
        {k['key'] for k in body['kpis']},
        {s['key'] for s in body['series']},
        {a['key'] for a in body['alerts']},
    )


async def test_the_dashboard_shows_inventory_only_to_an_inventory_reader(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
    stock: Inventory,
) -> None:
    await grant(db, SALES)
    kpis, series, alerts = _tiles(await _dashboard(http))
    assert 'stock_value' not in kpis
    assert 'stock_value_by_facility' not in series
    assert not alerts & {'stock_outs', 'below_reorder', 'dead_stock', 'uncosted_stock'}

    await grant(db, STOCK_REPORT)
    cache.responses.clear()
    body = await _dashboard(http)
    kpis, series, alerts = _tiles(body)
    assert 'stock_value' not in kpis and 'stock_value_by_facility' not in series
    assert {'stock_outs', 'below_reorder', 'uncosted_stock'} <= alerts
    assert 'dead_stock' not in alerts
    by_key = {a['key']: a for a in body['alerts']}
    assert by_key['stock_outs']['count'] == 1
    assert by_key['stock_outs']['detail']['kind'] == 'stock'
    assert by_key['stock_outs']['detail']['flag'] == 'stock_out'
    assert by_key['uncosted_stock']['count'] == 1


async def test_value_tiles_need_the_cost_privilege(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
    stock: Inventory,
) -> None:
    await grant(db, STOCK_REPORT, SystemObject.GROSS_PROFITS_BY_PRODUCT)
    body = await _dashboard(http)
    kpis, series, alerts = _tiles(body)

    assert 'stock_value' in kpis and 'stock_value_by_facility' in series and 'dead_stock' in alerts
    dead = next(a for a in body['alerts'] if a['key'] == 'dead_stock')
    assert (dead['count'], dead['amount']) == (1, '12.00')
    value = next(k for k in body['kpis'] if k['key'] == 'stock_value')
    assert value['value'] == '12.00'  # the dead pair; the clerk's scope leaves facility 2 out

    detail = await http.post(f'{BASE}/detail', json=dead['detail'] | {'limit': 100})
    assert detail.status_code == 200, detail.text
    assert detail.json()['total'] == dead['count']
    assert detail.json()['sums']['value'] == dead['amount']


# ── Spec 038, T027: receivables and payables (US2) ────────────────────────────

RECEIVABLES = (SystemObject.ACCOUNTS_RECEIVABLE, SystemObject.CUSTOMER_DEBT_REPORT)
RECEIVABLE_TILES = {'receivable_overdue', 'dso'}
RECEIVABLE_SERIES = {'receivable_overdue_trend', 'top_debtors', 'collected_vs_due'}


async def test_receivables_need_18_or_46_and_payables_19(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
) -> None:
    await grant(db, SALES)

    receivable = await http.post(f'{BASE}/query', json=query('receivable'))
    payable = await http.post(f'{BASE}/query', json=query('payable'))
    detail = await http.post(f'{BASE}/detail', json={'kind': 'receivables', **MAY})

    body = assert_problem(receivable, 403, 'auth.forbidden')
    assert sorted(g['system_object'] for g in body['params']['required']) == sorted(RECEIVABLES)
    body = assert_problem(payable, 403, 'auth.forbidden')
    assert [g['system_object'] for g in body['params']['required']] == [
        SystemObject.ACCOUNTS_PAYABLE
    ]
    assert_problem(detail, 403, 'auth.forbidden')

    await grant(db, SystemObject.CUSTOMER_DEBT_REPORT)
    answered = await http.post(f'{BASE}/query', json=query('receivable'))
    assert answered.status_code == 200, answered.text


async def test_receivable_scope_is_the_orders_facility(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
) -> None:
    """A clerk of facility 1 sees the customer's facility 1 order only, and can't name another."""
    other = await seed_facility(db)
    await credit_order(db, confirmed=datetime(2026, 5, 2), due=datetime(2026, 6, 2), price='300')
    await credit_order(
        db, confirmed=datetime(2026, 5, 3), due=datetime(2026, 6, 3), price='700', facility=other
    )
    await grant(db, SystemObject.ACCOUNTS_RECEIVABLE)
    today = {'start': local_now().date().isoformat(), 'end': local_now().date().isoformat()}

    answered = await http.post(
        f'{BASE}/query', json={'measures': ['receivable'], 'dimensions': ['customer'], **today}
    )
    elsewhere = await http.post(
        f'{BASE}/query', json={'measures': ['receivable'], 'facility': other, **today}
    )

    assert answered.status_code == 200, answered.text
    assert answered.json()['totals']['values']['receivable'] == '300.00'
    assert_problem(elsewhere, 403, 'facility.other_facility')


async def test_the_dashboard_shows_receivables_only_to_a_receivables_reader(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
) -> None:
    await grant(db, SALES)
    kpis, series, _ = _tiles(await _dashboard(http))
    assert not kpis & RECEIVABLE_TILES and not series & RECEIVABLE_SERIES

    await grant(db, SystemObject.ACCOUNTS_RECEIVABLE)
    cache.responses.clear()
    kpis, series, _ = _tiles(await _dashboard(http))
    assert RECEIVABLE_TILES <= kpis and RECEIVABLE_SERIES <= series


async def test_the_payables_alert_waits_for_the_cutoff(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
) -> None:
    vendor = await inventory_seed.supplier(db)
    item = await product(db, code='AP1')
    order, _ = await inventory_seed.purchase_order(
        db, lines=[(item, '1', 1)], supplier=vendor, price='100'
    )
    received = datetime(2026, 10, 2, 9)
    db.add(
        InventoryReceipt(
            facility=1, warehouse=1, purchase_order=order, creator=1, updater=1,
            creation_time=received, modification_time=received, completed=True,
            cancelled=False, serial=12,
        )  # fmt: skip
    )
    db.add(SupplierBalanceCutoff(supplier_balance_cutoff_id=1, cutoff=None))
    await db.commit()
    await grant(db, SALES, SystemObject.ACCOUNTS_PAYABLE)

    _, _, alerts = _tiles(await _dashboard(http))
    assert 'payables_overdue' not in alerts

    await db.execute(update(SupplierBalanceCutoff).values(cutoff=inventory_seed.WHEN))
    await db.commit()
    cache.responses.clear()
    body = await _dashboard(http)
    alert = next(a for a in body['alerts'] if a['key'] == 'payables_overdue')
    assert (alert['count'], alert['amount'], alert['detail']) == (1, '116.00', None)

# ── Customer 360 (US3) ────────────────────────────────────────────────────────


async def test_the_customer_360_needs_a_token(http: AsyncClient) -> None:
    app.dependency_overrides.pop(get_current_user)

    response = await http.get(f'{BASE}/customers/1', params=MAY)

    assert_problem(response, 401, 'auth.not_authenticated')


def _row_label(row: dict | None) -> str:
    return ' / '.join(key['label'] for key in row['keys']) if row else ''


async def test_the_customer_export_gives_the_responses_figures(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
) -> None:
    await credit_order(db, confirmed=datetime(2026, 5, 2), due=datetime(2026, 6, 2), price='300')
    await grant(db, SALES, SystemObject.RECEIVED_PAYMENTS, SystemObject.ACCOUNTS_RECEIVABLE, *COST)

    answered = await http.get(f'{BASE}/customers/1', params=MAY)
    exported = await export(http, {'format': 'csv', 'customer': {'customer': 1, **MAY}})

    assert answered.status_code == 200, answered.text
    assert exported.status_code == 200, exported.text
    body = answered.json()
    reader = csv.DictReader(io.StringIO(exported.content.decode('utf-8-sig')))
    assert reader.fieldnames == ['section', 'row', 'measure', 'value', 'comparison']
    found = {
        (line['section'], line['row'], line['measure']): (line['value'], line['comparison'])
        for line in reader
    }
    expected: dict[tuple[str, str, str], tuple[str, str]] = {}
    for name in ('sales', 'receivable', 'top_products'):
        section = body[name]
        rows = [(_row_label(r), r) for r in section['rows']]
        rows += [('(others)', section['others'])] if section['others'] else []
        rows.append(('TOTAL', section['totals']))
        for label, row in rows:
            for measure, value in row['values'].items():
                before = (row['comparison'] or {}).get(measure)
                expected[(name, label, measure)] = (value or '', before or '')
    for figure in (
        'last_purchase', 'orders_per_month', 'days_between_orders', 'credit_limit',
        'credit_utilization', 'owed_company',
    ):
        value = body[figure]
        if figure == 'last_purchase' and value:
            value = datetime.fromisoformat(value).isoformat(sep=' ', timespec='minutes')
        expected[('customer', '', figure)] = (value or '', '')
    assert found == expected
    assert found[('sales', 'TOTAL', 'net_sales')] == ('300.00', '0.00')
    assert ('sales', 'TOTAL', 'cost_coverage') in found  # #421


# ── Spec 038, T067: the SC-006 sweep over every new route ─────────────────────

#: Measures the catalog marks sensitive, read from it so a new one is swept without editing this.
SENSITIVE = {key.value for key, measure in MEASURES.items() if measure.sensitive}
#: Item fields that are cost anywhere they appear (detail items, kardex).
COST_FIELDS = {
    'cost', 'margin', 'unit_cost', 'movement_value', 'opening_value', 'closing_value',
}  # fmt: skip
#: The XLSX headers of the same: sensitive measure labels and the cost columns.
SENSITIVE_LABELS = {MEASURES[MeasureKey(k)].label for k in SENSITIVE} | {
    'Costo', 'Margen', 'Costo unitario', 'Valor del movimiento', 'Valor inicial', 'Valor final',
}  # fmt: skip
#: Where `value` is a stock pair's value at current cost (and nowhere else: a dashboard tile's or
#: the customer 360 export's `value` is what the caller may see).
VALUED = ('kardex', 'stock')
NEW_FAMILIES = (
    Family.INVENTORY, Family.RECEIVABLES, Family.PAYABLES, Family.COMMISSIONS, Family.FISCAL,
    Family.PURCHASES,
)  # fmt: skip
NEW_KINDS = (
    'stock', 'movements', 'receivables', 'invoices', 'uninvoiced_lines', 'purchases',
    'commission_lines',
)  # fmt: skip


def _keys(body: Any) -> set[str]:
    if isinstance(body, dict):
        return set(body) | {k for v in body.values() for k in _keys(v)}
    if isinstance(body, list):
        return {k for v in body for k in _keys(v)}
    return set()


def _sensitive_json(body: Any, valued: bool = False) -> set[str]:
    """Whole key names only: `uncosted_quantity`, the `uncosted` flag and `figures.values` pass.
    With `valued`, a kardex row's or a stock pair's `value` too."""
    found = _keys(body) & (SENSITIVE | COST_FIELDS)
    if valued:
        for item in body.get('items', []):
            found |= {f'figures.{k}' for k in (item.get('figures') or {})['values'] if k == 'value'}
        for row in body.get('rows', []):
            found |= {f'rows.{k}' for k in row if k == 'value'}
    return found


async def _sensitive_files(http: AsyncClient, name: str, source: dict) -> set[str]:
    """The CSV and XLSX headers of an export (and its cover sheet), and that its PDF is made."""
    found: set[str] = set()
    cost_value = name in VALUED
    for format_ in ('csv', 'xlsx', 'pdf'):
        response = await export(http, {'format': format_, **source})
        assert response.status_code == 200, (name, format_, response.text)
        if format_ == 'csv':
            reader = csv.DictReader(io.StringIO(response.content.decode('utf-8-sig')))
            header = set(reader.fieldnames or [])
            found |= header & (SENSITIVE | COST_FIELDS | ({'value'} if cost_value else set()))
            if name == 'customer':  # one line per measure, named in the `measure` column
                found |= {line['measure'] for line in reader} & SENSITIVE
        elif format_ == 'xlsx':
            book = openpyxl.load_workbook(io.BytesIO(response.content))
            labels = {str(c.value) for c in book['Datos'][1]}
            labels |= {str(row[0].value) for row in book['Resumen'].iter_rows()}
            found |= labels & (SENSITIVE_LABELS | ({'Valor'} if cost_value else set()))
    return {f'{name}:{key}' for key in found}


async def test_no_new_route_gives_cost_without_the_cost_privilege(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
    stock: Inventory,
) -> None:
    """SC-006: a caller with every family but cost (37–39) gets no cost-derived key anywhere."""
    await credit_order(db, confirmed=datetime(2026, 5, 2), due=datetime(2026, 6, 2), price='300')
    await grant(
        db,
        *dict.fromkeys(
            [
                *(o for f, os in FAMILY_PRIVILEGES.items() if f is not Family.COST for o in os),
                *detail.KIND_PRIVILEGE.values(),
            ]
        ),
    )
    found: set[str] = set()

    for family in NEW_FAMILIES:
        visible = [
            k.value for k, m in MEASURES.items() if m.family is family and not m.sensitive
        ]
        for first in range(0, len(visible), 12):  # at most 12 measures a query
            measures = visible[first : first + 12]
            answered = await http.post(
                f'{BASE}/query', json=query(*measures, comparison='previous_period')
            )
            assert answered.status_code == 200, (family, answered.text)
            found |= _sensitive_json(answered.json())
    dashboard = await _dashboard(http)
    found |= _sensitive_json(dashboard)
    found |= {t['key'] for t in dashboard['kpis'] + dashboard['series']} & SENSITIVE
    for kind in NEW_KINDS:
        body = {'kind': kind, **MAY}
        listed = await http.post(f'{BASE}/detail', json=body | {'limit': 100})
        assert listed.status_code == 200, (kind, listed.text)
        found |= {f'{kind}:{key}' for key in _sensitive_json(listed.json(), kind in VALUED)}
        found |= await _sensitive_files(http, kind, {'detail': body})
    pair = (await http.post(f'{BASE}/detail', json={'kind': 'stock', **MAY})).json()['items'][0]
    kardex = {'product': pair['product'], 'warehouse': pair['warehouse'], **MAY}
    shown = await http.get(f'{BASE}/kardex', params=kardex)
    assert shown.status_code == 200, shown.text
    assert shown.json()['rows'], 'the sweep must see a kardex row'
    found |= {f'kardex:{key}' for key in _sensitive_json(shown.json(), valued=True)}
    found |= await _sensitive_files(http, 'kardex', {'kardex': kardex})
    customer = await http.get(f'{BASE}/customers/1', params=MAY)
    assert customer.status_code == 200, customer.text
    found |= _sensitive_json(customer.json())
    found |= await _sensitive_files(http, 'customer', {'customer': {'customer': 1, **MAY}})
    view = await http.post(
        f'{BASE}/views',
        json={
            'name': 'Inventario',
            'kind': 'query',
            'definition': {'measures': ['on_hand', 'receivable', 'invoiced']},
            'period': {'key': 'fixed', **MAY},
        },
    )
    assert view.status_code == 201, view.text
    run = await http.post(f'{BASE}/views/{view.json()["analytics_view_id"]}/run')
    assert run.status_code == 200, run.text
    found |= _sensitive_json(run.json())

    assert found == set()


# ── Spec 038, T068: the family sweep over the dashboard ───────────────────────

#: The families of each alert: what it counts, and cost for the cost-derived ones.
ALERT_FAMILIES = {
    'overdue_credit_orders': {Family.SALES},
    'lines_below_cost': {Family.SALES, Family.COST},
    'lines_without_cost': {Family.SALES, Family.COST},
    'refund_rate': {Family.SALES},
    'stock_outs': {Family.INVENTORY},
    'below_reorder': {Family.INVENTORY},
    'dead_stock': {Family.INVENTORY, Family.COST},
    'uncosted_stock': {Family.INVENTORY},
    'payables_overdue': {Family.PAYABLES},
}


def _families_of(measures: list[str]) -> set[Family]:
    found = {MEASURES[MeasureKey(m)].family for m in measures}
    if any(MEASURES[MeasureKey(m)].sensitive for m in measures):
        found.add(Family.COST)
    return found


def _dashboard_families(body: dict) -> dict[str, set[Family]]:
    """Each tile, series and alert with the families it shows."""
    found = {f'kpi:{k["key"]}': _families_of(k['drill']['measures']) for k in body['kpis']}
    found |= {
        f'series:{s["key"]}': _families_of(s['query']['definition']['measures'])
        for s in body['series']
    }
    found |= {f'alert:{a["key"]}': ALERT_FAMILIES[a['key']] for a in body['alerts']}
    return found


async def _every_family(db: AsyncSession) -> None:  # noqa: F811
    """With `stock`: a tile, series or alert of every family that has one on the dashboard."""
    await credit_order(db, confirmed=datetime(2026, 3, 2), due=datetime(2026, 4, 2), price='300')
    vendor = await inventory_seed.supplier(db)
    item = await product(db, code='AP1')
    order, _ = await inventory_seed.purchase_order(
        db, lines=[(item, '1', 1)], supplier=vendor, price='100'
    )
    received = datetime(2026, 10, 2, 9)
    db.add(
        InventoryReceipt(
            facility=1, warehouse=1, purchase_order=order, creator=1, updater=1,
            creation_time=received, modification_time=received, completed=True,
            cancelled=False, serial=12,
        )  # fmt: skip
    )
    db.add(SupplierBalanceCutoff(supplier_balance_cutoff_id=1, cutoff=inventory_seed.WHEN))
    await db.commit()


async def test_without_a_family_the_dashboard_shows_nothing_of_it(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
    stock: Inventory,
) -> None:
    """SC-006: for each family, a caller holding every other one sees no tile, series or alert of
    it. Commissions and purchases have no dashboard tiles."""
    await _every_family(db)

    async def shown(*families: Family) -> dict[str, set[Family]]:
        await db.execute(delete(AccessPrivilege).where(AccessPrivilege.user_id == 'tester'))
        await db.commit()
        await grant(db, *(o for f in families for o in FAMILY_PRIVILEGES[f]))
        cache.responses.clear()
        return _dashboard_families(await _dashboard(http))

    every = await shown(*Family)
    assert set().union(*every.values()) == set(Family) - {
        Family.BULK, Family.COMMISSIONS, Family.PURCHASES,
    }  # fmt: skip
    for family in set(Family) - {Family.BULK}:
        others = [f for f in Family if f is not family]
        if not set(others) & set(MEASURE_FAMILIES):
            continue  # nothing opens the dashboard
        leaked = {name for name, of in (await shown(*others)).items() if family in of}
        assert leaked == set(), family


# ── The families filter: the UI loads tile groups in parallel (R18) ───────────

#: The families with a tile, series or alert on the dashboard.
TILED = (
    Family.SALES, Family.PAYMENTS, Family.INVENTORY, Family.RECEIVABLES, Family.PAYABLES,
    Family.FISCAL,
)  # fmt: skip


def _without_as_of(body: Any) -> Any:
    if isinstance(body, dict):
        return {key: _without_as_of(value) for key, value in body.items() if key != 'as_of'}
    if isinstance(body, list):
        return [_without_as_of(value) for value in body]
    return body


def _sections(body: dict) -> dict[str, list[str]]:
    """Each section's items, comparable whatever the order they come in."""
    return {
        section: sorted(json.dumps(_without_as_of(item), sort_keys=True) for item in body[section])
        for section in ('kpis', 'series', 'alerts')
    }


async def test_each_family_alone_gives_its_tiles_and_together_the_whole_dashboard(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
    stock: Inventory,
) -> None:
    await _every_family(db)
    await grant(db, *(o for f in Family for o in FAMILY_PRIVILEGES[f]))
    whole = await _dashboard(http)
    tiles = _dashboard_families(whole)

    union: dict[str, list] = {'kpis': [], 'series': [], 'alerts': []}
    for family in MEASURE_FAMILIES:
        body = await _dashboard(http, families=[family.value])
        assert body['definition']['families'] == [family.value]
        assert set(_dashboard_families(body)) == {n for n, of in tiles.items() if family in of}
        assert bool(body['kpis'] or body['series'] or body['alerts']) == (family in TILED), family
        for section in union:
            union[section] += body[section]

    assert _sections(union) == _sections(whole)


async def test_without_families_the_dashboard_is_every_family_and_cached_apart(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
    stock: Inventory,
) -> None:
    await grant(db, SALES, SystemObject.RECEIVED_PAYMENTS)
    whole = await _dashboard(http)
    listed = await _dashboard(http, families=[f.value for f in MEASURE_FAMILIES])
    payments = await http.get(f'{BASE}/dashboard', params=MAY | {'families': ['payments']})

    assert whole['definition']['families'] is None
    assert _sections(listed) == _sections(whole)
    assert len(cache.responses.entries) == 3
    assert payments.status_code == 200, payments.text
    kpis, series, alerts = _tiles(payments.json())
    assert kpis == {'collected', 'collected_today'} and series == {'payment_mix'} and not alerts
    assert 'net_sales' in {k['key'] for k in whole['kpis']}


async def test_a_family_the_caller_lacks_gives_no_tiles(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
    stock: Inventory,
) -> None:
    await grant(db, SALES)
    lacking = await _dashboard(http, families=['inventory'])
    mixed = await _dashboard(http, families=['inventory', 'sales'])
    unknown = await http.get(f'{BASE}/dashboard', params=MAY | {'families': ['weather']})

    assert (lacking['kpis'], lacking['series'], lacking['alerts']) == ([], [], [])
    assert _sections(mixed) == _sections(await _dashboard(http))
    assert unknown.status_code == 422, unknown.text


async def test_one_family_reads_only_its_own_facts(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
    stock: Inventory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A family's request reads no fact of another family, nor the overdue credit orders unless it
    is sales: each tile group costs only its own reads."""
    from app.services.analytics import dashboard
    from app.services.analytics import engine as analytics

    await _every_family(db)
    await grant(db, *(o for f in Family for o in FAMILY_PRIVILEGES[f]))
    read: set = set()
    jobs, overdue = analytics.fact_jobs, dashboard._overdue_job

    def spied_jobs(wanted):  # noqa: ANN001, ANN202
        read.update(fact for fact, _ in wanted)
        return jobs(wanted)

    async def spied_overdue(*args, **kw):  # noqa: ANN002, ANN003, ANN202
        read.add('overdue')
        return await overdue(*args, **kw)

    monkeypatch.setattr(analytics, 'fact_jobs', spied_jobs)
    monkeypatch.setattr(dashboard, '_overdue_job', spied_overdue)
    for family in TILED:
        read.clear()
        cache.responses.clear()
        await _dashboard(http, families=[family.value])
        own = {fact for m in MEASURES.values() if m.family is family for fact in m.facts}
        own |= {'overdue'} if family is Family.SALES else set()
        assert read and read <= own, (family, read - own)


async def test_a_dashboard_export_honours_its_families(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
    stock: Inventory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.analytics import dashboard

    await grant(db, SALES, SystemObject.RECEIVED_PAYMENTS)
    built: list = []
    build = dashboard.build

    async def spied(*args, **kw):  # noqa: ANN002, ANN003, ANN202
        built.append(await build(*args, **kw))
        return built[-1]

    monkeypatch.setattr(dashboard, 'build', spied)
    pdf = await export(http, {'format': 'pdf', 'dashboard': MAY | {'families': ['payments']}})

    assert pdf.status_code == 200, pdf.text
    assert {k.key for k in built[0].kpis} == {'collected', 'collected_today'}
    assert {s.key for s in built[0].series} == {'payment_mix'}
