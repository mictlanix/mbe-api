"""The /analytics/exports routes (spec 037, T042 and T043): files that match the screen.

Like `test_analytics.py`, these run the real engine on the integration database, so the files are
compared with real JSON answers (SC-004).
"""

import csv
import dataclasses
import io
import json
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import openpyxl
import pypdf
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import local_now
from app.core.config import settings
from app.core.deps import CurrentUser, get_current_user
from app.db.session import get_db
from app.enums import AccessRight, EntityStatus, PaymentTerms, PaymentType, SystemObject
from app.main import app
from app.models.analytics import AnalyticsExport
from app.models.commission import CommissionParticipation
from app.models.core import Employee
from app.models.sales import CustomerPayment
from app.models.user import AccessPrivilege
from app.rendering import formatting
from app.schemas.analytics import AnalyticsDetailRequest, DetailKind
from app.services.analytics import cache, exports
from tests.analytics_export import export
from tests.integration.analytics_seed import (
    CREDIT_CUSTOMER,
    L,
    cash_session,
    credit_note,
    payment,
    refund,
    sale,
    seed_catalog,
)
from tests.integration.conftest import db, engine, seeded, sessions  # noqa: F401  (fixtures)
from tests.problem import assert_problem

BASE = '/api/v1/analytics'
MAY = {'start': '2026-05-01', 'end': '2026-05-31'}
ADMIN = CurrentUser(
    user_id='tester', session_version=1, administrator=True, facility_id=1, employee_id=1
)


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path) -> Iterator[None]:
    original = settings.exports_dir
    settings.exports_dir = str(tmp_path / 'exports')
    cache.responses.clear()
    app.dependency_overrides[get_current_user] = lambda: ADMIN
    yield
    settings.exports_dir = original
    cache.responses.clear()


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


@pytest.fixture
async def month(db: AsyncSession) -> None:  # noqa: F811
    await seed_catalog(db)
    first, lines = await sale(
        db, datetime(2026, 5, 4, 9, 15), [L('2', '116', cost='58'), L('1', '58', product=2)]
    )
    await sale(db, datetime(2026, 5, 11, 13, 0), [L('4', '116', product=3)], customer=2)
    await sale(db, datetime(2026, 5, 17, 18, 45), [L('1', '232', product=2, cost='250')])
    await sale(db, datetime(2026, 4, 9, 10, 0), [L('1', '348')])
    await refund(db, first, [(lines[0], '1', L('2', '116'))], datetime(2026, 5, 20, 12, 0))
    await credit_note(db, datetime(2026, 5, 21, 12, 0), [L('1', '11.60')], serial=7501)
    await payment(db, datetime(2026, 5, 4, 9, 20), '290')
    await payment(db, datetime(2026, 5, 20, 12, 5), '-116')
    await payment(db, datetime(2026, 5, 22, 9, 0), '40', kind=PaymentType.CREDIT_NOTE, method=0)


def q(*measures: str, **definition: Any) -> dict:
    return {'measures': list(measures), **MAY, **definition}


#: Twenty fixed definitions (SC-004): every visible measure, each dimension at least once, a
#: comparison, top N with others, a label grouping and both VAT treatments.
DEFINITIONS = [
    q('net_sales', 'gross_sales', 'refunds', 'credit_notes', dimensions=['date']),
    q('net_sales', dimensions=['date'], grain='week', vat='included'),
    q('units', 'units_sold', 'units_refunded', dimensions=['product']),
    q('net_sales', dimensions=['product'], top=1),
    q('orders', 'average_ticket', dimensions=['customer']),
    q('net_sales', 'discounts', dimensions=['customer_type'], vat='included'),
    q('gross_margin', 'margin_pct', 'cost_of_sales', dimensions=['product']),
    q('costed_net_sales', 'cost_coverage', dimensions=['salesperson']),
    q('net_sales', dimensions=['brand']),
    q('units', dimensions=['model']),
    q('units', dimensions=['label']),
    q('net_sales', dimensions=['facility'], comparison='previous_period'),
    q('net_sales', dimensions=['point_of_sale', 'payment_terms']),
    q('orders', dimensions=['weekday', 'hour']),
    q('collected', 'payments', dimensions=['payment_method']),
    q('refunds_paid_out', 'store_credit_issued', dimensions=['cash_session']),
    q('collected', dimensions=['date'], grain='month', comparison='same_period_last_year'),
    q('net_sales', 'orders', dimensions=['salesperson', 'product'], vat='included'),
    q('gross_sales', dimensions=['date'], grain='quarter'),
    q('net_sales', 'gross_margin', 'units'),
]


async def _export(http: AsyncClient, fmt: str, **source: Any) -> Any:
    return await export(http, {'format': fmt, **source})


def _measure_values(answer: dict) -> list[list[str | None]]:
    """The query's rows, others and totals as measure values, in file order."""
    measures = answer['definition']['measures']
    rows = [*answer['rows'], *([answer['others']] if answer['others'] else []), answer['totals']]
    return [[row['values'][m] for m in measures] for row in rows]


@pytest.mark.parametrize('definition', DEFINITIONS, ids=[str(i) for i in range(20)])
async def test_every_value_matches_the_json(
    http: AsyncClient, month: None, definition: dict
) -> None:
    answer = (await http.post(f'{BASE}/query', json=definition)).json()
    expected = _measure_values(answer)
    width = len(definition['measures'])

    xlsx = await _export(http, 'xlsx', query=definition)
    csv_file = await _export(http, 'csv', query=definition)
    pdf = await _export(http, 'pdf', query=definition)

    assert xlsx.status_code == csv_file.status_code == pdf.status_code == 200
    assert xlsx.headers['content-disposition'].startswith('attachment;')

    rows = list(csv.reader(io.StringIO(csv_file.content.decode('utf-8-sig'))))
    # A comparison follows each measure with its own columns (#409).
    at = [rows[0].index(m) for m in definition['measures']]

    book = openpyxl.load_workbook(io.BytesIO(xlsx.content))
    sheet = book['Datos']
    assert sheet.freeze_panes == 'A2' and sheet.auto_filter.ref
    cells = [[[c.value for c in row][i] for i in at] for row in sheet.iter_rows(min_row=2)]
    assert [
        [None if v is None else Decimal(str(v)).quantize(Decimal(e or '0')) for v, e in zip(r, x)]
        for r, x in zip(cells, expected, strict=True)
    ] == [[None if e is None else Decimal(e) for e in x] for x in expected]
    cover = {row[0].value: row[1].value for row in book['Resumen'].iter_rows(min_row=3)}
    assert {'Periodo', 'Comparación', 'Filtros', 'IVA', 'Generado', 'Generado por'} <= set(cover)

    assert csv_file.content.startswith('﻿'.encode())
    assert len(rows[0]) == len(set(rows[0])) >= width
    assert [[r[i] for i in at] for r in rows[1:]] == [[e or '' for e in x] for x in expected]
    assert rows[-1][0] == 'TOTAL'

    assert pdf.content.startswith(b'%PDF')
    text = ''.join(page.extract_text() for page in pypdf.PdfReader(io.BytesIO(pdf.content)).pages)
    for row in expected:
        for value, measure in zip(row, definition['measures'], strict=True):
            if value is not None and measure in ('net_sales', 'gross_sales', 'collected'):
                assert formatting.money(Decimal(value)) in text


async def test_an_empty_result_exports_its_cover_header_and_zero_totals(http: AsyncClient) -> None:
    response = await _export(http, 'csv', query=q('net_sales', dimensions=['product']))

    rows = list(csv.reader(io.StringIO(response.content.decode('utf-8-sig'))))
    assert rows == [['product', 'net_sales'], ['TOTAL', '0.00']]


async def test_without_the_cost_privilege_no_export_has_cost_or_margin(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
    month: None,
) -> None:
    clerk = CurrentUser(
        user_id='tester', session_version=1, administrator=False, facility_id=1, employee_id=1
    )
    app.dependency_overrides[get_current_user] = lambda: clerk
    for obj in (SystemObject.SALES_BY_CUSTOMER, SystemObject.SALES_ORDERS):
        db.add(
            AccessPrivilege(user_id='tester', system_object=int(obj), privileges=AccessRight.READ)
        )
    await db.commit()
    detail = {'kind': 'lines', 'start': '2026-05-04', 'end': '2026-05-04'}

    lines = await _export(http, 'csv', detail=detail)
    refused = await _export(http, 'xlsx', query=q('gross_margin'))

    header = lines.content.decode('utf-8-sig').splitlines()[0]
    assert lines.status_code == 200, lines.text
    assert 'cost' not in header and 'margin' not in header
    # #394's columns are not cost-derived, and their names do not reveal one.
    assert {'unit_price', 'discount', 'vat', 'salesperson_name'} <= set(header.split(','))
    assert_problem(refused, 403, 'auth.forbidden')


def _resumen(response: Any) -> tuple[str, dict[str, str]]:
    sheet = openpyxl.load_workbook(io.BytesIO(response.content))['Resumen']
    return sheet['A1'].value, {row[0].value: row[1].value for row in sheet.iter_rows(min_row=3)}


def _pdf_text(response: Any) -> str:
    pages = pypdf.PdfReader(io.BytesIO(response.content)).pages
    return ''.join(page.extract_text() for page in pages)


async def test_an_overdue_orders_export_is_named_and_dated_today(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
    month: None,
) -> None:
    """#403: the list's name, "Al <today>" for a list that ignores the period, and names only."""
    await sale(
        db, datetime(2026, 2, 6, 11, 0), [L('1', '1160')], customer=CREDIT_CUSTOMER,
        terms=PaymentTerms.NET_D,
    )  # fmt: skip
    await db.commit()
    detail = {
        'kind': 'orders', 'flag': 'overdue', **MAY, 'facility': 1,
        'filters': [{'dimension': 'customer', 'values': [str(CREDIT_CUSTOMER)]}],
    }  # fmt: skip
    today = f'Al {local_now().date().isoformat()}'

    xlsx = await _export(http, 'xlsx', detail=detail)
    pdf = await _export(http, 'pdf', detail=detail)

    assert xlsx.status_code == pdf.status_code == 200, xlsx.text
    title, cover = _resumen(xlsx)
    assert title == 'Pedidos a crédito vencidos'
    assert cover['Periodo'] == today
    assert cover['Sucursal'] == 'Matriz'
    assert cover['Comparación'] == 'Ninguna'
    assert cover['Filtros'] == 'Cliente: Constructora Dos'
    text = _pdf_text(pdf)
    for line in ('Pedidos a crédito vencidos', today, 'Matriz', 'Cliente: Constructora Dos'):
        assert line in text
    assert '2026-05-01' not in text


async def test_a_query_export_writes_its_comparison_and_filters_by_name(
    http: AsyncClient, month: None
) -> None:
    definition = q(
        'net_sales', dimensions=['product'], comparison='previous_period', facility=1,
        filters=[
            {'dimension': 'label', 'values': ['1']},
            {'dimension': 'customer_type', 'values': ['credit', 'cash']},
        ],
    )  # fmt: skip

    xlsx = await _export(http, 'xlsx', query=definition)
    pdf = await _export(http, 'pdf', query=definition)

    assert xlsx.status_code == pdf.status_code == 200, xlsx.text
    title, cover = _resumen(xlsx)
    assert title == 'Consulta'
    assert cover['Periodo'] == '2026-05-01 a 2026-05-31'
    assert cover['Sucursal'] == 'Matriz'
    assert cover['Comparación'] == 'Periodo anterior'
    assert cover['Filtros'] == 'Etiqueta: Cementos; Tipo de cliente: Crédito, Contado'
    text = _pdf_text(pdf)
    for line in ('Periodo anterior', 'Etiqueta: Cementos', 'Matriz'):
        assert line in text
    assert 'previous_period' not in text


@pytest.mark.parametrize('top', [10, 1])
async def test_a_query_export_is_in_spanish_with_its_comparison_and_top(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
    month: None,
    top: int,
) -> None:
    """#409's example: gross sales, refunds and net sales by salesperson against the previous
    period, top N. Spanish headers, "(otros)", each measure's comparison, change and change % for
    the rows, the remainder and TOTAL as the query answers them, and the sort and top in the
    cover. Top 1 of the two salespeople leaves a remainder."""
    db.add(
        Employee(
            employee_id=2, first_name='Bea', last_name='Soto', nickname='bea', gender=2,
            birthday=datetime(1991, 1, 1).date(), sales_person=True, status=EntityStatus.ACTIVE,
            start_job_date=datetime(2021, 1, 1).date(),
        )
    )  # fmt: skip
    await db.commit()
    await sale(db, datetime(2026, 5, 6, 10, 0), [L('1', '580')], salesperson=2)
    await sale(db, datetime(2026, 4, 7, 10, 0), [L('1', '290')], salesperson=2)
    await db.commit()
    measures = ['gross_sales', 'refunds', 'net_sales']
    definition = q(
        *measures, dimensions=['salesperson'], comparison='previous_period', sort='-net_sales',
        top=top,
    )  # fmt: skip
    answer = (await http.post(f'{BASE}/query', json=definition)).json()
    lines = [*answer['rows'], *([answer['others']] if answer['others'] else []), answer['totals']]
    assert (answer['others'] is not None) is (top == 1)
    parts = ('values', 'comparison', 'change', 'change_pct')
    expected = [[(row[p] or {}).get(m) for m in measures for p in parts] for row in lines]
    labels = [
        *(
            row['keys'][0]['label'] if row['keys'][0]['value'] else 'Sin agente'
            for row in answer['rows']
        ),
        *(['(otros)'] if answer['others'] else []),
        'TOTAL',
    ]
    names = ['Ventas brutas', 'Devoluciones', 'Ventas netas']

    xlsx = await _export(http, 'xlsx', query=definition)
    csv_file = await _export(http, 'csv', query=definition)
    pdf = await _export(http, 'pdf', query=definition)

    assert xlsx.status_code == csv_file.status_code == pdf.status_code == 200, xlsx.text
    headers = ['Vendedor'] + [
        f'{name}{part}'
        for name in names
        for part in ('', ' · comparación', ' · cambio', ' · cambio %')
    ]
    book = openpyxl.load_workbook(io.BytesIO(xlsx.content))
    data = [[c.value for c in row] for row in book['Datos'].iter_rows()]
    assert data[0] == headers
    assert [row[0] for row in data[1:]] == labels
    assert [
        [None if v is None else Decimal(str(v)).quantize(Decimal(e)) for v, e in zip(r[1:], x)]
        for r, x in zip(data[1:], expected, strict=True)
    ] == [[None if e is None else Decimal(e) for e in x] for x in expected]
    _, cover = _resumen(xlsx)
    assert cover['Comparación'] == 'Periodo anterior'
    assert cover['Ordenar por'] == 'Ventas netas (descendente)'
    assert cover['Primeros'] == str(top)

    rows = list(csv.reader(io.StringIO(csv_file.content.decode('utf-8-sig'))))
    assert rows[0] == ['salesperson'] + [
        f'{m}{suffix}' for m in measures for suffix in ('', '_comparison', '_change', '_change_pct')
    ]
    assert [r[0] for r in rows[1:]] == labels
    assert [r[1:] for r in rows[1:]] == [[e or '' for e in x] for x in expected]

    text = ' '.join(_pdf_text(pdf).split())
    # The PDF's cover writes its names, then its values.
    for line in [*headers, 'TOTAL', 'Ordenar por', 'Ventas netas (descendente)', 'Primeros']:
        assert line in text
    assert ('(otros)' in text) is (top == 1)
    totals = answer['totals']
    for part in ('values', 'comparison', 'change'):
        assert formatting.money(Decimal(totals[part]['net_sales'])) in text
    for english in ('Gross sales', 'Refunds', 'Net sales', 'Salesperson', '(others)'):
        assert english not in text
        assert english not in str(data)
        assert english not in csv_file.content.decode('utf-8-sig')


async def test_a_commission_participation_filter_is_written_by_name(
    db: AsyncSession,  # noqa: F811
) -> None:
    db.add(CommissionParticipation(commission_participation_id=3, name='Vendedor del pedido'))
    await db.flush()
    request = AnalyticsDetailRequest(
        kind=DetailKind.COMMISSION_LINES, **MAY,
        filters=[{'dimension': 'commission_participation', 'values': ['3']}],
    )  # fmt: skip

    written = await exports._filter_names(db, request)

    assert written == 'Participación en comisión: Vendedor del pedido'


# ── T043: refusals and background jobs ────────────────────────────────────────


@pytest.mark.parametrize(
    ('fmt', 'source'),
    [
        ('csv', {}),
        ('csv', {'query': q('net_sales'), 'detail': {'kind': 'lines', **MAY}}),
        ('xlsx', {'dashboard': MAY}),
    ],
)
async def test_one_source_and_a_dashboard_only_as_pdf(
    http: AsyncClient, fmt: str, source: dict
) -> None:
    assert_problem(await _export(http, fmt, **source), 422, 'analytics.export_source_invalid')


async def test_a_dashboard_exports_to_pdf(http: AsyncClient, month: None) -> None:
    response = await _export(http, 'pdf', dashboard=MAY)

    assert response.status_code == 200, response.text
    assert response.content.startswith(b'%PDF')


async def test_a_pdf_over_the_cap_is_refused(
    http: AsyncClient, month: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(exports, 'PDF_ROWS', 1)

    response = await _export(http, 'pdf', query=q('net_sales', dimensions=['product']))

    problem = assert_problem(response, 422, 'analytics.pdf_too_large')
    assert problem['params'] == {'rows': 4, 'max_rows': 1}  # products 1–3 and the credit note


async def test_a_large_export_runs_in_the_background(
    http: AsyncClient, month: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(exports, 'INLINE_ROWS', 1)

    started = await _export(http, 'csv', detail={'kind': 'lines', **MAY})
    await exports.drain()
    job = started.json()
    status = await http.get(f'{BASE}/exports/{job["analytics_export_id"]}')
    downloaded = await http.get(f'{BASE}/exports/{job["analytics_export_id"]}/file')

    assert started.status_code == 202, started.text
    assert job['status'] == 'pending' and job['download_url'] is None
    assert status.json()['status'] == 'ready'
    assert status.json()['row_count'] == 4
    assert status.json()['download_url'].endswith(f'/{job["analytics_export_id"]}/file')
    assert downloaded.status_code == 200
    assert downloaded.content.startswith('﻿'.encode())
    assert len(downloaded.content.decode('utf-8-sig').splitlines()) == 6  # header, 4, total


async def test_a_small_export_is_stored_and_ready_at_once(
    http: AsyncClient,
    month: None,
) -> None:
    """#364: always 202. A small export (a PDF here) is written within the request and stored as a
    background one is, ready at once, for its owner only, for 24 hours."""
    query = q('net_sales', dimensions=['product'])
    started = await http.post(f'{BASE}/exports', json={'format': 'pdf', 'query': query})
    job = started.json()
    path = f'{BASE}/exports/{job["analytics_export_id"]}/file'
    downloaded = await http.get(path)
    app.dependency_overrides[get_current_user] = lambda: dataclasses.replace(ADMIN, user_id='other')
    other = await http.get(path)

    assert started.status_code == 202, started.text
    assert (job['format'], job['status'], job['row_count']) == ('pdf', 'ready', 4)
    assert job['download_url'].endswith(f'/{job["analytics_export_id"]}/file')
    expiry = datetime.fromisoformat(job['expiry_time'])
    assert expiry - datetime.fromisoformat(job['completion_time']) == exports.EXPIRY
    assert (Path(settings.exports_dir) / f'{job["analytics_export_id"]}.pdf').exists()
    assert downloaded.status_code == 200
    assert downloaded.headers['content-type'] == 'application/pdf'
    # Named for what it holds and its period (#394); stored under its id.
    assert downloaded.headers['content-disposition'] == (
        'attachment; filename="consulta_2026-05-01_2026-05-31.pdf"'
    )
    assert downloaded.content.startswith(b'%PDF')
    assert_problem(other, 404, 'resource.not_found')


def test_creating_an_export_declares_only_the_202() -> None:
    """#364: one success body, so a generated client gets one return type."""
    responses = app.openapi()['paths'][f'{BASE}/exports']['post']['responses']

    assert [code for code in responses if code.startswith('2')] == ['202']
    assert list(responses['202']['content']) == ['application/json']
    assert responses['202']['content']['application/json']['schema'] == {
        '$ref': '#/components/schemas/AnalyticsExportResponse'
    }


async def _row(db: AsyncSession, **values: Any) -> int:  # noqa: F811
    now = local_now()
    row = AnalyticsExport(
        user='tester', source=2, format=2, definition='{}', creation_time=now, **values
    )
    db.add(row)
    await db.commit()
    return row.analytics_export_id


async def test_another_users_export_is_not_found(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
) -> None:
    mine = await _row(db, status=0)
    other = dataclasses.replace(ADMIN, user_id='other')
    app.dependency_overrides[get_current_user] = lambda: other

    for path in (f'{BASE}/exports/{mine}', f'{BASE}/exports/{mine}/file', f'{BASE}/exports/999'):
        problem = assert_problem(await http.get(path), 404, 'resource.not_found')
        assert problem['params']['resource'] == 'analytics_export'


async def test_a_running_export_is_not_ready(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
) -> None:
    running = await _row(db, status=1)

    problem = assert_problem(
        await http.get(f'{BASE}/exports/{running}/file'), 409, 'analytics.export_not_ready'
    )
    assert problem['params'] == {'status': 'running'}


async def test_after_expiry_the_export_is_gone(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
) -> None:
    gone = await _row(
        db, status=2, file_name='old.csv', completion_time=local_now() - timedelta(hours=25),
        expiry_time=local_now() - timedelta(hours=1),
    )  # fmt: skip
    path = Path(settings.exports_dir) / 'old.csv'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('x')

    response = await http.get(f'{BASE}/exports/{gone}/file')

    assert_problem(response, 410, 'analytics.export_expired')
    assert not path.exists()


async def test_a_running_export_older_than_ten_minutes_reads_as_failed(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
) -> None:
    stale = AnalyticsExport(
        user='tester', source=0, format=2, definition='{}', status=1,
        creation_time=local_now() - timedelta(minutes=11),
    )  # fmt: skip
    db.add(stale)
    await db.commit()

    body = (await http.get(f'{BASE}/exports/{stale.analytics_export_id}')).json()

    assert body['status'] == 'failed'


async def test_bulk_detail_exports_need_113(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
) -> None:
    clerk = CurrentUser(
        user_id='tester', session_version=1, administrator=False, facility_id=1, employee_id=1
    )
    app.dependency_overrides[get_current_user] = lambda: clerk
    for obj in (SystemObject.SALES_BY_CUSTOMER, SystemObject.SALES_ORDERS):
        db.add(
            AccessPrivilege(user_id='tester', system_object=int(obj), privileges=AccessRight.READ)
        )
    await db.commit()
    bulk = {'kind': 'lines', **MAY}
    one_day = {'kind': 'lines', 'start': '2026-05-04', 'end': '2026-05-04'}

    refused = await _export(http, 'csv', detail=bulk)
    narrow = await _export(http, 'csv', detail=one_day)
    db.add(AccessPrivilege(user_id='tester', system_object=113, privileges=AccessRight.READ))
    await db.commit()
    allowed = await _export(http, 'csv', detail=bulk)
    app.dependency_overrides[get_current_user] = lambda: ADMIN
    administrator = await _export(http, 'csv', detail=bulk)

    problem = assert_problem(refused, 403, 'auth.forbidden')
    assert problem['params']['required'] == [{'system_object': 113, 'right': int(AccessRight.READ)}]
    assert narrow.status_code == allowed.status_code == administrator.status_code == 200


async def test_a_bulk_purchases_export_needs_113(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
) -> None:
    """Spec 038, legacy row 38: the purchases CSV is under spec 037's bulk rule."""
    clerk = CurrentUser(
        user_id='tester', session_version=1, administrator=False, facility_id=1, employee_id=1
    )
    app.dependency_overrides[get_current_user] = lambda: clerk
    db.add(
        AccessPrivilege(
            user_id='tester', system_object=int(SystemObject.PURCHASES_ORDERS),
            privileges=AccessRight.READ,
        )
    )  # fmt: skip
    await db.commit()
    bulk = {'kind': 'purchases', **MAY}

    refused = await _export(http, 'csv', detail=bulk)
    db.add(AccessPrivilege(user_id='tester', system_object=113, privileges=AccessRight.READ))
    await db.commit()
    allowed = await _export(http, 'csv', detail=bulk)

    problem = assert_problem(refused, 403, 'auth.forbidden')
    assert problem['params']['required'] == [{'system_object': 113, 'right': int(AccessRight.READ)}]
    assert allowed.status_code == 200, allowed.text


def _csv(response: Any) -> list[dict[str, str]]:
    assert response.status_code == 200, response.text
    return list(csv.DictReader(io.StringIO(response.content.decode('utf-8-sig'))))


async def test_a_payments_export_has_its_own_columns_and_no_product(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
    month: None,
) -> None:
    """#394: reference, cash session, verified and currency; names beside the ids; no product."""
    session = await cash_session(db, datetime(2026, 5, 6, 8, 0))
    paid = await payment(db, datetime(2026, 5, 6, 9, 0), '50', method=3, session=session)
    row = await db.get(CustomerPayment, paid)
    row.reference, row.verifier = 'REF-77', 1
    await db.commit()
    detail = {'kind': 'payments', **MAY}

    shown = (await http.post(f'{BASE}/detail', json=detail)).json()
    exported = await _export(http, 'csv', detail=detail)
    lines = _csv(exported)

    item = next(i for i in shown['items'] if i['id'] == paid)
    assert item['salesperson_name'] == 'Ana Ruiz'  # the item's own, as #395's commission lines
    assert item['figures']['values'] == {
        'reference': 'REF-77', 'cash_session': str(session), 'verified': 'true',
        'currency': 'MXN',
    }  # fmt: skip
    header = list(lines[0])
    assert not {'product_code', 'product_name', 'quantity'} & set(header)
    for key in ('facility', 'salesperson', 'payment_method'):
        assert header[header.index(key) + 1] == f'{key}_name'
    line = next(x for x in lines if x['document_id'] == str(paid))
    assert {k: line[k] for k in ('reference', 'cash_session', 'verified', 'currency')} == {
        'reference': 'REF-77', 'cash_session': str(session), 'verified': 'true',
        'currency': 'MXN',
    }  # fmt: skip
    assert (line['facility_name'], line['salesperson_name']) == ('Matriz', 'Ana Ruiz')
    assert line['payment_method_name'] == 'Transferencia Electrónica'
    outside = next(x for x in lines if x['document_id'] not in (str(paid), 'TOTAL'))
    assert (outside['salesperson'], outside['salesperson_name']) == ('', '')
    assert (outside['cash_session'], outside['verified']) == ('', 'false')
    assert lines[-1]['document_id'] == 'TOTAL'
    assert lines[-1]['amount'] == shown['sums']['amount']
    assert exported.headers['content-disposition'] == (
        'attachment; filename="pagos_2026-05-01_2026-05-31.csv"'
    )


@pytest.mark.parametrize(
    ('vat', 'unit_price', 'discount', 'amount'),
    [('excluded', '100.0000', '20.00', '180.00'), ('included', '116.0000', '23.20', '208.80')],
)
async def test_a_lines_export_has_price_discount_vat_and_the_order_date(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
    vat: str,
    unit_price: str,
    discount: str,
    amount: str,
) -> None:
    """#394: a line's unit price (before discount) and discount follow the VAT treatment, as
    `amount` and `sums.discount` do; its VAT is the line's own. The XLSX names each id too."""
    await seed_catalog(db)
    order, (line_id,) = await sale(db, datetime(2026, 5, 2, 10, 0), [L('2', '116', discount='0.1')])
    detail = {'kind': 'lines', 'start': '2026-05-02', 'end': '2026-05-02', 'vat': vat}

    shown = (await http.post(f'{BASE}/detail', json=detail)).json()
    lines = _csv(await _export(http, 'csv', detail=detail))
    book = openpyxl.load_workbook(io.BytesIO((await _export(http, 'xlsx', detail=detail)).content))

    (item,) = shown['items']
    assert item['amount'] == amount
    assert item['figures']['values'] == {
        'unit_price': unit_price, 'discount': discount, 'vat': '28.80',
        'order_date': '2026-05-02T10:00:00',
    }  # fmt: skip
    assert shown['sums']['discount'] == discount
    line, total = lines
    assert (line['document_id'], line['unit_price'], line['discount']) == (
        str(order),
        unit_price,
        discount,
    )
    assert (line['vat'], line['order_date']) == ('28.80', '2026-05-02 10:00')
    assert (total['document_id'], total['discount']) == ('TOTAL', discount)
    labels = [c.value for c in next(book['Datos'].iter_rows(max_row=1))]
    assert labels[labels.index('Sucursal') + 1] == 'Nombre de la sucursal'
    assert labels[labels.index('Vendedor') + 1] == 'Nombre del vendedor'
    assert 'Precio unitario' in labels and 'Fecha del pedido' in labels
    names = [c.value for c in list(book['Datos'].iter_rows(min_row=2, max_row=2))[0]]
    assert names[labels.index('Nombre de la sucursal')] == 'Matriz'
    assert names[labels.index('Nombre del vendedor')] == 'Ana Ruiz'


@pytest.mark.parametrize(
    ('source', 'request_', 'fmt', 'name'),
    [
        (0, {'start': '2026-11-01', 'end': '2026-11-30'}, 0, 'consulta_2026-11-01_2026-11-30.xlsx'),
        (1, {'start': '2026-11-01', 'end': '2026-11-30'}, 1, 'tablero_2026-11-01_2026-11-30.pdf'),
        (2, {'kind': 'lines', 'start': '2026-11-01', 'end': '2026-11-02'}, 2,
         'partidas_2026-11-01_2026-11-02.csv'),
        (2, {'kind': 'orders', 'start': '2026-11-01', 'end': '2026-11-30'}, 2,
         'ventas_2026-11-01_2026-11-30.csv'),
        (2, {'kind': 'purchases', 'start': '2026-11-01', 'end': '2026-11-30'}, 0,
         'compras_2026-11-01_2026-11-30.xlsx'),
        (3, {'product': 1, 'warehouse': 1, 'start': '2026-01-01', 'end': '2026-11-30'}, 2,
         'kardex_2026-01-01_2026-11-30.csv'),
        (4, {'customer': 1, 'start': '2026-11-01', 'end': '2026-11-30'}, 1,
         'cliente_2026-11-01_2026-11-30.pdf'),
    ],
)  # fmt: skip
def test_a_download_is_named_for_what_it_holds(
    source: int, request_: dict, fmt: int, name: str
) -> None:
    """#394: the UI's Spanish word for the source or detail kind, then the period; ASCII only."""
    row = AnalyticsExport(
        source=source, format=fmt, definition=json.dumps({'request': request_}), file_name='9.x'
    )

    assert exports.download_name(row) == name
    assert name.isascii()


def test_every_detail_kind_has_an_ascii_file_name() -> None:
    assert set(exports.DETAIL_SLUGS) == set(DetailKind)
    assert all(slug.isascii() and slug.replace('_', '').isalpha() for slug in
               exports.DETAIL_SLUGS.values())  # fmt: skip


async def test_the_list_holds_only_the_callers_live_exports_newest_first(
    http: AsyncClient,
    db: AsyncSession,  # noqa: F811
    month: None,
) -> None:
    """#394: what `GET /exports/{id}` would answer, for every export of the caller's, so a
    background one survives a reload. Never another user's, though both are administrators."""
    now = local_now()
    stale = await _row(db, status=3)
    await db.execute(
        AnalyticsExport.__table__.update()
        .where(AnalyticsExport.analytics_export_id == stale)
        .values(creation_time=now - timedelta(hours=25))
    )
    await db.commit()
    await _row(
        db, status=2, file_name='old.csv', completion_time=now - timedelta(hours=25),
        expiry_time=now - timedelta(hours=1),
    )  # fmt: skip
    detail = {'kind': 'payments', **MAY}
    first = (await http.post(f'{BASE}/exports', json={'format': 'csv', 'detail': detail})).json()
    second = await http.post(f'{BASE}/exports', json={'format': 'xlsx', 'query': q('net_sales')})
    second = second.json()
    app.dependency_overrides[get_current_user] = lambda: dataclasses.replace(ADMIN, user_id='other')
    theirs = await http.get(f'{BASE}/exports')
    app.dependency_overrides[get_current_user] = lambda: ADMIN

    listed = await http.get(f'{BASE}/exports')
    paged = await http.get(f'{BASE}/exports', params={'skip': 1, 'limit': 1})

    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body['total'] == 2
    assert [e['analytics_export_id'] for e in body['items']] == [
        second['analytics_export_id'],
        first['analytics_export_id'],
    ]
    assert body['items'][0] == second
    assert (body['items'][1]['source'], body['items'][1]['detail_kind']) == ('detail', 'payments')
    assert (body['items'][1]['format'], body['items'][1]['status']) == ('csv', 'ready')
    assert body['items'][0]['detail_kind'] is None
    assert [e['analytics_export_id'] for e in paged.json()['items']] == [
        first['analytics_export_id']
    ]
    assert paged.json()['total'] == 2
    assert theirs.json() == {'items': [], 'total': 0}


@pytest.mark.parametrize(
    ('definition', 'labels'),
    [
        (q('net_sales', dimensions=['customer_type']), {'Crédito', 'Contado'}),
        (q('collected', dimensions=['payment_method']), {formatting.method_name(1)}),
        (q('units', dimensions=['warehouse']), {'Almacén'}),  # #422
    ],
)
async def test_a_query_export_names_coded_rows_in_spanish(
    http: AsyncClient, month: None, definition: dict, labels: set[str]
) -> None:
    """#409: a coded row reads as mbe-ui shows it, as a filter on it does (#403)."""
    response = await _export(http, 'csv', query=definition)

    rows = list(csv.reader(io.StringIO(response.content.decode('utf-8-sig'))))
    assert labels <= {row[0] for row in rows[1:-1]}
