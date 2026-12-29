"""Accounts receivable and accounts payable views and statements (spec 033, contracts/accounts.md).

Both sides share these shapes. Fields that exist on one side only are optional: the sales agent
on customers, the facility and salesperson on orders, the cutoff on suppliers.
"""

from datetime import date
from decimal import Decimal
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_core import PydanticCustomError

from app.enums import CurrencyCode, PaymentMethod
from app.schemas import LocalDateTime
from app.schemas.problem import WarningPart
from app.schemas.sales_quote import QuoteEmailRequest


class Buckets(BaseModel):
    """Aging by days past due. Each document lands in exactly one, so they add up to owed."""

    model_config = ConfigDict(populate_by_name=True)

    current: Decimal
    days_1_30: Decimal = Field(alias='1-30')
    days_31_60: Decimal = Field(alias='31-60')
    days_61_90: Decimal = Field(alias='61-90')
    days_90_plus: Decimal = Field(alias='90+')


class PartySummary(BaseModel):
    party: int
    name: str
    #: Customers only: `customer.salesperson`.
    sales_agent: int | None = None
    sales_agent_name: str | None = None
    owed: Decimal
    overdue: Decimal
    buckets: Buckets
    oldest: LocalDateTime | None
    credit: Decimal
    net: Decimal
    credit_limit: Decimal | None = Field(
        description="The party's one limit, company-wide: a customer's is not per facility."
    )
    credit_days: int | None
    owed_company: Decimal = Field(
        description='Owed across every facility, whatever the scope: the balance the credit '
        'limit is used by. Utilization and available credit read it (FR-015, #388).'
    )
    utilization: Decimal | None = Field(
        description='owed_company ÷ credit_limit, company-wide like the limit, so it can exceed '
        'owed ÷ credit_limit for a facility-scoped reader; null without a limit.'
    )
    available_credit: Decimal | None = Field(
        description='credit_limit − owed_company, company-wide; null without a limit.'
    )


class AccountScope(BaseModel):
    facility: int | None
    all_facilities: bool


class AccountTotals(BaseModel):
    """Null each, with `analytics.history_missing`, when the month-end `as_of` read was never
    written: nothing to total is no 0.00 (#435)."""

    owed: Decimal | None
    overdue: Decimal | None
    buckets: Buckets | None


class AccountsSummaryResponse(BaseModel):
    items: list[PartySummary]
    total: int
    scope: AccountScope
    totals: AccountTotals
    #: Suppliers only: balances count from this date; null until go-live sets it.
    cutoff: LocalDateTime | None = None
    as_of: date | None = Field(
        None,
        description='Customers only: the day the balances are at, today or the stored month-end '
        'the `as_of` parameter read (#388). Null on accounts payable.',
    )
    warnings: list[WarningPart] = Field(
        default=[],
        description='`analytics.history_missing` when the month-end `as_of` read was never '
        'written: the list is then empty, not a sign that nobody owed anything (#414).',
    )


class LinkedDocument(BaseModel):
    id: int
    label: str


class OpenDocument(BaseModel):
    id: int
    #: Null for a PO, which has no serial.
    serial: int | None
    date: LocalDateTime
    due_date: LocalDateTime | None
    days_past_due: int
    bucket: str
    #: Orders only.
    facility: int | None = None
    facility_code: str | None = None
    salesperson: int | None = None
    #: As `sales_agent_name`; null without a salesperson or once the employee row is gone.
    salesperson_name: str | None = None
    linked: list[LinkedDocument]
    currency: CurrencyCode
    exchange_rate: Decimal
    total: Decimal
    #: Refunds and credit notes on an order; returns on a PO, always 0.
    deductions: Decimal
    applied: Decimal
    balance: Decimal


class AccountPayment(BaseModel):
    id: int
    serial: int | None
    date: LocalDateTime
    method: PaymentMethod | None
    currency: CurrencyCode
    amount: Decimal
    #: What can still be applied: unapplied on a customer payment, credit on a supplier payment.
    unapplied: Decimal


class PartyDetail(BaseModel):
    summary: PartySummary
    documents: list[OpenDocument]
    payments: list[AccountPayment]


class StatementEmailRequest(BaseModel):
    """Contacts of the party and typed addresses; at most 10 recipients in all (FR-024)."""

    contacts: list[int] = Field(default=[], max_length=10)
    to: list[str] = Field(default=[], max_length=10)

    @field_validator('to')
    @classmethod
    def _valid_and_distinct(cls, value: list[str]) -> list[str]:
        """Quotes' rule (spec 024): trimmed, checked, deduplicated case-insensitively."""
        return QuoteEmailRequest._valid_and_distinct(value)

    @model_validator(mode='after')
    def _someone(self) -> Self:
        if not self.contacts and not self.to:
            raise PydanticCustomError(
                'statement_email_no_recipient', 'Choose at least one contact or type an address'
            )
        return self


class StatementEmailResponse(BaseModel):
    sent_at: LocalDateTime
    to: list[str]
