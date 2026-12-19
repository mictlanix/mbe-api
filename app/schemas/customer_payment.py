from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from app.enums import CurrencyCode, PaymentMethod, PaymentType
from app.schemas import CUSTOMER_DISPLAY_NAME_DESCRIPTION, CUSTOMER_NAME_DESCRIPTION, LocalDateTime


class CustomerPaymentCreate(BaseModel):
    customer: int
    amount: Decimal = Field(gt=0)
    method: PaymentMethod
    currency: CurrencyCode | None = None
    payment_charge: int | None = None
    reference: str | None = Field(default=None, max_length=50)
    date: LocalDateTime | None = None
    payment_type: PaymentType = PaymentType.IMMEDIATE


class PaymentRejection(BaseModel):
    """A payment's latest rejection, read back from its incidence (#310)."""

    reason: str | None
    rejected_by: int
    rejected_at: LocalDateTime | None


class CustomerPaymentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    customer_payment_id: int
    customer: int
    #: The customer's own name, joined from `customer` (#270). Same field name as
    #: `SalesOrderSummary.customer_display_name`, so the payment and order lists agree.
    customer_display_name: str | None = Field(
        default=None, description=CUSTOMER_DISPLAY_NAME_DESCRIPTION
    )
    amount: Decimal
    currency: CurrencyCode
    method: PaymentMethod
    payment_charge: int | None
    reference: str | None
    date: LocalDateTime
    facility: int
    #: The facility's name, joined from `facility` (#370). `null` only if the row is gone.
    facility_name: str | None = None
    #: The folio on the payment's ticket: its facility's payment sequence, shared with the current
    #: system (spec 035). 0 only on payments written before this API numbered them.
    serial: int
    cash_session: int | None
    #: The cash session's cashier, as the analytics `salesperson` of a payment (#394). Null, with
    #: its name, when the payment has no cash session.
    salesperson: int | None = None
    salesperson_name: str | None = None
    payment_type: PaymentType
    verifier: int | None
    # Derived: amount less its non-cancelled applications and their change (never stored)
    unapplied: Decimal
    #: The latest rejection, or null if never rejected. A rejection blocks nothing: the payment
    #: stays unverified and can still be verified or rejected again (#310).
    last_rejection: PaymentRejection | None = None


class ApplicationCreate(BaseModel):
    sales_order: int
    amount: Decimal = Field(gt=0)
    # Change handed back on a cash tender; it consumes the payment's unapplied amount too (spec 033)
    amount_change: Decimal = Field(default=Decimal(0), ge=0)


class ApplicationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    sales_order_payment_id: int
    sales_order: int
    customer_payment: int
    amount: Decimal
    amount_change: Decimal
    applier: int | None
    date: LocalDateTime | None
    cancelled: bool


class OrderApplicationResponse(ApplicationResponse):
    """An application seen from the order's side, with its payment flattened onto it (#134).

    The payment fields are the ones needed to render a row — how it was tendered, what identifies
    it, and whether verification has passed. `date` stays the application's; the payment's own is
    `payment_date`, because the two differ whenever a payment is applied later than it was taken.
    """

    method: PaymentMethod
    currency: CurrencyCode
    reference: str | None
    payment_date: LocalDateTime
    payment_type: PaymentType
    verifier: int | None


class ReversalRequest(BaseModel):
    """The reason is mandatory — SC-009 allows no anonymous or unexplained reversal."""

    reason: str = Field(min_length=1, max_length=500)


class RejectionRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


class OutstandingOrderResponse(BaseModel):
    sales_order_id: int
    serial: int | None
    customer: int
    #: The per-document override, null on every order that did not set one — which was all 1,840
    #: outstanding orders when #174 was raised, so a list rendering it showed a dash on every row.
    #: Read `customer_display_name` to show a customer; this only says whether the document
    #: overrides that name.
    customer_name: str | None = Field(default=None, description=CUSTOMER_NAME_DESCRIPTION)
    #: The customer's own name, joined from `customer` (#174). Same field name as
    #: `SalesOrderSummary.customer_display_name` (#173), so the two lists agree.
    customer_display_name: str | None = Field(
        default=None, description=CUSTOMER_DISPLAY_NAME_DESCRIPTION
    )
    date: LocalDateTime
    due_date: LocalDateTime
    currency: CurrencyCode
    total: Decimal
    balance: Decimal
