"""Spec 037, T044: the export rules, without a database or a route."""

import io
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import openpyxl
import pytest

from app.schemas.analytics import (
    FLAG_KINDS,
    AnalyticsDetailRequest,
    AnalyticsFilter,
    DetailFlag,
    DetailKind,
    DimensionKey,
    ExportFormat,
)
from app.services.analytics import exports
from app.services.analytics.catalog import DIMENSIONS, MEASURES
from app.services.analytics.exports import Column, Table


@pytest.mark.parametrize(
    ('format_', 'rows', 'mode'),
    [
        (ExportFormat.XLSX, 10_000, 'inline'),
        (ExportFormat.XLSX, 10_001, 'background'),
        (ExportFormat.CSV, 10_000, 'inline'),
        (ExportFormat.CSV, 10_001, 'background'),
        (ExportFormat.PDF, 2_000, 'inline'),
        (ExportFormat.PDF, 2_001, 'refused'),
    ],
)
def test_export_mode(format_: ExportFormat, rows: int, mode: str) -> None:
    assert exports.export_mode(format_, rows) == mode


TABLE = Table(
    'Consulta',
    [
        Column('date', 'Fecha', 'date'),
        Column('product', 'Producto', 'text'),
        Column('net_sales', 'Ventas netas', 'money'),
        Column('units', 'Unidades', 'quantity'),
        Column('margin_pct', 'Margen %', 'ratio'),
    ],
    [
        [date(2026, 5, 4), 'P1 ' + 'x' * 80, Decimal('1234.50'), Decimal('3.5000'), None],
        [date(2026, 5, 5), 'P2', Decimal('-10.00'), Decimal('1.0000'), Decimal('0.2530')],
    ],
    ['TOTAL', None, Decimal('1224.50'), Decimal('4.5000'), Decimal('0.2400')],
    [('Periodo', '2026-05-01 a 2026-05-31')],
)


def test_column_widths_follow_the_longest_value_capped_at_sixty() -> None:
    widths = exports.column_widths(TABLE)

    assert widths[0] == len('2026-05-04') + 2
    assert widths[1] == 60
    assert widths[2] == len('Ventas netas') + 2


def test_csv_values() -> None:
    assert exports.formatted(date(2026, 5, 4), 'date') == '2026-05-04'
    assert exports.formatted(Decimal('1234.50'), 'money') == '1234.50'
    assert exports.formatted(Decimal('0.2530'), 'ratio') == '0.2530'
    assert exports.formatted(None, 'money') == ''
    assert exports.formatted(datetime(2026, 5, 4, 9, 5, 30), 'datetime') == '2026-05-04 09:05'


def test_the_csv_has_a_bom_keys_and_a_total_row() -> None:
    buffer = io.BytesIO()
    exports.write_csv(TABLE, buffer)
    text = buffer.getvalue()

    assert text.startswith('﻿'.encode())
    lines = text.decode('utf-8-sig').splitlines()
    assert lines[0] == 'date,product,net_sales,units,margin_pct'
    assert lines[2] == '2026-05-05,P2,-10.00,1.0000,0.2530'
    assert lines[-1] == 'TOTAL,,1224.50,4.5000,0.2400'


def test_the_xlsx_cells_are_typed_and_formatted() -> None:
    buffer = io.BytesIO()
    exports.write_xlsx(TABLE, buffer)
    book = openpyxl.load_workbook(io.BytesIO(buffer.getvalue()))

    assert book.sheetnames == ['Resumen', 'Datos']
    data = book['Datos']
    assert data.freeze_panes == 'A2'
    assert data.auto_filter.ref is not None
    assert isinstance(data['A2'].value, datetime) and data['A2'].number_format == 'yyyy-mm-dd'
    assert data['C2'].value == 1234.5 and data['C2'].number_format == '#,##0.00'
    assert data['E3'].number_format == '0.0%'
    assert data['A4'].value == 'TOTAL' and data['C4'].font.b
    assert book['Resumen']['A3'].value == 'Periodo'


def _detail(kind: DetailKind, **kw: object) -> AnalyticsDetailRequest:
    return AnalyticsDetailRequest(kind=kind, start=date(2026, 5, 1), end=date(2026, 5, 31), **kw)


def test_bulk_detail_is_lines_payments_or_purchases_over_days_without_filters() -> None:
    narrowed = [AnalyticsFilter(dimension=DimensionKey.CUSTOMER, values=['2'])]
    one_day = AnalyticsDetailRequest(
        kind=DetailKind.LINES, start=date(2026, 5, 4), end=date(2026, 5, 4)
    )

    assert exports.is_bulk_detail(_detail(DetailKind.LINES))
    assert exports.is_bulk_detail(_detail(DetailKind.PAYMENTS))
    # Spec 038, legacy row 38: the purchases CSV is under the same rule.
    assert exports.is_bulk_detail(_detail(DetailKind.PURCHASES))
    assert not exports.is_bulk_detail(_detail(DetailKind.PURCHASES, flag=DetailFlag.PRICE_CHANGE))
    assert not exports.is_bulk_detail(_detail(DetailKind.ORDERS))
    assert not exports.is_bulk_detail(_detail(DetailKind.LINES, filters=narrowed))
    assert not exports.is_bulk_detail(_detail(DetailKind.PAYMENTS, flag=DetailFlag.COLLECTED))
    assert not exports.is_bulk_detail(one_day)


def test_every_detail_kind_and_flag_has_a_spanish_title() -> None:
    for kind in DetailKind:
        assert exports.DETAIL_TITLES[(kind, None)]
    for flag, kinds in FLAG_KINDS.items():
        for kind in kinds:
            assert (kind, flag) in exports.DETAIL_TITLES, (kind, flag)


def test_only_overdue_receivables_and_stock_details_are_as_of_a_date() -> None:
    def request(kind: DetailKind, flag: DetailFlag | None = None) -> AnalyticsDetailRequest:
        may = {'start': date(2026, 5, 1), 'end': date(2026, 5, 31)}
        return AnalyticsDetailRequest(kind=kind, flag=flag, **may)

    assert exports.as_of(request(DetailKind.ORDERS, DetailFlag.OVERDUE)) is not None
    assert exports.as_of(request(DetailKind.RECEIVABLES)) == date(2026, 5, 31)
    assert exports.as_of(request(DetailKind.STOCK)) == date(2026, 5, 31)
    dated = {kind for kind in DetailKind if exports.as_of(request(kind)) is not None}
    assert dated == {DetailKind.RECEIVABLES, DetailKind.STOCK}


async def test_coded_filter_values_none_and_cash_sessions_are_written_in_spanish() -> None:
    """#403: no internal key reaches the cover; these dimensions need no lookup, so no database."""

    def filters(dimension: DimensionKey, *values: str) -> AnalyticsFilter:
        return AnalyticsFilter(dimension=dimension, values=list(values))

    request = AnalyticsDetailRequest(
        kind=DetailKind.MOVEMENTS, start=date(2026, 5, 1), end=date(2026, 5, 31),
        filters=[
            filters(DimensionKey.MOVEMENT_TYPE, '1', '5', '12'),
            filters(DimensionKey.CASH_SESSION, '42', ''),
            filters(DimensionKey.SALES_AGENT, ''),
            filters(DimensionKey.AGING_BUCKET, 'current', '31-60'),
            filters(DimensionKey.DUE_BUCKET, '31-60'),
        ],
    )  # fmt: skip

    written = await exports._filter_names(None, request)  # type: ignore[arg-type]

    assert written == (
        'Tipo de movimiento: Pedido, Traspaso, Conteo físico; '
        'Sesión de caja: Sesión 42, Sin valor; '
        'Agente de ventas: Sin agente; '
        'Rango de antigüedad: Al corriente, 31–60 días; '
        'Rango de vencimiento: Vence en 31–60 días'
    )


def test_every_measure_and_dimension_has_a_spanish_header() -> None:
    """#409: a query export names every catalog key as mbe-ui does, never by its English label."""
    assert set(exports.MEASURE_NAMES) == set(MEASURES)
    assert set(exports.DIMENSION_NAMES) == set(DIMENSIONS)
    named = [(exports.MEASURE_NAMES, MEASURES), (exports.DIMENSION_NAMES, DIMENSIONS)]
    for names, catalog in named:
        for key, name in names.items():
            assert name and name != catalog[key].label, key


def test_whole_quantities_show_without_a_dot_and_stay_numbers() -> None:
    """#424: `#,##0` for a whole quantity, `#,##0.####` otherwise, the TOTAL line alike."""
    values = ['12', '0', '-9', '0.47', '1260']
    table = Table(
        'Existencias',
        [
            Column('code', 'Código', 'text'),
            Column('a', 'A', 'quantity'),
            Column('b', 'B', 'quantity'),
        ],
        [[f'P{n}', Decimal(v), Decimal('1.0000')] for n, v in enumerate(values)],
        ['TOTAL', Decimal('1263.4700'), Decimal('5.0000')],
    )
    buffer = io.BytesIO()
    exports.write_xlsx(table, buffer)
    data = openpyxl.load_workbook(io.BytesIO(buffer.getvalue()))['Datos']

    cells = [data.cell(row, 2) for row in range(2, 7)]
    assert [c.value for c in cells] == [12, 0, -9, 0.47, 1260]
    assert all(c.data_type == 'n' for c in cells)
    assert [c.number_format for c in cells] == ['#,##0', '#,##0', '#,##0', '#,##0.####', '#,##0']
    assert data['B7'].number_format == '#,##0.####' and data['B7'].font.b
    assert data['C7'].value == 5 and data['C7'].number_format == '#,##0' and data['C7'].font.b


def test_coded_columns_are_named_in_xlsx_and_keyed_in_csv() -> None:
    """#425: XLSX (and the PDF, from the same `labelled` table) write each key's Spanish name,
    each of a list's keys too; the CSV keeps the keys."""
    flags = Column('flags', 'Alertas', 'text', exports.CODED_NAMES['flags'])
    source = Column('source', 'Movimiento', 'text', exports.CODED_NAMES['source'])
    table = Table(
        'Existencias',
        [Column('code', 'Código', 'text'), flags, source],
        [['P1', 'stock_out, below_reorder', 'inventory_transfer'], ['P2', None, 'unknown']],
        ['TOTAL', None, None],
    )

    assert exports.labelled(table).rows == [
        ['P1', 'Agotado, Por reabastecer', 'Traspaso'],
        ['P2', None, 'Movimiento'],
    ]
    buffer = io.BytesIO()
    exports.write_xlsx(table, buffer)
    data = openpyxl.load_workbook(io.BytesIO(buffer.getvalue()))['Datos']
    assert data['B2'].value == 'Agotado, Por reabastecer' and data['C2'].value == 'Traspaso'
    buffer = io.BytesIO()
    exports.write_csv(table, buffer)
    assert buffer.getvalue().decode('utf-8-sig').splitlines()[1] == (
        'P1,"stock_out, below_reorder",inventory_transfer'
    )


def test_every_coded_figure_has_a_spanish_name() -> None:
    """#425: each key the detail writes in a coded column is named: the movement types, the stock
    flags, the buckets, a fiscal document's type and status, a commission's status and movement."""
    names = exports.CODED_NAMES
    assert set(names['flags']) == {
        DetailFlag.STOCK_OUT, DetailFlag.BELOW_REORDER, DetailFlag.DEAD, DetailFlag.SLOW,
        DetailFlag.UNCOSTED,
    }  # fmt: skip
    assert names['flags']['slow'] == 'Lento'
    assert names['source']['sales_order'] == 'Pedido'
    assert names['source']['customer_refund'] == 'Devolución'
    assert names['source']['delivery_itinerary'] == 'Itinerario de reparto'
    assert set(names['bucket']) == {'current', '1-30', '31-60', '61-90', '90+'}
    assert set(names['due_bucket']) == {'overdue', '1-7', '8-30', '31-60', '60+'}
    assert set(names['status']) == {'stamped', 'cancelled', 'pending', 'provisional', 'closed'}
    assert set(names['movement']) == {'sale', 'refund'}
    coded = {c.key for columns in exports.FIGURE_COLUMNS.values() for c in columns}
    assert set(names) - {'source'} <= coded


@pytest.mark.parametrize(
    ('kind', 'flag', 'vat', 'included'),
    [
        (DetailKind.RECEIVABLES, None, 'excluded', True),
        (DetailKind.RECEIVABLES, DetailFlag.OVERDUE, 'excluded', True),
        (DetailKind.ORDERS, DetailFlag.OVERDUE, 'excluded', True),
        (DetailKind.PAYMENTS, None, 'excluded', True),
        (DetailKind.COMMISSION_LINES, None, 'excluded', True),
        (DetailKind.ORDERS, None, 'excluded', False),
        (DetailKind.LINES, None, 'excluded', False),
        (DetailKind.LINES, None, 'included', True),
        (DetailKind.INVOICES, None, 'included', True),
        (DetailKind.PAYMENTS, None, 'included', True),
        (DetailKind.PURCHASES, None, 'included', False),
        (DetailKind.STOCK, None, 'included', False),
        (DetailKind.MOVEMENTS, None, 'included', False),
    ],
)
def test_the_lists_that_ignore_vat_say_what_their_amounts_hold(
    kind: DetailKind, flag: DetailFlag | None, vat: str, included: bool
) -> None:
    """#427: the lists whose amounts always include VAT never say "Sin IVA", and those that never
    do never say "Incluido"; every other list says what `vat` asks."""
    request = _detail(kind, flag=flag, vat=vat)

    assert exports._vat_included(request) is included


def test_columns_that_never_apply_are_left_out() -> None:
    """#425, #427: no document, customer, salesperson, amount, margin or payment method on a stock
    pair; no product, cost, margin or payment method on an open order's balance."""
    stock = [c.key for c in exports.detail_columns(True, DetailKind.STOCK)]
    receivable = [c.key for c in exports.detail_columns(True, DetailKind.RECEIVABLES)]

    assert stock == ['facility', 'product_code', 'product_name', 'quantity', 'cost']
    assert receivable == [
        'document_id', 'folio', 'date', 'facility', 'customer', 'customer_name', 'salesperson',
        'salesperson_name', 'amount',
    ]  # fmt: skip
    movements = [c.key for c in exports.detail_columns(True, DetailKind.MOVEMENTS)]
    assert movements == [
        'document_id', 'folio', 'date', 'facility', 'product_code', 'product_name', 'quantity',
    ]  # fmt: skip


def _section(**values: Decimal) -> SimpleNamespace:
    """A query answer as `customer_table` reads it: one row, a remainder and the totals."""
    key = SimpleNamespace(label='current')
    row = SimpleNamespace(keys=[key], values=values, comparison=None)
    return SimpleNamespace(rows=[row], others=row, totals=row)


@pytest.mark.parametrize(
    ('sales', 'receivable', 'vat'),
    [
        (True, True, 'Sin IVA en ventas; los saldos por cobrar incluyen IVA'),
        (False, True, 'Incluido'),
        (True, False, 'Sin IVA'),
    ],
)
def test_the_customer_export_is_in_spanish_and_says_what_its_amounts_hold(
    sales: bool, receivable: bool, vat: str
) -> None:
    """#433: sections, measures, aging buckets and "(otros)" in Spanish in XLSX and PDF, keys in
    the CSV; the IVA line says the receivable balances include VAT."""
    result = SimpleNamespace(
        customer=1, customer_name='C', last_purchase=None, orders_per_month=Decimal(1),
        days_between_orders=None, credit_limit=None, credit_utilization=None,
        owed_company=Decimal(5), top_products=None,
        sales=_section(net_sales=Decimal(1)) if sales else None,
        receivable=_section(receivable=Decimal(2)) if receivable else None,
    )  # fmt: skip

    table = exports.customer_table(result, [('IVA', 'Sin IVA')])

    assert dict(table.cover)['IVA'] == vat
    named = {tuple(row[:3]) for row in exports.labelled(table).rows}
    keyed = {tuple(row[:3]) for row in table.rows}
    if sales:
        assert ('Ventas', '(otros)', 'Ventas netas') in named
        assert ('sales', '(others)', 'net_sales') in keyed
        assert ('Cliente', '', 'Pedidos por mes') in named
    if receivable:
        assert ('Antigüedad del saldo', 'Al corriente', 'Por cobrar') in named
        assert ('receivable', 'current', 'receivable') in keyed
        assert ('Cliente', '', 'Saldo en toda la empresa') in named
