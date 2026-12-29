"""#424, #425, #427: the stock, movements, kardex and receivables exports write whole quantities
without a dot, names instead of ids and keys (XLSX and PDF; the CSV keeps the keys), only the
columns that apply, and "IVA: Incluido" on balances that always include VAT."""

import csv
import io
from datetime import timedelta
from typing import Any

import openpyxl
import pypdf
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import local_now
from app.enums import SystemObject
from app.models.core import Warehouse
from app.models.product import Product
from tests.analytics_export import export
from tests.api.test_analytics_operations import (  # noqa: F401  (fixtures)
    BASE,
    COST,
    MAY,
    SALES,
    STOCK_REPORT,
    _clerk,
    _fresh_cache,
    grant,
    http,
    stock,
)
from tests.integration.conftest import db, engine, seeded, sessions  # noqa: F401  (fixtures)
from tests.integration.inventory_seed import Inventory, cost
from tests.integration.receivable_seed import credit_order

#: The spec 037 columns that never apply to a stock pair (#425).
NOT_STOCK = {
    'Documento', 'Folio', 'Fecha', 'Cliente', 'Nombre del cliente', 'Vendedor',
    'Nombre del vendedor', 'Importe', 'Margen', 'Forma de pago', 'Nombre de la forma de pago',
}  # fmt: skip
#: The same for an open order's balance (#427).
NOT_RECEIVABLE = {
    'Código', 'Producto', 'Cantidad', 'Costo', 'Margen', 'Forma de pago',
    'Nombre de la forma de pago',
}  # fmt: skip


def _book(response: Any) -> openpyxl.Workbook:
    assert response.status_code == 200, response.text
    return openpyxl.load_workbook(io.BytesIO(response.content))


def _datos(response: Any) -> tuple[list[str], list[dict[str, Any]]]:
    """The Datos sheet's header and its rows (TOTAL included) by header."""
    rows = list(_book(response)['Datos'].iter_rows())
    header = [c.value for c in rows[0]]
    return header, [dict(zip(header, row, strict=True)) for row in rows[1:]]


def _resumen(response: Any) -> dict[str, Any]:
    sheet = _book(response)['Resumen']
    return {row[0].value: row[1] for row in sheet.iter_rows(min_row=3)}


def _csv(response: Any) -> list[dict[str, str]]:
    assert response.status_code == 200, response.text
    return list(csv.DictReader(io.StringIO(response.content.decode('utf-8-sig'))))


def _pdf_text(response: Any) -> str:
    assert response.status_code == 200, response.text
    pages = pypdf.PdfReader(io.BytesIO(response.content)).pages
    return ''.join(page.extract_text() for page in pages)


async def _all(http: AsyncClient, source: dict) -> tuple[Any, Any, Any]:  # noqa: F811
    return tuple([await export(http, {'format': f, **source}) for f in ('xlsx', 'csv', 'pdf')])


async def _pair(http: AsyncClient, code: str) -> dict:  # noqa: F811
    items = (await http.post(f'{BASE}/detail', json={'kind': 'stock', **MAY})).json()['items']
    return next(i for i in items if i['product_code'] == code)


async def test_the_kardex_resumen_names_its_product_and_warehouse_and_types_its_figures(
    http: AsyncClient,  # noqa: F811
    db: AsyncSession,  # noqa: F811
    stock: Inventory,  # noqa: F811
) -> None:
    await grant(db, STOCK_REPORT, *COST)
    pair = await _pair(http, 'OUT')
    await cost(db, pair['product'], '2.5')
    kardex = {'product': pair['product'], 'warehouse': pair['warehouse'], **MAY}
    product = await db.get(Product, pair['product'])
    warehouse = await db.get(Warehouse, pair['warehouse'])

    xlsx, csv_, pdf = await _all(http, {'kardex': kardex})

    cover = _resumen(xlsx)
    assert cover['Producto'].value == f'{product.code} {product.name}'
    assert cover['Almacén'].value == warehouse.name
    for name, value in (('Saldo inicial', 0), ('Entradas', 5), ('Salidas', 5)):
        assert cover[name].data_type == 'n' and cover[name].value == value, name
        assert cover[name].number_format == '#,##0', name
    assert cover['Costo unitario'].value == 2.5
    assert cover['Costo unitario'].number_format == '#,##0.00'
    assert cover['Valor inicial'].value == 0 and cover['Valor final'].value == 0
    # The movement by its Spanish name in XLSX and PDF, by its key in the CSV.
    _, rows = _datos(xlsx)
    assert [r['Movimiento'].value for r in rows[:-1]] == ['Ajuste (sistema anterior)', 'Pedido']
    assert [r['Cantidad'].value for r in rows] == [5, -5, 0]
    assert all(r['Cantidad'].number_format == '#,##0' for r in rows)
    assert [line['source'] for line in _csv(csv_)[:-1]] == ['inventory_adjustment', 'sales_order']
    text = _pdf_text(pdf)
    assert 'Pedido' in text and 'sales_order' not in text


async def test_the_stock_export_has_only_stock_columns_and_its_alerts_in_spanish(
    http: AsyncClient,  # noqa: F811
    db: AsyncSession,  # noqa: F811
    stock: Inventory,  # noqa: F811
) -> None:
    await grant(db, STOCK_REPORT, *COST)

    xlsx, csv_, pdf = await _all(http, {'detail': {'kind': 'stock', **MAY}})

    header, rows = _datos(xlsx)
    assert not NOT_STOCK & set(header), NOT_STOCK & set(header)
    assert header[:6] == [
        'Sucursal', 'Nombre de la sucursal', 'Código', 'Producto', 'Cantidad', 'Costo',
    ]  # fmt: skip
    assert rows[-1][header[0]].value == 'TOTAL'
    alerts = {r['Producto'].value: r['Alertas'].value for r in rows[:-1]}
    assert alerts['Producto OUT'] == 'Agotado, Por reabastecer'
    assert alerts['Producto DEAD'] == 'Sin movimiento'
    assert 'Sin costo' in alerts['Producto UC'].split(', ')
    flags = {line['product_code']: line['flags'] for line in _csv(csv_)}
    assert flags['OUT'] == 'stock_out, below_reorder'
    assert 'customer' not in flags and len(next(iter(_csv(csv_)))) == len(header)
    text = _pdf_text(pdf)
    assert 'Agotado' in text and 'stock_out' not in text and 'Vendedor' not in text


async def test_the_movements_export_names_its_source(
    http: AsyncClient,  # noqa: F811
    db: AsyncSession,  # noqa: F811
    stock: Inventory,  # noqa: F811
) -> None:
    await grant(db, STOCK_REPORT, SystemObject.KARDEX)

    xlsx, csv_, pdf = await _all(http, {'detail': {'kind': 'movements', **MAY}})

    _, rows = _datos(xlsx)
    shown = {r['Movimiento'].value for r in rows[:-1]}
    assert shown == {'Ajuste (sistema anterior)', 'Pedido'}
    assert {line['source'] for line in _csv(csv_)[:-1]} == {'inventory_adjustment', 'sales_order'}
    assert 'inventory_adjustment' not in _pdf_text(pdf)


async def test_a_receivables_export_says_vat_is_included_and_has_only_its_columns(
    http: AsyncClient,  # noqa: F811
    db: AsyncSession,  # noqa: F811
) -> None:
    now = local_now().replace(microsecond=0)
    await credit_order(db, confirmed=now - timedelta(days=5), due=now + timedelta(days=3))
    await credit_order(db, confirmed=now - timedelta(days=40), due=now - timedelta(days=10))
    await grant(db, SystemObject.CUSTOMER_DEBT_REPORT, SystemObject.SALES_ORDERS, *COST)
    today = {'start': now.date().isoformat(), 'end': now.date().isoformat()}

    for flag, title in ((None, 'Cartera abierta'), ('overdue', 'Cartera vencida')):
        detail = {'kind': 'receivables', **today} | ({'flag': flag} if flag else {})
        xlsx, csv_, pdf = await _all(http, {'detail': detail})

        assert _book(xlsx)['Resumen']['A1'].value == title
        assert _resumen(xlsx)['IVA'].value == 'Incluido'
        assert 'Sin IVA' not in _pdf_text(pdf)
        header, rows = _datos(xlsx)
        assert not NOT_RECEIVABLE & set(header), NOT_RECEIVABLE & set(header)
        assert not {'product_code', 'quantity', 'cost', 'payment_method'} & set(_csv(csv_)[0])
        buckets = {(r['Antigüedad'].value, r['Vence en'].value) for r in rows[:-1]}
        keys = {(line['bucket'], line['due_bucket']) for line in _csv(csv_)[:-1]}
        if flag is None:
            assert buckets == {('Al corriente', 'Vence en 1–7 días'), ('1–30 días', 'Vencido')}
            assert keys == {('current', '1-7'), ('1-30', 'overdue')}
        else:
            assert buckets == {('1–30 días', 'Vencido')}


async def test_the_kardex_pdf_shows_the_resumen_lines(
    http: AsyncClient,  # noqa: F811
    db: AsyncSession,  # noqa: F811
    stock: Inventory,  # noqa: F811
) -> None:
    """#434: the PDF's header holds the XLSX Resumen's product, warehouse, balance and cost lines,
    the quantities and money as the PDF formats them."""
    await grant(db, STOCK_REPORT, *COST)
    pair = await _pair(http, 'OUT')
    await cost(db, pair['product'], '2.5')
    kardex = {'product': pair['product'], 'warehouse': pair['warehouse'], **MAY}
    product = await db.get(Product, pair['product'])
    warehouse = await db.get(Warehouse, pair['warehouse'])

    pdf = await export(http, {'format': 'pdf', 'kardex': kardex})

    # pypdf reads the header's names, then its values, each on its own line.
    text = _pdf_text(pdf)
    lines = iter(text.splitlines())
    names = (
        'Producto', 'Almacén', 'Saldo inicial', 'Entradas', 'Salidas', 'Costo unitario',
        'Valor inicial', 'Valor final',
    )  # fmt: skip
    values = (
        f'{product.code} {product.name}', warehouse.name, '0', '5', '5', '$2.50', '$0.00', '$0.00',
    )  # fmt: skip
    assert all(name in text for name in names), text
    missing = [line for line in values if line not in lines]  # in this order
    assert not missing, (missing, text)


#: Customer 360's internal names, which XLSX and PDF write in Spanish (#433).
CUSTOMER_KEYS = (
    'sales', 'receivable', 'top_products', 'net_sales', 'gross_margin', 'receivable_current',
    'orders_per_month', 'owed_company', '(others)', 'current',
)  # fmt: skip


async def test_the_customer_export_names_its_sections_and_measures_in_spanish(
    http: AsyncClient,  # noqa: F811
    db: AsyncSession,  # noqa: F811
) -> None:
    """#433: sections, measures and aging buckets by their Spanish names in XLSX and PDF, by their
    keys in the CSV; the IVA line says the receivable balances include VAT."""
    now = local_now().replace(microsecond=0)
    await credit_order(db, confirmed=now - timedelta(days=5), due=now + timedelta(days=3))
    await grant(db, SALES, SystemObject.RECEIVED_PAYMENTS, SystemObject.ACCOUNTS_RECEIVABLE, *COST)
    period = {'start': (now.date() - timedelta(days=30)).isoformat(), 'end': now.date().isoformat()}

    xlsx, csv_, pdf = await _all(http, {'customer': {'customer': 1, **period}})

    _, rows = _datos(xlsx)
    shown = {(r['Sección'].value, r['Fila'].value, r['Medida'].value) for r in rows}
    assert ('Ventas', 'TOTAL', 'Ventas netas') in shown
    assert ('Ventas', 'TOTAL', 'Utilidad bruta') in shown
    assert ('Antigüedad del saldo', 'Al corriente', 'Por cobrar vigente') in shown
    assert ('Productos más comprados', 'TOTAL', 'Unidades netas') in shown
    assert ('Cliente', '', 'Pedidos por mes') in shown
    assert ('Cliente', '', 'Saldo en toda la empresa') in shown
    written = {v for line in shown for v in line}
    assert not written & set(CUSTOMER_KEYS), written & set(CUSTOMER_KEYS)
    keys = {(line['section'], line['row'], line['measure']) for line in _csv(csv_)}
    assert ('sales', 'TOTAL', 'net_sales') in keys
    assert ('receivable', 'current', 'receivable_current') in keys
    assert ('customer', '', 'owed_company') in keys
    vat = 'Sin IVA en ventas; los saldos por cobrar incluyen IVA'
    assert _resumen(xlsx)['IVA'].value == vat
    text = _pdf_text(pdf)
    assert 'Ventas netas' in text and 'Antigüedad del saldo' in text
    assert 'net_sales' not in text and 'receivable_current' not in text
    assert 'saldos por cobrar incluyen IVA' in ' '.join(text.split())
