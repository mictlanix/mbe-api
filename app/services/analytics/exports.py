"""Analytics exports (spec 037, FR-050–FR-055, research R12, contracts/api.md "Exports").

An export runs its source exactly as the screen does (the engine for a query, the dashboard, the
detail) and writes that answer, so every value matches the JSON for the same request. Every file
is stored in `settings.exports_dir` and downloaded by its owner for 24 hours (#364): up to 10,000
rows it is written within the request and ready at once; above, an XLSX or CSV is written by a
background task. A PDF is always written within the request and holds at most 2,000 table rows.

Writing a file is blocking work, so every writer and every file delete runs in a worker thread
(constitution VI).
"""

import asyncio
import csv
import io
import json
import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, NamedTuple

import anyio
import xlsxwriter
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import rendering
from app.core.clock import local_now
from app.core.config import settings
from app.core.deps import CurrentUser
from app.core.error_codes import ErrorCode
from app.core.errors import DomainError, not_found
from app.enums import TransactionType
from app.models.analytics import AnalyticsExport, AnalyticsView
from app.models.core import Employee, Facility, Warehouse
from app.models.product import Product
from app.rendering import formatting
from app.schemas import ListResponse
from app.schemas.analytics import (
    AnalyticsCustomerRequest,
    AnalyticsCustomerResponse,
    AnalyticsDashboardRequest,
    AnalyticsDashboardResponse,
    AnalyticsDetailRequest,
    AnalyticsDetailResponse,
    AnalyticsExportRequest,
    AnalyticsExportResponse,
    AnalyticsKardexRequest,
    AnalyticsKardexResponse,
    AnalyticsQueryRequest,
    AnalyticsQueryResponse,
    DetailFlag,
    DetailKind,
    DimensionKey,
    ExportFormat,
    ExportSource,
    ExportStatus,
    Grain,
    MeasureKey,
)
from app.services import fk_expansion, kardex_service, print_contexts
from app.services.analytics import customer, dashboard, detail, engine, kardex
from app.services.analytics.catalog import MEASURE_FAMILIES, MEASURES, Family

log = logging.getLogger(__name__)

INLINE_ROWS = 10_000
PDF_ROWS = 2_000
WIDEST = 60
LANDSCAPE_COLUMNS = 8
EXPIRY = timedelta(hours=24)
STALE = timedelta(minutes=10)

SOURCE_CODES = {
    ExportSource.QUERY: 0,
    ExportSource.DASHBOARD: 1,
    ExportSource.DETAIL: 2,
    ExportSource.KARDEX: 3,
    ExportSource.CUSTOMER: 4,
}
FORMAT_CODES = {ExportFormat.XLSX: 0, ExportFormat.PDF: 1, ExportFormat.CSV: 2}
STATUS_CODES = {
    ExportStatus.PENDING: 0,
    ExportStatus.RUNNING: 1,
    ExportStatus.READY: 2,
    ExportStatus.FAILED: 3,
}
MEDIA_TYPES = {
    ExportFormat.XLSX: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    ExportFormat.CSV: 'text/csv; charset=utf-8',
    ExportFormat.PDF: 'application/pdf',
}
#: Every file response is binary, as the PDF routes declare (`rendering.PDF_RESPONSE`).
FILE_SCHEMA = {'schema': {'type': 'string', 'format': 'binary'}}
#: XLSX number formats per unit (contracts/api.md "File layout").
CELL_FORMATS = {
    'money': '#,##0.00',
    'quantity': '#,##0.####',
    'count': '#,##0',
    'ratio': '0.0%',
    'date': 'yyyy-mm-dd',
    'datetime': 'yyyy-mm-dd hh:mm',
}


# ── The table every format writes ─────────────────────────────────────────────


@dataclass
class Column:
    key: str
    label: str
    unit: str  # text | int | date | datetime | money | quantity | count | ratio
    #: A coded text column's Spanish names by key, which XLSX and PDF write (#425); the CSV keeps
    #: the keys.
    names: dict[str, str] | None = None


class Figure(NamedTuple):
    """A number on the cover sheet, written as a typed cell in its unit's format (#425)."""

    value: Decimal
    unit: str


@dataclass
class Table:
    title: str
    columns: list[Column]
    rows: list[list[Any]]
    totals: list[Any] | None
    cover: list[tuple[str, str | Figure]] = field(default_factory=list)


def export_mode(format_: ExportFormat, rows: int) -> str:
    """`inline`, `background` or `refused` (FR-054): PDFs are always inline and capped."""
    if format_ is ExportFormat.PDF:
        return 'refused' if rows > PDF_ROWS else 'inline'
    return 'background' if rows > INLINE_ROWS else 'inline'


def is_bulk_detail(request: AnalyticsDetailRequest) -> bool:
    """A legacy-style bulk download (FR-055): lines, payments or (spec 038, legacy row 38) purchases
    over more than one day, with no other filter. It needs Download CSV files (113)."""
    return (
        request.kind in (DetailKind.LINES, DetailKind.PAYMENTS, DetailKind.PURCHASES)
        and request.end > request.start
        and not request.filters
        and request.flag is None
    )


def formatted(value: Any, unit: str) -> str:
    """A value as text: what sizes a column and what the CSV holds (ISO dates, dot decimals)."""
    if value is None:
        return ''
    if isinstance(value, datetime):
        return value.isoformat(sep=' ', timespec='minutes')
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, 'f')
    return str(value)


def column_widths(table: Table) -> list[int]:
    """The longest formatted value (or header) per column, capped at 60."""
    widths = [len(column.label) for column in table.columns]
    for row in [*table.rows, *([table.totals] if table.totals else [])]:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(formatted(value, table.columns[index].unit)))
    return [min(width + 2, WIDEST) for width in widths]


def write_csv(table: Table, path: Path | io.BytesIO) -> None:
    """UTF-8 with a BOM, comma separated, ISO dates, dot decimals, raw ratios, a TOTAL row."""
    text = io.StringIO()
    writer = csv.writer(text, lineterminator='\r\n')
    writer.writerow([column.key for column in table.columns])
    for row in table.rows:
        writer.writerow([formatted(v, c.unit) for v, c in zip(row, table.columns, strict=True)])
    if table.totals is not None:
        writer.writerow(
            [formatted(v, c.unit) for v, c in zip(table.totals, table.columns, strict=True)]
        )
    data = '﻿'.encode() + text.getvalue().encode('utf-8')
    if isinstance(path, io.BytesIO):
        path.write(data)
    else:
        path.write_bytes(data)


def labelled(table: Table) -> Table:
    """The table as XLSX and PDF write it: each coded value by its Spanish name, each key of a
    list joined by ", " (a stock pair's flags) by its own (#425). The CSV keeps the keys."""
    coded = [(index, c.names) for index, c in enumerate(table.columns) if c.names]
    if not coded:
        return table
    rows = [list(row) for row in table.rows]
    for row in rows:
        for index, names in coded:
            if isinstance(row[index], str):
                row[index] = ', '.join(names.get(key, key) for key in row[index].split(', '))
    return replace(table, rows=rows)


def _number_format(unit: str, number: float) -> str:
    """The format of a number cell: a whole quantity takes the count's, so 12 shows as `12`, not
    `12.` (#424)."""
    return 'count' if unit == 'quantity' and number.is_integer() else unit


def write_xlsx(table: Table, path: Path | io.BytesIO) -> None:
    """A "Resumen" cover sheet and a "Datos" sheet of typed cells, written as a stream."""
    table = labelled(table)
    workbook = xlsxwriter.Workbook(path, {'constant_memory': True, 'in_memory': False})
    bold = workbook.add_format({'bold': True})
    formats = {unit: workbook.add_format({'num_format': f}) for unit, f in CELL_FORMATS.items()}
    totals = {
        unit: workbook.add_format({'num_format': f, 'bold': True})
        for unit, f in CELL_FORMATS.items()
    }

    cover = workbook.add_worksheet('Resumen')
    cover.set_column(0, 0, 22)
    cover.set_column(1, 1, 60)
    cover.write(0, 0, table.title, bold)
    for index, (name, value) in enumerate(table.cover, start=2):
        cover.write_string(index, 0, name, bold)
        if isinstance(value, Figure):
            number = float(value.value)
            cover.write_number(index, 1, number, formats[_number_format(value.unit, number)])
        else:
            cover.write_string(index, 1, value)

    sheet = workbook.add_worksheet('Datos')
    for index, width in enumerate(column_widths(table)):
        sheet.set_column(index, index, width)
    for index, column in enumerate(table.columns):
        sheet.write_string(0, index, column.label, bold)
    sheet.freeze_panes(1, 0)
    last = len(table.rows) + (1 if table.totals is not None else 0)
    sheet.autofilter(0, 0, max(len(table.rows), 1), len(table.columns) - 1)
    for number, row in enumerate(table.rows, start=1):
        _write_row(sheet, number, row, table.columns, formats)
    if table.totals is not None:
        _write_row(sheet, last, table.totals, table.columns, totals, bold)
    workbook.close()


def _write_row(
    sheet: Any,
    number: int,
    row: Sequence[Any],
    columns: Sequence[Column],
    formats: dict[str, Any],
    text_format: Any = None,
) -> None:
    for index, (value, column) in enumerate(zip(row, columns, strict=True)):
        if value is None:
            sheet.write_blank(number, index, None, text_format)
        elif column.unit in ('money', 'quantity', 'count', 'ratio', 'int') and not isinstance(
            value, str
        ):
            figure = float(value)
            sheet.write_number(
                number, index, figure, formats.get(_number_format(column.unit, figure))
            )
        elif column.unit in ('date', 'datetime') and isinstance(value, (date, datetime)):
            moment = (
                value
                if isinstance(value, datetime)
                else datetime.combine(value, datetime.min.time())
            )
            sheet.write_datetime(number, index, moment, formats[column.unit])
        else:
            sheet.write_string(number, index, str(value), text_format)


# ── Tables from each source ───────────────────────────────────────────────────


def _unit(measure: str) -> str:
    return MEASURES[MeasureKey(measure)].unit


def query_table(result: AnalyticsQueryResponse, cover: list[tuple[str, str]]) -> Table:
    """The dimension columns then the measure columns, named in Spanish as mbe-ui names them
    (#409); with a comparison each measure is followed by its comparison, change and change %, as
    the engine gives them. "(otros)", then the totals, last."""
    definition = result.definition
    day_dates = definition.grain.value == 'day'
    columns = [
        Column(
            d.value, DIMENSION_NAMES[d], 'date' if d is DimensionKey.DATE and day_dates else 'text'
        )
        for d in definition.dimensions
    ] or [Column('total', '', 'text')]
    compared = definition.comparison is not None
    figures: list[tuple[str, str]] = []  # (row field, measure) per measure column
    for m in definition.measures:
        name, unit = MEASURE_NAMES[m], MEASURES[m].unit
        columns.append(Column(m.value, name, unit))
        figures.append(('values', m.value))
        if compared:
            columns += [
                Column(f'{m.value}_comparison', f'{name} · comparación', unit),
                Column(f'{m.value}_change', f'{name} · cambio', unit),
                Column(f'{m.value}_change_pct', f'{name} · cambio %', 'ratio'),
            ]
            figures += [(part, m.value) for part in ('comparison', 'change', 'change_pct')]
    blank = [None] * (max(len(definition.dimensions), 1) - 1)

    def keys_of(row: Any) -> list[Any]:
        return [
            date.fromisoformat(key.value)
            if column.unit == 'date' and key.value
            else value_name(
                key.dimension,
                None if key.value is None else engine.parse_value(key.dimension, key.value),
                key.label,
            )
            for key, column in zip(row.keys, columns, strict=False)
        ]

    def values_of(row: Any) -> list[Any]:
        return [(getattr(row, part) or {}).get(m) for part, m in figures]

    rows = [keys_of(row) + values_of(row) for row in result.rows]
    if result.others is not None:
        rows.append(['(otros)', *blank, *values_of(result.others)])
    totals = ['TOTAL', *blank, *values_of(result.totals)]
    return Table('Consulta', columns, rows, totals, cover)


def detail_columns(cost: bool, kind: DetailKind) -> list[Column]:
    """Spec 037's columns, less those that never apply to the kind (`LEFT_OUT`)."""
    columns = [
        Column('document_id', 'Documento', 'int'),
        Column('folio', 'Folio', 'text'),
        Column('date', 'Fecha', 'datetime'),
        Column('facility', 'Sucursal', 'int'),
        Column('customer', 'Cliente', 'int'),
        Column('customer_name', 'Nombre del cliente', 'text'),
        Column('salesperson', 'Vendedor', 'int'),
        Column('salesperson_name', 'Nombre del vendedor', 'text'),
        Column('product_code', 'Código', 'text'),
        Column('product_name', 'Producto', 'text'),
        Column('quantity', 'Cantidad', 'quantity'),
        Column('amount', 'Importe', 'money'),
    ]
    if cost:
        columns += [Column('cost', 'Costo', 'money'), Column('margin', 'Margen', 'money')]
    columns.append(Column('payment_method', 'Forma de pago', 'int'))
    return [c for c in columns if c.key not in LEFT_OUT.get(kind, set())]


#: The product columns, empty on a payment.
PRODUCT_KEYS = {'product_code', 'product_name', 'quantity'}
#: The spec 037 columns that never apply to a kind, left out of its export with their names: a
#: payment has no product (#394); a stock pair no document, date, customer, salesperson, amount,
#: margin or payment method (#425); an open order's balance no product, cost, margin or payment
#: method (#427); a ledger movement no customer, salesperson, amount, cost, margin or payment
#: method.
LEFT_OUT = {
    DetailKind.PAYMENTS: PRODUCT_KEYS,
    DetailKind.STOCK: {
        'document_id', 'folio', 'date', 'customer', 'customer_name', 'salesperson',
        'salesperson_name', 'amount', 'margin', 'payment_method',
    },
    DetailKind.RECEIVABLES: {*PRODUCT_KEYS, 'cost', 'margin', 'payment_method'},
    DetailKind.MOVEMENTS: {
        'customer', 'customer_name', 'salesperson', 'salesperson_name', 'amount', 'cost',
        'margin', 'payment_method',
    },
}  # fmt: skip
#: The name written beside each id column of a detail export (#394), keyed by the id column; the
#: salesperson's is the item's own `salesperson_name`.
NAME_COLUMNS = {
    'facility': Column('facility_name', 'Nombre de la sucursal', 'text'),
    'payment_method': Column('payment_method_name', 'Nombre de la forma de pago', 'text'),
    'warehouse': Column('warehouse_name', 'Nombre del almacén', 'text'),
}
NAMED = {column.key: key for key, column in NAME_COLUMNS.items()}


async def detail_names(db: AsyncSession, items: Sequence[Any]) -> dict[str, dict[Any, str | None]]:
    """The names of `NAME_COLUMNS`' ids among `items`: one query per catalog, none for an id
    column that is null throughout. A payment method reads as its ticket prints it
    (`formatting.method_name`)."""

    def ids(key: str) -> set[Any]:
        return {getattr(i, key) for i in items if getattr(i, key) is not None}

    named = fk_expansion.row_name
    sources = {
        'facility': (Facility, Facility.facility_id, named),
        'warehouse': (Warehouse, Warehouse.warehouse_id, named),
    }
    names: dict[str, dict[Any, str | None]] = {
        'payment_method': {m: formatting.method_name(m) for m in ids('payment_method')}
    }
    for key, (model, pk, name_of) in sources.items():
        rows = await fk_expansion.batch_fetch(db, model, pk, ids(key))
        names[key] = {k: name_of(row) for k, row in rows.items()}
    return names


#: The spec 038 kinds' own columns, `figures.values` in the contract's order (contracts/api.md
#: "Detail"), so a file holds what the screen shows. A figure named as an item field is left out.
FIGURE_COLUMNS = {
    DetailKind.STOCK: [
        Column('on_hand', 'Existencia', 'quantity'),
        Column('reserved', 'Reservado', 'quantity'),
        Column('available', 'Disponible', 'quantity'),
        Column('in_transit', 'En tránsito', 'quantity'),
        Column('velocity', 'Venta diaria', 'quantity'),
        Column('cover', 'Días de cobertura', 'quantity'),
        Column('reorder_point', 'Punto de reorden', 'quantity'),
        Column('suggested', 'Sugerido', 'quantity'),
        Column('last_movement', 'Último movimiento', 'datetime'),
        Column('value', 'Valor', 'money'),
        Column('flags', 'Alertas', 'text'),
    ],
    DetailKind.MOVEMENTS: [
        Column('movement_type', 'Tipo', 'int'),
        Column('source', 'Movimiento', 'text'),
        Column('reference', 'Referencia', 'int'),
    ],
    DetailKind.RECEIVABLES: [
        Column('balance', 'Saldo', 'money'),
        Column('exchange_rate', 'Tipo de cambio', 'quantity'),
        Column('due_date', 'Vencimiento', 'datetime'),
        Column('days_past_due', 'Días vencido', 'int'),
        Column('bucket', 'Antigüedad', 'text'),
        Column('due_bucket', 'Vence en', 'text'),
    ],
    DetailKind.INVOICES: [
        Column('type', 'Tipo', 'text'),
        Column('status', 'Estado', 'text'),
        Column('issuer', 'Emisor', 'text'),
        Column('uuid', 'UUID', 'text'),
        Column('issued', 'Emitido', 'datetime'),
        Column('stamped', 'Timbrado', 'datetime'),
        Column('cancelled', 'Cancelado', 'datetime'),
        Column('subtotal', 'Subtotal', 'money'),
        Column('vat', 'IVA', 'money'),
        Column('total', 'Total', 'money'),
    ],
    DetailKind.UNINVOICED_LINES: [
        Column('sold', 'Vendido', 'quantity'),
        Column('invoiced', 'Facturado', 'quantity'),
        Column('invoiced_amount', 'Importe facturado', 'money'),
        Column('first_invoiced', 'Primera factura', 'datetime'),
        Column('lag_days', 'Días a facturar', 'int'),
    ],
    DetailKind.PURCHASES: [
        Column('supplier', 'Proveedor', 'int'),
        Column('supplier_name', 'Nombre del proveedor', 'text'),
        Column('unit_price', 'Precio unitario', 'money'),
        Column('previous_price', 'Precio anterior', 'money'),
        Column('change', 'Cambio', 'money'),
        Column('change_pct', 'Cambio %', 'ratio'),
        Column('received', 'Recibido', 'quantity'),
    ],
    # #394: a payment's and a line's own columns.
    DetailKind.PAYMENTS: [
        Column('reference', 'Referencia', 'text'),
        Column('cash_session', 'Corte de caja', 'int'),
        Column('verified', 'Verificado', 'text'),
        Column('currency', 'Moneda', 'text'),
    ],
    DetailKind.LINES: [
        Column('unit_price', 'Precio unitario', 'money'),
        Column('discount', 'Descuento', 'money'),
        Column('vat', 'IVA', 'money'),
        Column('order_date', 'Fecha del pedido', 'datetime'),
    ],
    DetailKind.COMMISSION_LINES: [
        Column('month', 'Mes', 'datetime'),
        Column('status', 'Estado', 'text'),
        Column('movement', 'Movimiento', 'text'),
        Column('scheme', 'Esquema', 'int'),
        Column('sales_order', 'Pedido', 'int'),
        Column('sales_order_detail', 'Partida', 'int'),
        Column('customer_refund_detail', 'Partida de devolución', 'int'),
        Column('order_date', 'Fecha del pedido', 'datetime'),
        Column('paid_date', 'Fecha de pago', 'datetime'),
        Column('order_salesperson', 'Vendedor del pedido', 'int'),
        Column('order_salesperson_name', 'Nombre del vendedor del pedido', 'text'),
        Column('customer_salesperson', 'Vendedor del cliente', 'int'),
        Column('customer_salesperson_name', 'Nombre del vendedor del cliente', 'text'),
        Column('product', 'Producto (id)', 'int'),
        Column('label', 'Etiqueta', 'int'),
        Column('label_name', 'Nombre de la etiqueta', 'text'),
        Column('label_rate', 'Tasa de la etiqueta', 'quantity'),
        Column('participation', 'Participación', 'int'),
        Column('participation_name', 'Nombre de la participación', 'text'),
        Column('participation_rate', 'Parte del agente', 'quantity'),
        Column('rate', 'Tasa', 'quantity'),
        Column('price', 'Precio', 'money'),
        Column('base', 'Base', 'money'),
        Column('share', 'Parte pagada', 'quantity'),
        Column('full_commission', 'Comisión completa', 'money'),
    ],
}
#: The kinds whose items carry a warehouse.
WAREHOUSE_KINDS = {DetailKind.STOCK, DetailKind.MOVEMENTS, DetailKind.PURCHASES}
#: Spec 037's sums shown in its kinds' TOTAL line.
SUMMED = ('quantity', 'amount', 'cost', 'margin')


def _figure(value: str | None, unit: str) -> Any:
    """A figure's text as a typed cell: decimals, ints, and dates or datetimes by their shape."""
    if value is None or unit == 'text':
        return value
    if unit == 'int':
        return int(value)
    if unit == 'datetime':
        return datetime.fromisoformat(value) if 'T' in value else date.fromisoformat(value)
    return Decimal(value)


def detail_table(
    result: AnalyticsDetailResponse,
    cost: bool,
    cover: list[tuple[str, str]],
    kind: DetailKind,
    names: dict[str, dict[Any, str | None]],
    title: str = 'Detalle',
) -> Table:
    """Spec 037's columns, each id followed by its name (`detail_names`, #394); a spec 038 kind
    adds its warehouse and its figures (a stock pair's value with the cost privilege only), as
    payments and lines add theirs (#394), and totals every column its `sums` names."""
    columns = detail_columns(cost, kind)
    figures = [
        replace(c, names=CODED_NAMES.get(c.key))
        for c in FIGURE_COLUMNS.get(kind, [])
        if cost or c.key not in detail.SENSITIVE_VALUES
    ]
    if kind in WAREHOUSE_KINDS:
        columns.append(Column('warehouse', 'Almacén', 'int'))
    columns = [
        named
        for c in columns
        for named in ([c, NAME_COLUMNS[c.key]] if c.key in NAME_COLUMNS else [c])
    ]
    rows = []
    for item in result.items:
        values = item.figures.values if item.figures is not None else {}
        if item.figures is not None and item.figures.flags is not None:
            values = {**values, 'flags': ', '.join(item.figures.flags)}
        rows.append(
            [
                names[NAMED[c.key]].get(getattr(item, NAMED[c.key]))
                if c.key in NAMED
                else getattr(item, c.key)
                for c in columns
            ]
            + [_figure(values.get(c.key), c.unit) for c in figures]
        )
    columns += figures
    sums = result.sums
    summed = SUMMED if kind not in FIGURE_COLUMNS else [c.key for c in columns]
    totals = [
        'TOTAL' if index == 0 else sums.get(c.key) if c.key in summed else None
        for index, c in enumerate(columns)
    ]
    if columns[0].key == 'document_id':
        columns[0] = Column('document_id', 'Documento', 'text')
    return Table(title, columns, rows, totals, cover)


def kardex_table(
    result: AnalyticsKardexResponse, cost: bool, cover: list[tuple[str, str]], product: Product
) -> Table:
    """Every entry of the range with its running balance; the value column with cost only. The
    cover names the product and warehouse and writes its figures as numbers (#425)."""
    columns = [
        Column('date', 'Fecha', 'datetime'),
        Column('movement_type', 'Tipo', 'int'),
        Column('source', 'Movimiento', 'text', CODED_NAMES['source']),
        Column('reference', 'Referencia', 'int'),
        Column('document_id', 'Documento', 'int'),
        Column('folio', 'Folio', 'text'),
        Column('quantity', 'Cantidad', 'quantity'),
        Column('balance', 'Saldo', 'quantity'),
    ]
    if cost:
        columns += [
            Column('value', 'Valor', 'money'),
            Column('movement_value', 'Valor del movimiento', 'money'),
        ]
    rows = [[getattr(row, c.key) for c in columns] for row in result.rows]
    moved_value = (
        None
        if result.closing_value is None or result.opening_value is None
        else result.closing_value - result.opening_value
    )
    totals = [
        'TOTAL' if c.key == 'date' else
        result.closing - result.opening if c.key == 'quantity' else
        result.closing if c.key == 'balance' else
        result.closing_value if c.key == 'value' else
        moved_value if c.key == 'movement_value' else None
        for c in columns
    ]  # fmt: skip
    columns[0] = Column('date', 'Fecha', 'text')
    lines: list[tuple[str, str | Figure]] = [
        ('Producto', f'{product.code} {product.name}'),
        ('Almacén', result.warehouse_name or ''),
        ('Saldo inicial', Figure(result.opening, 'quantity')),
        ('Entradas', Figure(result.units_in, 'quantity')),
        ('Salidas', Figure(result.units_out, 'quantity')),
        *cover,
    ]
    if cost:
        for label, amount in (
            ('Costo unitario', result.unit_cost),
            ('Valor inicial', result.opening_value),
            ('Valor final', result.closing_value),
        ):
            lines.append((label, 'Sin costo' if amount is None else Figure(amount, 'money')))
    return Table('Kardex', columns, rows, totals, lines)


def customer_table(result: AnalyticsCustomerResponse, cover: list[tuple[str, str]]) -> Table:
    """One line per section row and measure, with its comparison, then the customer's figures. The
    row is the keys' labels, "(others)" or TOTAL; a section the caller lacks has no lines. XLSX and
    PDF name the sections, measures, aging buckets and "(others)" in Spanish (#433); the CSV keeps
    the keys."""
    columns = [
        Column('section', 'Sección', 'text', SECTION_NAMES),
        Column('row', 'Fila', 'text', {'(others)': '(otros)'} | CODED_NAMES['bucket']),
        Column('measure', 'Medida', 'text', CUSTOMER_MEASURE_NAMES),
        Column('value', 'Valor', 'quantity'),
        Column('comparison', 'Comparación', 'quantity'),
    ]
    rows: list[list[Any]] = []
    for name in ('sales', 'receivable', 'top_products'):
        section: AnalyticsQueryResponse | None = getattr(result, name)
        if section is None:
            continue
        labelled = [(' / '.join(k.label for k in row.keys), row) for row in section.rows]
        if section.others is not None:
            labelled.append(('(others)', section.others))
        labelled.append(('TOTAL', section.totals))
        for label, row in labelled:
            for measure, value in row.values.items():
                rows.append([name, label, measure, value, (row.comparison or {}).get(measure)])
    figures: list[tuple[str, Any]] = []
    if result.sales is not None:
        figures += [
            ('last_purchase', formatted(result.last_purchase, 'datetime') or None),
            ('orders_per_month', result.orders_per_month),
            ('days_between_orders', result.days_between_orders),
        ]
    if result.receivable is not None:
        figures += [
            ('credit_limit', result.credit_limit),
            ('credit_utilization', result.credit_utilization),
            ('owed_company', result.owed_company),
        ]
    rows += [['customer', '', key, value, None] for key, value in figures]
    lines = [('Cliente', f'{result.customer} {result.customer_name}'), *cover]
    if result.receivable is not None:
        # Sales are always without VAT here; receivable balances always include it (#433).
        vat = 'Incluido' if result.sales is None else CUSTOMER_VAT
        lines = [(n, vat if n == 'IVA' else v) for n, v in lines]
    return Table(f'Cliente {result.customer_name}', columns, rows, None, lines)


# ── Running an export ─────────────────────────────────────────────────────────


def source_of(request: AnalyticsExportRequest) -> ExportSource:
    given = [
        source
        for source, value in (
            (ExportSource.QUERY, request.query),
            (ExportSource.DASHBOARD, request.dashboard),
            (ExportSource.DETAIL, request.detail),
            (ExportSource.KARDEX, request.kardex),
            (ExportSource.CUSTOMER, request.customer),
        )
        if value is not None
    ]
    if len(given) != 1 or (
        given[0] is ExportSource.DASHBOARD and request.format is not ExportFormat.PDF
    ):
        raise DomainError(
            ErrorCode.ANALYTICS_EXPORT_SOURCE_INVALID,
            'Name exactly one source; a dashboard exports only to PDF',
        )
    return given[0]


@dataclass
class Checked:
    """An export request checked as its source's route checks it, ready to run anywhere."""

    source: ExportSource
    format: ExportFormat
    request: (
        AnalyticsQueryRequest
        | AnalyticsDashboardRequest
        | AnalyticsDetailRequest
        | AnalyticsKardexRequest
        | AnalyticsCustomerRequest
    )
    facility: int | None
    families: set[Family]
    user: str
    user_name: str
    #: A query's families scoped apart from `facility` (#395).
    scopes: dict[Family, int | None] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(
            {
                'request': json.loads(self.request.model_dump_json()),
                'facility': self.facility,
                'families': sorted(f.value for f in self.families),
                'user_name': self.user_name,
            }
        )


async def check(db: AsyncSession, request: AnalyticsExportRequest, current: CurrentUser) -> Checked:
    source = source_of(request)
    held = await engine.families(db, current)
    scopes: dict[Family, int | None] = {}
    match source:
        case ExportSource.QUERY:
            prepared = await engine.prepare(db, request.query, current)
            inner: Any = prepared.definition
            facility = prepared.facility
            scopes = prepared.scopes
        case ExportSource.DASHBOARD:
            if not held & set(MEASURE_FAMILIES):
                raise engine.family_forbidden(Family.SALES)
            engine.validate_period(request.dashboard.start, request.dashboard.end)
            facility = await engine.resolve_scope(db, current, request.dashboard.facility)
            inner = request.dashboard.model_copy(update={'facility': facility})
        case ExportSource.KARDEX:
            facility, _ = await kardex.check(db, request.kardex, current)
            inner = request.kardex
        case ExportSource.CUSTOMER:
            _, facility = await customer.check(db, request.customer, current, held)
            inner = request.customer.model_copy(update={'facility': facility})
        case _:
            if is_bulk_detail(request.detail) and Family.BULK not in held:
                raise engine.family_forbidden(Family.BULK)
            inner, facility, _ = await detail.check(db, request.detail, current)
    employee = await db.get(Employee, current.employee_id) if current.employee_id else None
    name = f'{employee.first_name} {employee.last_name}' if employee else current.user_id
    return Checked(source, request.format, inner, facility, held, current.user_id, name, scopes)


async def build_table(
    db: AsyncSession, checked: Checked, *, count_only: bool = False
) -> tuple[int, Any]:
    """`(rows, answer)`: the source run as its route runs it. `count_only` skips a detail's rows."""
    # A detail or kardex counted only builds no table, so it needs no cover.
    counted = count_only and checked.source in (ExportSource.DETAIL, ExportSource.KARDEX)
    cover = [] if counted else await _cover(db, checked)
    cost = Family.COST in checked.families
    match checked.source:
        case ExportSource.QUERY:
            definition = checked.request
            prepared = engine.Prepared(
                definition,
                engine.parse_filters(definition.filters),
                checked.facility,
                checked.families,
                scopes=checked.scopes,
            )
            result = await engine.execute(db, prepared)
            table = query_table(result, cover)
            return len(table.rows), table
        case ExportSource.DETAIL:
            result = await detail.execute(
                db, checked.request, checked.facility, everything=not count_only
            )
            if count_only:
                return result.total, None
            names = await detail_names(db, result.items)
            title = detail_title(checked.request)
            return result.total, detail_table(
                result, cost, cover, checked.request.kind, names, title
            )
        case ExportSource.KARDEX:
            found = await kardex.read(db, checked.request, cost=cost, everything=not count_only)
            if count_only:
                return found.total, None
            product = await db.get(Product, checked.request.product)
            return found.total, kardex_table(found, cost, cover, product)
        case ExportSource.CUSTOMER:
            answer = await customer.build(
                db, checked.request, _checked_user(checked), checked.families
            )
            table = customer_table(answer, cover)
            return len(table.rows), table
        case _:
            built = await dashboard.build(
                db, checked.request, _checked_user(checked), checked.families
            )
            return sum(len(s.query.rows) for s in built.series), built


def _checked_user(checked: Checked) -> CurrentUser:
    """The caller of a dashboard or customer 360 export, built with the families checked at the
    request so it shows what the caller saw. The facility was resolved then too, which is what
    makes the build's scope check a no-op."""
    return CurrentUser(
        user_id=checked.user, session_version=0, administrator=True,
        facility_id=checked.facility or 0, employee_id=0,
    )  # fmt: skip


#: A detail export's title (#403): the mbe-ui screen's name for its kind, or for its alert when
#: the flag is one (mbe-ui `analytics_detail_screen.dart` `_title`, `analytics_labels.dart`).
DETAIL_TITLES: dict[tuple[DetailKind, DetailFlag | None], str] = {
    (DetailKind.ORDERS, None): 'Pedidos',
    (DetailKind.ORDERS, DetailFlag.OVERDUE): 'Pedidos a crédito vencidos',
    (DetailKind.LINES, None): 'Partidas',
    (DetailKind.LINES, DetailFlag.BELOW_COST): 'Partidas bajo costo',
    (DetailKind.LINES, DetailFlag.WITHOUT_COST): 'Partidas sin costo',
    (DetailKind.REFUNDS, None): 'Devoluciones',
    (DetailKind.CREDIT_NOTES, None): 'Notas de crédito',
    (DetailKind.PAYMENTS, None): 'Pagos',
    (DetailKind.PAYMENTS, DetailFlag.COLLECTED): 'Pagos cobrados',
    (DetailKind.PAYMENTS, DetailFlag.PAID_OUT): 'Reembolsos pagados',
    (DetailKind.PAYMENTS, DetailFlag.STORE_CREDIT): 'Saldo a favor emitido',
    (DetailKind.STOCK, None): 'Existencias',
    (DetailKind.STOCK, DetailFlag.STOCK_OUT): 'Sin existencia',
    (DetailKind.STOCK, DetailFlag.BELOW_REORDER): 'Bajo punto de reorden',
    (DetailKind.STOCK, DetailFlag.DEAD): 'Inventario sin movimiento',
    (DetailKind.STOCK, DetailFlag.SLOW): 'Inventario de lento movimiento',
    (DetailKind.STOCK, DetailFlag.UNCOSTED): 'Inventario sin costo',
    (DetailKind.MOVEMENTS, None): 'Movimientos',
    (DetailKind.RECEIVABLES, None): 'Cartera abierta',
    (DetailKind.RECEIVABLES, DetailFlag.OVERDUE): 'Cartera vencida',
    (DetailKind.INVOICES, None): 'Documentos fiscales',
    (DetailKind.UNINVOICED_LINES, None): 'Ventas sin facturar',
    (DetailKind.PURCHASES, None): 'Partidas de compra',
    (DetailKind.PURCHASES, DetailFlag.PRICE_CHANGE): 'Partidas de compra con cambio de precio',
    (DetailKind.COMMISSION_LINES, None): 'Partidas de comisión',
}
#: The comparison as the mbe-ui selector names it.
COMPARISON_NAMES = {
    'previous_period': 'Periodo anterior',
    'same_period_last_year': 'Mismo periodo del año pasado',
}
#: Each dimension's name, as the mbe-ui `analyticsDimension*` strings and the detail columns name
#: it.
DIMENSION_NAMES = {
    DimensionKey.DATE: 'Fecha',
    DimensionKey.WEEKDAY: 'Día de la semana',
    DimensionKey.HOUR: 'Hora',
    DimensionKey.FACILITY: 'Sucursal',
    DimensionKey.POINT_OF_SALE: 'Punto de venta',
    DimensionKey.SALESPERSON: 'Vendedor',
    DimensionKey.CASH_SESSION: 'Sesión de caja',
    DimensionKey.CUSTOMER: 'Cliente',
    DimensionKey.CUSTOMER_TYPE: 'Tipo de cliente',
    DimensionKey.PRODUCT: 'Producto',
    DimensionKey.BRAND: 'Marca',
    DimensionKey.MODEL: 'Modelo',
    DimensionKey.LABEL: 'Etiqueta',
    DimensionKey.PAYMENT_TERMS: 'Condición de pago',
    DimensionKey.PAYMENT_METHOD: 'Forma de pago',
    DimensionKey.WAREHOUSE: 'Almacén',
    DimensionKey.MOVEMENT_TYPE: 'Tipo de movimiento',
    DimensionKey.SUPPLIER: 'Proveedor',
    DimensionKey.AGING_BUCKET: 'Rango de antigüedad',
    DimensionKey.DUE_BUCKET: 'Rango de vencimiento',
    DimensionKey.SALES_AGENT: 'Agente de ventas',
    DimensionKey.COMMISSION_PARTICIPATION: 'Participación en comisión',
    DimensionKey.COMMISSION_STATUS: 'Estado de la comisión',
    DimensionKey.ISSUER: 'Emisor',
    DimensionKey.DOCUMENT_STATUS: 'Estado del documento',
    DimensionKey.DOCUMENT_TYPE: 'Tipo de documento',
}
#: Each measure's name, as the mbe-ui `analyticsMeasure*` strings name it (#409).
MEASURE_NAMES = {
    MeasureKey.GROSS_SALES: 'Ventas brutas',
    MeasureKey.DISCOUNTS: 'Descuentos',
    MeasureKey.REFUNDS: 'Devoluciones',
    MeasureKey.CREDIT_NOTES: 'Notas de crédito',
    MeasureKey.NET_SALES: 'Ventas netas',
    MeasureKey.COSTED_NET_SALES: 'Ventas netas con costo',
    MeasureKey.COST_COVERAGE: 'Cobertura de costo',
    MeasureKey.COST_OF_SALES: 'Costo de ventas',
    MeasureKey.GROSS_MARGIN: 'Utilidad bruta',
    MeasureKey.MARGIN_PCT: 'Margen %',
    MeasureKey.UNITS_SOLD: 'Unidades vendidas',
    MeasureKey.UNITS_REFUNDED: 'Unidades devueltas',
    MeasureKey.UNITS: 'Unidades netas',
    MeasureKey.ORDERS: 'Pedidos',
    MeasureKey.AVERAGE_TICKET: 'Ticket promedio',
    MeasureKey.COLLECTED: 'Cobrado',
    MeasureKey.REFUNDS_PAID_OUT: 'Devoluciones pagadas',
    MeasureKey.STORE_CREDIT_ISSUED: 'Saldo a favor emitido',
    MeasureKey.PAYMENTS: 'Pagos',
    MeasureKey.ON_HAND: 'Existencia',
    MeasureKey.RESERVED: 'Reservado',
    MeasureKey.AVAILABLE: 'Disponible',
    MeasureKey.IN_TRANSIT: 'En tránsito',
    MeasureKey.STOCK_VALUE: 'Valor del inventario',
    MeasureKey.STOCK_COST_COVERAGE: 'Cobertura de costo del inventario',
    MeasureKey.UNCOSTED_QUANTITY: 'Cantidad sin costo',
    MeasureKey.UNITS_IN: 'Unidades que entran',
    MeasureKey.UNITS_OUT: 'Unidades que salen',
    MeasureKey.UNITS_IN_VALUE: 'Valor de las entradas',
    MeasureKey.UNITS_OUT_VALUE: 'Valor de las salidas',
    MeasureKey.MOVEMENT_DOCUMENTS: 'Documentos de movimiento',
    MeasureKey.SALES_VELOCITY: 'Velocidad de venta',
    MeasureKey.DAYS_OF_COVER: 'Días de cobertura',
    MeasureKey.STOCK_OUT_PAIRS: 'Productos sin existencia',
    MeasureKey.BELOW_REORDER_PAIRS: 'Productos bajo punto de reorden',
    MeasureKey.SUGGESTED_QUANTITY: 'Cantidad sugerida',
    MeasureKey.DEAD_STOCK_QUANTITY: 'Cantidad sin movimiento',
    MeasureKey.DEAD_STOCK_VALUE: 'Valor sin movimiento',
    MeasureKey.SLOW_STOCK_QUANTITY: 'Cantidad de lento movimiento',
    MeasureKey.SLOW_STOCK_VALUE: 'Valor de lento movimiento',
    MeasureKey.TURNOVER: 'Rotación',
    MeasureKey.DAYS_OF_INVENTORY: 'Días de inventario',
    MeasureKey.RECEIVABLE: 'Por cobrar',
    MeasureKey.RECEIVABLE_CURRENT: 'Por cobrar vigente',
    MeasureKey.RECEIVABLE_OVERDUE: 'Por cobrar vencido',
    MeasureKey.OPEN_ORDERS: 'Pedidos abiertos',
    MeasureKey.CREDIT_SALES: 'Ventas a crédito',
    MeasureKey.COLLECTED_ON_CREDIT: 'Cobrado de crédito',
    MeasureKey.DUE_IN_PERIOD: 'Vence en el periodo',
    MeasureKey.DUE_COLLECTED: 'Cobrado de lo vencido',
    MeasureKey.DSO: 'Días de cobro (DSO)',
    MeasureKey.CEI: 'Efectividad de cobranza (CEI)',
    MeasureKey.CREDIT_LIMIT: 'Límite de crédito',
    MeasureKey.CREDIT_UTILIZATION: 'Uso del crédito',
    MeasureKey.PAYABLE: 'Por pagar',
    MeasureKey.PAYABLE_CURRENT: 'Por pagar vigente',
    MeasureKey.PAYABLE_OVERDUE: 'Por pagar vencido',
    MeasureKey.OPEN_PURCHASE_ORDERS: 'Órdenes de compra abiertas',
    MeasureKey.COMMISSION: 'Comisión',
    MeasureKey.COMMISSION_BASE: 'Base de comisión',
    MeasureKey.COMMISSION_LINES: 'Partidas con comisión',
    MeasureKey.INVOICED: 'Facturado',
    MeasureKey.INVOICES: 'Facturas',
    MeasureKey.STANDALONE_INVOICED: 'Facturado sin pedido',
    MeasureKey.PAYMENT_RECEIPTS: 'Recibos de pago',
    MeasureKey.OUTPUT_VAT: 'IVA trasladado',
    MeasureKey.INVOICED_SALES: 'Ventas facturadas',
    MeasureKey.UNINVOICED_SALES: 'Ventas sin facturar',
    MeasureKey.INVOICE_COVERAGE: 'Cobertura de facturación',
    MeasureKey.INVOICING_LAG: 'Retraso de facturación',
    MeasureKey.FISCAL_DOCUMENTS: 'Documentos fiscales',
    MeasureKey.CREDITED: 'Acreditado',
    MeasureKey.PURCHASES: 'Compras',
    MeasureKey.PURCHASE_QUANTITY: 'Cantidad comprada',
    MeasureKey.RECEIVED_QUANTITY: 'Cantidad recibida',
    MeasureKey.PURCHASE_ORDERS: 'Órdenes de compra',
    MeasureKey.AVERAGE_PURCHASE_PRICE: 'Precio promedio de compra',
    MeasureKey.AVERAGE_SALE_PRICE: 'Precio promedio de venta',
    MeasureKey.PURCHASE_SALE_SPREAD: 'Diferencia compra-venta',
    MeasureKey.PURCHASE_SALE_SPREAD_PCT: 'Diferencia compra-venta %',
}
#: The coded filter values in Spanish, per dimension: the buckets and movement types as mbe-ui
#: names them (`agingBucketLabel`, `dueBucketLabel`, `kardexSourceLabel`); an issuer's RFC is
#: written as given.
VALUE_NAMES: dict[DimensionKey, dict[Any, str]] = {
    DimensionKey.CUSTOMER_TYPE: {'credit': 'Crédito', 'cash': 'Contado'},
    DimensionKey.PAYMENT_TERMS: {'immediate': 'Contado', 'credit': 'Crédito'},
    DimensionKey.AGING_BUCKET: {
        'current': 'Al corriente', '1-30': '1–30 días', '31-60': '31–60 días',
        '61-90': '61–90 días', '90+': 'Más de 90 días',
    },
    DimensionKey.DUE_BUCKET: {
        'overdue': 'Vencido', '1-7': 'Vence en 1–7 días', '8-30': 'Vence en 8–30 días',
        '31-60': 'Vence en 31–60 días', '60+': 'Vence en más de 60 días',
    },
    DimensionKey.COMMISSION_STATUS: {'provisional': 'Provisional', 'closed': 'Cerrada'},
    DimensionKey.DOCUMENT_STATUS: {
        'stamped': 'Timbrado', 'cancelled': 'Cancelado', 'pending': 'Pendiente',
    },
    DimensionKey.DOCUMENT_TYPE: {
        'invoice': 'Factura', 'credit_note': 'Nota de crédito',
        'payment_receipt': 'Recibo de pago',
    },
    DimensionKey.MOVEMENT_TYPE: {
        1: 'Pedido', 2: 'Devolución', 3: 'Salida de almacén', 4: 'Entrada de almacén',
        5: 'Traspaso', 6: 'Orden de compra', 7: 'Devolución a proveedor',
        8: 'Ajuste (sistema anterior)', 9: 'Conversión de producto',
        10: 'Itinerario de reparto', 12: 'Conteo físico', 13: 'Entrega en mostrador',
    },
}  # fmt: skip
#: The coded text columns of the detail and kardex exports in Spanish, by column key (#425): a
#: movement's source by its type as mbe-ui's `kardexSourceLabel` names it ("Movimiento" for one it
#: doesn't know), a stock pair's flags as Existencias' views name them, the buckets, a fiscal
#: document's type and status and a commission's status as `VALUE_NAMES` does, a commission line's
#: movement and a payment's verification.
CODED_NAMES: dict[str, dict[str, str]] = {
    'source': {
        kardex_service.source_name(type_): VALUE_NAMES[DimensionKey.MOVEMENT_TYPE].get(
            type_, 'Movimiento'
        )
        for type_ in TransactionType
    }
    | {'unknown': 'Movimiento'},
    'flags': {
        DetailFlag.STOCK_OUT: 'Agotado', DetailFlag.BELOW_REORDER: 'Por reabastecer',
        DetailFlag.DEAD: 'Sin movimiento', DetailFlag.SLOW: 'Lento',
        DetailFlag.UNCOSTED: 'Sin costo',
    },
    'bucket': VALUE_NAMES[DimensionKey.AGING_BUCKET],
    'due_bucket': VALUE_NAMES[DimensionKey.DUE_BUCKET],
    'type': VALUE_NAMES[DimensionKey.DOCUMENT_TYPE],
    'status': VALUE_NAMES[DimensionKey.DOCUMENT_STATUS]
    | VALUE_NAMES[DimensionKey.COMMISSION_STATUS],
    'movement': {'sale': 'Venta', 'refund': 'Devolución'},
    'verified': {'true': 'Sí', 'false': 'No'},
}  # fmt: skip
#: The customer 360 export's sections and its own figures as the Cliente 360 screen names them
#: (mbe-ui `customer360*`); its measures as `MEASURE_NAMES` does (#433).
SECTION_NAMES = {
    'sales': 'Ventas', 'receivable': 'Antigüedad del saldo',
    'top_products': 'Productos más comprados', 'customer': 'Cliente',
}  # fmt: skip
CUSTOMER_MEASURE_NAMES = {k.value: v for k, v in MEASURE_NAMES.items()} | {
    'last_purchase': 'Última compra', 'orders_per_month': 'Pedidos por mes',
    'days_between_orders': 'Días entre compras', 'credit_limit': 'Límite de crédito',
    'credit_utilization': 'Uso del crédito', 'owed_company': 'Saldo en toda la empresa',
}  # fmt: skip
#: The customer 360 export's IVA line when it holds sales and receivable balances (#433): its
#: sales never include VAT, the balances always do (spec 038 R9).
CUSTOMER_VAT = 'Sin IVA en ventas; los saldos por cobrar incluyen IVA'
#: The lists whose amounts ignore `vat`, and whether they include VAT (#427): open credit orders'
#: balances, payments as tendered and commission lines (whose base is the line with VAT) do;
#: purchase lines (before tax) and stock and movements (at cost) don't. Orders with flag
#: `overdue` are balances too.
VAT_FIXED = {
    DetailKind.RECEIVABLES: True, DetailKind.PAYMENTS: True, DetailKind.COMMISSION_LINES: True,
    DetailKind.PURCHASES: False, DetailKind.STOCK: False, DetailKind.MOVEMENTS: False,
}  # fmt: skip
#: The "none" value as mbe-ui shows it: "Sin agente" for an agent, else "Sin valor".
NO_AGENT = {DimensionKey.SALES_AGENT, DimensionKey.SALESPERSON}


def detail_title(request: AnalyticsDetailRequest) -> str:
    return DETAIL_TITLES.get((request.kind, request.flag), DETAIL_TITLES[(request.kind, None)])


def as_of(request: Any) -> date | None:
    """The day a detail that ignores the period lists (#403): overdue orders today, receivables
    and stock at the day `detail` reads them; None for every other list."""
    if not isinstance(request, AnalyticsDetailRequest):
        return None
    if request.kind is DetailKind.RECEIVABLES:
        return detail.receivable_day(request)
    if request.flag is DetailFlag.OVERDUE:
        return local_now().date()
    if request.kind is DetailKind.STOCK:
        return detail.stock_moment(request)
    return None


def value_name(dimension: DimensionKey, value: Any, label: str) -> str:
    """A dimension value in Spanish as mbe-ui shows it: "none", coded values, weekdays, payment
    methods and cash sessions; any other value by its `label`."""
    if value is None:
        return 'Sin agente' if dimension in NO_AGENT else 'Sin valor'
    if dimension in VALUE_NAMES:
        return VALUE_NAMES[dimension].get(value, label)
    if dimension is DimensionKey.WEEKDAY:
        return dict(WEEKDAYS).get(value, label)
    if dimension is DimensionKey.PAYMENT_METHOD:
        return formatting.method_name(value)
    if dimension is DimensionKey.CASH_SESSION:
        return f'Sesión {value}'
    return label


async def _filter_names(db: AsyncSession, request: Any) -> str:
    """Each filter as "<dimension>: <values>", the values named as the query rows label them
    (`engine.resolve_labels`), coded values and "none" in Spanish as mbe-ui shows them, brand and
    model as given."""
    grain = getattr(request, 'grain', Grain.DAY)
    written = []
    for item in getattr(request, 'filters', []):
        dimension = item.dimension
        values = [engine.parse_value(dimension, v) for v in item.values]
        looked_up = await engine.resolve_labels(db, [dimension], [(v,) for v in values])

        def name(value: Any, given: str) -> str:
            if value is not None and dimension in (DimensionKey.BRAND, DimensionKey.MODEL):
                return given
            label = engine.key_label(dimension, value, grain, looked_up, None)
            return value_name(dimension, value, label)

        names = [name(v, given) for v, given in zip(values, item.values, strict=True)]
        written.append(f'{DIMENSION_NAMES[dimension]}: {", ".join(names)}')
    return '; '.join(written) or 'Ninguno'


def _query_order(request: AnalyticsQueryRequest) -> list[tuple[str, str]]:
    """A query's sort and row limit as Explorar's definition panel words them (#409): "Ordenar
    por" "<name> (descendente)" or "(ascendente)", and "Primeros" N."""
    lines = []
    if request.sort:
        key = request.sort.removeprefix('-')
        names = {k.value: v for k, v in (*DIMENSION_NAMES.items(), *MEASURE_NAMES.items())}
        name = names[key]
        order = 'descendente' if request.sort.startswith('-') else 'ascendente'
        lines.append(('Ordenar por', f'{name} ({order})'))
    if request.top is not None:
        lines.append(('Primeros', str(request.top)))
    return lines


def _vat_included(request: Any) -> bool:
    """Whether the amounts include VAT: as `vat` says, except on the lists that ignore it (#427)."""
    if isinstance(request, AnalyticsDetailRequest):
        if request.flag is DetailFlag.OVERDUE:
            return True
        if request.kind in VAT_FIXED:
            return VAT_FIXED[request.kind]
    vat = getattr(request, 'vat', None)
    return vat is not None and vat.value == 'included'


async def _cover(db: AsyncSession, checked: Checked) -> list[tuple[str, str]]:
    request = checked.request
    day = as_of(request)
    period = f'{request.start.isoformat()} a {request.end.isoformat()}'
    facility = await db.get(Facility, checked.facility) if checked.facility is not None else None
    lines = [
        ('Periodo', period if day is None else f'Al {day.isoformat()}'),
        ('Sucursal', 'Todas' if facility is None else facility.name),
    ]
    comparison = getattr(request, 'comparison', None)
    lines.append(('Comparación', COMPARISON_NAMES.get(comparison or '', 'Ninguna')))
    lines.append(('Filtros', await _filter_names(db, request)))
    if isinstance(request, AnalyticsQueryRequest):
        lines += _query_order(request)
    lines.append(('IVA', 'Incluido' if _vat_included(request) else 'Sin IVA'))
    lines.append(('Generado', local_now().isoformat(sep=' ', timespec='minutes')))
    lines.append(('Generado por', f'{checked.user_name} ({checked.user})'))
    return lines


def file_bytes(table: Table, format_: ExportFormat) -> bytes:
    buffer = io.BytesIO()
    (write_xlsx if format_ is ExportFormat.XLSX else write_csv)(table, buffer)
    return buffer.getvalue()


SERIES_TITLES = {
    'sales_over_time': 'Ventas netas en el tiempo',
    'sales_by_facility': 'Ventas netas por sucursal',
    'sales_by_label': 'Ventas netas por etiqueta',
    'sales_by_brand': 'Ventas netas por marca',
    'top_products': 'Productos principales',
    'top_customers': 'Clientes principales',
    'payment_mix': 'Cobranza por forma de pago',
    'heatmap': 'Pedidos por día y hora',
    'stock_value_by_facility': 'Valor de inventario por sucursal',
}
WEEKDAYS = [(1, 'Lun'), (2, 'Mar'), (3, 'Mié'), (4, 'Jue'), (5, 'Vie'), (6, 'Sáb'), (7, 'Dom')]


def _float(value: Decimal | None) -> float:
    return float(value or 0)


def chart_data(answer: AnalyticsDashboardResponse) -> tuple[list[dict], list[dict]]:
    """The dashboard's KPIs and series as the PDF template draws them, from the same rows."""
    kpis = [
        {
            'label': kpi.key,
            'unit': MEASURES[kpi.drill.measures[0]].unit,
            'value': kpi.value,
            'comparison': kpi.comparison,
            'change_pct': kpi.change_pct,
        }
        for kpi in answer.kpis
    ]
    charts = []
    for series in answer.series:
        query = series.query
        measure = query.definition.measures[0].value
        chart: dict[str, Any] = {
            'title': SERIES_TITLES.get(series.key, series.key),
            'chart': series.chart,
        }
        if series.chart == 'heatmap':
            chart['cells'] = {
                (int(row.keys[0].value), int(row.keys[1].value)): _float(row.values[measure])
                for row in query.rows
                if row.keys[0].value is not None and row.keys[1].value is not None
            }
            chart['days'] = WEEKDAYS
            chart['hours'] = list(range(24))
        else:
            chart['points'] = [
                (row.keys[0].label, _float(row.values[measure])) for row in query.rows
            ]
            if query.others is not None:
                chart['points'].append(('(otros)', _float(query.others.values[measure])))
            chart['comparison'] = [
                (row.keys[0].label, _float((row.comparison or {}).get(measure)))
                for row in query.rows
                if row.comparison is not None
            ]
        charts.append(chart)
    return kpis, charts


async def render_pdf(db: AsyncSession, checked: Checked, answer: Any) -> bytes:
    """The PDF of a query, a detail or the dashboard (FR-052), on the spec 019 printing."""
    title = answer.title if isinstance(answer, Table) else 'Tablero'
    header = await print_contexts.header_context(db, checked.facility or 1, title, letter=True)
    table = labelled(answer) if isinstance(answer, Table) else None
    kpis, charts = ([], []) if table is not None else chart_data(answer)
    context = {
        'header': header,
        'title': title,
        # A table's cover is its Resumen, so the PDF shows the same lines (#434).
        'cover': table.cover if table is not None else await _cover(db, checked),
        'table': table,
        'landscape': table is None or len(table.columns) > LANDSCAPE_COLUMNS,
        'kpis': kpis,
        'charts': charts,
    }
    return await rendering.render_pdf('analytics_report.html', context)


# ── Background jobs ───────────────────────────────────────────────────────────

_tasks: set[asyncio.Task] = set()


async def drain() -> None:
    """Wait for every background export this process started (tests use it)."""
    while _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)


def _path(row: AnalyticsExport) -> Path:
    return Path(settings.exports_dir) / (row.file_name or '')


def _new_row(checked: Checked, status: ExportStatus) -> AnalyticsExport:
    """The caller's export row: only its owner reads it (`read_export`)."""
    return AnalyticsExport(
        user=checked.user,
        source=SOURCE_CODES[checked.source],
        format=FORMAT_CODES[checked.format],
        definition=checked.to_json(),
        status=STATUS_CODES[status],
        creation_time=local_now(),
    )


async def store(db: AsyncSession, checked: Checked, count: int, data: bytes) -> AnalyticsExport:
    """A small export built within the request, stored as a background one stores its file and
    ready at once (#364): the client downloads it from `/exports/{id}/file`, until its expiry."""
    row = _new_row(checked, ExportStatus.RUNNING)
    db.add(row)
    await db.flush()
    await _finish(row, checked.format, count, data)
    await db.commit()
    return row


async def start_background(db: AsyncSession, checked: Checked) -> AnalyticsExport:
    row = _new_row(checked, ExportStatus.PENDING)
    db.add(row)
    await db.commit()
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    task = asyncio.create_task(_run(sessions, row.analytics_export_id, checked))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return row


async def _run(sessions: async_sessionmaker, export_id: int, checked: Checked) -> None:
    async with sessions() as db:
        row = await db.get(AnalyticsExport, export_id)
        row.status = STATUS_CODES[ExportStatus.RUNNING]
        await db.commit()
        try:
            count, table = await build_table(db, checked)
            data = await anyio.to_thread.run_sync(file_bytes, table, checked.format)
            await _finish(row, checked.format, count, data)
        except Exception:
            log.exception('analytics export %s failed', export_id)
            row.status = STATUS_CODES[ExportStatus.FAILED]
        await db.commit()


async def _finish(row: AnalyticsExport, format_: ExportFormat, count: int, data: bytes) -> None:
    """Write the file and mark the row ready for 24 hours. The caller commits."""
    row.file_name = f'{row.analytics_export_id}.{format_.value}'
    await anyio.to_thread.run_sync(_save, _path(row), data)
    row.row_count = count
    row.status = STATUS_CODES[ExportStatus.READY]
    row.completion_time = local_now()
    row.expiry_time = row.completion_time + EXPIRY


def _save(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _delete(path: Path) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def status_of(row: AnalyticsExport, now: datetime) -> ExportStatus:
    status = {code: name for name, code in STATUS_CODES.items()}[row.status]
    if status is ExportStatus.RUNNING and now - row.creation_time > STALE:
        return ExportStatus.FAILED  # its worker died
    return status


async def read_export(db: AsyncSession, export_id: int, current: CurrentUser) -> AnalyticsExport:
    """The caller's own export. Another user's is not found; an expired one is gone (410)."""
    row = await db.get(AnalyticsExport, export_id)
    if row is None or row.user != current.user_id:
        raise not_found(AnalyticsExport, export_id)
    now = local_now()
    if row.expiry_time is not None and now >= row.expiry_time:
        if row.file_name:
            await anyio.to_thread.run_sync(_delete, _path(row))
        raise DomainError(
            ErrorCode.ANALYTICS_EXPORT_EXPIRED,
            'The export was deleted after 24 hours',
            {'expiry_time': row.expiry_time.isoformat()},
        )
    return row


async def list_exports(
    db: AsyncSession, current: CurrentUser, skip: int, limit: int
) -> ListResponse[AnalyticsExportResponse]:
    """The caller's own exports, newest first (#394), as `read_export` reads one: never another
    user's, whoever asks. Leaves out the expired, which `read_export` answers 410 and the purge
    deletes, and those never finished 24 hours after they began, which nothing expires."""
    now = local_now()
    where = and_(
        AnalyticsExport.user == current.user_id,
        or_(
            AnalyticsExport.expiry_time > now,
            and_(
                AnalyticsExport.expiry_time.is_(None),
                AnalyticsExport.creation_time > now - EXPIRY,
            ),
        ),
    )
    total = (await db.execute(select(func.count()).where(where))).scalar_one()
    query = (
        select(AnalyticsExport)
        .where(where)
        .order_by(AnalyticsExport.creation_time.desc(), AnalyticsExport.analytics_export_id.desc())
        .offset(skip)
        .limit(limit)
    )
    rows = (await db.execute(query)).scalars().all()
    return ListResponse(items=[response_of(row, now) for row in rows], total=total)


def response_of(row: AnalyticsExport, now: datetime) -> AnalyticsExportResponse:
    sources = {code: name for name, code in SOURCE_CODES.items()}
    formats = {code: name for name, code in FORMAT_CODES.items()}
    status = status_of(row, now)
    source = sources[row.source]
    return AnalyticsExportResponse(
        analytics_export_id=row.analytics_export_id,
        source=source,
        detail_kind=(
            json.loads(row.definition).get('request', {}).get('kind')
            if source is ExportSource.DETAIL
            else None
        ),
        format=formats[row.format],
        status=status,
        row_count=row.row_count,
        creation_time=row.creation_time,
        completion_time=row.completion_time,
        expiry_time=row.expiry_time,
        download_url=(
            f'{settings.api_v1_prefix}/analytics/exports/{row.analytics_export_id}/file'
            if status is ExportStatus.READY
            else None
        ),
    )


#: A download's name says what it holds, in the UI's Spanish words (#394): the detail's kind, or
#: else the source. ASCII only, so the header needs no encoding.
SOURCE_SLUGS = {
    ExportSource.QUERY: 'consulta',
    ExportSource.DASHBOARD: 'tablero',
    ExportSource.KARDEX: 'kardex',
    ExportSource.CUSTOMER: 'cliente',
}
DETAIL_SLUGS = {
    DetailKind.ORDERS: 'ventas',
    DetailKind.LINES: 'partidas',
    DetailKind.REFUNDS: 'devoluciones',
    DetailKind.CREDIT_NOTES: 'notas_de_credito',
    DetailKind.PAYMENTS: 'pagos',
    DetailKind.STOCK: 'existencias',
    DetailKind.MOVEMENTS: 'movimientos',
    DetailKind.RECEIVABLES: 'cartera',
    DetailKind.INVOICES: 'facturas',
    DetailKind.UNINVOICED_LINES: 'partidas_sin_facturar',
    DetailKind.PURCHASES: 'compras',
    DetailKind.COMMISSION_LINES: 'comisiones',
}


def download_name(row: AnalyticsExport) -> str:
    """`<what>_<start>_<end>.<format>`, as `pagos_2026-11-01_2026-11-30.csv` (#394). Every source
    has a period; its dates are ISO, from the stored definition."""
    request = json.loads(row.definition)['request']
    source = {code: name for name, code in SOURCE_CODES.items()}[row.source]
    format_ = {code: name for name, code in FORMAT_CODES.items()}[row.format]
    slug = (
        DETAIL_SLUGS[DetailKind(request['kind'])]
        if source is ExportSource.DETAIL
        else SOURCE_SLUGS[source]
    )
    return f'{slug}_{request["start"]}_{request["end"]}.{format_.value}'


async def read_file(row: AnalyticsExport) -> bytes:
    status = status_of(row, local_now())
    if status is not ExportStatus.READY:
        raise DomainError(
            ErrorCode.ANALYTICS_EXPORT_NOT_READY,
            'The export is not ready',
            {'status': status.value},
        )
    return await anyio.to_thread.run_sync(_path(row).read_bytes)


async def purge(db: AsyncSession, now: datetime) -> int:
    """Delete the files and rows of every export past its expiry (the purge job)."""
    rows = (
        (await db.execute(select(AnalyticsExport).where(AnalyticsExport.expiry_time <= now)))
        .scalars()
        .all()
    )
    for row in rows:
        if row.file_name:
            await anyio.to_thread.run_sync(_delete, _path(row))
        await db.delete(row)
    await db.commit()
    return len(rows)


async def delete_for_user(db: AsyncSession, user_id: str) -> None:
    """Delete a user's exports, rows and files, and their saved views (spec 038), before the user
    is deleted. A view's shares, schedules and sends cascade with it. The caller commits."""
    await db.execute(delete(AnalyticsView).where(AnalyticsView.user == user_id))
    rows = (
        (await db.execute(select(AnalyticsExport).where(AnalyticsExport.user == user_id)))
        .scalars()
        .all()
    )
    for row in rows:
        if row.file_name:
            await anyio.to_thread.run_sync(_delete, _path(row))
        await db.delete(row)
