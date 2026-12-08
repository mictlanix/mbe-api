"""An exact code, then an exact barcode, ranks first in the product search (#367).

On mbe_dev `search=1259` matched 14 products and the one whose code is `1259` was not on the first
page of 10: products holding `1259` inside a name, SKU or longer code came first. The rows here put
the substring matches on lower ids, so an unordered scan would return them first too.
"""

from decimal import Decimal

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import CurrencyCode, EntityStatus
from app.models.product import Product


async def _catalog(db: AsyncSession) -> None:
    rows = [
        (2, 'A12590', 'Codo 1/2', {}),
        (3, 'B7', 'Tubo 12590 cx-90', {}),
        (4, 'C8', 'Cople', {'sku': '193212591'}),
        (5, 'D9', 'Llave', {'model': '7501746011259'}),
        (6, 'E10', 'Escuadra', {'bar_code': '1259'}),
        (7, '1259', 'CODO HIDRAULICO CEMENTAR 1/2" X 90° REXOLIT', {}),
        (8, 'CX-9', 'Codo X', {}),
    ]
    for product_id, code, name, extra in rows:
        db.add(
            Product(
                product_id=product_id,
                code=code,
                name=name,
                unit_of_measurement='H87',
                tax_rate=Decimal('0.16'),
                tax_included=False,
                price_type=0,
                currency=CurrencyCode.MXN,
                min_order_qty=1,
                status=EntityStatus.ACTIVE,
                stock_verification=False,
                stockable=True,
                salable=True,
                purchasable=True,
                perishable=False,
                seriable=False,
                invoiceable=True,
                **extra,
            )
        )
    await db.commit()


async def _search(client: AsyncClient, query: str) -> dict:
    r = await client.get(f'/api/v1/products?status=0&stockable=true&{query}')
    assert r.status_code == 200, r.text
    return r.json()


async def test_an_exact_code_then_an_exact_barcode_rank_first(
    client: AsyncClient, db: AsyncSession
) -> None:
    await _catalog(db)
    everything = await _search(client, 'search=1259&limit=100')

    page = await _search(client, 'search=1259&skip=0&limit=2')

    assert [row['product_id'] for row in page['items']] == [7, 6]
    assert page['total'] == everything['total'] == 6
    assert [row['product_id'] for row in everything['items']] == [7, 6, 2, 3, 4, 5]


async def test_the_exact_code_ignores_case(client: AsyncClient, db: AsyncSession) -> None:
    await _catalog(db)

    page = await _search(client, 'search=cx-9&limit=1')

    assert page['items'][0]['code'] == 'CX-9'
