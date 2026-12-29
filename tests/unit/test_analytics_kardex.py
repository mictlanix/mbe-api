"""Spec 038, T015: the analytics kardex, paged over any range with value (research R6).

Spec 030's kardex caps a range at 366 days; this one pages instead, so each page must start from
the balance its skipped entries left, exactly as one long read would.
"""

from datetime import date, datetime
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import CurrentUser
from app.core.error_codes import ErrorCode
from app.core.errors import DomainError
from app.models.inventory import InventoryIssue, InventoryTransfer
from app.schemas.analytics import AnalyticsKardexRequest
from app.services import kardex_service
from app.services.analytics import kardex
from tests.analytics_export import export
from tests.integration.conftest import (  # noqa: F401
    client,
    current_user,
    db,
    engine,
    seeded,
    sessions,
)
from tests.integration.inventory_seed import cost, product
from tests.integration.stock_seed import T, entry

pytestmark = pytest.mark.usefixtures('seeded')

ADMIN = CurrentUser(
    user_id='tester', session_version=1, administrator=True, facility_id=1, employee_id=1
)
W = 1
START, END = date(2025, 3, 1), date(2026, 9, 30)


@pytest.fixture
async def ledger(db: AsyncSession) -> int:  # noqa: F811
    """Seven entries over 18 months, one before the range."""
    p = await product(db, code='K')
    await cost(db, p, '4')
    for qty, at, source in (
        ('20', datetime(2025, 2, 20), T.INVENTORY_ADJUSTMENT),  # before the range
        ('10', datetime(2025, 3, 1, 9), T.INVENTORY_RECEIPT),
        ('-3', datetime(2025, 8, 1), T.SALES_ORDER),
        ('-2', datetime(2025, 12, 31, 23), T.SALES_ORDER),
        ('5', datetime(2026, 2, 1), T.INVENTORY_ADJUSTMENT),
        ('-4', datetime(2026, 7, 1), T.SALES_ORDER),
        ('-1', datetime(2026, 9, 30, 18), T.SALES_ORDER),
        ('9', datetime(2026, 10, 1), T.INVENTORY_ADJUSTMENT),  # after the range
    ):
        await entry(db, p, W, qty, at, source=source)
    return p


def _request(product_id: int, **kw: object) -> AnalyticsKardexRequest:
    return AnalyticsKardexRequest(
        **{'product': product_id, 'warehouse': W, 'start': START, 'end': END} | kw
    )


async def test_pages_continue_the_running_balance(db: AsyncSession, ledger: int) -> None:  # noqa: F811
    pages = [
        await kardex.read(db, _request(ledger, skip=skip, limit=2), cost=True) for skip in (0, 2, 4)
    ]

    assert [p.total for p in pages] == [6, 6, 6]
    rows = [row for page in pages for row in page.rows]
    assert [r.quantity for r in rows] == [10, -3, -2, 5, -4, -1]
    for before, page in zip(pages, pages[1:], strict=False):
        first = page.rows[0]
        assert first.balance - first.quantity == before.rows[-1].balance
    assert [r.balance for r in rows] == [30, 27, 25, 30, 26, 25]


async def test_the_balances_match_spec_030s_kardex(db: AsyncSession, ledger: int) -> None:  # noqa: F811
    """Spec 030's route covers at most 366 days, so it is read in two pieces."""
    found = await kardex.read(db, _request(ledger, limit=500), cost=True)
    first = await kardex_service.kardex(
        db, product=ledger, warehouse=W, from_=START, to=date(2025, 12, 31)
    )
    second = await kardex_service.kardex(
        db, product=ledger, warehouse=W, from_=date(2026, 1, 1), to=END
    )

    assert [r.balance for r in found.rows] == [r.balance for r in (*first.rows, *second.rows)]
    assert found.opening == first.opening and found.closing == second.closing


async def test_opening_and_closing_bound_the_range(db: AsyncSession, ledger: int) -> None:  # noqa: F811
    found = await kardex.read(db, _request(ledger, skip=2, limit=2), cost=True)

    assert found.opening == 20
    assert found.closing == 25
    assert (found.start, found.end, found.product, found.warehouse) == (START, END, ledger, W)


async def test_value_is_the_balance_at_the_current_cost(db: AsyncSession, ledger: int) -> None:  # noqa: F811
    found = await kardex.read(db, _request(ledger, limit=1), cost=True)
    hidden = await kardex.read(db, _request(ledger, limit=1), cost=False)

    assert found.unit_cost == Decimal('4')
    assert found.rows[0].value == Decimal('120.00')
    data = kardex.serialize(hidden, cost_visible=False)
    assert 'unit_cost' not in data
    assert all('value' not in row for row in data['rows'])
    assert 'unit_cost' in kardex.serialize(found, cost_visible=True)


async def test_a_start_before_the_history_is_refused(db: AsyncSession, ledger: int) -> None:  # noqa: F811
    with pytest.raises(DomainError) as refused:
        await kardex.check(db, _request(ledger, start=date(2025, 2, 6)), ADMIN)

    assert refused.value.code is ErrorCode.ANALYTICS_BEFORE_HISTORY
    assert refused.value.params['history'] == 'stock'


async def test_a_page_holds_at_most_500_entries(client: AsyncClient, ledger: int) -> None:  # noqa: F811
    params = {'product': ledger, 'warehouse': W, 'start': '2025-03-01', 'end': '2026-09-30'}
    too_many = await client.get('/api/v1/analytics/kardex', params={**params, 'limit': 501})
    allowed = await client.get('/api/v1/analytics/kardex', params={**params, 'limit': 500})

    assert too_many.status_code == 422
    assert allowed.status_code == 200, allowed.text
    assert [row['balance'] for row in allowed.json()['rows']][-1] == '25.0000'


async def test_the_kardex_exports_every_entry(client: AsyncClient, ledger: int) -> None:  # noqa: F811
    body = {
        'format': 'csv',
        'kardex': {
            'product': ledger, 'warehouse': W, 'start': '2025-03-01', 'end': '2026-09-30',
            'skip': 4, 'limit': 1,
        },
    }  # fmt: skip
    response = await export(client, body)

    assert response.status_code == 200, response.text
    lines = response.content.decode('utf-8-sig').splitlines()
    assert lines[0].split(',') == [
        'date', 'movement_type', 'source', 'reference', 'document_id', 'folio', 'quantity',
        'balance', 'value', 'movement_value',
    ]  # fmt: skip
    assert len(lines) == 1 + 6 + 1  # skip and limit are ignored; a TOTAL row closes it
    assert lines[-1].split(',')[-3] == '25.0000'


# ── Folios (#423) ─────────────────────────────────────────────────────────────


WHEN = datetime(2026, 1, 15)


async def _documents(db: AsyncSession, issues: int) -> int:  # noqa: F811
    """A product moved by `issues` numbered issues (folios 301…), a transfer never numbered and an
    entry with no document."""
    p = await product(db, code='F')
    stamp = {'facility': 1, 'creator': 1, 'updater': 1, 'creation_time': WHEN,
             'modification_time': WHEN, 'warehouse': W, 'completed': True,
             'cancelled': False}  # fmt: skip
    for n in range(issues):
        issue = InventoryIssue(serial=301 + n, **stamp)
        db.add(issue)
        await db.flush()
        await entry(
            db, p, W, '-1', datetime(2026, 3, 1 + n), source=T.INVENTORY_ISSUE,
            reference=issue.inventory_issue_id,
        )  # fmt: skip
    transfer = InventoryTransfer(serial=None, warehouse_to=2, **stamp)
    db.add(transfer)
    await db.flush()
    await entry(
        db, p, W, '-1', datetime(2026, 4, 1), source=T.INVENTORY_TRANSFER,
        reference=transfer.inventory_transfer_id,
    )  # fmt: skip
    await entry(db, p, W, '9', datetime(2026, 2, 1))
    return p


async def test_each_row_carries_its_documents_folio(client: AsyncClient, db: AsyncSession) -> None:  # noqa: F811
    """The number the document's screen shows, beside its id; null without one."""
    p = await _documents(db, issues=2)
    params = {'product': p, 'warehouse': W, 'start': '2026-01-01', 'end': '2026-06-30'}

    rows = (await client.get('/api/v1/analytics/kardex', params=params)).json()['rows']
    moved = await client.post(
        '/api/v1/analytics/detail',
        json={'kind': 'movements', 'start': '2026-01-01', 'end': '2026-06-30', 'sort': 'date',
              'filters': [{'dimension': 'product', 'values': [str(p)]}]},
    )  # fmt: skip
    exported = await export(client, {'format': 'csv', 'kardex': params})

    assert [(r['source'], r['folio']) for r in rows] == [
        ('inventory_adjustment', None),
        ('inventory_issue', '301'),
        ('inventory_issue', '302'),
        ('inventory_transfer', None),
    ]
    assert all(r['document_id'] is not None for r in rows[1:])
    items = moved.json()['items']
    assert [(i['document_id'], i['folio']) for i in items] == [
        (r['document_id'], r['folio']) for r in rows
    ]
    lines = exported.content.decode('utf-8-sig').splitlines()
    folio = lines[0].split(',').index('folio')
    assert [line.split(',')[folio] for line in lines[1:-1]] == ['', '301', '302', '']


DOCUMENT_TABLES = ('INVENTORY_ISSUE', 'INVENTORY_TRANSFER')


@pytest.mark.parametrize('issues', [1, 5])
async def test_folios_cost_one_query_per_document_type(db: AsyncSession, issues: int) -> None:  # noqa: F811
    p = await _documents(db, issues=issues)
    selects: list[str] = []

    def _record(_conn, _cursor, statement, _params, _context, _many) -> None:  # noqa: ANN001
        head = statement.lstrip().upper()
        if head.startswith('SELECT') and any(f'FROM {t}' in head for t in DOCUMENT_TABLES):
            selects.append(statement)

    bind = db.get_bind()
    event.listen(bind, 'before_cursor_execute', _record)
    try:
        found = await kardex.read(
            db, _request(p, start=date(2026, 1, 1), end=date(2026, 6, 30)), cost=False
        )
    finally:
        event.remove(bind, 'before_cursor_execute', _record)

    assert len(found.rows) == issues + 2
    assert len(selects) == 2, selects  # one for the issues, one for the transfer


def test_a_purchase_order_s_folio_is_its_id() -> None:
    """#423: a purchase order has no serial; its id is its folio, as in the purchases detail."""
    from app.schemas.inventory import KardexDocument
    from app.services import kardex_service

    order = KardexDocument(type=int(kardex_service.T.PURCHASE_ORDER), id=512, facility=1)
    issue = KardexDocument(type=int(kardex_service.T.INVENTORY_ISSUE), id=8674, serial=312)
    transfer = KardexDocument(type=int(kardex_service.T.INVENTORY_TRANSFER), id=18735)
    assert kardex_service.folio(order) == '512'
    assert kardex_service.folio(issue) == '312'
    assert kardex_service.folio(transfer) is None
    assert kardex_service.folio(None) is None
