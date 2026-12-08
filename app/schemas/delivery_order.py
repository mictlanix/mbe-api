from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, computed_field

from app.enums import DeliveryOrderStatus, FulfillmentType
from app.schemas import CUSTOMER_DISPLAY_NAME_DESCRIPTION, LocalDateTime

# ── Lines ─────────────────────────────────────────────────────────────────────


class DeliveryOrderLineResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    delivery_order_detail_id: int
    sales_order_detail: int | None
    product: int
    product_code: str
    product_name: str
    warehouse: int
    #: The warehouse's name, joined from `warehouse` (#370): it may be another facility's. `null`
    #: only if the row is gone.
    warehouse_name: str | None = None
    quantity: Decimal
    committed_quantity: Decimal
    delivered_quantity: Decimal
    returned_quantity: Decimal

    @computed_field
    @property
    def open_quantity(self) -> Decimal:
        """What is still loadable: ordered less delivered, returned and committed (FR-026).

        Returned quantity is subtracted because those goods are accounted for elsewhere — by the
        child order a partial delivery creates, or by the requeue that puts them back in play.
        """
        return (
            self.quantity
            - self.delivered_quantity
            - self.returned_quantity
            - self.committed_quantity
        )


class DeliveryOrderLineUpdate(BaseModel):
    quantity: Decimal = Field(gt=0)


class DeliveryOrderLineRequest(BaseModel):
    """One sales-order line, and how much of it this delivery should carry (#138)."""

    sales_order_detail: int
    quantity: Decimal = Field(gt=0)


class DeliverableLineResponse(BaseModel):
    """A sales line with something left to deliver, and how much (#313)."""

    model_config = ConfigDict(from_attributes=True)

    sales_order: int
    sales_order_detail: int
    facility: int
    product: int
    product_code: str
    product_name: str
    # Null when the sale named none; `add_line` then dispatches from the delivery order's facility.
    warehouse: int | None
    #: The warehouse's name, joined from `warehouse` (#370): it may be another facility's. `null`
    #: when the sale named none or the row is gone.
    warehouse_name: str | None = None
    quantity: Decimal
    covered: Decimal

    @computed_field
    @property
    def remaining(self) -> Decimal:
        return self.quantity - self.covered


# ── Header ────────────────────────────────────────────────────────────────────


class DeliveryOrderCreate(BaseModel):
    """Raised from a sales order — the only origin (spec Assumptions)."""

    sales_order: int
    # Omitted means "work it out from the ship-to address". Supplied when one sales order splits
    # across both kinds: part collected at the counter, the rest shipped (FR-005a).
    fulfillment_type: FulfillmentType | None = None
    # Omitted means every quantity the sale still owes — the original and only behaviour. Supplied
    # when one sale splits across several destinations, so this delivery must claim a named subset
    # rather than everything left (#138). An explicit empty list is the third case and the opposite
    # of omitting it: create the destination now, carrying nothing, and assign quantities into it
    # afterwards with `POST /{id}/lines` (#163, #165). The three stay distinguishable because the
    # service tests `lines is not None`, never truthiness — `if lines:` would fold the empty list
    # back into the omitted case and claim everything the sale owes.
    lines: list[DeliveryOrderLineRequest] | None = None
    # The destination's own header, for that same split: each address needs its own contact, date
    # and instructions. Each falls back to the sale's value when omitted, so a caller that sets
    # none of them gets exactly what it got before (#146).
    ship_to: int | None = None
    contact: int | None = None
    date: LocalDateTime | None = None
    comment: str | None = None


class DeliveryOrderUpdate(BaseModel):
    date: LocalDateTime | None = None
    priority: int | None = Field(default=None, ge=0)
    ship_to: int | None = None
    contact: int | None = None
    comment: str | None = None


class ReasonRequest(BaseModel):
    """Rejection, cancellation and failure all have to say why (FR-007, FR-023)."""

    reason: str = Field(min_length=1)


class DeliveryOrderSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    delivery_order_id: int
    facility: int
    serial: int | None
    customer: int
    #: The customer's own name, joined from `customer` (#324, #325), as on `SalesOrderSummary`.
    customer_display_name: str | None = Field(
        default=None, description=CUSTOMER_DISPLAY_NAME_DESCRIPTION
    )
    # The sales this delivery draws on, derived from the lines and attached by
    # `attach_sales_orders` (#147). A list, not a value: a delivery order and a sales order are
    # many-to-many — one sale splits across destinations, one shipment consolidates several of a
    # customer's sales. This was `sales_order: int | None`, filled by `min()` over the lines, which
    # named one sale of a consolidated shipment and dropped the rest with nothing in the response to
    # say so. Defaulted rather than required so a path that has not attached it answers `[]` instead
    # of failing serialisation; `[]` also covers a line set with no sales-order link at all, and a
    # destination created empty and not yet filled.
    sales_orders: list[int] = []
    ship_to: int | None
    #: `ship_to` as one line, the way mbe-ui formats an address (#324, #325). `null` for a counter
    #: pickup, which has no ship-to, or if the address row is gone.
    ship_to_label: str | None = None
    #: The facility's name, joined from `facility` (#324, #325). `null` only if the row is gone.
    facility_name: str | None = None
    date: LocalDateTime | None
    priority: int
    status: DeliveryOrderStatus
    fulfillment_type: FulfillmentType
    parent_delivery_order: int | None


class DeliveryOrderResponse(DeliveryOrderSummary):
    contact: int | None
    comment: str | None
    rejection_reason: str | None
    proof_of_delivery: int | None
    creation_time: LocalDateTime
    modification_time: LocalDateTime
    lines: list[DeliveryOrderLineResponse] = []


# ── History and proof ─────────────────────────────────────────────────────────


class DeliveryOrderEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    delivery_order_event_id: int
    from_status: DeliveryOrderStatus | None
    to_status: DeliveryOrderStatus
    employee: int
    #: The employee's first and last name, as every `creator_name` (#370). `null` only if the
    #: employee row is gone.
    employee_name: str | None = None
    event_time: LocalDateTime
    reason: str | None


class ProofOfDeliveryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    proof_of_delivery_id: int
    receiver_name: str
    receiver_id_shown: str
    captured_time: LocalDateTime
    captured_by: int
    # The filename only. The bytes come from an authenticated route, never a static URL (FR-044a).
    image_file: str
