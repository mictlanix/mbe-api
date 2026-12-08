from collections.abc import Sequence
from typing import Any

from sqlalchemy import Row, Select, case, delete, func, insert, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.constants import COST_PRICE_LIST_ID
from app.core.error_codes import ErrorCode
from app.core.errors import DomainError, not_found
from app.enums import EntityStatus, SourceType
from app.models.core import Label
from app.models.product import PriceList, Product, ProductPrice, product_label
from app.models.sat_catalog import SatProductService, SatUnitOfMeasurement
from app.models.supplier import Supplier
from app.schemas.product import ProductCreate, ProductMergeRequest, ProductUpdate
from app.schemas.sat_catalog import SatUnitOfMeasurementResponse
from app.services import incidences, product_price_service
from app.services.references import (
    assert_not_referenced,
    find_blocking_references,
    referencing_columns,
)
from app.services.sat_catalog_service import SAT_CATALOG_MAP, to_response


def _apply_product_filters(
    query: Select[Any],
    *,
    search: str | None,
    label: list[int] | None,
    status: EntityStatus | None,
    stockable: bool | None,
    salable: bool | None,
    purchasable: bool | None,
    perishable: bool | None,
    seriable: bool | None,
    invoiceable: bool | None,
    supplier: int | None,
    missing_price_list: int | None = None,
) -> Select[Any]:
    if search:
        term = f'%{search}%'
        terms = [
            Product.code.ilike(term),
            Product.name.ilike(term),
            Product.model.ilike(term),
            Product.sku.ilike(term),
            Product.brand.ilike(term),
        ]
        # Exact, and stripped: a scanner may append a newline, and a partial barcode is noise
        if search.strip():
            terms.append(Product.bar_code == search.strip())
        query = query.where(or_(*terms))

    if label:
        labeled_products = (
            select(product_label.c['product'])
            .where(product_label.c['label'].in_(label))
            .group_by(product_label.c['product'])
            .having(func.count(func.distinct(product_label.c['label'])) == len(label))
        )
        query = query.where(Product.product_id.in_(labeled_products))

    if status is not None:
        query = query.where(Product.status == status)
    if stockable is not None:
        query = query.where(Product.stockable == stockable)
    if salable is not None:
        query = query.where(Product.salable == salable)
    if purchasable is not None:
        query = query.where(Product.purchasable == purchasable)
    if perishable is not None:
        query = query.where(Product.perishable == perishable)
    if seriable is not None:
        query = query.where(Product.seriable == seriable)
    if invoiceable is not None:
        query = query.where(Product.invoiceable == invoiceable)
    if supplier is not None:
        query = query.where(Product.supplier == supplier)

    if missing_price_list is not None:
        # "What still needs pricing?" — the one question a pricing screen exists to answer, and
        # the one `GET /product-prices` cannot: it answers the inverse, and a client cannot
        # subtract one paged list from another paged list of 21k products (#184). `NOT EXISTS`
        # rather than a `NOT IN` subquery, which is the form that stays correct on a nullable
        # column and the one MariaDB can satisfy straight off `product_price(product, list)`.
        query = query.where(
            ~select(ProductPrice.product_price_id)
            .where(
                ProductPrice.product == Product.product_id,
                ProductPrice.price_list == missing_price_list,
            )
            .exists()
        )

    return query


async def list_products(
    db: AsyncSession,
    *,
    search: str | None = None,
    label: list[int] | None = None,
    status: EntityStatus | None = None,
    stockable: bool | None = None,
    salable: bool | None = None,
    purchasable: bool | None = None,
    perishable: bool | None = None,
    seriable: bool | None = None,
    invoiceable: bool | None = None,
    supplier: int | None = None,
    missing_price_list: int | None = None,
    skip: int = 0,
    limit: int = 20,
) -> tuple[Sequence[Product], int]:
    base = _apply_product_filters(
        select(Product),
        search=search,
        label=label,
        status=status,
        stockable=stockable,
        salable=salable,
        purchasable=purchasable,
        perishable=perishable,
        seriable=seriable,
        invoiceable=invoiceable,
        supplier=supplier,
        missing_price_list=missing_price_list,
    )
    count_q = _apply_product_filters(
        select(func.count()).select_from(Product),
        search=search,
        label=label,
        status=status,
        stockable=stockable,
        salable=salable,
        purchasable=purchasable,
        perishable=perishable,
        seriable=seriable,
        invoiceable=invoiceable,
        supplier=supplier,
        missing_price_list=missing_price_list,
    )

    term = (search or '').strip()
    if term:
        # An exact code, then an exact barcode, ahead of substring matches: a short code such as
        # `1259` is otherwise lost among products holding it inside a barcode or name (#367).
        # The id breaks ties so pages stay stable under the sort.
        base = base.order_by(
            case((func.lower(func.trim(Product.code)) == term.lower(), 0), else_=1),
            case((Product.bar_code == term, 0), else_=1),
            Product.product_id,
        )

    total: int = (await db.execute(count_q)).scalar_one()
    products = (await db.execute(base.offset(skip).limit(limit))).scalars().all()
    await _attach_unit_of_measurement(db, products)
    return products, total


async def get_label_facets(
    db: AsyncSession,
    *,
    search: str | None = None,
    label: list[int] | None = None,
    status: EntityStatus | None = None,
    stockable: bool | None = None,
    salable: bool | None = None,
    purchasable: bool | None = None,
    perishable: bool | None = None,
    seriable: bool | None = None,
    invoiceable: bool | None = None,
    supplier: int | None = None,
    missing_price_list: int | None = None,
) -> Sequence[Row[Any]]:
    matching = _apply_product_filters(
        select(Product.product_id),
        search=search,
        label=label,
        status=status,
        stockable=stockable,
        salable=salable,
        purchasable=purchasable,
        perishable=perishable,
        seriable=seriable,
        invoiceable=invoiceable,
        supplier=supplier,
        missing_price_list=missing_price_list,
    )
    facet_q = (
        select(
            product_label.c['label'].label('label_id'),
            func.count(func.distinct(product_label.c['product'])).label('count'),
        )
        .where(product_label.c['product'].in_(matching))
        .group_by(product_label.c['label'])
    )
    return (await db.execute(facet_q)).all()


async def get_missing_price_facets(
    db: AsyncSession,
    *,
    search: str | None = None,
    label: list[int] | None = None,
    status: EntityStatus | None = None,
    stockable: bool | None = None,
    salable: bool | None = None,
    purchasable: bool | None = None,
    perishable: bool | None = None,
    seriable: bool | None = None,
    invoiceable: bool | None = None,
    supplier: int | None = None,
) -> list[tuple[int, int]]:
    """`(price_list_id, missing_count)` for every price list, over the current filter set (#184).

    The chip row above a pricing grid — `Missing Mostrador (14)`, `Missing Mayoreo (37)` — is one
    count per list, and asking for it as one `missing_price_list=` call per list is the fan-out the
    filter was added to remove.

    Counted as *matching minus priced* rather than by a `NOT EXISTS` per list. Both give the same
    answer; this one is two indexed aggregates regardless of how many lists exist, where the other
    is a full scan per list, and it does not need a cross join to keep a list whose count is zero.
    A list nobody has priced at all still gets a row, which is the row a client most needs to see.

    Deliberately no `missing_price_list` parameter: the counts describe the unfiltered worklist, so
    that clicking a chip does not change the numbers on the chips beside it.
    """
    matching = _apply_product_filters(
        select(Product.product_id),
        search=search,
        label=label,
        status=status,
        stockable=stockable,
        salable=salable,
        purchasable=purchasable,
        perishable=perishable,
        seriable=seriable,
        invoiceable=invoiceable,
        supplier=supplier,
    )
    total: int = (
        await db.execute(
            _apply_product_filters(
                select(func.count()).select_from(Product),
                search=search,
                label=label,
                status=status,
                stockable=stockable,
                salable=salable,
                purchasable=purchasable,
                perishable=perishable,
                seriable=seriable,
                invoiceable=invoiceable,
                supplier=supplier,
            )
        )
    ).scalar_one()

    priced: dict[int, int] = {
        row[0]: row[1]
        for row in (
            await db.execute(
                select(ProductPrice.price_list, func.count(func.distinct(ProductPrice.product)))
                .where(ProductPrice.product.in_(matching))
                .group_by(ProductPrice.price_list)
            )
        ).all()
    }
    # Every list but the cost one (#194): these chips are a sale-price worklist, and cost is a
    # computed average, not a price anyone fills in per product.
    lists = (
        (
            await db.execute(
                select(PriceList.price_list_id).where(PriceList.price_list_id != COST_PRICE_LIST_ID)
            )
        )
        .scalars()
        .all()
    )
    return [(pl_id, total - priced.get(pl_id, 0)) for pl_id in lists]


async def _get_labels(db: AsyncSession, product_id: int) -> list[Label]:
    rows = (
        (
            await db.execute(
                select(Label)
                .join(product_label, product_label.c['label'] == Label.label_id)
                .where(product_label.c['product'] == product_id)
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


async def _set_labels(db: AsyncSession, product_id: int, label_ids: list[int]) -> None:
    await db.execute(delete(product_label).where(product_label.c['product'] == product_id))
    if label_ids:
        await db.execute(
            insert(product_label),
            [{'product': product_id, 'label': label_id} for label_id in label_ids],
        )


async def _attach_unit_of_measurement(db: AsyncSession, products: Sequence[Product]) -> None:
    """Attach only `unit_of_measurement` — the single FK field ProductListItem exposes.

    Returns the full sat_unit_of_measurement record (id, name, description, symbol), not just
    the generic id/description shape used by the standalone SAT catalog endpoints.
    """
    if not products:
        return
    unit_ids = {p.unit_of_measurement for p in products}
    units = (
        (
            await db.execute(
                select(SatUnitOfMeasurement).where(
                    SatUnitOfMeasurement.sat_unit_of_measurement_id.in_(unit_ids)
                )
            )
        )
        .scalars()
        .all()
    )
    units_by_id = {u.sat_unit_of_measurement_id: u for u in units}
    for p in products:
        # Written under a separate key: the mapped column is shared through the session
        # identity map, so overwriting it corrupts every reader of the raw FK (#95, #104).
        unit_row = units_by_id.get(p.unit_of_measurement)
        p.__dict__['unit_of_measurement_detail'] = (
            SatUnitOfMeasurementResponse(
                id=unit_row.sat_unit_of_measurement_id,
                name=unit_row.name,
                description=unit_row.description,
                symbol=unit_row.symbol,
            )
            if unit_row
            else None
        )


async def _attach_product_relations(db: AsyncSession, products: Sequence[Product]) -> None:
    """Attach unit_of_measurement, key, and supplier — full FK set for ProductResponse."""
    if not products:
        return
    await _attach_unit_of_measurement(db, products)
    key_config = SAT_CATALOG_MAP['product-services']

    key_ids = {p.key for p in products if p.key is not None}
    keys_by_id: dict[str, SatProductService] = {}
    if key_ids:
        keys = (
            (
                await db.execute(
                    select(SatProductService).where(
                        SatProductService.sat_product_service_id.in_(key_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        keys_by_id = {k.sat_product_service_id: k for k in keys}

    supplier_ids = {p.supplier for p in products if p.supplier is not None}
    suppliers_by_id: dict[int, Supplier] = {}
    if supplier_ids:
        suppliers = (
            (await db.execute(select(Supplier).where(Supplier.supplier_id.in_(supplier_ids))))
            .scalars()
            .all()
        )
        suppliers_by_id = {s.supplier_id: s for s in suppliers}

    for p in products:
        # Written under a separate key: the mapped column is shared through the session
        # identity map, so overwriting it corrupts every reader of the raw FK (#95, #104).
        key_row = keys_by_id.get(p.key) if p.key is not None else None
        p.__dict__['key_detail'] = to_response(key_row, key_config) if key_row else None
        p.__dict__['supplier_detail'] = (
            suppliers_by_id.get(p.supplier) if p.supplier is not None else None
        )


async def get_product(db: AsyncSession, product_id: int) -> Product | None:
    product = await db.get(Product, product_id)
    if product is None:
        return None
    product.__dict__['labels'] = await _get_labels(db, product_id)
    await _attach_product_relations(db, [product])
    return product


async def _check_code_unique(db: AsyncSession, code: str, exclude_id: int | None = None) -> None:
    q = select(Product).where(Product.code == code)
    if exclude_id is not None:
        q = q.where(Product.product_id != exclude_id)
    existing = (await db.execute(q)).scalar_one_or_none()
    if existing is not None:
        raise DomainError(
            ErrorCode.RESOURCE_ALREADY_EXISTS,
            'Product code already exists',
            {'resource': 'product', 'field': 'code'},
        )


async def create_product(
    db: AsyncSession, data: ProductCreate, settings: Settings, *, updater: int
) -> Product:
    await _check_code_unique(db, data.code)

    product = Product(
        code=data.code,
        name=data.name,
        photo=data.photo or settings.default_photo_file,
        sku=data.sku,
        brand=data.brand,
        model=data.model,
        bar_code=data.bar_code or None,
        location=data.location,
        unit_of_measurement=data.unit_of_measurement,
        key=data.key,
        tax_rate=data.tax_rate if data.tax_rate is not None else settings.default_vat,
        tax_included=(
            data.tax_included if data.tax_included is not None else settings.is_tax_included
        ),
        price_type=data.price_type if data.price_type is not None else settings.default_price_type,
        currency=data.currency,
        min_order_qty=1,
        supplier=data.supplier,
        stockable=data.stockable,
        perishable=data.perishable,
        seriable=data.seriable,
        purchasable=data.purchasable,
        salable=data.salable,
        invoiceable=data.invoiceable,
        stock_verification=data.stock_required if data.stock_required is not None else True,
        status=EntityStatus.ACTIVE,
        comment=data.comment,
    )
    db.add(product)
    await db.flush()  # get product_id before setting labels

    if data.labels is not None:
        await _set_labels(db, product.product_id, data.labels)

    incidences.record(
        db,
        source=SourceType.PRODUCT,
        instance_id=product.product_id,
        updater=updater,
        reason=f'Product {product.code} created',
        context=product.name,
    )
    await db.commit()
    await db.refresh(product)
    product.__dict__['labels'] = await _get_labels(db, product.product_id)
    await _attach_product_relations(db, [product])
    return product


async def update_product(
    db: AsyncSession, product: Product, data: ProductUpdate, *, updater: int
) -> Product:
    if data.code is not None and data.code != product.code:
        await _check_code_unique(db, data.code, exclude_id=product.product_id)
        product.code = data.code
    if data.name is not None:
        product.name = data.name
    if 'photo' in data.model_fields_set:
        product.photo = data.photo
    if data.sku is not None:
        product.sku = data.sku
    if data.brand is not None:
        product.brand = data.brand
    if data.model is not None:
        product.model = data.model
    if data.bar_code is not None:
        product.bar_code = data.bar_code or None
    if data.location is not None:
        product.location = data.location
    if data.unit_of_measurement is not None:
        product.unit_of_measurement = data.unit_of_measurement
    if data.key is not None:
        product.key = data.key
    if data.tax_rate is not None:
        product.tax_rate = data.tax_rate
    if data.tax_included is not None:
        product.tax_included = data.tax_included
    if data.price_type is not None:
        product.price_type = data.price_type
    if data.currency is not None:
        product.currency = data.currency
    if data.min_order_qty is not None:
        product.min_order_qty = data.min_order_qty
    if data.supplier is not None:
        product.supplier = data.supplier
    if data.stockable is not None:
        product.stockable = data.stockable
    if data.perishable is not None:
        product.perishable = data.perishable
    if data.seriable is not None:
        product.seriable = data.seriable
    if data.purchasable is not None:
        product.purchasable = data.purchasable
    if data.salable is not None:
        product.salable = data.salable
    if data.invoiceable is not None:
        product.invoiceable = data.invoiceable
    if data.stock_required is not None:
        product.stock_verification = data.stock_required
    if data.status is not None:
        product.status = data.status
    if data.comment is not None:
        product.comment = data.comment
    if data.labels is not None:
        await _set_labels(db, product.product_id, data.labels)

    incidences.record(
        db,
        source=SourceType.PRODUCT,
        instance_id=product.product_id,
        updater=updater,
        reason=f'Product {product.code} updated',
        context='Changed: ' + ', '.join(sorted(data.model_fields_set)),
    )
    await db.commit()
    await db.refresh(product)
    product.__dict__['labels'] = await _get_labels(db, product.product_id)
    await _attach_product_relations(db, [product])
    return product


async def delete_product(db: AsyncSession, product: Product, *, updater: int) -> None:
    await assert_not_referenced(db, product, exempt=frozenset({'product_price'}))
    await product_price_service.delete_for_product(db, product.product_id)
    incidences.record(
        db,
        source=SourceType.PRODUCT,
        instance_id=product.product_id,
        updater=updater,
        reason=f'Product {product.code} deleted',
        context=f'{product.code} {product.name}',
    )
    await db.delete(product)
    await db.commit()


# Per-product configuration the canonical already owns, so a merge drops the duplicate's rows
# instead of moving them: prices, labels, commission assignment and per-customer discounts
# describe how *this* catalog row is set up, not history that happened to it. Each has a unique
# key covering the product column — `product_price(product, list)`, `product_label(product,
# label)`, `commission_product(product)`, `customer_discount(customer, product)` — so the
# duplicate's rows could never all land on the canonical anyway; dropping them outright makes the
# outcome the same for every row rather than depending on which ones happened to collide.
_MERGE_DISCARD = frozenset(
    {'product_price', 'product_label', 'commission_product', 'customer_discount'}
)


async def _load_merge_pair(db: AsyncSession, req: ProductMergeRequest) -> tuple[Product, Product]:
    """Return `(canonical, duplicate)`, rejecting the pair a merge would refuse.

    Shared with the preview so a preview that answers has the same pair a merge would act on.
    """
    if req.product_id == req.duplicate_id:
        raise DomainError(
            ErrorCode.PRODUCT_MERGE_WITH_ITSELF, 'Cannot merge a product with itself'
        )

    canonical = await db.get(Product, req.product_id)
    duplicate = await db.get(Product, req.duplicate_id)
    if canonical is None:
        raise not_found(Product, req.product_id, detail='Canonical product not found')
    if duplicate is None:
        raise not_found(Product, req.duplicate_id, detail='Duplicate product not found')
    return canonical, duplicate


async def preview_merge(db: AsyncSession, req: ProductMergeRequest) -> list[tuple[str, int]]:
    """Count the rows riding on the duplicate, largest first, without touching any of them.

    Reported per `table.column` off the mapped metadata, so a new foreign key to `product`
    shows up the moment its model exists — no list to keep in step with `merge_products`.
    """
    _, duplicate = await _load_merge_pair(db, req)
    return await find_blocking_references(db, duplicate)


async def merge_products(db: AsyncSession, req: ProductMergeRequest) -> None:
    """Move the duplicate's history onto the canonical, drop its configuration, delete it.

    Both rows describe the same physical product entered twice, so every reference to what
    *happened* follows — including `fiscal_document_detail`. A stamped CFDI keeps its own
    `product_code` / `product_name` snapshot, so what the document says was invoiced does not
    change; only the catalog row it points at does, and that row is about to stop existing.

    How the duplicate was *set up* does not follow: its prices, labels, commission assignment
    and per-customer discounts are discarded, because the canonical is the row being kept and
    its own configuration is the one that survives.
    """
    _, duplicate = await _load_merge_pair(db, req)

    ids = {'canonical': req.product_id, 'duplicate': req.duplicate_id}
    # Raw statements: a bulk UPDATE or DELETE by foreign key needs no ORM instances, and the set
    # comes from the mapped metadata rather than a list, so a new foreign key to `product` is
    # handled as soon as its model exists (#112) — and is the same set the preview counts. Every
    # relation goes through this one loop, so which side of the split it falls on is the only
    # thing that varies.
    for table, column in referencing_columns(Product):
        if table.name in _MERGE_DISCARD:
            await db.execute(
                text(f'DELETE FROM {table.name} WHERE {column.name} = :duplicate'),
                {'duplicate': req.duplicate_id},
            )
        else:
            await db.execute(
                text(
                    f'UPDATE {table.name} SET {column.name} = :canonical '
                    f'WHERE {column.name} = :duplicate'
                ),
                ids,
            )

    await db.delete(duplicate)
    await db.commit()
