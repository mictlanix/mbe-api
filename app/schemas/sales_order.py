from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from app.enums import CurrencyCode, FulfillmentType, OrderOrigin, PaymentTerms, Priority
from app.schemas import CUSTOMER_DISPLAY_NAME_DESCRIPTION, CUSTOMER_NAME_DESCRIPTION, LocalDateTime
from app.schemas.sat_catalog import SatUnitOfMeasurementResponse

# ── Lifecycle ─────────────────────────────────────────────────────────────────


class DocumentStatus(StrEnum):
    """One lifecycle state, derived from the completed/cancelled/paid flags.

    Clients get a single state rather than three raw booleans they would have to combine
    themselves — and combine identically everywhere, or disagree about what an order is.
    """

    DRAFT = 'draft'
    COMPLETED = 'completed'
    PAID = 'paid'
    CANCELLED = 'cancelled'


def derive_status(*, completed: bool, cancelled: bool, paid: bool = False) -> DocumentStatus:
    if cancelled:
        return DocumentStatus.CANCELLED
    if paid:
        return DocumentStatus.PAID
    if completed:
        return DocumentStatus.COMPLETED
    return DocumentStatus.DRAFT


# ── Lines ─────────────────────────────────────────────────────────────────────


class SalesOrderLineCreate(BaseModel):
    product: int
    quantity: Decimal | None = Field(default=None, gt=0)
    price: Decimal | None = Field(default=None, ge=0)
    #: Omitted means the customer's override for the product, else 0 (spec 023 FR-001).
    discount_rate: Decimal | None = Field(default=None, ge=0, le=1)
    #: Omitted means the product's own rate. Supplied, it overrides for this line only (#135).
    tax_rate: Decimal | None = Field(default=None, ge=0, le=1)
    warehouse: int | None = None
    comment: str | None = None


class SalesOrderLineUpdate(BaseModel):
    quantity: Decimal | None = Field(default=None, gt=0)
    price: Decimal | None = Field(default=None, ge=0)
    discount_rate: Decimal | None = Field(default=None, ge=0, le=1)
    tax_rate: Decimal | None = Field(default=None, ge=0, le=1)
    warehouse: int | None = None
    comment: str | None = None


class SalesOrderLineResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    sales_order_detail_id: int
    product: int
    product_code: str
    product_name: str
    # The product's unit, in the same full shape the product endpoints return (#145). Not stored on
    # the line: `sales_order_detail` snapshots the code and the name and nothing else, so this is
    # read through the product and attached by `attach_derived`. `null` only if the SAT catalog has
    # no row for the product's unit.
    unit_of_measurement: SatUnitOfMeasurementResponse | None = None
    # The product's photo as a resolved URL (#157). Read through the product and attached by
    # `attach_derived` for the same reason the unit is: a resumed sale re-reads its lines and never
    # re-runs the lookup. `null` if the product has no photo.
    photo: str | None = None
    quantity: Decimal
    cost: Decimal
    price: Decimal
    discount_rate: Decimal
    tax_rate: Decimal
    tax_included: bool
    currency: CurrencyCode
    exchange_rate: Decimal
    warehouse: int | None
    #: The warehouse's name, joined from `warehouse` (#370): it may be another facility's. `null`
    #: when the line names no warehouse or the row is gone.
    warehouse_name: str | None = None
    comment: str | None
    # Derived, never stored (spec Assumption 7)
    subtotal: Decimal
    tax_total: Decimal
    total: Decimal


# ── Header ────────────────────────────────────────────────────────────────────


class SalesOrderCreate(BaseModel):
    """Every field is optional — an empty body opens a draft on configured defaults (FR-010)."""

    customer: int | None = None
    salesperson: int | None = None
    point_sale: int | None = None
    payment_terms: PaymentTerms | None = None
    currency: CurrencyCode | None = None
    date: LocalDateTime | None = None
    promise_date: LocalDateTime | None = None
    contact: int | None = None
    ship_to: int | None = None
    recipient: str | None = Field(default=None, max_length=13)
    customer_name: str | None = Field(default=None, max_length=100)
    priority: Priority = Priority.NORMAL
    comment: str | None = None
    # How the goods reach the customer, as the cashier stated it: delivered, collected at the
    # counter, or mixed. Omitted means not recorded — the API infers nothing on the caller's behalf,
    # because the third state is exactly what cannot be inferred from the address (#170).
    fulfillment_intent: FulfillmentType | None = Field(
        default=None,
        description=(
            'How the cashier said the goods would reach the customer: 0 pickup, 1 delivery, '
            '2 mixed (part collected, the rest shipped). Null means it was never recorded — '
            'not "delivery". Same scale as delivery_order.fulfillment_type, which never '
            'carries 2.'
        ),
    )
    # Which workflow raised this order (#209). Omitted means not recorded — the API infers nothing
    # from `point_sale` (the same register a walk-in sale would carry), from `customer` (the
    # walk-in customer is a register convention, not a rule), or from `fulfillment_intent` (which
    # says how goods leave, not where the order came from).
    origin: OrderOrigin | None = Field(
        default=None,
        description=(
            'Which workflow raised the order: 0 the point of sale, 1 the back office. Null '
            'means it was never recorded — not "point of sale". Set at creation; it cannot '
            'be changed afterwards.'
        ),
    )


class SalesOrderUpdate(BaseModel):
    customer: int | None = None
    salesperson: int | None = None
    payment_terms: PaymentTerms | None = None
    currency: CurrencyCode | None = None
    promise_date: LocalDateTime | None = None
    contact: int | None = None
    ship_to: int | None = None
    recipient: str | None = Field(default=None, max_length=13)
    customer_name: str | None = Field(default=None, max_length=100)
    # The one field that stays editable after completion (FR-011)
    priority: Priority | None = None
    comment: str | None = None
    # Editable while the sale is a draft, like every field but `priority`: the cashier can change
    # their mind about how the goods leave before the sale is confirmed. Sending `null` clears it
    # back to "not recorded", which is how the other nullable fields here behave (#170).
    fulfillment_intent: FulfillmentType | None = Field(
        default=None,
        description=(
            'How the cashier said the goods would reach the customer: 0 pickup, 1 delivery, '
            '2 mixed (part collected, the rest shipped). Null means it was never recorded — '
            'not "delivery". Same scale as delivery_order.fulfillment_type, which never '
            'carries 2.'
        ),
    )


class SalesOrderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    sales_order_id: int
    facility: int
    #: The facility's name, joined from `facility` (#370). `null` only if the row is gone.
    facility_name: str | None = None
    serial: int | None
    point_sale: int
    #: The point of sale's name, joined from `point_sale` (#370). `null` only if the row is gone.
    point_sale_name: str | None = None
    salesperson: int
    #: The salesperson's first and last name, as every `creator_name` (#370). `null` only if the
    #: employee row is gone.
    salesperson_name: str | None = None
    customer: int
    customer_name: str | None
    sales_quote: int | None
    payment_terms: PaymentTerms
    date: LocalDateTime
    #: When the order was confirmed (spec 037): the moment analytics count the sale on. Null on
    #: drafts.
    confirmation_time: LocalDateTime | None = None
    promise_date: LocalDateTime
    due_date: LocalDateTime
    contact: int | None
    ship_to: int | None
    recipient: str | None
    recipient_name: str | None
    currency: CurrencyCode
    exchange_rate: Decimal
    priority: Priority
    comment: str | None
    # `null` for every sale that predates #170 and every one raised without stating it. A client
    # must handle that rather than read it as `delivery`.
    fulfillment_intent: FulfillmentType | None = Field(
        default=None,
        description=(
            'How the cashier said the goods would reach the customer: 0 pickup, 1 delivery, '
            '2 mixed (part collected, the rest shipped). Null means it was never recorded — '
            'not "delivery". Same scale as delivery_order.fulfillment_type, which never '
            'carries 2.'
        ),
    )
    # `null` on every order raised before #209 and on every one raised without declaring it. A
    # client must handle that rather than read it as "point of sale".
    origin: OrderOrigin | None = Field(
        default=None,
        description=(
            'Which workflow raised the order: 0 the point of sale, 1 the back office. Null '
            'means it was never recorded — not "point of sale". Set at creation; it cannot '
            'be changed afterwards.'
        ),
    )
    status: DocumentStatus
    lines: list[SalesOrderLineResponse] = []
    subtotal: Decimal
    tax_total: Decimal
    total: Decimal
    balance: Decimal


class SalesOrderSummary(BaseModel):
    """Flat row for list endpoints — no lines, so a page of orders stays one query."""

    model_config = ConfigDict(from_attributes=True)

    sales_order_id: int
    serial: int | None
    customer: int
    #: The per-document override, exactly as the data dictionary defines it — null on every sale
    #: that did not set one, which is every ordinary sale. Read `customer_display_name` to show a
    #: customer on a row; this field only says whether the document overrides that name.
    customer_name: str | None = Field(default=None, description=CUSTOMER_NAME_DESCRIPTION)
    #: The customer's own name, joined from `customer` (#172). A list row has no other way to it:
    #: resolving it client-side costs one `GET /customers/{id}` per distinct customer on the page,
    #: and there is no fetch-by-ids to batch that into. `null` only if the customer row is gone.
    customer_display_name: str | None = Field(
        default=None, description=CUSTOMER_DISPLAY_NAME_DESCRIPTION
    )
    #: The quote this order was converted from, or `null` (#209). A plain column on the order, so
    #: a list row carries it for free — it answers "what preceded this", which is a different
    #: question from `origin`'s "which workflow raised this", and the two stay independent.
    sales_quote: int | None = None
    salesperson: int
    date: LocalDateTime
    due_date: LocalDateTime
    currency: CurrencyCode
    status: DocumentStatus
    # Which workflow raised the order, on the row itself — a back-office list separates itself from
    # the register's without one `GET /sales-orders/{id}` per row (#209).
    origin: OrderOrigin | None = Field(
        default=None,
        description=(
            'Which workflow raised the order: 0 the point of sale, 1 the back office. Null means '
            'it was never recorded — not "point of sale". Set at creation; it cannot be '
            'changed afterwards.'
        ),
    )
    total: Decimal
    balance: Decimal


# ── Product lookup ────────────────────────────────────────────────────────────


class ProductStockResponse(BaseModel):
    warehouse: int
    warehouse_name: str | None = None
    #: The facility that owns the warehouse (#242). `None` only for an explicitly requested
    #: warehouse that does not exist, which is still reported, with zero stock.
    facility: int | None = None
    facility_name: str | None = None
    #: What is physically there.
    on_hand: Decimal
    #: What can still be promised: on-hand less what confirmed orders have reserved. This is the
    #: figure confirmation checks against, so it is the one that predicts whether a sale will go
    #: through. `on_hand` is kept beside it because "we have five, three are spoken for" is more
    #: use to a salesperson than either number alone.
    available: Decimal


class ProductLookupResponse(BaseModel):
    product: int
    code: str
    name: str
    sku: str | None
    brand: str | None
    model: str | None
    bar_code: str | None
    #: So a capture grid can show the unit on the row it just scanned, without a second call per
    #: product to `/products` (#145).
    unit_of_measurement: SatUnitOfMeasurementResponse | None = None
    #: The product's photo as a resolved URL, for the thumbnail beside the row a capture grid just
    #: scanned — same reason as the unit above, and reading `/products` for it asks a cashier to
    #: hold a privilege the sale itself does not need (#157). `null` if the product has no photo.
    photo: str | None = None
    price: Decimal
    tax_rate: Decimal
    tax_included: bool
    min_order_qty: int
    stock_required: bool
    stockable: bool
    stock: list[ProductStockResponse] = []
